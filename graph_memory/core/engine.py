import sqlite3
import json
import os
import hashlib
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from typing import Optional

# ---------------------------------------------------------------------------
# Database Configuration
# ---------------------------------------------------------------------------

def get_db_path(workspace_dir: str = None) -> str:
    """
    Resolve the SQLite database path. Checks GRAPH_MEMORY_DB_PATH env var first,
    then falls back to workspace_dir/.agents/graph_memory.sqlite.
    """
    env_path = os.environ.get("GRAPH_MEMORY_DB_PATH")
    if env_path:
        return env_path
    
    if not workspace_dir:
        workspace_dir = os.getcwd()
        
    agents_dir = os.path.join(workspace_dir, ".agents")
    os.makedirs(agents_dir, exist_ok=True)
    return os.path.join(agents_dir, "graph_memory.sqlite")

# ---------------------------------------------------------------------------
# Concurrency & Transactions
# ---------------------------------------------------------------------------

@contextmanager
def get_connection(db_path: str):
    """
    Provides a base connection with required PRAGMAs for concurrency and integrity.
    """
    # check_same_thread=False allows multi-agent thread pools (like CrewAI) to share connections safely.
    conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
    # WAL mode for concurrent readers and a single writer
    conn.execute("PRAGMA journal_mode = WAL;")
    # Enforce foreign key constraints
    conn.execute("PRAGMA foreign_keys = ON;")
    # Enable auto-vacuum to instantly reclaim space when nodes are pruned/soft-deleted
    conn.execute("PRAGMA auto_vacuum = INCREMENTAL;")
    
    try:
        yield conn
    finally:
        conn.close()

@contextmanager
def write_transaction(conn: sqlite3.Connection):
    """
    Forces an immediate write-lock. 
    Prevents 'database is locked' deadlock errors when multiple agents try to write simultaneously in WAL mode.
    """
    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield conn
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise e

# ---------------------------------------------------------------------------
# Schema Initialization
# ---------------------------------------------------------------------------

def _migrate_v1(conn: sqlite3.Connection):
    """v1 -> v2: the trust/verification columns, previously re-attempted on every
    init via try/except ALTER. Now they run exactly once, on upgrade, and a
    database created after v3.9.0 carries them in the base DDL instead."""
    for table, column, decl in (
        ("Nodes", "trust_score", "FLOAT DEFAULT 1.0"),
        ("Edges", "trust_score", "FLOAT DEFAULT 1.0"),
        ("Nodes", "verification_method", "TEXT DEFAULT 'unknown'"),
        ("Edges", "verification_method", "TEXT DEFAULT 'unknown'"),
    ):
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _migrate_v2(conn: sqlite3.Connection):
    """v2 -> v3: target-side edge index. Edges' UNIQUE(source, target, type) only
    serves source-side scans; sweeps, stub detection and cross-file resolution all
    filter on target_id, which was a full scan. Same statement also lands in the
    base DDL below for fresh databases."""
    conn.execute("CREATE INDEX IF NOT EXISTS idx_edges_target ON Edges(target_id, relation_type)")


_MIGRATIONS = {1: _migrate_v1, 2: _migrate_v2}

SCHEMA_VERSION = 3

def init_db(db_path: str):
    """
    Initialize the Trust-Weighted Epistemic Graph schema.

    Schema evolution is versioned (v3.9.0): `schema_version` holds one row, and
    `_MIGRATIONS[v]` upgrades a database from version v to v+1. Fresh databases
    are created at the latest version and no migration runs; databases from
    before versioning exist are treated as version 1 (the historical
    try/except-ALTER state) and upgraded in order. An upgrade failure rolls back
    the whole init transaction, so a half-migrated file never records a version.
    """
    with get_connection(db_path) as conn:
        with write_transaction(conn):
            # Snapshot pre-existing tables before any DDL: this decides whether
            # the store is fresh or predates schema versioning.
            legacy_db = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'Nodes'"
            ).fetchone() is not None
            # Nodes Table (Entities)
            # Includes tracking for memory decay and soft deletes.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS Nodes (
                    id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    properties TEXT, -- JSON payload
                    created_at TEXT NOT NULL,
                    last_verified_at TEXT,
                    updated_at TEXT NOT NULL,
                    access_count INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'active', -- active, superseded
                    is_deleted INTEGER DEFAULT 0,
                    trust_score FLOAT DEFAULT 1.0,
                    verification_method TEXT DEFAULT 'unknown'
                )
            """)
            
            # Edges Table (Relations)
            # Uses ON DELETE CASCADE and a UNIQUE composite key.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS Edges (
                    source_id TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    relation_type TEXT NOT NULL,
                    properties TEXT, -- JSON payload
                    created_at TEXT NOT NULL,
                    last_verified_at TEXT,
                    status TEXT DEFAULT 'active', -- active, superseded
                    trust_score FLOAT DEFAULT 1.0,
                    verification_method TEXT DEFAULT 'unknown',
                    FOREIGN KEY(source_id) REFERENCES Nodes(id) ON DELETE CASCADE,
                    FOREIGN KEY(target_id) REFERENCES Nodes(id) ON DELETE CASCADE,
                    UNIQUE(source_id, target_id, relation_type)
                )
            """)
            
            # Decision_Ledger Table (First-Class Multi-Agent Audit Trail)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS Decision_Ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    node_id TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    rationale TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    FOREIGN KEY(node_id) REFERENCES Nodes(id) ON DELETE CASCADE
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_agent ON Decision_Ledger(agent_name);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_node ON Decision_Ledger(node_id);")

            # Session_Logs Table & FTS5 Index (Episodic Multi-Session Archive)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS Session_Logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_session_id ON Session_Logs(session_id);")
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS Session_Logs_fts USING fts5(session_id, agent_name, role, content);")

            # Snapshot cache: stores the last rendered prompt snapshot with a content
            # fingerprint so unchanged graphs return byte-identical text (prompt-cache stable).
            conn.execute("""
                CREATE TABLE IF NOT EXISTS Snapshot_Cache (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    fingerprint TEXT NOT NULL,
                    content TEXT NOT NULL,
                    generated_at TEXT NOT NULL
                )
            """)

            # --- Schema versioning (v3.9.0) -----------------------------
            # A database predating this table is version 1: its historical
            # schema was tracked only through the try/except ALTERs that used
            # to run on every init. Those ALTERs now live in _MIGRATIONS[1] and
            # run exactly once, on upgrade.
            conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
            row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
            if row is None:
                current_version = 1 if legacy_db else SCHEMA_VERSION
                conn.execute("INSERT INTO schema_version (version) VALUES (?)", (current_version,))
            else:
                current_version = row[0]
            if current_version > SCHEMA_VERSION:
                raise sqlite3.OperationalError(
                    f"Database schema v{current_version} is newer than this build supports "
                    f"(v{SCHEMA_VERSION}). Upgrade graph-memory before opening it."
                )
            
            # FTS5 Shadow Table for Full-Text Search
            conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS NodesFTS USING fts5(
                    id, label, properties, content='Nodes', content_rowid='rowid'
                )
            """)
            
            # Triggers to keep FTS5 synchronized with the main Nodes table
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS tr_nodes_ai AFTER INSERT ON Nodes BEGIN
                    INSERT INTO NodesFTS(rowid, id, label, properties)
                    VALUES (new.rowid, new.id, new.label, new.properties);
                END;
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS tr_nodes_ad AFTER DELETE ON Nodes BEGIN
                    INSERT INTO NodesFTS(NodesFTS, rowid, id, label, properties)
                    VALUES ('delete', old.rowid, old.id, old.label, old.properties);
                END;
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS tr_nodes_au AFTER UPDATE ON Nodes BEGIN
                    INSERT INTO NodesFTS(NodesFTS, rowid, id, label, properties)
                    VALUES ('delete', old.rowid, old.id, old.label, old.properties);
                    INSERT INTO NodesFTS(rowid, id, label, properties)
                    VALUES (new.rowid, new.id, new.label, new.properties);
                END;
            """)
            
            # JSON Expression Index
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_nodes_type
                ON Nodes(json_extract(properties, '$.type'))
            """)

            # Target-side edge index (v3.9.0): stub detection, sweep_orphans and
            # cross-file resolution filter on target_id, which the composite
            # UNIQUE(source, target, type) cannot serve. Fresh databases get it
            # here; v2-and-older stores get it via _migrate_v2.
            conn.execute("CREATE INDEX IF NOT EXISTS idx_edges_target ON Edges(target_id, relation_type)")

            # Pending migrations run last, once all current DDL exists, and the
            # version is only recorded after every step succeeded — the
            # surrounding write_transaction rolls the lot back on failure.
            while current_version < SCHEMA_VERSION:
                _MIGRATIONS[current_version](conn)
                current_version += 1
                conn.execute("UPDATE schema_version SET version = ?", (current_version,))

        # NOTE (v3.7.0): identifier/substring search uses a LIKE-based fallback in
        # search_nodes instead of a second FTS5 index. An external-content trigram
        # FTS5 table with keep-in-sync triggers proved fragile under WAL on
        # SQLite 3.50.4 (trigger-driven updates intermittently raised "database
        # disk image is malformed"); a substring scan over node IDs delivers the
        # same behavior with no corruption surface.

def calculate_effective_trust(base_trust: float, last_verified_at: str, half_life_days: float = 30.0) -> float:
    """
    Calculates time-decayed effective trust score based on Ebbinghaus forgetting curve half-life.
    Formula: base_trust * (0.5 ** (elapsed_days / half_life_days))
    """
    if not last_verified_at:
        return base_trust
    try:
        verified_dt = datetime.fromisoformat(last_verified_at)
        now = datetime.now(timezone.utc)
        if verified_dt.tzinfo is None:
            verified_dt = verified_dt.replace(tzinfo=timezone.utc)
        elapsed_days = (now - verified_dt).total_seconds() / 86400.0
        if elapsed_days <= 0:
            return base_trust
        decay_factor = 0.5 ** (elapsed_days / half_life_days)
        return round(base_trust * decay_factor, 4)
    except Exception:
        return base_trust

def get_effective_trust_for_node(db_path: str, node_id: str, half_life_days: float = 30.0) -> float:
    """Returns effective trust score for a node."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT trust_score, last_verified_at FROM Nodes WHERE id = ?", (node_id,)).fetchone()
        if not row:
            return 1.0
        return calculate_effective_trust(row[0] or 1.0, row[1], half_life_days)

def record_decision_ledger(db_path: str, node_id: str, agent_name: str, action: str, rationale: str):
    """Records an entry in the first-class Decision_Ledger table."""
    with get_connection(db_path) as conn:
        with write_transaction(conn):
            conn.execute("""
                INSERT INTO Decision_Ledger (node_id, agent_name, action, rationale, timestamp)
                VALUES (?, ?, ?, ?, ?)
            """, (node_id, agent_name or "System", action, rationale or "N/A", now_iso()))

def query_decision_ledger(db_path: str, agent_name: str = None, node_id: str = None, days: int = None, limit: int = 50) -> list:
    """Queries historical decision entries across nodes by agent, node_id, or timeframe."""
    with get_connection(db_path) as conn:
        query = "SELECT id, node_id, agent_name, action, rationale, timestamp FROM Decision_Ledger WHERE 1=1"
        params = []
        if agent_name:
            query += " AND agent_name = ?"
            params.append(agent_name)
        if node_id:
            query += " AND node_id = ?"
            params.append(node_id)
        if days:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            query += " AND timestamp >= ?"
            params.append(cutoff)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        
        rows = conn.execute(query, params).fetchall()
        return [
            {
                "id": r[0],
                "node_id": r[1],
                "agent_name": r[2],
                "action": r[3],
                "rationale": r[4],
                "timestamp": r[5]
            }
            for r in rows
        ]

def log_session_message(db_path: str, session_id: str, agent_name: str, role: str, content: str) -> int:
    """Logs a conversation message into Session_Logs and updates FTS5 index."""
    init_db(db_path)
    ts = now_iso()
    with get_connection(db_path) as conn:
        with write_transaction(conn):
            cursor = conn.execute("""
                INSERT INTO Session_Logs (session_id, agent_name, role, content, timestamp)
                VALUES (?, ?, ?, ?, ?)
            """, (session_id, agent_name, role, content, ts))
            row_id = cursor.lastrowid
            try:
                conn.execute("""
                    INSERT INTO Session_Logs_fts (rowid, session_id, agent_name, role, content)
                    VALUES (?, ?, ?, ?, ?)
                """, (row_id, session_id, agent_name, role, content))
            except sqlite3.OperationalError:
                pass
            return row_id

def search_session_logs(db_path: str, query_str: str, session_id: str = None, limit: int = 20) -> list:
    """Performs FTS5 search across historic session logs."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        formatted_query = ' OR '.join(query_str.split()) if '"' not in query_str else query_str
        sql = """
            SELECT s.id, s.session_id, s.agent_name, s.role, s.content, s.timestamp
            FROM Session_Logs s
            JOIN Session_Logs_fts fts ON s.id = fts.rowid
            WHERE Session_Logs_fts MATCH ?
        """
        params = [formatted_query]
        if session_id:
            sql += " AND s.session_id = ?"
            params.append(session_id)
        sql += " ORDER BY s.id DESC LIMIT ?"
        params.append(limit)
        
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            # Fallback to LIKE if FTS expression fails
            sql_fallback = "SELECT id, session_id, agent_name, role, content, timestamp FROM Session_Logs WHERE content LIKE ? ORDER BY id DESC LIMIT ?"
            rows = conn.execute(sql_fallback, (f"%{query_str}%", limit)).fetchall()
            
        return [
            {
                "id": r[0],
                "session_id": r[1],
                "agent_name": r[2],
                "role": r[3],
                "content": r[4],
                "timestamp": r[5]
            }
            for r in rows
        ]

# ---------------------------------------------------------------------------
# Core Operations
# ---------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def search_nodes(db_path: str, query: str, min_trust: float = 0.6, half_life_days: float = 30.0) -> list:
    """
    Full-Text Search across the graph using FTS5. Excludes soft-deleted nodes and those below effective trust threshold.
    Calculates time-decayed effective trust score dynamically based on last_verified_at.
    Access-count bumps for all matched nodes are batched into a single write transaction.
    """
    init_db(db_path)
    with get_connection(db_path) as conn:
        try:
            rows = conn.execute("""
                SELECT n.id, n.label, n.properties, n.status, n.trust_score, n.last_verified_at 
                FROM NodesFTS f
                JOIN Nodes n ON f.rowid = n.rowid
                WHERE NodesFTS MATCH ? AND n.is_deleted = 0
                ORDER BY rank
                LIMIT 50
            """, (query,)).fetchall()
        except sqlite3.OperationalError:
            rows = []

        # Identifier fallback: single tokens like 'effective_trus' tokenize to nothing
        # in the unicode61 index — substring-match node IDs directly instead.
        if not rows and len(query) >= 3 and len(query.split()) == 1:
            try:
                rows = conn.execute("""
                    SELECT n.id, n.label, n.properties, n.status, n.trust_score, n.last_verified_at
                    FROM Nodes n
                    WHERE n.is_deleted = 0 AND n.id LIKE ?
                    ORDER BY n.id ASC
                    LIMIT 50
                """, (f"%{query}%",)).fetchall()
            except sqlite3.OperationalError:
                rows = []

        results = []
        matched_ids = []
        for row in rows:
            node_id, label, props_json, status, base_trust, last_verified_at = row
            eff_trust = calculate_effective_trust(base_trust or 1.0, last_verified_at, half_life_days)
            
            if eff_trust < min_trust:
                continue
                
            props = json.loads(props_json) if props_json else {}
            results.append({
                "id": node_id,
                "label": label,
                "properties": props,
                "status": status,
                "effective_trust": eff_trust
            })
            matched_ids.append(node_id)
            
            if len(results) >= 20:
                break
                
        # Batched read-feedback: one write transaction for the whole result set
        # instead of one transaction per row (prevents write amplification on the read path).
        if matched_ids:
            placeholders = ",".join("?" * len(matched_ids))
            with write_transaction(conn):
                conn.execute(f"""
                    UPDATE Nodes 
                    SET access_count = access_count + 1, updated_at = ? 
                    WHERE id IN ({placeholders})
                """, (now_iso(), *matched_ids))
                
        return results

MAX_NODE_HISTORY = 10  # retained entries per node; older mechanical entries are pruned on upsert

# Inbound-evidence propagation depth for reverify_hash_stable_nodes(): each pass
# advances one derivation layer (file -> component -> call stub -> ...). Chains are
# short; the cap only guards against pathological graphs.
MAX_VERIFICATION_PASSES = 20

def get_or_create_node(
    db_path: str, 
    node_id: str, 
    label: str, 
    properties: dict = None, 
    trust_score: float = 1.0, 
    verification_method: str = "unknown", 
    link_to: str = None, 
    link_type: str = "PART_OF",
    agent_name: str = "Tree-sitter",
    rationale: str = None,
    design_intent: str = None,
    log_ledger: bool = True
) -> str:
    """
    Creates a node, or returns an existing one to prevent fragmentation.
    Implements agent provenance attribution and decision history tracking.
    History is capped at MAX_NODE_HISTORY entries and consecutive identical entries are
    collapsed, so repeated mechanical re-verifications never grow the JSON payload.
    Set log_ledger=False for deterministic bulk operations (e.g. AST re-parsing) that
    are not agent decisions — provenance for those still lives in node properties.
    """
    init_db(db_path)
    node_id = resolve_canonical_id(db_path, node_id)
    if link_to:
        link_to = resolve_canonical_id(db_path, link_to)
    props = properties or {}
    
    if "author_agent" not in props:
        props["author_agent"] = agent_name
    props["last_modified_by"] = agent_name
    if rationale:
        props["rationale"] = rationale
    if design_intent:
        props["design_intent"] = design_intent
        
    history_entry = {
        "timestamp": now_iso(),
        "agent": agent_name,
        "action": "upsert_node",
        "rationale": rationale or "Node created or updated"
    }

    with get_connection(db_path) as conn:
        with write_transaction(conn):
            row = conn.execute("SELECT id, properties FROM Nodes WHERE id = ?", (node_id,)).fetchone()
            
            if row:
                existing_props = json.loads(row[1]) if row[1] else {}
                hist = existing_props.get("history", [])
                last = hist[-1] if hist else None
                is_repeat = (
                    last
                    and last.get("agent") == history_entry["agent"]
                    and last.get("action") == history_entry["action"]
                    and last.get("rationale") == history_entry["rationale"]
                )
                if not is_repeat:
                    hist.append(history_entry)
                existing_props["history"] = hist[-MAX_NODE_HISTORY:]
                
                existing_obs = existing_props.get("observations", [])
                new_obs = props.get("observations", [])
                combined_obs = list(dict.fromkeys(existing_obs + new_obs))

                # Epistemic contradiction tracking (v3.7.0): when an agent-driven
                # upsert overwrites a scalar assertion with a different value, record
                # the conflict. Mechanical AST re-verification (log_ledger=False)
                # updates facts to current source-of-truth and never conflicts.
                if log_ledger:
                    conflicts = existing_props.get("conflicts", [])
                    for ckey in ("description", "summary", "design_intent"):
                        new_val = props.get(ckey)
                        old_val = existing_props.get(ckey)
                        if new_val and old_val and new_val != old_val:
                            conflicts.append({
                                "key": ckey, "old": old_val, "new": new_val,
                                "agent": agent_name, "timestamp": now_iso(),
                            })
                    if conflicts:
                        existing_props["conflicts"] = conflicts[-5:]

                existing_props.update(props)
                existing_props["observations"] = combined_obs
                
                conn.execute("""
                    UPDATE Nodes 
                    SET properties = ?, is_deleted = 0, status = 'active', updated_at = ?, last_verified_at = ?, access_count = access_count + 1, trust_score = MAX(trust_score, ?), verification_method = ?
                    WHERE id = ?
                """, (json.dumps(existing_props), now_iso(), now_iso(), trust_score, verification_method, node_id))
            else:
                props["history"] = [history_entry]
                conn.execute("""
                    INSERT INTO Nodes (id, label, properties, created_at, last_verified_at, updated_at, trust_score, verification_method)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (node_id, label, json.dumps(props), now_iso(), now_iso(), now_iso(), trust_score, verification_method))
                
            if link_to:
                conn.execute("""
                    INSERT INTO Nodes (id, label, properties, created_at, last_verified_at, updated_at, trust_score, verification_method)
                    VALUES (?, 'Fact_Node', '{}', ?, ?, ?, 1.0, 'auto')
                    ON CONFLICT(id) DO NOTHING
                """, (link_to, now_iso(), now_iso(), now_iso()))
                
                conn.execute("""
                    INSERT INTO Edges (source_id, target_id, relation_type, properties, created_at, last_verified_at, trust_score, verification_method)
                    VALUES (?, ?, ?, '{}', ?, ?, ?, ?)
                    ON CONFLICT(source_id, target_id, relation_type) DO UPDATE SET
                        last_verified_at = excluded.last_verified_at,
                        verification_method = excluded.verification_method,
                        trust_score = MAX(trust_score, excluded.trust_score)
                """, (node_id, link_to, link_type, now_iso(), now_iso(), trust_score, verification_method))
            
            if log_ledger:
                conn.execute("""
                    INSERT INTO Decision_Ledger (node_id, agent_name, action, rationale, timestamp)
                    VALUES (?, ?, ?, ?, ?)
                """, (node_id, agent_name or "System", "upsert_node", rationale or "Node created or updated", now_iso()))
            
            return node_id

def bulk_upsert_nodes(db_path: str, nodes: list, edges: list = None, agent_name: str = "Tree-sitter", rationale: str = None) -> dict:
    """
    Batch ingestion primitive: upserts many nodes (and optional edges) in ONE
    connection and ONE write transaction, with identical semantics to
    get_or_create_node (history cap + consecutive dedupe, observation merge,
    trust MAX) minus the Decision_Ledger write. Eliminates per-node connection
    opens — the difference between minutes and seconds on repos with tens of
    thousands of symbols.

    nodes: [{id, label, properties, trust_score, verification_method, link_to, link_type}, ...]
    edges: [{source_id, target_id, relation_type, trust_score, verification_method, properties?}, ...]
    """
    init_db(db_path)
    ts = now_iso()
    edges = edges or []
    history_entry = {
        "timestamp": ts,
        "agent": agent_name,
        "action": "upsert_node",
        "rationale": rationale or "Node created or updated",
    }

    with get_connection(db_path) as conn:
        with write_transaction(conn):
            # Preload existing properties for all touched ids in one pass.
            touched = [n["id"] for n in nodes]
            touched += [n["link_to"] for n in nodes if n.get("link_to")]
            touched += [e["source_id"] for e in edges] + [e["target_id"] for e in edges]
            existing = {}
            for i in range(0, len(touched), 500):
                chunk = touched[i:i + 500]
                placeholders = ",".join("?" * len(chunk))
                for row_id, row_props in conn.execute(
                    f"SELECT id, properties FROM Nodes WHERE id IN ({placeholders})", chunk
                ).fetchall():
                    existing[row_id] = row_props

            for spec in nodes:
                node_id = spec["id"]
                props = dict(spec.get("properties") or {})
                props.setdefault("author_agent", agent_name)
                props["last_modified_by"] = agent_name
                if rationale:
                    props["rationale"] = rationale

                if node_id in existing:
                    raw = existing[node_id]
                    existing_props = json.loads(raw) if raw else {}
                    hist = existing_props.get("history", [])
                    last = hist[-1] if hist else None
                    if not (last and last.get("agent") == history_entry["agent"]
                            and last.get("action") == history_entry["action"]
                            and last.get("rationale") == history_entry["rationale"]):
                        hist.append(dict(history_entry))

                    combined_obs = list(dict.fromkeys(
                        existing_props.get("observations", []) + props.get("observations", [])
                    ))
                    existing_props.update(props)
                    existing_props["observations"] = combined_obs
                    existing_props["history"] = hist[-MAX_NODE_HISTORY:]

                    conn.execute("""
                        UPDATE Nodes
                        SET properties = ?, is_deleted = 0, status = 'active', updated_at = ?, last_verified_at = ?,
                            access_count = access_count + 1, trust_score = MAX(trust_score, ?), verification_method = ?
                        WHERE id = ?
                    """, (json.dumps(existing_props), ts, ts, spec.get("trust_score", 1.0),
                          spec.get("verification_method", "unknown"), node_id))
                else:
                    props["history"] = [dict(history_entry)]
                    conn.execute("""
                        INSERT INTO Nodes (id, label, properties, created_at, last_verified_at, updated_at, trust_score, verification_method)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, (node_id, spec.get("label", "Fact_Node"), json.dumps(props), ts, ts, ts,
                          spec.get("trust_score", 1.0), spec.get("verification_method", "unknown")))
                    existing[node_id] = json.dumps(props)

                link_to = spec.get("link_to")
                if link_to:
                    if link_to not in existing:
                        conn.execute("""
                            INSERT INTO Nodes (id, label, properties, created_at, last_verified_at, updated_at, trust_score, verification_method)
                            VALUES (?, 'Fact_Node', '{}', ?, ?, ?, 1.0, 'auto')
                            ON CONFLICT(id) DO NOTHING
                        """, (link_to, ts, ts, ts))
                        existing[link_to] = "{}"
                    conn.execute("""
                        INSERT INTO Edges (source_id, target_id, relation_type, properties, created_at, last_verified_at, trust_score, verification_method)
                        VALUES (?, ?, ?, '{}', ?, ?, ?, ?)
                        ON CONFLICT(source_id, target_id, relation_type) DO UPDATE SET
                            last_verified_at = excluded.last_verified_at,
                            verification_method = excluded.verification_method,
                            trust_score = MAX(trust_score, excluded.trust_score)
                    """, (node_id, link_to, spec.get("link_type", "PART_OF"), ts, ts,
                          spec.get("trust_score", 1.0), spec.get("verification_method", "unknown")))

            for e in edges:
                for endpoint in (e["source_id"], e["target_id"]):
                    if endpoint not in existing:
                        conn.execute("""
                            INSERT INTO Nodes (id, label, properties, created_at, last_verified_at, updated_at, trust_score, verification_method)
                            VALUES (?, 'Fact_Node', '{}', ?, ?, ?, 1.0, 'auto')
                            ON CONFLICT(id) DO NOTHING
                        """, (endpoint, ts, ts, ts))
                        existing[endpoint] = "{}"
                conn.execute("""
                    INSERT INTO Edges (source_id, target_id, relation_type, properties, created_at, last_verified_at, trust_score, verification_method)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_id, target_id, relation_type) DO UPDATE SET
                        last_verified_at = excluded.last_verified_at,
                        verification_method = excluded.verification_method,
                        trust_score = MAX(trust_score, excluded.trust_score),
                        properties = CASE WHEN excluded.properties = '{}' THEN Edges.properties
                                          ELSE excluded.properties END
                """, (e["source_id"], e["target_id"], e["relation_type"],
                      json.dumps(e.get("properties") or {}), ts, ts,
                      e.get("trust_score", 1.0), e.get("verification_method", "unknown")))

    return {"nodes": len(nodes), "edges": len(edges)}

def sweep_orphans(db_path: str, root_id: str = None) -> int:
    """Soft-deletes all edge-less nodes, excluding every Project root (Project_* nodes)
    plus the explicitly provided root. Project roots are structural hubs and are never swept,
    even when temporarily edge-less. Returns rows affected."""
    init_db(db_path)
    
    with get_connection(db_path) as conn:
        with write_transaction(conn):
            cursor = conn.execute("""
                UPDATE Nodes 
                SET is_deleted = 1, updated_at = ?
                WHERE id != ?
                          AND id NOT LIKE 'Project\\_%' ESCAPE '\\'
                  AND is_deleted = 0
                  AND NOT EXISTS (SELECT 1 FROM Edges WHERE source_id = Nodes.id)
                  AND NOT EXISTS (SELECT 1 FROM Edges WHERE target_id = Nodes.id)
            """, (now_iso(), root_id or ""))
            return cursor.rowcount

def detect_contradictions(db_path: str, limit: int = 20) -> list:
    """Returns nodes carrying recorded conflicts — places where different agents
    asserted different values for the same scalar fact. The epistemic core of
    multi-agent memory: disagreements become visible instead of silently overwriting."""
    init_db(db_path)
    results = []
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT id, label, properties FROM Nodes "
            "WHERE is_deleted = 0 AND properties LIKE '%\"conflicts\"%' LIMIT ?",
            (limit,),
        ).fetchall()
        for node_id, label, props_json in rows:
            props = json.loads(props_json) if props_json else {}
            conflicts = props.get("conflicts", [])
            if conflicts:
                results.append({"node_id": node_id, "label": label, "conflicts": conflicts})
    return results

def prune_stale_nodes(db_path: str, days: int = 45, min_trust: float = 0.2, half_life_days: float = 30.0) -> int:
    """
    Garbage collection: soft-deletes nodes that are all of — older than `days`
    since last verification, decayed below `min_trust` effective trust, and
    without incoming edges (nothing references them). Project roots are never pruned.
    Returns the number of pruned nodes.
    """
    init_db(db_path)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    doomed = []
    with get_connection(db_path) as conn:
        candidates = conn.execute("""
            SELECT id, trust_score, last_verified_at FROM Nodes
            WHERE is_deleted = 0
                          AND id NOT LIKE 'Project\\_%' ESCAPE '\\'
              AND last_verified_at < ?
              AND NOT EXISTS (SELECT 1 FROM Edges WHERE target_id = Nodes.id)
        """, (cutoff,)).fetchall()
        for node_id, base_trust, last_verified in candidates:
            eff = calculate_effective_trust(base_trust or 1.0, last_verified, half_life_days)
            if eff < min_trust:
                doomed.append(node_id)

        if doomed:
            with write_transaction(conn):
                for i in range(0, len(doomed), 500):
                    chunk = doomed[i:i + 500]
                    placeholders = ",".join("?" * len(chunk))
                    conn.execute(
                        f"UPDATE Nodes SET is_deleted = 1, status = 'pruned', updated_at = ? "
                        f"WHERE id IN ({placeholders})",
                        (now_iso(), *chunk),
                    )
    return len(doomed)

def reverify_hash_stable_nodes(db_path: str) -> dict:
    """
    Mechanically re-verifies derived facts whose source file is byte-identical to the
    hash recorded at ingest time.

    AST nodes are derived, not asserted: if the file has not changed since the parse,
    the signature, docstring and call edges extracted from it are still true, so the
    fact can be re-verified with no agent, no test run and no human. Files whose content
    changed are left to the incremental ingester.

    Derived facts that own no file (call stubs, import targets, directory MOCs, the
    project root) are verified by evidence instead: a node is re-verified when every
    derived node feeding it is itself verified. Agent-authored nodes are never verified
    here — a curated card, a release node or a distilled fact is an assertion, and
    nothing on disk proves it. Inbound edges from those nodes are not evidence for a
    derivation, so a knowledge card attached to the project root cannot freeze it.

    Writes only trust_score / last_verified_at / verification_method, so node payloads —
    and the prompt-stable snapshot rendered from them — do not churn. No Decision_Ledger
    rows: mechanical re-verification is not an agent decision (same signal isolation as
    the v3.4.1 AST-upsert fix).
    """
    init_db(db_path)
    stats = {
        "files_checked": 0,
        "files_stable": 0,
        "files_changed": 0,
        "files_missing": 0,
        "nodes_reverified": 0,
        "nodes_propagated": 0,
    }

    with get_connection(db_path) as conn:
        derived = {}
        file_meta = {}
        for node_id, entity_type, rel_path, file_path, abs_path, stored_hash in conn.execute("""
            SELECT id,
                   json_extract(properties, '$.entity_type'),
                   json_extract(properties, '$.path'),
                   json_extract(properties, '$.file_path'),
                   json_extract(properties, '$.abs_path'),
                   json_extract(properties, '$.file_hash')
            FROM Nodes
            WHERE is_deleted = 0 AND json_extract(properties, '$.entity_type') IN
                  ('File', 'Component', 'External_Dependency', 'MOC_Hub', 'Project')
        """).fetchall():
            derived[node_id] = (entity_type, file_path or rel_path)
            if entity_type == "File":
                file_meta[node_id] = (rel_path, abs_path, stored_hash)

        stable_paths = set()
        verified = []
        for node_id, (rel_path, abs_path, stored_hash) in file_meta.items():
            if not (rel_path and abs_path and stored_hash):
                continue
            stats["files_checked"] += 1
            try:
                with open(abs_path, "rb") as fh:
                    digest = hashlib.sha256(fh.read()).hexdigest()
            except OSError:
                stats["files_missing"] += 1
                continue
            if digest != stored_hash:
                stats["files_changed"] += 1
                continue
            stats["files_stable"] += 1
            stable_paths.add(rel_path)
            verified.append(node_id)

        if not stable_paths:
            return stats

        # Components whose own file did not change are directly verified.
        for node_id, (entity_type, rel_path) in derived.items():
            if entity_type != "File" and rel_path in stable_paths:
                verified.append(node_id)

        verified = set(verified)
        stats["nodes_reverified"] = len(verified)

        # Fixed point over inbound evidence: stubs, dependency targets, MOCs and roots
        # carry no file of their own; every derived input that feeds them must be verified.
        candidate_ids = {node_id: rel_path for node_id, (_, rel_path) in derived.items()}
        if len(candidate_ids) > len(verified):
            evidence = {node_id: set() for node_id in candidate_ids}
            for source_id, target_id in conn.execute(
                "SELECT source_id, target_id FROM Edges"
            ).fetchall():
                if target_id in evidence and source_id in candidate_ids:
                    evidence[target_id].add(source_id)

            pending = [n for n in candidate_ids if n not in verified]
            for _ in range(MAX_VERIFICATION_PASSES):
                newly = [
                    node_id for node_id in pending
                    if evidence[node_id] and evidence[node_id] <= verified
                ]
                if not newly:
                    break
                verified.update(newly)
                pending = [n for n in pending if n not in verified]
            stats["nodes_propagated"] = len(verified) - stats["nodes_reverified"]
            stats["nodes_reverified"] = len(verified)

        targets = sorted(verified)
        timestamp = now_iso()
        with write_transaction(conn):
            for i in range(0, len(targets), 500):
                chunk = targets[i:i + 500]
                placeholders = ",".join("?" * len(chunk))
                conn.execute(
                    f"UPDATE Nodes SET trust_score = 1.0, last_verified_at = ?, "
                    f"verification_method = 'hash_stable' "
                    f"WHERE id IN ({placeholders})",
                    (timestamp, *chunk),
                )

    return stats

def reverify_test_backed_nodes(
    db_path: str,
    workspace_dir: Optional[str] = None,
    test_cmd: Optional[str] = None,
    timeout: int = 600,
) -> dict:
    """
    Mechanically re-verifies curated nodes by running the project's test suite.

    Curated facts — knowledge cards, release milestones, episodic notes — are
    assertions with no file to hash, so reverify_hash_stable_nodes can never
    touch them and they decay below the retrieval floor on a quiet repo. A green
    test suite is the only machine-checkable evidence that the system still
    behaves the way those cards describe, so the pass bumps their verification
    clock. This is an approximation: a green suite does not prove a card whose
    behavior no test exercises, so the bump is bounded (trust is restored but
    the method recorded is 'test_pass', not 'manual').

    Command resolution: explicit `test_cmd` > env GRAPH_MEMORY_TEST_CMD >
    `python -m pytest -q`, run in `workspace_dir` (default: the project root
    inferred from the db location). A missing test runner or a red/timeout run
    re-verifies nothing; only exit code 0 counts.

    Bumps only trust_score / last_verified_at / verification_method on curated
    labels, never the payload, so snapshots stay prompt-stable. No
    Decision_Ledger rows — mechanical signal isolation, same as hash_stable.
    """
    import subprocess

    init_db(db_path)
    stats = {"passed": False, "exit_code": None, "nodes_reverified": 0}

    if workspace_dir is None:
        parent = os.path.dirname(os.path.abspath(db_path))
        workspace_dir = os.path.dirname(parent) if os.path.basename(parent) == ".agents" else parent
    cmd = test_cmd or os.environ.get("GRAPH_MEMORY_TEST_CMD") or "python -m pytest -q"

    try:
        run = subprocess.run(
            cmd, shell=True, cwd=workspace_dir,
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        stats["error"] = str(exc)
        return stats

    stats["exit_code"] = run.returncode
    if run.returncode != 0:
        return stats
    stats["passed"] = True

    with get_connection(db_path) as conn:
        with write_transaction(conn):
            cur = conn.execute("""
                UPDATE Nodes
                SET trust_score = MAX(trust_score, 1.0),
                    last_verified_at = ?,
                    verification_method = 'test_pass'
                WHERE is_deleted = 0
                  AND label IN ('Fact_Node', 'Knowledge_Node', 'Release_Node', 'Episode_Node')
                  AND (json_extract(properties, '$.entity_type') IS NULL
                       OR json_extract(properties, '$.entity_type')
                          NOT IN ('File', 'Component', 'External_Dependency', 'MOC_Hub', 'Project'))
            """, (now_iso(),))
            stats["nodes_reverified"] = cur.rowcount
    return stats

def create_relation(
    db_path: str, 
    source_id: str, 
    target_id: str, 
    relation_type: str, 
    props: dict = None,
    trust_score: float = 1.0,
    verification_method: str = "unknown"
):
    """
    Creates a directional edge between source_id and target_id with ON CONFLICT UPDATE semantics.
    Resolves canonical pointers automatically.
    """
    init_db(db_path)
    source_id = resolve_canonical_id(db_path, source_id)
    target_id = resolve_canonical_id(db_path, target_id)
    
    if props is None:
        props = {}
        
    with get_connection(db_path) as conn:
        with write_transaction(conn):
            conn.execute("""
                INSERT INTO Nodes (id, label, properties, created_at, last_verified_at, updated_at, trust_score, verification_method)
                VALUES (?, 'Fact_Node', '{}', ?, ?, ?, 1.0, 'auto')
                ON CONFLICT(id) DO NOTHING
            """, (source_id, now_iso(), now_iso(), now_iso()))
            conn.execute("""
                INSERT INTO Nodes (id, label, properties, created_at, last_verified_at, updated_at, trust_score, verification_method)
                VALUES (?, 'Fact_Node', '{}', ?, ?, ?, 1.0, 'auto')
                ON CONFLICT(id) DO NOTHING
            """, (target_id, now_iso(), now_iso(), now_iso()))

            conn.execute("""
                INSERT INTO Edges (source_id, target_id, relation_type, properties, created_at, last_verified_at, trust_score, verification_method)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id, target_id, relation_type) DO UPDATE SET
                    properties = excluded.properties,
                    last_verified_at = excluded.last_verified_at,
                    verification_method = excluded.verification_method,
                    trust_score = MAX(trust_score, excluded.trust_score)
            """, (source_id, target_id, relation_type, json.dumps(props), now_iso(), now_iso(), trust_score, verification_method))

def add_observation(
    db_path: str, 
    node_id: str, 
    observation: str,
    agent_name: str = "AI-Agent",
    rationale: str = None
):
    """
    Appends an observation and logs decision rationale in history and Decision_Ledger.
    """
    init_db(db_path)
    node_id = resolve_canonical_id(db_path, node_id)
    
    with get_connection(db_path) as conn:
        with write_transaction(conn):
            row = conn.execute("SELECT properties FROM Nodes WHERE id = ? AND is_deleted = 0", (node_id,)).fetchone()
            if not row:
                raise ValueError(f"Node '{node_id}' not found or is deleted.")
            
            props = json.loads(row[0]) if row[0] else {}
            obs_list = props.get("observations", [])
            if observation not in obs_list:
                obs_list.append(observation)
            props["observations"] = obs_list
            props["last_modified_by"] = agent_name
            
            hist = props.get("history", [])
            hist.append({
                "timestamp": now_iso(),
                "agent": agent_name,
                "action": "add_observation",
                "observation": observation,
                "rationale": rationale or "Added observation"
            })
            props["history"] = hist
            
            conn.execute("""
                UPDATE Nodes 
                SET properties = ?, updated_at = ?, last_verified_at = ?
                WHERE id = ?
            """, (json.dumps(props), now_iso(), now_iso(), node_id))
            
            conn.execute("""
                INSERT INTO Decision_Ledger (node_id, agent_name, action, rationale, timestamp)
                VALUES (?, ?, ?, ?, ?)
            """, (node_id, agent_name or "System", "add_observation", rationale or f"Observation: {observation[:100]}", now_iso()))

def soft_delete_entity(db_path: str, node_id: str):
    """
    Soft-deletes a node by setting is_deleted=1.
    """
    init_db(db_path)
    with get_connection(db_path) as conn:
        with write_transaction(conn):
            conn.execute("UPDATE Nodes SET is_deleted = 1, updated_at = ? WHERE id = ?", (now_iso(), node_id))

def delete_relation(db_path: str, source_id: str, target_id: str, relation_type: str):
    """
    Hard-deletes an edge.
    """
    init_db(db_path)
    with get_connection(db_path) as conn:
        with write_transaction(conn):
            conn.execute("""
                DELETE FROM Edges 
                WHERE source_id = ? AND target_id = ? AND relation_type = ?
            """, (source_id, target_id, relation_type))

def read_graph(db_path: str) -> dict:
    """
    Exports the entire active graph topology.
    """
    init_db(db_path)
    with get_connection(db_path) as conn:
        nodes = []
        for row in conn.execute("SELECT id, label, properties, trust_score, created_at, last_verified_at FROM Nodes WHERE is_deleted = 0").fetchall():
            nodes.append({
                "id": row[0],
                "label": row[1],
                "properties": json.loads(row[2]) if row[2] else {},
                "trust_score": row[3],
                "created_at": row[4],
                "last_verified_at": row[5]
            })
            
        edges = []
        for row in conn.execute("SELECT e.source_id, e.target_id, e.relation_type, e.properties, e.trust_score, e.verification_method, e.created_at, e.last_verified_at FROM Edges e JOIN Nodes s ON s.id = e.source_id JOIN Nodes t ON t.id = e.target_id WHERE s.is_deleted = 0 AND t.is_deleted = 0").fetchall():
            edges.append({
                "source_id": row[0],
                "target_id": row[1],
                "relation_type": row[2],
                "properties": json.loads(row[3]) if row[3] else {},
                "trust_score": row[4],
                "verification_method": row[5],
                "created_at": row[6],
                "last_verified_at": row[7]
            })
            
        return {"nodes": nodes, "edges": edges}

# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------

def serialize_subgraph(db_path: str, central_node_id: str, min_trust: float = 0.0, half_life_days: float = 30.0) -> str:
    """
    Converts a node's immediate neighborhood into an LLM-readable format.
    Maximizes attention while minimizing token bloat. Automatically follows alias redirects.
    Computes time-decayed effective trust score dynamically based on last_verified_at.
    """
    init_db(db_path)
    canon_id = resolve_canonical_id(db_path, central_node_id)
    is_redirected = (canon_id != central_node_id)
    original_requested_id = central_node_id
    central_node_id = canon_id

    with get_connection(db_path) as conn:
        node = conn.execute("""
            SELECT label, properties, status, updated_at, created_at, last_verified_at, trust_score 
            FROM Nodes 
            WHERE id = ? AND is_deleted = 0
        """, (central_node_id,)).fetchone()
        
        if not node:
            return f"Node '{original_requested_id}' not found or deleted."
            
        label, props_json, status, updated_at, created_at, last_verified_at, base_trust = node
        base_t = base_trust if base_trust is not None else 1.0
        eff_t = calculate_effective_trust(base_t, last_verified_at, half_life_days)
        
        if eff_t < min_trust:
            return f"Node '{original_requested_id}' is below trust threshold (Effective Trust: {eff_t:.2f} < {min_trust:.2f})."
            
        props = json.loads(props_json) if props_json else {}
        
        output = []
        if is_redirected:
            output.append(f"[Alias Redirect: '{original_requested_id}' was merged into canonical entity '{central_node_id}']")

        author = props.get("author_agent", "Unknown")
        last_mod = props.get("last_modified_by", author)
        rationale = props.get("rationale")
        intent = props.get("design_intent")
        signature = props.get("signature")
        docstring = props.get("docstring")
        start_line = props.get("start_line")
        end_line = props.get("end_line")
        snippet = props.get("snippet")
        history = props.get("history", [])

        pct_decay = round((1.0 - (eff_t / base_t)) * 100) if base_t > 0 else 0

        output.extend([
            f"Entity: {central_node_id} ({label})",
            f"Author Agent: {author} | Last Modified By: {last_mod}",
            f"Effective Trust: {eff_t:.2f} (Base: {base_t:.2f}, {pct_decay}% decay over {half_life_days}d half-life)",
            f"Status: {status} | Created: {created_at} | Last Verified: {last_verified_at} | Last Updated: {updated_at}",
        ])

        if signature:
            output.append(f"Signature: {signature}")
        if start_line and end_line:
            output.append(f"Line Range: L{start_line}-L{end_line}")
        if docstring:
            output.append(f"Docstring: {docstring}")
        if rationale:
            output.append(f"Rationale: {rationale}")
        if intent:
            output.append(f"Design Intent: {intent}")

        output.append(f"Metadata: {json.dumps(props, indent=2)}")

        if history:
            output.append("Decision History:")
            for h in history[-5:]:
                ts = h.get("timestamp", "")
                ag = h.get("agent", "Agent")
                rat = h.get("rationale") or h.get("action", "")
                output.append(f"  • [{ts}] ({ag}): {rat}")

        if snippet:
            output.append(f"Code Snippet Preview:\n```\n{snippet}\n```")

        output.append("Relationships:")
        
        edges = conn.execute("""
            SELECT relation_type, target_id, properties, created_at, last_verified_at, trust_score 
            FROM Edges 
            WHERE source_id = ?
        """, (central_node_id,)).fetchall()
        
        valid_edges = []
        for rel_type, target, e_props, c_at, v_at, e_trust in edges:
            e_eff_t = calculate_effective_trust(e_trust or 1.0, v_at, half_life_days)
            if e_eff_t >= min_trust:
                valid_edges.append((rel_type, target, e_props, c_at, v_at, e_eff_t))
                
        if not valid_edges:
            output.append("  (None)")
        else:
            for rel_type, target, e_props, c_at, v_at, e_eff_t in valid_edges:
                output.append(f"  -[{rel_type}]-> {target} (Effective Trust: {e_eff_t:.2f}, Context: {e_props}, Created: {c_at}, Verified: {v_at})")
                
        # Also show incoming edges
        incoming_edges = conn.execute("""
            SELECT source_id, relation_type, properties, created_at, last_verified_at, trust_score 
            FROM Edges 
            WHERE target_id = ?
        """, (central_node_id,)).fetchall()
        
        valid_incoming = []
        for source, rel_type, e_props, c_at, v_at, e_trust in incoming_edges:
            e_eff_t = calculate_effective_trust(e_trust or 1.0, v_at, half_life_days)
            if e_eff_t >= min_trust:
                valid_incoming.append((source, rel_type, e_props, c_at, v_at, e_eff_t))
        
        if valid_incoming:
            output.append("Incoming Relationships:")
            for source, rel_type, e_props, c_at, v_at, e_eff_t in valid_incoming:
                output.append(f"  {source} -[{rel_type}]-> (this) (Effective Trust: {e_eff_t:.2f}, Context: {e_props}, Created: {c_at}, Verified: {v_at})")
                
        return "\n".join(output)

# ---------------------------------------------------------------------------
# Seed Memory, Graph Hygiene & Maintenance (Understory Upgrades)
# ---------------------------------------------------------------------------

def get_seed_memory(db_path: str, max_items: int = 10) -> str:
    """
    Solves AI cold-start amnesia by summarizing top-level memory hubs and active entities.
    Returns a compact summary string intended for MCP tool descriptions / initialization.
    """
    if not os.path.exists(db_path):
        return "Knowledge graph is currently empty."
        
    with get_connection(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM Nodes WHERE is_deleted = 0 AND status = 'active'").fetchone()[0]
        if count == 0:
            return "Knowledge graph is empty (0 active nodes)."
            
        rows = conn.execute("""
            SELECT id, label, properties FROM Nodes 
            WHERE is_deleted = 0 AND status = 'active'
            ORDER BY access_count DESC, updated_at DESC LIMIT ?
        """, (max_items,)).fetchall()
        
        items = []
        for r_id, r_label, r_props in rows:
            props = json.loads(r_props) if r_props else {}
            entity_type = props.get("entity_type") or r_label
            items.append(f"{r_id} ({entity_type})")
            
        return f"Active Graph Memory Context ({count} total nodes). Key Hubs: " + ", ".join(items)

def lint_graph(db_path: str, fix: bool = False) -> dict:
    """
    Performs deterministic graph hygiene checks:
    - Finds orphan nodes (no incoming or outgoing edges)
    - Finds dangling edges (source or target node deleted/missing)
    If fix=True, removes dangling edges and soft-deletes orphan nodes.
    """
    init_db(db_path)
    results = {
        "orphans": [],
        "dangling_edges": [],
        "fixed_orphans": 0,
        "fixed_edges": 0
    }
    
    with get_connection(db_path) as conn:
        # 1. Detect Orphan Nodes
        orphan_rows = conn.execute("""
            SELECT id, label FROM Nodes 
            WHERE is_deleted = 0 AND status = 'active'
            AND id NOT IN (SELECT source_id FROM Edges UNION SELECT target_id FROM Edges)
        """).fetchall()
        results["orphans"] = [{"id": r[0], "label": r[1]} for r in orphan_rows]
        
        # 2. Detect Dangling Edges
        dangling_rows = conn.execute("""
            SELECT source_id, target_id, relation_type FROM Edges
            WHERE source_id NOT IN (SELECT id FROM Nodes WHERE is_deleted = 0)
               OR target_id NOT IN (SELECT id FROM Nodes WHERE is_deleted = 0)
        """).fetchall()
        results["dangling_edges"] = [{"source": r[0], "target": r[1], "relation": r[2]} for r in dangling_rows]
        
        # 3. Apply fixes if requested
        if fix:
            with write_transaction(conn):
                if results["dangling_edges"]:
                    conn.execute("""
                        DELETE FROM Edges
                        WHERE source_id NOT IN (SELECT id FROM Nodes WHERE is_deleted = 0)
                           OR target_id NOT IN (SELECT id FROM Nodes WHERE is_deleted = 0)
                    """)
                    results["fixed_edges"] = len(results["dangling_edges"])
                    
                if results["orphans"]:
                    for orphan in results["orphans"]:
                        conn.execute("UPDATE Nodes SET is_deleted = 1, updated_at = ? WHERE id = ?", (now_iso(), orphan["id"]))
                    results["fixed_orphans"] = len(results["orphans"])
                    
    return results

def consolidate_graph(db_path: str) -> dict:
    """
    Performs database housekeeping ("Dreaming"):
    - Cleans dangling edges
    - Reclaims SQLite disk space via PRAGMA incremental_vacuum
    """
    init_db(db_path)
    stats = {"cleaned_edges": 0, "vacuumed": True}
    with get_connection(db_path) as conn:
        with write_transaction(conn):
            cursor = conn.execute("""
                DELETE FROM Edges 
                WHERE source_id NOT IN (SELECT id FROM Nodes WHERE is_deleted = 0) 
                   OR target_id NOT IN (SELECT id FROM Nodes WHERE is_deleted = 0)
            """)
            stats["cleaned_edges"] = cursor.rowcount
            conn.execute("PRAGMA incremental_vacuum;")
    return stats

def resolve_canonical_id(db_path: str, node_id: str, max_depth: int = 10) -> str:
    """
    Recursively follows 'merged_into' pointers with a visited set and depth cap
    to resolve to the active canonical node ID.
    """
    if not db_path:
        return node_id
    init_db(db_path)
        
    visited = set()
    curr_id = node_id
    
    with get_connection(db_path) as conn:
        while curr_id and curr_id not in visited and len(visited) < max_depth:
            visited.add(curr_id)
            row = conn.execute("SELECT is_deleted, status, properties FROM Nodes WHERE id = ?", (curr_id,)).fetchone()
            if not row:
                break
            is_deleted, status, props_json = row
            if is_deleted == 1 and status == 'merged':
                props = json.loads(props_json) if props_json else {}
                target = props.get("merged_into")
                if target:
                    curr_id = target
                else:
                    break
            else:
                break
                
    return curr_id

def merge_nodes(db_path: str, source_id: str, target_id: str) -> dict:
    """
    Safely merges source_id into target_id:
    1. Resolves canonical targets.
    2. Combines observations & metadata, recording source_id in target_id's 'aliases' list.
    3. Prevents self-loops by removing direct edges between source_id and target_id.
    4. Rewires all incoming/outgoing edges using ON CONFLICT to prevent UNIQUE constraint crashes.
    5. Soft-deletes source_id with is_deleted=1, status='merged', merged_into=target_id.
    6. Reclaims SQLite disk space via PRAGMA incremental_vacuum.
    """
    init_db(db_path)
    
    if source_id == target_id:
        return {"status": "error", "message": "Cannot merge a node into itself."}
        
    canon_source = resolve_canonical_id(db_path, source_id)
    canon_target = resolve_canonical_id(db_path, target_id)
    
    if canon_source == canon_target:
        return {"status": "error", "message": "Source and Target already resolve to the same canonical entity."}
        
    with get_connection(db_path) as conn:
        with write_transaction(conn):
            s_row = conn.execute("SELECT label, properties FROM Nodes WHERE id = ? AND is_deleted = 0", (canon_source,)).fetchone()
            t_row = conn.execute("SELECT label, properties FROM Nodes WHERE id = ? AND is_deleted = 0", (canon_target,)).fetchone()
            
            if not s_row:
                return {"status": "error", "message": f"Source node '{canon_source}' not found or deleted."}
            if not t_row:
                return {"status": "error", "message": f"Target node '{canon_target}' not found or deleted."}
                
            s_props = json.loads(s_row[1]) if s_row[1] else {}
            t_props = json.loads(t_row[1]) if t_row[1] else {}
            
            # Combine observations
            s_obs = s_props.get("observations", [])
            t_obs = t_props.get("observations", [])
            combined_obs = list(dict.fromkeys(t_obs + s_obs)) # Deduplicate preserving order
            
            # Combine aliases
            aliases = t_props.get("aliases", [])
            if canon_source not in aliases:
                aliases.append(canon_source)
            s_aliases = s_props.get("aliases", [])
            for sa in s_aliases:
                if sa not in aliases:
                    aliases.append(sa)
                    
            t_props.update(s_props)
            t_props["observations"] = combined_obs
            t_props["aliases"] = aliases
            
            # Update target node properties
            conn.execute("""
                UPDATE Nodes 
                SET properties = ?, updated_at = ?, last_verified_at = ?, access_count = access_count + 1
                WHERE id = ?
            """, (json.dumps(t_props), now_iso(), now_iso(), canon_target))
            
            # 1. Remove direct edges between source and target (prevents self-loops)
            conn.execute("DELETE FROM Edges WHERE (source_id = ? AND target_id = ?) OR (source_id = ? AND target_id = ?)", 
                         (canon_source, canon_target, canon_target, canon_source))
                         
            # 2. Rewire Outgoing Edges: source_id -> X => target_id -> X
            outgoing_edges = conn.execute("SELECT target_id, relation_type, properties, trust_score, verification_method FROM Edges WHERE source_id = ?", (canon_source,)).fetchall()
            for tgt, rel_type, e_props, trust, v_method in outgoing_edges:
                if tgt != canon_target:
                    conn.execute("""
                        INSERT INTO Edges (source_id, target_id, relation_type, properties, created_at, last_verified_at, trust_score, verification_method)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(source_id, target_id, relation_type) DO UPDATE SET
                            trust_score = MAX(trust_score, excluded.trust_score),
                            last_verified_at = excluded.last_verified_at
                    """, (canon_target, tgt, rel_type, e_props, now_iso(), now_iso(), trust, v_method))
            conn.execute("DELETE FROM Edges WHERE source_id = ?", (canon_source,))
            
            # 3. Rewire Incoming Edges: X -> source_id => X -> target_id
            incoming_edges = conn.execute("SELECT source_id, relation_type, properties, trust_score, verification_method FROM Edges WHERE target_id = ?", (canon_source,)).fetchall()
            for src, rel_type, e_props, trust, v_method in incoming_edges:
                if src != canon_target:
                    conn.execute("""
                        INSERT INTO Edges (source_id, target_id, relation_type, properties, created_at, last_verified_at, trust_score, verification_method)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(source_id, target_id, relation_type) DO UPDATE SET
                            trust_score = MAX(trust_score, excluded.trust_score),
                            last_verified_at = excluded.last_verified_at
                    """, (src, canon_target, rel_type, e_props, now_iso(), now_iso(), trust, v_method))
            conn.execute("DELETE FROM Edges WHERE target_id = ?", (canon_source,))
            
            # 4. Soft-delete source_id with merged status
            s_props["merged_into"] = canon_target
            conn.execute("""
                UPDATE Nodes 
                SET is_deleted = 1, status = 'merged', properties = ?, updated_at = ?
                WHERE id = ?
            """, (json.dumps(s_props), now_iso(), canon_source))
            
            # 5. Vacuum
            conn.execute("PRAGMA incremental_vacuum;")
            
    return {"status": "success", "source": canon_source, "target": canon_target}


# ---------------------------------------------------------------------------
# Batch Operations (v3.8.0)
# ---------------------------------------------------------------------------

def batch_create_entities(db_path: str, entities: list, agent_name: str = "AI-Agent") -> dict:
    """
    Create/update multiple nodes in a single transaction.
    Returns count of created/updated nodes.
    
    entities: [{"name": "...", "entityType": "...", "observations": [...], ...}, ...]
    """
    if not entities:
        return {"created": 0, "total": 0}
    
    init_db(db_path)
    ts = now_iso()
    created = 0
    
    with get_connection(db_path) as conn:
        with write_transaction(conn):
            for entity in entities:
                node_id = entity.get("name", "")
                if not node_id:
                    continue
                    
                label = entity.get("entityType", "Fact_Node")
                raw_obs = entity.get("observations", [])
                if isinstance(raw_obs, dict):
                    props = dict(raw_obs)
                else:
                    # MCP schema (and the README) advertise a list of strings.
                    props = {"observations": [str(o) for o in raw_obs]}
                props.setdefault("observations", [])
                props.setdefault("author_agent", agent_name)
                props["last_modified_by"] = agent_name
                trust = entity.get("trust_score", 1.0)
                
                # Check if node exists
                existing = conn.execute(
                    "SELECT properties FROM Nodes WHERE id = ? AND is_deleted = 0", (node_id,)
                ).fetchone()
                
                if existing:
                    # Merge properties
                    old_props = json.loads(existing[0]) if existing[0] else {}
                    old_props.update(props)
                    conn.execute("""
                        UPDATE Nodes 
                        SET properties = ?, updated_at = ?, last_verified_at = ?, 
                            trust_score = MAX(trust_score, ?)
                        WHERE id = ?
                    """, (json.dumps(old_props), ts, ts, trust, node_id))
                else:
                    # Create new node
                    props["history"] = [{
                        "timestamp": ts,
                        "agent": agent_name,
                        "action": "create_entity",
                    }]
                    conn.execute("""
                        INSERT INTO Nodes (id, label, properties, created_at, last_verified_at, updated_at, trust_score, verification_method)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'agent')
                    """, (node_id, label, json.dumps(props), ts, ts, ts, trust))
                    created += 1
                
                # Log to decision ledger
                conn.execute("""
                    INSERT INTO Decision_Ledger (node_id, agent_name, action, rationale, timestamp)
                    VALUES (?, ?, 'create_entity', ?, ?)
                """, (node_id, agent_name, f"Created/updated entity {node_id}", ts))
    
    return {"created": created, "total": len(entities)}


def batch_create_relations(db_path: str, relations: list, agent_name: str = "AI-Agent") -> dict:
    """
    Create multiple relations in a single transaction.
    Returns count of created relations.
    
    relations: [{"from": "...", "to": "...", "relationType": "..."}, ...]
    """
    if not relations:
        return {"created": 0, "total": 0}
    
    init_db(db_path)
    ts = now_iso()
    created = 0
    
    with get_connection(db_path) as conn:
        with write_transaction(conn):
            for rel in relations:
                source_id = rel.get("from", "")
                target_id = rel.get("to", "")
                relation_type = rel.get("relationType", "RELATED_TO")
                
                if not source_id or not target_id:
                    continue
                
                # Resolve canonical IDs
                source_id = resolve_canonical_id(db_path, source_id)
                target_id = resolve_canonical_id(db_path, target_id)
                
                # Ensure both nodes exist
                for node_id in (source_id, target_id):
                    conn.execute("""
                        INSERT INTO Nodes (id, label, properties, created_at, last_verified_at, updated_at, trust_score, verification_method)
                        VALUES (?, 'Fact_Node', '{}', ?, ?, ?, 1.0, 'auto')
                        ON CONFLICT(id) DO NOTHING
                    """, (node_id, ts, ts, ts))
                
                # Create edge
                conn.execute("""
                    INSERT INTO Edges (source_id, target_id, relation_type, properties, created_at, last_verified_at, trust_score, verification_method)
                    VALUES (?, ?, ?, '{}', ?, ?, 1.0, 'agent')
                    ON CONFLICT(source_id, target_id, relation_type) DO UPDATE SET
                        last_verified_at = excluded.last_verified_at
                """, (source_id, target_id, relation_type, ts, ts))
                created += 1
                
                # Log to decision ledger
                conn.execute("""
                    INSERT INTO Decision_Ledger (node_id, agent_name, action, rationale, timestamp)
                    VALUES (?, ?, 'create_relation', ?, ?)
                """, (source_id, agent_name, f"Created relation {source_id} -> {target_id}", ts))
    
    return {"created": created, "total": len(relations)}


def batch_add_observations(db_path: str, observations: list, agent_name: str = "AI-Agent") -> dict:
    """
    Add multiple observations to nodes in a single transaction.
    Returns count of nodes updated.
    
    observations: [{"entityName": "...", "contents": "..."}, ...]
    """
    if not observations:
        return {"updated": 0, "total": 0}
    
    init_db(db_path)
    ts = now_iso()
    updated = 0
    
    with get_connection(db_path) as conn:
        with write_transaction(conn):
            for obs in observations:
                node_id = obs.get("entityName", "")
                content = obs.get("contents", "")
                
                if not node_id or not content:
                    continue
                
                node_id = resolve_canonical_id(db_path, node_id)
                
                # Get existing properties
                row = conn.execute(
                    "SELECT properties FROM Nodes WHERE id = ? AND is_deleted = 0", (node_id,)
                ).fetchone()
                
                if not row:
                    continue
                
                props = json.loads(row[0]) if row[0] else {}
                obs_list = props.get("observations", [])
                if content not in obs_list:
                    obs_list.append(content)
                props["observations"] = obs_list
                props["last_modified_by"] = agent_name
                
                # Update node
                conn.execute("""
                    UPDATE Nodes 
                    SET properties = ?, updated_at = ?, last_verified_at = ?
                    WHERE id = ?
                """, (json.dumps(props), ts, ts, node_id))
                updated += 1
                
                # Log to decision ledger
                conn.execute("""
                    INSERT INTO Decision_Ledger (node_id, agent_name, action, rationale, timestamp)
                    VALUES (?, ?, 'add_observation', ?, ?)
                """, (node_id, agent_name, f"Added observation: {content[:100]}", ts))
    
    return {"updated": updated, "total": len(observations)}
