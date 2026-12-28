"""
v3.10.0 regression tests: Gemini CLI and Copilot CLI hooks.

Both harnesses are current, high-volume, and were missing from the hook list.
The registration shapes are pinned here because a wrong path or key silently
does nothing:

- Gemini CLI reads MCP servers from `~/.gemini/settings.json` (`mcpServers.<name>`
  with `command`) and loads `~/.gemini/GEMINI.md` as its global context file.
- Copilot CLI reads `~/.copilot/mcp-config.json` (`mcpServers.<name>` with
  `type: "local"`, `command`, `args`, `tools`) and applies
  `~/.copilot/copilot-instructions.md` to every session.
"""
import json
import os

import pytest

from graph_memory.integrations import framework_hooks as fh


@pytest.fixture()
def home(tmp_path, monkeypatch):
    settings = tmp_path / ".gemini" / "settings.json"
    gemini_md = tmp_path / ".gemini" / "GEMINI.md"
    copilot_mcp = tmp_path / ".copilot" / "mcp-config.json"
    copilot_md = tmp_path / ".copilot" / "copilot-instructions.md"
    monkeypatch.setattr(fh, "GEMINI_SETTINGS_PATH", str(settings))
    monkeypatch.setattr(fh, "GEMINI_CONTEXT_FILE", str(gemini_md))
    monkeypatch.setattr(fh, "COPILOT_MCP_PATH", str(copilot_mcp))
    monkeypatch.setattr(fh, "COPILOT_INSTRUCTIONS_FILE", str(copilot_md))
    # _REFRESHABLE captured the module-level paths at import time; point it at the temp files too.
    monkeypatch.setitem(fh._REFRESHABLE, "gemini-cli", (str(gemini_md), fh._render_gemini_cli))
    monkeypatch.setitem(fh._REFRESHABLE, "copilot-cli", (str(copilot_md), fh._render_copilot_cli))
    db = str(tmp_path / "graph_memory.sqlite")
    return {
        "settings": settings,
        "gemini_md": gemini_md,
        "copilot_mcp": copilot_mcp,
        "copilot_md": copilot_md,
        "db": db,
    }


def test_registry_covers_both_cli_harnesses():
    status = fh.get_hook_status()
    names = [s["framework"] for s in status]
    assert len(names) == 11
    assert "gemini-cli" in names
    assert "copilot-cli" in names


def test_gemini_cli_install_preserves_settings_and_uninstalls(home):
    settings = home["settings"]
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"theme": "GitHub", "mcpServers": {"other": {"command": "x"}}}))

    ok, msg = fh.install_gemini_cli_hook(home["db"])
    assert ok, msg

    data = json.loads(settings.read_text())
    assert data["theme"] == "GitHub"                      # unrelated settings survive
    assert data["mcpServers"]["other"] == {"command": "x"}
    assert data["mcpServers"]["graph-memory"]["command"] == "graph-memory-mcp"

    md = home["gemini_md"].read_text()
    assert md.count(fh.MARKED_SECTION_START) == 1
    assert "Lifecycle Protocol" in md

    # idempotent: a second install must not duplicate the section or the entry
    ok, msg = fh.install_gemini_cli_hook(home["db"])
    assert ok, msg
    md = home["gemini_md"].read_text()
    assert md.count(fh.MARKED_SECTION_START) == 1

    ok, msg = fh.uninstall_gemini_cli_hook()
    assert ok, msg
    data = json.loads(settings.read_text())
    assert "graph-memory" not in data["mcpServers"]
    assert "graph-memory" not in home["gemini_md"].read_text()


def test_copilot_cli_install_and_uninstall(home):
    ok, msg = fh.install_copilot_cli_hook(home["db"])
    assert ok, msg

    data = json.loads(home["copilot_mcp"].read_text())
    entry = data["mcpServers"]["graph-memory"]
    assert entry["type"] == "local"
    assert entry["command"] == "graph-memory-mcp"
    assert entry["tools"] == ["*"]

    md = home["copilot_md"].read_text()
    assert md.count(fh.MARKED_SECTION_START) == 1

    ok, msg = fh.uninstall_copilot_cli_hook()
    assert ok, msg
    assert "graph-memory" not in json.loads(home["copilot_mcp"].read_text())["mcpServers"]
    assert "graph-memory" not in home["copilot_md"].read_text()


def test_refresh_rewrites_new_sections_in_place(home):
    fh.install_gemini_cli_hook(home["db"])
    fh.install_copilot_cli_hook(home["db"])
    refreshed = fh.refresh_installed_snapshots(home["db"])
    assert "gemini-cli" in refreshed
    assert "copilot-cli" in refreshed
    for path in (home["gemini_md"], home["copilot_md"]):
        text = path.read_text()
        assert text.count(fh.MARKED_SECTION_START) == 1
        assert text.count(fh.MARKED_SECTION_END) == 1
