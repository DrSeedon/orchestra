"""Orchestra's advertised tools survive the Harness role filter."""

import pytest

from app import mcp_stdio
from app.backend_harness import HarnessBackend
from app.harness.mcp import _to_openai_schema


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["reader", "reviewer", "worker", "specialist", "implementer", "orchestrator"])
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
    assert "skill_get" in names
    meta = {"orchestra_tool_call", "orchestra_tool_describe"}
    eager_read = {"get_worker_logs", "task_get"}
    deferred_read = {"read_log_result_page", "get_worker_info", "skill_search", "task_list"}
    management = {"spawn_worker", "kill_worker", "merge_worker"}
    if role in {"reader", "reviewer"}:
        assert (eager_read | deferred_read) <= names and not (meta | management) & names
    else:
        assert (meta | eager_read) <= names and not deferred_read & names
        assert management & names == (management if role == "orchestrator" else set())
