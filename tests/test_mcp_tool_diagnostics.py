import pytest

from app import mcp_stdio as m


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role,mode,disabled,name,reason",
    [
        ("worker", "full", [], "spawn_worker", "role_policy"),
        ("reviewer", "full", [], "bg_create", "role_policy"),
        ("orchestrator", "full", ["task_get"], "task_get", "disabled_tools"),
        ("orchestrator", "read-only", [], "bg_create", "access_mode"),
    ],
)
async def test_hidden_tool_reports_policy_in_all_dispatch_paths(monkeypatch, role, mode, disabled, name, reason):
    monkeypatch.setattr(m, "ROLE", role)
    monkeypatch.setattr(m, "ACCESS_MODE", mode)
    monkeypatch.setattr(m, "DISABLED_TOOLS", disabled)

    for caller in ("orchestra_tool_describe", "orchestra_tool_call", name):
        result = await m.mcp.call_tool(caller, {} if caller == name else {"tool": name})
        assert result.isError
        error = result.structuredContent["error"]
        expected_code = "tool_disabled" if caller == name and disabled else "tool_not_allowed"
        assert error["code"] == expected_code
        assert error["details"]["kind"] == "policy_hidden"
        assert error["details"]["reason"] == reason
        assert error["details"]["tool"] == name


@pytest.mark.asyncio
async def test_access_mode_diagnostics_after_startup_prunes_registry(monkeypatch):
    server = m.OrchestraMCP("probe")

    @server.tool()
    def bg_create() -> str:
        pytest.fail("A pruned tool must never execute")

    monkeypatch.setattr(m, "mcp", server)
    monkeypatch.setattr(m, "_access_filtered_tools", set())
    monkeypatch.setattr(m, "ACCESS_MODE", "read-only")
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    m._apply_access_mode()
    assert server._tool_manager.get_tool("bg_create") is None

    for caller in ("orchestra_tool_describe", "orchestra_tool_call", "bg_create"):
        result = await server.call_tool(caller, {"tool": "bg_create"} if caller != "bg_create" else {})
        assert result.isError
        assert result.structuredContent["error"]["details"]["reason"] == "access_mode"


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["orchestra_tool_call", "orchestra_tool_describe"])
async def test_meta_wrappers_cannot_be_targets(target):
    for caller in ("orchestra_tool_call", "orchestra_tool_describe"):
        result = await m.mcp.call_tool(caller, {"tool": target})
        assert result.isError
        error = result.structuredContent["error"]
        assert error["code"] == "tool_not_allowed"
        assert error["details"]["kind"] == "policy_hidden"
        assert error["details"]["reason"] == "meta_tool"


@pytest.mark.asyncio
async def test_unknown_tool_suggestions_contain_only_available_names(monkeypatch):
    monkeypatch.setattr(m, "ROLE", "worker")
    monkeypatch.setattr(m, "ACCESS_MODE", "read-only")
    monkeypatch.setattr(m, "DISABLED_TOOLS", ["get_worker_logs", "task_ge"])
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    compact = {tool.name for tool in await m.mcp.list_tools()}
    assert "task_list" not in compact
    assert "get_worker_logs" in compact  # Kept in the eager catalog for compatibility.
    with monkeypatch.context() as full_catalog:
        full_catalog.setenv("ORCHESTRA_MCP_COMPACT", "0")
        offered = {tool.name for tool in await m.mcp.list_tools()} | (compact & m._META_ORCHESTRA_TOOLS)

    for typo, near_match, expected in (
        ("task_ge", "task_get", True),
        ("task_lst", "task_list", True),
        ("get_worker_log", "get_worker_logs", False),
        ("list_orchestratrs", "list_orchestrators", False),
        ("bg_creat", "bg_create", False),
    ):
        for caller in ("orchestra_tool_describe", "orchestra_tool_call", typo):
            result = await m.mcp.call_tool(caller, {"tool": typo} if caller != typo else {})
            assert result.isError
            error = result.structuredContent["error"]
            assert error["code"] == "unknown_tool"
            suggestions = error["details"]["suggestions"]
            assert len(suggestions) <= 3
            assert set(suggestions) <= offered - set(m.DISABLED_TOOLS)
            assert (near_match in suggestions) == expected

    typo = "orchestra_tool_cal"
    direct = await m.mcp.call_tool(typo, {})
    assert "orchestra_tool_call" in direct.structuredContent["error"]["details"]["suggestions"]
    wrapped = await m.mcp.call_tool("orchestra_tool_call", {"tool": typo})
    assert "orchestra_tool_call" not in wrapped.structuredContent["error"]["details"]["suggestions"]
