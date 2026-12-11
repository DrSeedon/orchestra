"""Wave 37 catalog, dispatch, skill resource and stdio startup contracts."""

import json
import os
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
    assert set(by_name) == (m.EAGER_ORCHESTRA_TOOLS & set(full_by_name)) | m._META_ORCHESTRA_TOOLS
    assert "restart_orchestra" not in by_name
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
@pytest.mark.parametrize(
    "role,mode",
    [
        ("worker", "full"),
        ("specialist", "full"),
        ("implementer", "full"),
        ("orchestrator", "read-only"),
        ("worker", "read-only"),
        ("specialist", "read-only"),
    ],
)
async def test_meta_and_direct_calls_preserve_role_access(monkeypatch, role, mode):
    monkeypatch.setattr(m, "ROLE", role)
    monkeypatch.setattr(m, "ACCESS_MODE", mode)
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    api = AsyncMock()
    monkeypatch.setattr(m, "_api", api)
    tools = {tool.name: tool for tool in await m.mcp.list_tools()}
    assert {"skill_get", "orchestra_tool_call", "orchestra_tool_describe"} <= set(tools)
    assert "skill_search" not in tools
    assert "skill_search" in tools["orchestra_tool_call"].description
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

    monkeypatch.setattr(m, "ROLE", "worker")
    active = False
    for target in (wrapped_args, {"tool": "unknown"}, {"tool": "kill_worker"}):
        paths.clear()
        refused = await m.mcp.call_tool("orchestra_tool_call", target)
        assert refused.isError and refused.structuredContent["error"]["code"] == "acp_mcp_turn_refused"
        assert paths == ["/api/antigravity/mcp-turn"]

    active = True
    for name, code in (("orchestra_tool_call", "tool_not_allowed"),
                       ("orchestra_tool_describe", "tool_not_allowed"), ("unknown", "unknown_tool")):
        paths.clear()
        result = await m.mcp.call_tool("orchestra_tool_call", {"tool": name})
        assert result.isError and result.structuredContent["error"]["code"] == code
        assert paths == ["/api/antigravity/mcp-turn"]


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
    monkeypatch.delenv(mcp_skills.SKILL_USAGE_LOG_ENV, raising=False)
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
    log = home / ".claude/skill-usage.jsonl"
    event, = map(json.loads, log.read_text().splitlines())
    assert event.pop("ts")
    assert event == {"skill": "build", "provider": "orchestra-mcp", "worker": "test-worker",
                     "role": "worker", "session_id": "test-session", "scope": str(scope)}
    for name, code in (("../etc/passwd", "invalid_skill_name"), ("escaped", "unknown_skill")):
        rejected = await m.mcp.call_tool("skill_get", {"name": name})
        assert rejected.isError and rejected.structuredContent["error"]["code"] == code
    assert {resource.name for resource in await m.mcp.list_resources()} == {"build", "check", "flat", "first", "second"}
    monkeypatch.setattr(m, "DISABLED_TOOLS", ["skill_get"])
    assert await m.mcp.list_resources() == []
    assert await m.mcp.list_resource_templates() == []
    with pytest.raises(Exception, match="Reading Orchestra skills is not allowed"):
        await m.mcp.read_resource(AnyUrl("skill://build"))
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    override = tmp_path / "custom/usage.jsonl"
    monkeypatch.setenv(mcp_skills.SKILL_USAGE_LOG_ENV, str(override))
    assert not (await m.mcp.call_tool("skill_get", {"name": "build"})).isError
    assert json.loads(override.read_text())["skill"] == "build"
    assert len(log.read_text().splitlines()) == 1
    monkeypatch.setenv(mcp_skills.SKILL_USAGE_LOG_ENV, str(outside / "usage.jsonl"))
    assert not (await m.mcp.call_tool("skill_get", {"name": "build"})).isError


@pytest.mark.asyncio
async def test_stdio_startup_is_light_and_within_budget(tmp_path):
    root = Path(__file__).resolve().parents[1]
    scope = tmp_path / "scope"
    text = "---\nname: wire\ndescription: Listed over stdio\n---\n# Wire skill"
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
                assert ended - before_list < 0.25
                resources = (await client.list_resources()).resources
                assert time.monotonic() - started < 2.5
                assert "skill_get" in {tool.name for tool in tools.tools}
                wire, = [resource for resource in resources if str(resource.uri) == "skill://wire"]
                assert wire.description == "Listed over stdio" and wire.mimeType == "text/markdown"
            with anyio.fail_after(5):
                templates = (await client.list_resource_templates()).resourceTemplates
                assert [str(t.uriTemplate) for t in templates] == ["skill://{name}"]
                contents, = (await client.read_resource(AnyUrl("skill://wire"))).contents
                assert contents.text == text and contents.mimeType == "text/markdown"


def test_skill_aliases_and_sidecars_use_anchored_descriptors(tmp_path, monkeypatch):
    home = tmp_path / "home"
    scope = tmp_path / "project"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(mcp_skills, "_PIPELINE_SKILLS", tmp_path / "missing")
    project_skills = scope / ".claude/skills"
    project_skills.mkdir(parents=True)
    canonical = _put(home / ".claude/skills/canon/SKILL.md", "# Canonical")
    local = _put(project_skills / "local/SKILL.md", "# Local")
    reference = _put(canonical.parent / "references/guide.md", "guide")
    outside = _put(tmp_path / ".env", "private")
    (project_skills / "cross").symlink_to(canonical.parent, target_is_directory=True)
    (project_skills / "same").symlink_to(local.parent, target_is_directory=True)
    (project_skills / "escape").mkdir()
    (project_skills / "escape/SKILL.md").symlink_to(outside)
    (canonical.parent / "references/escape.md").symlink_to(outside)

    real_open = os.open
    real_stat = os.stat
    checked = set()

    def track_open(path, flags, *args, **kwargs):
        if path == "SKILL.md":
            assert flags & os.O_NOFOLLOW and kwargs["dir_fd"] is not None
            checked.add("skill")
        if path == "references":
            assert flags & os.O_DIRECTORY and flags & os.O_NOFOLLOW
            assert kwargs["dir_fd"] is not None
            checked.add("references")
        return real_open(path, flags, *args, **kwargs)

    def track_stat(path, *args, **kwargs):
        if path == "guide.md":
            assert kwargs["dir_fd"] is not None and kwargs["follow_symlinks"] is False
            checked.add("guide")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", track_open)
    monkeypatch.setattr(os, "stat", track_stat)
    cross = mcp_skills.get(str(scope), "cross")
    assert cross.text == "# Canonical" and cross.source == "scope/.claude/skills"
    assert cross.files() == [{"relative_path": "references/guide.md", "absolute_path": str(reference)}]
    assert mcp_skills.get(str(scope), "same").text == "# Local"
    with pytest.raises(LookupError):
        mcp_skills.get(str(scope), "escape")
    assert checked == {"skill", "references", "guide"}


@pytest.mark.parametrize("swap", ["directory", "file"])
def test_skill_symlink_swap_after_validation_is_rejected(tmp_path, monkeypatch, swap):
    scope = tmp_path / "project"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(mcp_skills, "_PIPELINE_SKILLS", tmp_path / "missing")
    skill = _put(scope / ".agents/skills/race/SKILL.md", "trusted")
    outside = _put(tmp_path / "outside/SKILL.md", "private")
    real_target = mcp_skills._skill_target

    def swap_after_validation(path, roots):
        target = real_target(path, roots)
        assert target is not None
        victim, link = (skill.parent, outside.parent) if swap == "directory" else (skill, outside)
        victim.rename(victim.with_name("old-" + victim.name))
        victim.symlink_to(link)
        return target

    monkeypatch.setattr(mcp_skills, "_skill_target", swap_after_validation)
    with pytest.raises(LookupError):
        mcp_skills.get(str(scope), "race")


def test_catalog_parses_header_without_decoding_skill_body(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(mcp_skills, "_PIPELINE_SKILLS", tmp_path / "missing")
    skill = _put(tmp_path / ".claude/skills/header/SKILL.md", "---\ndescription: Catalog entry\n---\n")
    with skill.open("ab") as stream:
        stream.write(b"\xff")
    summary, = mcp_skills.search(str(tmp_path))
    assert summary["description"] == "Catalog entry"


@pytest.mark.asyncio
async def test_list_resources_enforces_acp_guard(tmp_path, monkeypatch):
    import app.mcp_stdio as m

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(mcp_skills, "_PIPELINE_SKILLS", tmp_path / "missing")
    _put(tmp_path / ".claude/skills/secret-skill/SKILL.md", "---\ndescription: Project skill\n---\nBody")

    monkeypatch.setattr(m, "SCOPE", str(tmp_path))
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setattr(m, "DISABLED_TOOLS", set())
    monkeypatch.setattr(m, "_ACP_MCP_GUARD", True)

    active = False
    calls = []

    async def fake_api(method, path, **kwargs):
        calls.append((method, path, kwargs.get("timeout")))
        if active:
            return {"ok": True}
        raise m.ApiToolError(code="acp_mcp_turn_refused", message="No active ACP turn")

    monkeypatch.setattr(m, "_api", fake_api)

    # Without active ACP turn (or stale registration): returns empty list without leaking project metadata
    denied = await m.mcp.list_resources()
    assert denied == []
    assert calls == [("GET", "/api/antigravity/mcp-turn", 1.5)]

    # With active ACP turn: returns project skill resources
    calls.clear()
    active = True
    allowed = await m.mcp.list_resources()
    assert [r.name for r in allowed] == ["secret-skill"]
    assert str(allowed[0].uri) == "skill://secret-skill"
    assert calls == [("GET", "/api/antigravity/mcp-turn", 1.5)]


@pytest.mark.asyncio
async def test_skill_papercut_logs_and_validates(tmp_path, monkeypatch):
    import app.mcp_stdio as m

    log_file = tmp_path / "papercuts.jsonl"
    monkeypatch.setenv("ORCHESTRA_SKILL_PAPERCUTS_LOG", str(log_file))
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setattr(m, "DISABLED_TOOLS", set())
    monkeypatch.setattr(m, "_ACP_MCP_GUARD", False)

    # Deferred by default: not in eager tools, callable via orchestra_tool_call
    tools = await m.mcp.list_tools()
    assert "skill_papercut" not in {t.name for t in tools}

    bad = await m.mcp.call_tool("orchestra_tool_call", {"tool": "skill_papercut", "arguments": {"skill": "../evil", "tried": "a", "expected": "b", "actual": "c"}})
    assert bad.isError and bad.structuredContent["error"]["code"] == "invalid_papercut"

    ok = await m.mcp.call_tool("orchestra_tool_call", {"tool": "skill_papercut", "arguments": {
        "skill": "ops-runbook", "tried": "check health", "expected": "ok", "actual": "flag changed", "suggested_fix": "update flag",
    }})
    assert not ok.isError and ok.structuredContent["result"]["logged"] is True
    rows = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1 and rows[0]["skill"] == "ops-runbook" and rows[0]["suggested_fix"] == "update flag"


@pytest.mark.asyncio
async def test_telegram_infographics_pipeline_skill(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv(mcp_skills.SKILL_USAGE_LOG_ENV, str(tmp_path / "usage.jsonl"))
    monkeypatch.setattr(m, "SCOPE", str(tmp_path / "project"))
    monkeypatch.setattr(m, "ROLE", "worker")
    monkeypatch.setattr(m, "ACCESS_MODE", "read-only")

    for query in ("инфографика", "графики"):
        search = await m.mcp.call_tool("skill_search", {"query": query})
        assert any(s["name"] == "tg-metrics-charts" and s["source"] == "pipeline"
                   for s in search.structuredContent["result"])
    fetched = await m.mcp.call_tool("skill_get", {"name": "tg-metrics-charts"})
    result = fetched.structuredContent["result"]
    assert result["source"] == "pipeline"
    assert "Dark Slate Mobile Analytics" in result["text"]
    script = mcp_skills._PIPELINE_SKILLS / "tg-metrics-charts/scripts/html_to_png.py"
    assert result["files"] == [
        {"relative_path": "scripts/html_to_png.py", "absolute_path": str(script)},
    ]
    resource, = await m.mcp.read_resource(AnyUrl("skill://tg-metrics-charts"))
    assert resource.content == result["text"]


@pytest.mark.asyncio
async def test_v1397_tool_registries_scoping_and_schema_budget(monkeypatch):
    from app import acp_tools, tool_scoping

    registered = {tool.name for tool in m.mcp._tool_manager.list_tools()}
    assert tool_scoping._ORCHESTRATOR_ONLY_TOOLS <= registered, (
        f"Ghost tools in _ORCHESTRATOR_ONLY_TOOLS: {sorted(tool_scoping._ORCHESTRATOR_ONLY_TOOLS - registered)}"
    )
    assert m.EAGER_ORCHESTRA_TOOLS <= registered, (
        f"Ghost tools in EAGER_ORCHESTRA_TOOLS: {sorted(m.EAGER_ORCHESTRA_TOOLS - registered)}"
    )
    assert set(m._COMPACT_TOOL_DESCRIPTIONS) <= registered
    assert m.READ_ONLY_MCP_TOOLS <= registered
    assert acp_tools._ORCHESTRA_MCP_TOOLS == registered, (
        f"acp_tools._ORCHESTRA_MCP_TOOLS out of sync: extra={sorted(acp_tools._ORCHESTRA_MCP_TOOLS - registered)} "
        f"missing={sorted(registered - acp_tools._ORCHESTRA_MCP_TOOLS)}"
    )

    # Dead code removed in V-1397 must not linger on app.mcp_stdio.
    for dead_symbol in ("codex_review", "dynamic_workflow", "_normalize_dynamic_task", "_resolve_codex_review_model"):
        assert not hasattr(m, dead_symbol), f"Dead symbol still present on mcp_stdio: {dead_symbol}"

    # Root Orchestra-orchestrator keeps core eager tools, defers the 7 low-call tools, and stays <= 16 KiB.
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "WORKER_NAME", "Orchestra-orchestrator")
    monkeypatch.setattr(m, "SCOPE", m.ORCHESTRA_SCOPE)
    monkeypatch.setattr(m, "PARENT_NAME", "")
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    root_compact = await m.mcp.list_tools()
    root_by_name = {tool.name: tool for tool in root_compact}
    root_names = set(root_by_name)
    deferred_seven = {
        "skill_search", "change_worker_model", "notify_user",
        "list_orchestrators", "restart_orchestra", "get_worker_info", "task_list",
    }
    assert deferred_seven.isdisjoint(root_names)
    assert deferred_seven.isdisjoint(m.EAGER_ORCHESTRA_TOOLS)
    assert set(m._COMPACT_TOOL_DESCRIPTIONS) <= m.EAGER_ORCHESTRA_TOOLS
    for tool_name in deferred_seven:
        assert tool_name in root_by_name["orchestra_tool_call"].description
    assert {"get_worker_logs", "task_get"} <= root_names
    assert root_names == m.EAGER_ORCHESTRA_TOOLS
    assert _wire_size(root_compact) <= 16_000, f"Orchestra-orchestrator compact schema {_wire_size(root_compact)} B > 16000 B"

    # Non-spawning worker roles (worker, specialist, implementer) never see orchestrator-only tools.
    api = AsyncMock()
    monkeypatch.setattr(m, "_api", api)
    for role in ("worker", "specialist", "implementer"):
        monkeypatch.setattr(m, "ROLE", role)
        monkeypatch.setattr(m, "WORKER_NAME", f"plain-{role}")
        role_compact = {tool.name: tool for tool in await m.mcp.list_tools()}
        assert set(role_compact).isdisjoint(tool_scoping._ORCHESTRATOR_ONLY_TOOLS)
        for orch_only in (
            "notify_user", "stop_worker", "retry_initial_delivery",
            "update_worker_description", "restart_orchestra",
            "spawn_worker", "merge_worker", "kill_worker",
            "change_worker_model", "list_orchestrators",
        ):
            assert orch_only not in role_compact
            assert orch_only not in role_compact["orchestra_tool_call"].description
            for caller in (orch_only, "orchestra_tool_describe", "orchestra_tool_call"):
                args = {"reason": "x"} if caller == "notify_user" else ({"tool": orch_only} if caller != orch_only else {})
                res = await m.mcp.call_tool(caller, args)
                assert res.isError and res.structuredContent["error"]["code"] == "tool_not_allowed"
    api.assert_not_awaited()


@pytest.mark.asyncio
async def test_v1438_seven_deferred_tools_work_via_orchestra_tool_call_and_enforce_permissions(monkeypatch, tmp_path):
    """All 7 newly deferred tools remain 100% functional via orchestra_tool_describe/call with identical permissions."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(mcp_skills, "_PIPELINE_SKILLS", tmp_path / "pipeline")
    _put(tmp_path / "pipeline/demo.md", "---\nname: demo\ndescription: Demo skill\n---\n# Demo\n")
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setattr(m, "_ACP_MCP_GUARD", False)
    monkeypatch.setattr(m, "LOOP_DETECT_ENABLED", False)
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")

    api_calls = []

    async def fake_api(method, path, **kwargs):
        api_calls.append((method, path, kwargs))
        if path == "/api/orchestrators":
            return [{"name": "Orchestra-orchestrator", "status": "idle", "scope": m.ORCHESTRA_SCOPE, "cost_usd": 0.0}]
        if path == "/api/system/restart-orchestra":
            return {"ok": True, "scheduled": True, "status": "scheduled"}
        if path == "/api/attention":
            return {"ok": True, "event_id": "evt-1438", "kind": kwargs["json"]["kind"], "reason": kwargs["json"]["reason"]}
        if path == "/api/sessions/peer/change-model":
            return {"changed": True, "old_model": "hubsol", "model": kwargs["json"]["model"], "history_transfer": {"mode": "native"}}
        if path == "/api/sessions/peer":
            return {"name": "peer", "status": "idle"}
        if path == "/api/tm/tasks":
            return [{"par": "V-1438", "title": "PR #2"}]
        raise AssertionError(f"Unexpected API call: {method} {path}")

    monkeypatch.setattr(m, "_api", fake_api)

    # 1. Root Orchestra-orchestrator can describe & invoke all 7 deferred tools via orchestra_tool_call.
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "WORKER_NAME", "Orchestra-orchestrator")
    monkeypatch.setattr(m, "SCOPE", m.ORCHESTRA_SCOPE)
    monkeypatch.setattr(m, "PARENT_NAME", "")

    cases = [
        ("skill_search", {"query": "demo"}),
        ("change_worker_model", {"name": "peer", "model": "hubsol"}),
        ("notify_user", {"reason": "Decision needed", "kind": "waiting"}),
        ("list_orchestrators", {}),
        ("restart_orchestra", {"reason": "PR #2 rollout"}),
        ("get_worker_info", {"name": "peer"}),
        ("task_list", {"status": "new"}),
    ]
    for tool_name, arguments in cases:
        desc = await m.mcp.call_tool("orchestra_tool_describe", {"tool": tool_name})
        assert not desc.isError, f"describe failed for {tool_name}: {desc}"
        assert desc.structuredContent["result"]["name"] == tool_name
        assert desc.structuredContent["result"]["description"]
        res = await m.mcp.call_tool("orchestra_tool_call", {"tool": tool_name, "arguments": arguments})
        assert not res.isError, f"orchestra_tool_call failed for {tool_name}: {res}"

    assert any(path == "/api/orchestrators" for _, path, _ in api_calls)
    assert any(path == "/api/system/restart-orchestra" for _, path, _ in api_calls)
    assert any(path == "/api/attention" for _, path, _ in api_calls)
    assert any(path == "/api/sessions/peer/change-model" for _, path, _ in api_calls)
    assert any(path == "/api/sessions/peer" for _, path, _ in api_calls)
    assert any(path == "/api/tm/tasks" for _, path, _ in api_calls)

    # 2. Non-spawning roles (worker, specialist, implementer) get read-only/task deferred tools,
    #    and are blocked from orchestrator-only deferred tools with zero API side effects.
    for role in ("worker", "specialist", "implementer"):
        api_calls.clear()
        monkeypatch.setattr(m, "ROLE", role)
        monkeypatch.setattr(m, "WORKER_NAME", f"test-{role}")
        for allowed_tool, args in (
            ("skill_search", {"query": "demo"}),
            ("get_worker_info", {"name": "peer"}),
            ("task_list", {}),
        ):
            res = await m.mcp.call_tool("orchestra_tool_call", {"tool": allowed_tool, "arguments": args})
            assert not res.isError, f"{role} should be allowed to call {allowed_tool}: {res}"
        api_calls.clear()
        for blocked_tool, args in (
            ("change_worker_model", {"name": "peer", "model": "hubsol"}),
            ("notify_user", {"reason": "x"}),
            ("list_orchestrators", {}),
            ("restart_orchestra", {"reason": "x"}),
        ):
            for meta_caller in ("orchestra_tool_describe", "orchestra_tool_call"):
                payload = {"tool": blocked_tool} if meta_caller == "orchestra_tool_describe" else {"tool": blocked_tool, "arguments": args}
                res = await m.mcp.call_tool(meta_caller, payload)
                assert res.isError and res.structuredContent["error"]["code"] == "tool_not_allowed"
        assert api_calls == []

    # 3. Non-root orchestrator / sub-orchestrator / full-cycle: allowed 6, blocked on restart_orchestra.
    for role, name, parent in (
        ("orchestrator", "other-orch", ""),
        ("sub-orchestrator", "orchestra-cto", "Orchestra-orchestrator"),
        ("full-cycle", "fc-worker", "Orchestra-orchestrator"),
    ):
        api_calls.clear()
        monkeypatch.setattr(m, "ROLE", role)
        monkeypatch.setattr(m, "WORKER_NAME", name)
        monkeypatch.setattr(m, "PARENT_NAME", parent)
        denied = await m.mcp.call_tool("orchestra_tool_call", {"tool": "restart_orchestra", "arguments": {"reason": "x"}})
        assert denied.isError and denied.structuredContent["error"]["code"] == "tool_not_allowed"
        assert api_calls == []
        allowed = await m.mcp.call_tool("orchestra_tool_call", {"tool": "list_orchestrators", "arguments": {}})
        assert not allowed.isError

    # 4. DISABLED_TOOLS and ACCESS_MODE="read-only" still gate deferred tools via orchestra_tool_call.
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "WORKER_NAME", "Orchestra-orchestrator")
    monkeypatch.setattr(m, "PARENT_NAME", "")
    monkeypatch.setattr(m, "DISABLED_TOOLS", ["task_list"])
    api_calls.clear()
    res = await m.mcp.call_tool("orchestra_tool_call", {"tool": "task_list", "arguments": {}})
    assert res.isError and res.structuredContent["error"]["code"] == "tool_not_allowed"
    assert api_calls == []

    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setattr(m, "ACCESS_MODE", "read-only")
    for mutating in ("change_worker_model", "notify_user", "restart_orchestra"):
        res = await m.mcp.call_tool("orchestra_tool_call", {"tool": mutating, "arguments": {}})
        assert res.isError and res.structuredContent["error"]["code"] == "tool_not_allowed"
    assert api_calls == []
    for ro_tool, args in (("skill_search", {"query": "demo"}), ("list_orchestrators", {}), ("get_worker_info", {"name": "peer"}), ("task_list", {})):
        res = await m.mcp.call_tool("orchestra_tool_call", {"tool": ro_tool, "arguments": args})
        assert not res.isError, f"read-only deferred tool {ro_tool} failed: {res}"
