"""Orchestra's advertised tools survive the Harness role filter."""

import pytest

from app import mcp_stdio
from app.backend_harness import HarnessBackend
from app.harness.mcp import _to_openai_schema


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["reader", "reviewer", "worker", "orchestrator"])
async def test_harness_receives_role_tool_catalog(tmp_path, monkeypatch, role):
    monkeypatch.setattr(mcp_stdio, "ROLE", role)
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    config = {"orchestra": {"env": {"ORCHESTRA_ROLE": role}}}
    backend = HarnessBackend(model="nvidia/nemotron-3-ultra-550b-a55b:free",
                             cwd=str(tmp_path), mcp_servers=config)
    catalog = await mcp_stdio.mcp.list_tools()
    backend._tool_schemas = [_to_openai_schema(tool.model_dump(by_alias=True)) for tool in catalog]
    schemas = backend._turn_tool_schemas("low", allow_review=False)
    names = {schema["function"]["name"] for schema in schemas}
    assert names == {tool.name for tool in catalog}
    assert {"skill_search", "skill_get"} <= names
    meta = {"orchestra_tool_call", "orchestra_tool_describe"}
    native = {"get_worker_info", "get_worker_logs", "read_log_result_page", "task_get"}
    management = {"spawn_worker", "kill_worker", "merge_worker"}
    if role in {"reader", "reviewer"}:
        assert native <= names and not (meta | management) & names
    else:
        assert meta <= names and not native & names
        assert management & names == (management if role == "orchestrator" else set())
