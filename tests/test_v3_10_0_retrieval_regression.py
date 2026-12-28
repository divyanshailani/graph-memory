"""
v3.10.0 retrieval regression check.

The refresh must not weaken retrieval. The failure this measures is the one that
makes memory actively harmful: a stale note sitting in the injected snapshot with
enough trust to override the current answer, so an agent that would have answered
correctly from the repo answers wrong from memory.

Setup: one retired fact ("Heroku v82") last verified 300 days ago, and one current
fact ("Heroku v83") verified now. With a 30-day half-life the retired note's
effective trust is ~0.001, far under the 0.7 snapshot floor.

Measured:
1. `search_nodes` at the default 0.6 floor returns the current fact and not the retired one.
2. The injected snapshot mentions v83 and never v82.
3. Teeth check: with the retired note's verification time reset to now, the same
   query and snapshot *do* see it — so (1) and (2) are the decay floor working, not
   a query that misses the row.
"""
import json

import pytest

from graph_memory.core import engine
from graph_memory.core.snapshot import generate_active_snapshot


@pytest.fixture()
def db(tmp_path):
    return str(tmp_path / "graph_memory.sqlite")


def _add_fact(db_path, node_id, description):
    engine.batch_create_entities(
        db_path,
        [{"name": node_id, "entityType": "Fact_Node", "observations": {"description": description}}],
    )


def _set_verified_days_ago(db_path, node_id, days):
    from datetime import datetime, timedelta, timezone

    stamp = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with engine.get_connection(db_path) as conn:
        with engine.write_transaction(conn):
            conn.execute(
                "UPDATE Nodes SET last_verified_at = ? WHERE id = ?", (stamp, node_id)
            )


def test_stale_note_cannot_override_the_current_answer(db):
    _add_fact(db, "deploy_target", "Deploy target is Heroku v82")
    _add_fact(db, "deploy_target_2026_12", "Deploy target is Heroku v83")
    _set_verified_days_ago(db, "deploy_target", 300)

    hits = engine.search_nodes(db, "deploy target", min_trust=0.6)
    ids = [h["id"] for h in hits]
    assert "deploy_target_2026_12" in ids
    assert "deploy_target" not in ids

    snapshot = generate_active_snapshot(db, max_tokens=600, min_trust=0.7)
    assert "Deploy target is Heroku v83" in snapshot
    assert "Deploy target is Heroku v82" not in snapshot


def test_the_measurement_has_teeth(db):
    """Same rows, no decay: both notes surface, so the assertions above are not vacuous."""
    _add_fact(db, "deploy_target", "Deploy target is Heroku v82")
    _add_fact(db, "deploy_target_2026_12", "Deploy target is Heroku v83")

    hits = engine.search_nodes(db, "deploy target", min_trust=0.6)
    assert {h["id"] for h in hits} == {"deploy_target", "deploy_target_2026_12"}

    snapshot = generate_active_snapshot(db, max_tokens=600, min_trust=0.7)
    assert "Deploy target is Heroku v82" in snapshot
    assert "Deploy target is Heroku v83" in snapshot
    # ...and the hazard is concrete: at equal trust the retired note sorts first
    # (tie-break is node id), so an agent reading top-down would meet v82 before v83.
    # That is precisely the state the decay floor above prevents.
    facts = [ln for ln in snapshot.splitlines() if ln.startswith("- [deploy_target")]
    assert "Heroku v82" in facts[0]
    assert "Heroku v83" in facts[1]
