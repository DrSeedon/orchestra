"""Wave 37 catalog, dispatch, skill resource and stdio startup contracts."""

import json
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import AnyUrl

from app import mcp_skills, mcp_stdio as m
from app import tg_project_channels


def _wire_size(tools):
    return len(json.dumps([tool.model_dump(by_alias=True, exclude_none=True) for tool in tools],
                          ensure_ascii=False, separators=(",", ":")).encode())


@pytest.mark.asyncio
async def test_compact_catalog_and_full_fallback(monkeypatch):
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(tg_project_channels, "session_binding", lambda *_: object())
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "0")
    full = await m.mcp.list_tools()
    full_by_name = {tool.name: tool for tool in full}
    monkeypatch.delenv("ORCHESTRA_MCP_COMPACT")
    compact = await m.mcp.list_tools()
    by_name = {tool.name: tool for tool in compact}
    assert set(by_name) == m.EAGER_ORCHESTRA_TOOLS
    assert _wire_size(compact) <= min(18_000, 0.45 * _wire_size(full))
    deferred = sorted(set(full_by_name) - m.EAGER_ORCHESTRA_TOOLS)
    assert by_name["orchestra_tool_call"].description.endswith(", ".join(deferred) + ".")
    result = await m.mcp.call_tool("orchestra_tool_describe", {"tool": "bg_create"})
    assert result.structuredContent["result"] == {
        "name": "bg_create",
        "description": full_by_name["bg_create"].description,
        "inputSchema": full_by_name["bg_create"].inputSchema,
    }
    assert by_name["bg_create"].inputSchema == full_by_name["bg_create"].inputSchema
    assert by_name["bg_create"].outputSchema == full_by_name["bg_create"].outputSchema
    monkeypatch.setattr(tg_project_channels, "session_binding", lambda *_: None)
    assert "publish_project_status" not in {tool.name for tool in await m.mcp.list_tools()}
    monkeypatch.setattr(m, "ACCESS_MODE", "reducer")
    assert {tool.name for tool in await m.mcp.list_tools()} == m.REDUCER_MCP_TOOLS


@pytest.mark.asyncio
@pytest.mark.parametrize("role,mode", [("worker", "full"), ("orchestrator", "read-only"), ("worker", "read-only")])
async def test_meta_and_direct_calls_preserve_role_access(monkeypatch, role, mode):
    monkeypatch.setattr(m, "ROLE", role)
    monkeypatch.setattr(m, "ACCESS_MODE", mode)
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    api = AsyncMock()
    monkeypatch.setattr(m, "_api", api)
    tools = {tool.name: tool for tool in await m.mcp.list_tools()}
    assert {"skill_search", "skill_get", "orchestra_tool_call", "orchestra_tool_describe"} <= set(tools)
    for name in ("spawn_worker", "merge_worker", "kill_worker"):
        assert name not in tools
        assert name not in tools["orchestra_tool_call"].description
        for caller in ("orchestra_tool_describe", "orchestra_tool_call", name):
            result = await m.mcp.call_tool(caller, {"tool": name} if caller != name else {})
            assert result.isError and result.structuredContent["error"]["code"] == "tool_not_allowed"
    api.assert_not_awaited()


@pytest.mark.asyncio
async def test_deferred_dispatch_has_same_acp_admission_and_receipt(monkeypatch):
    monkeypatch.setattr(m, "_ACP_MCP_GUARD", True)
    monkeypatch.setattr(m, "_ACP_MCP_TOKEN", "test-acp-registration")
    monkeypatch.setattr(m, "_MCP_PROOF", "test-session-proof")
    monkeypatch.setattr(m, "SESSION_ID", "test-session")
    monkeypatch.setattr(m, "LOOP_DETECT_ENABLED", True)
    paths = []
    active = True

    async def api(method, path, **kwargs):
        paths.append(path)
        assert method == "GET"
        headers = m._auth_headers()
        assert headers[m.ACP_MCP_TOKEN_HEADER] == "test-acp-registration"
        assert headers["X-Orchestra-Mcp-Proof"] == "test-session-proof"
        if path == "/api/mcp/guard-turn":
            return {"turn": "wave37-turn", "warn_streak": 2}
        if path == "/api/antigravity/mcp-turn":
            return {"ok": active}
        assert path == "/api/sessions/peer"
        return {"name": "peer"}

    monkeypatch.setattr(m, "_api", api)
    monkeypatch.setattr(m.mcp, "_guard_turn", "")
    monkeypatch.setattr(m.mcp, "_guard_call", 0)
    monkeypatch.setattr(m.mcp, "_loop_detector", None, raising=False)
    args = {"name": "peer"}
    direct = await m.mcp.call_tool("get_worker_info", args)
    wrapped_args = {"tool": "get_worker_info", "arguments": args}
    wrapped = await m.mcp.call_tool("orchestra_tool_call", wrapped_args)
    assert not direct.isError and not wrapped.isError
    assert direct.structuredContent == wrapped.structuredContent
    assert "loop" in wrapped.content[-1].text.lower()
    assert "/api/mcp/guard-turn" in paths and paths.count("/api/sessions/peer") == 2
    assert paths.count("/api/antigravity/mcp-turn") == 2

    active = False
    refused = await m.mcp.call_tool("orchestra_tool_call", wrapped_args)
    assert refused.isError and refused.structuredContent["error"]["code"] == "acp_mcp_turn_refused"
    assert paths.count("/api/sessions/peer") == 2

    for name, code in (("orchestra_tool_call", "tool_not_allowed"),
                       ("orchestra_tool_describe", "tool_not_allowed"), ("unknown", "unknown_tool")):
        result = await m.mcp.call_tool("orchestra_tool_call", {"tool": name})
        assert result.isError and result.structuredContent["error"]["code"] == code


@pytest.mark.asyncio
async def test_meta_reader_preserves_tool_result_ownership(monkeypatch):
    from app.tool_output_compactor import ToolResultStore

    owner = "/project:session"
    archive = ToolResultStore()
    monkeypatch.setattr(m, "TOOL_RESULTS", archive)
    monkeypatch.setattr(m, "SCOPE", "/project")
    monkeypatch.setattr(m, "SESSION_ID", "session")
    raw = "long result " * 100
    receipt = json.loads(archive.present(raw, owner=owner, budget=64))
    arguments = {"result_id": receipt["result_id"], "cursor": 2, "limit": 16}
    wrapped = {"tool": "read_log_result_page", "arguments": arguments}
    direct = await m.mcp.call_tool("read_log_result_page", arguments)
    via_meta = await m.mcp.call_tool("orchestra_tool_call", wrapped)
    assert direct.structuredContent == via_meta.structuredContent
    assert json.loads(via_meta.structuredContent["result"])["text"] == raw[2:18]
    monkeypatch.setattr(m, "SESSION_ID", "other")
    refused = await m.mcp.call_tool("orchestra_tool_call", wrapped)
    assert refused.isError and refused.structuredContent["error"]["code"] == "tool_result_unavailable"


def _put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path.resolve()


@pytest.mark.asyncio
async def test_skill_catalog_precedence_resource_telemetry_and_containment(tmp_path, monkeypatch):
    home = tmp_path / "home"
    scope = tmp_path / "project"
    pipeline = tmp_path / "pipeline"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(mcp_skills, "_PIPELINE_SKILLS", pipeline)
    monkeypatch.setattr(m, "SCOPE", str(scope))
    monkeypatch.setattr(m, "ROLE", "worker")
    monkeypatch.setattr(m, "ACCESS_MODE", "read-only")
    monkeypatch.setattr(m, "WORKER_NAME", "test-worker")
    monkeypatch.setattr(m, "SESSION_ID", "test-session")
    text = "---\nname: build\ndescription: >\n  Build a local\n  artifact\n---\n# Local skill\n"
    skill = _put(scope / ".claude/skills/build/SKILL.md", text)
    script = _put(skill.parent / "scripts/build.py", "pass")
    guide = _put(skill.parent / "references/more/guide.md", "guide")
    outside = _put(tmp_path / "outside/SKILL.md", "# Outside")
    (skill.parent / "references/outside.md").symlink_to(outside)
    (skill.parent.parent / "escaped").symlink_to(outside.parent, target_is_directory=True)
    _put(scope / ".agents/skills/build/SKILL.md", "# Shadowed")
    _put(scope / ".agents/skills/check/SKILL.md", "# Check")
    _put(pipeline / "build.md", "---\nname: build\ndescription: Shadowed\n---\n# Shadowed")
    _put(pipeline / "flat.md", "---\nname: flat\ndescription: Published\n---\n# Pipeline")
    _put(pipeline / "bare.md", "# No frontmatter")
    _put(home / ".claude/skills/first/SKILL.md", "# Claude")
    _put(home / ".codex/skills/first/SKILL.md", "# Shadowed by Claude")
    _put(home / ".codex/skills/second/SKILL.md", "# Codex")

    search = await m.mcp.call_tool("skill_search", {"query": "local artifact"})
    assert search.structuredContent["result"] == [
        {"name": "build", "description": "Build a local artifact", "source": "scope/.claude/skills"},
    ]
    assert [(s["name"], s["source"]) for s in mcp_skills.search(str(scope))] == [
        ("build", "scope/.claude/skills"), ("check", "scope/.agents/skills"),
        ("flat", "pipeline"), ("first", "~/.claude/skills"), ("second", "~/.codex/skills"),
    ]
    fetched = await m.mcp.call_tool("skill_get", {"name": "build"})
    assert fetched.structuredContent["result"]["text"] == text
    assert fetched.structuredContent["result"]["files"] == [
        {"relative_path": "references/more/guide.md", "absolute_path": str(guide)},
        {"relative_path": "scripts/build.py", "absolute_path": str(script)},
    ]
    resource, = await m.mcp.read_resource(AnyUrl("skill://build"))
    assert resource.content == text and resource.mime_type == "text/markdown"
    log = home / ".claude/hooks/skill-usage.jsonl"
    event, = map(json.loads, log.read_text().splitlines())
    assert event.pop("ts")
    assert event == {"skill": "build", "provider": "orchestra-mcp", "worker": "test-worker",
                     "role": "worker", "session_id": "test-session", "scope": str(scope)}
    for name, code in (("../etc/passwd", "invalid_skill_name"), ("escaped", "unknown_skill")):
        rejected = await m.mcp.call_tool("skill_get", {"name": name})
        assert rejected.isError and rejected.structuredContent["error"]["code"] == code
    monkeypatch.setattr(m, "DISABLED_TOOLS", ["skill_get"])
    with pytest.raises(Exception, match="Reading Orchestra skills is not allowed"):
        await m.mcp.read_resource(AnyUrl("skill://build"))
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setenv("HOME", str(outside))
    assert not (await m.mcp.call_tool("skill_get", {"name": "build"})).isError


@pytest.mark.asyncio
async def test_stdio_startup_is_light_and_within_budget(tmp_path):
    root = Path(__file__).resolve().parents[1]
    scope = tmp_path / "scope"
    text = "# Wire skill"
    _put(scope / ".agents/skills/wire/SKILL.md", text)
    command = """
import runpy
import sys

blocked = {"aiogram", "app.db", "app.message_deliveries"}

class RejectHeavyImports:
    def find_spec(self, fullname, path=None, target=None):
        if fullname in blocked:
            raise AssertionError(f"Unexpected startup import: {fullname}")

assert not blocked.intersection(sys.modules)
sys.meta_path.insert(0, RejectHeavyImports())
runpy.run_module("app.mcp_stdio", run_name="__main__")
"""
    params = StdioServerParameters(
        command=sys.executable, args=["-c", command], cwd=root,
        env={"HOME": str(tmp_path), "ORCHESTRA_MCP_COMPACT": "1", "ORCHESTRA_ROLE": "orchestrator",
             "ORCHESTRA_ACCESS_MODE": "full", "ORCHESTRA_SCOPE": str(scope), "ORCHESTRA_SESSION_ID": ""},
    )
    started = time.monotonic()
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as client:
            with anyio.fail_after(2.5):
                await client.initialize()
                before_list = time.monotonic()
                tools = await client.list_tools()
                ended = time.monotonic()
                assert ended - started < 2.5
                assert ended - before_list < 0.25
                assert "skill_get" in {tool.name for tool in tools.tools}
            with anyio.fail_after(5):
                templates = (await client.list_resource_templates()).resourceTemplates
                assert [str(t.uriTemplate) for t in templates] == ["skill://{name}"]
                contents, = (await client.read_resource(AnyUrl("skill://wire"))).contents
                assert contents.text == text and contents.mimeType == "text/markdown"
