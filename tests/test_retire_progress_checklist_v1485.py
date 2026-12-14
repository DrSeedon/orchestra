"""V-1485: retirement of update_progress and update_checklist from prompts, Hub outbox & MCP."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams

from app import acp_tools, backend_hub, hub_outbox, kb_index, mcp_stdio as m, tool_scoping
from app.manager import ROLE_SYSTEM_PROMPT

REPO_ROOT = Path(__file__).resolve().parents[1]
RETIRED_TOOLS = ("update_progress", "update_checklist")


def test_default_pipeline_has_zero_references_to_retired_tools():
    pipelines_dir = REPO_ROOT / ".orchestra" / "pipelines"
    matches = []
    for path in sorted(pipelines_dir.rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for tool_name in RETIRED_TOOLS:
            if tool_name in text:
                matches.append(f"{path.relative_to(REPO_ROOT)}: {tool_name}")
    assert matches == [], f"Unexpected retired tool mentions in .orchestra/pipelines/: {matches}"

    for role in ("orchestrator", "sub-orchestrator", "worker", "full-cycle", "specialist"):
        prompt = ROLE_SYSTEM_PROMPT("default", role)
        for tool_name in RETIRED_TOOLS:
            assert tool_name not in prompt, f"{tool_name} leaked into default {role} prompt"


def test_hub_preambles_omit_retired_tools():
    for who in (
        hub_outbox.Identity("w1", "wrk", "/scope", parent_name="orch", role="worker"),
        hub_outbox.Identity("w2", "wrk", "/scope", parent_name="", role="worker"),
        hub_outbox.Identity("o1", "orch", "/scope", role="orchestrator", is_orchestrator=True),
    ):
        for has_link in (False, True):
            prompt = backend_hub.hub_preamble(who, "V-1485", has_link=has_link)
            for tool_name in RETIRED_TOOLS:
                assert tool_name not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator", "worker", "full-cycle", "reader", "reviewer"])
@pytest.mark.parametrize("access_mode", ["full", "read-only", "reducer"])
@pytest.mark.parametrize("compact", ["1", "0"])
async def test_mcp_catalog_and_describe_hide_retired_tools(monkeypatch, role, access_mode, compact):
    monkeypatch.setattr(m, "ROLE", role)
    monkeypatch.setattr(m, "ACCESS_MODE", access_mode)
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", compact)

    registered = {tool.name for tool in m.mcp._tool_manager.list_tools()}
    assert registered.isdisjoint(RETIRED_TOOLS)
    assert m.EAGER_ORCHESTRA_TOOLS.isdisjoint(RETIRED_TOOLS)
    assert set(m._COMPACT_TOOL_DESCRIPTIONS).isdisjoint(RETIRED_TOOLS)
    assert m.REDUCER_MCP_TOOLS.isdisjoint(RETIRED_TOOLS)
    assert acp_tools._ORCHESTRA_MCP_TOOLS.isdisjoint(RETIRED_TOOLS)
    assert tool_scoping.role_tool_names(set(RETIRED_TOOLS), "reader") == set()

    listed = await m.mcp.list_tools()
    by_name = {tool.name: tool for tool in listed}
    for tool_name in RETIRED_TOOLS:
        assert tool_name not in by_name
        if "orchestra_tool_call" in by_name:
            assert tool_name not in (by_name["orchestra_tool_call"].description or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name,args", [
    ("update_progress", {"percent": 50, "status": "testing"}),
    ("update_progress", {}),
    ("update_checklist", {"items": ["a", "b"], "completed": [0], "current": 1, "estimates_minutes": [2, 3]}),
    ("update_checklist", {"bad": "payload"}),
])
async def test_mcp_describe_rejects_but_legacy_calls_return_soft_retired_noop(monkeypatch, tool_name, args):
    monkeypatch.setattr(m, "ROLE", "worker")
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setattr(m, "_ACP_MCP_GUARD", False)
    monkeypatch.setattr(m, "LOOP_DETECT_ENABLED", False)
    api = AsyncMock()
    monkeypatch.setattr(m, "_api", api)

    # orchestra_tool_describe must NOT expose retired tools to new agents.
    described = await m.mcp.call_tool("orchestra_tool_describe", {"tool": tool_name})
    assert described.isError
    assert described.structuredContent["error"]["code"] == "unknown_tool"

    # Legacy invocation via orchestra_tool_call returns soft non-error retired no-op.
    via_meta = await m.mcp.call_tool("orchestra_tool_call", {"tool": tool_name, "arguments": args})
    assert not via_meta.isError
    assert via_meta.structuredContent["error"] is None
    assert tool_name in via_meta.structuredContent["result"]
    assert "retired" in via_meta.structuredContent["result"].lower()

    # Legacy direct MCP CallToolRequest (cached tool list in an already-running session).
    handler = m.mcp._mcp_server.request_handlers[CallToolRequest]
    direct = (
        await handler(CallToolRequest(params=CallToolRequestParams(name=tool_name, arguments=args)))
    ).root
    assert not direct.isError
    assert direct.structuredContent["error"] is None
    assert tool_name in direct.structuredContent["result"]
    assert "retired" in direct.structuredContent["result"].lower()

    api.assert_not_awaited()


@pytest.mark.asyncio
async def test_mcp_retired_tool_still_enforces_acp_guard(monkeypatch):
    monkeypatch.setattr(m, "ROLE", "worker")
    monkeypatch.setattr(m, "_ACP_MCP_GUARD", True)
    monkeypatch.setattr(m, "_ACP_MCP_TOKEN", "tok")
    monkeypatch.setattr(m, "SESSION_ID", "sid")

    async def inactive_turn(method, path, **kwargs):
        assert path == "/api/antigravity/mcp-turn"
        return {"ok": False}

    monkeypatch.setattr(m, "_api", inactive_turn)
    for caller, payload in (
        ("orchestra_tool_call", {"tool": "update_progress", "arguments": {"percent": 10, "status": "hi"}}),
        ("update_progress", {"percent": 10, "status": "hi"}),
    ):
        res = await m.mcp.call_tool(caller, payload)
        assert res.isError
        assert res.structuredContent["error"]["code"] == "acp_mcp_turn_refused"


@pytest.mark.asyncio
@pytest.mark.parametrize("role,is_orch", [("worker", False), ("orchestrator", True)])
async def test_hub_outbox_handles_legacy_retired_tools_as_soft_noops(role, is_orch):
    raw = "\n".join([
        json.dumps({"tool": "update_progress", "args": {"percent": 45, "status": "legacy"}}),
        json.dumps({"tool": "update_progress", "args": {"percent": "malformed"}}),
        json.dumps({"tool": "update_checklist", "args": {"items": ["a"], "completed": [0], "current": 0}}),
    ]).encode()
    entries, parse_dropped = hub_outbox.parse_outbox(raw, role=role, is_orchestrator=is_orch)
    assert parse_dropped == []
    assert [e["tool"] for e in entries] == ["update_progress", "update_progress", "update_checklist"]

    api_calls = []

    async def fake_call(method: str, path: str, body: dict):
        api_calls.append((method, path, body))
        return {"ok": True}

    who = hub_outbox.Identity(
        session_id="s-1", name="legacy-agent", scope="/scope",
        parent_name="" if is_orch else "boss", role=role, is_orchestrator=is_orch,
    )
    report = await hub_outbox.execute(entries, who, fake_call)
    assert api_calls == []
    assert report.dropped == []
    assert report.rejected == []
    assert report.done == [
        "update_progress (retired no-op)",
        "update_progress (retired no-op)",
        "update_checklist (retired no-op)",
    ]


def test_self_estimation_kb_entry_is_indexed_and_complete(tmp_path):
    """Public KB index loads cleanly without overlay; operator self-estimation KB indexes via kb_topic_index."""
    public_index = kb_index.kb_topic_index(REPO_ROOT)
    assert "agent-control.md" in public_index

    kb_dir = tmp_path / ".orchestra" / "kb"
    kb_dir.mkdir(parents=True)
    (tmp_path / ".orchestra" / "layout.json").write_text("{}\n", encoding="utf-8")
    (kb_dir / "self-estimation.md").write_text(
        "# Self-estimation audit (#V-1478, #V-1483)\n\nVerdict: hurt / retired.\nCue: do not re-enable.\n",
        encoding="utf-8",
    )
    (kb_dir / "README.md").write_text(
        "- [self-estimation](self-estimation.md) — Audit (#V-1478, #V-1483, verdict: hurt / retired, cue)\n",
        encoding="utf-8",
    )
    fixture_index = kb_index.kb_topic_index(tmp_path)
    assert "self-estimation.md" in fixture_index
