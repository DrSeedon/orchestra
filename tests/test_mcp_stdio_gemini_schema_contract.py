"""Offline regression and mutation tests for the Gemini MCP preflight."""

import os
from pathlib import Path
import subprocess
import sys
from typing import Literal

import pytest

from app import gemini_schema as contract
from app.gemini_schema import validate_schema, validate_tools


def _tool(prop):
    return {"name": "example", "inputSchema": {"type": "object", "properties": {"field": prop}}}


@pytest.mark.parametrize("bad", [
    None, True, {}, {"type": "null"}, {"type": "date"}, {"type": ["string", "null"]},
    {"$ref": "#/$defs/value"}, {"type": "object", "$defs": {}},
    {"oneOf": [{"type": "integer"}, {"type": "string"}]},
    {"allOf": [{"type": "number"}]}, {"type": "string", "const": "x"},
    {"type": "number", "minimum": True}, {"type": "number", "minimum": float("inf")},
    {"type": "integer", "minimum": 3, "maximum": 2}, {"type": "string", "minLength": -1},
    {"type": "array"}, {"type": "array", "items": []}, {"type": "array", "items": {}},
    {"type": "string", "items": {"type": "string"}}, {"type": "object", "properties": []},
    {"type": "object", "properties": {"": {"type": "boolean"}}},
    {"type": "object", "properties": {"key": True}},
    {"type": "object", "additionalProperties": {"type": "string", "enum": [""]}},
    {"type": "object", "additionalProperties": 1}, {"type": "object"}, {"type": "object", "properties": {}},
    {"type": "number", "default": float("nan")},
    {"type": "boolean", "properties": {}}, {"type": "string", "default": None},
    {"type": "integer", "enum": [1, 2]}, {"type": "string", "enum": ["a"], "default": "b"},
    {"anyOf": []}, {"anyOf": {}}, {"anyOf": [{"type": "string"}, None]},
    {"anyOf": [{"type": "null"}, {"type": "null"}]},
    {"anyOf": [{"type": "number"}, {"type": "null"}], "type": "string"},
])
def test_reject_unsupported_or_malformed_nodes(bad):
    with pytest.raises(ValueError, match=r"example.inputSchema.properties.field"):
        validate_tools([_tool(bad)])


@pytest.mark.parametrize("entries", [None, "x", [], [""], ["x", " "], ["x", "x"], ["x", 1], [[]]])
@pytest.mark.parametrize("key", ["enum", "required"])
def test_string_lists(key, entries):
    node = {"type": "string"} if key == "enum" else {"type": "object", "properties": {"x": {"type": "integer"}}}
    with pytest.raises(ValueError, match=key):
        validate_schema({**node, key: entries})


def test_required_points_to_a_sibling_property():
    with pytest.raises(ValueError, match=r"required\[0\]"):
        validate_schema({"type": "object", "properties": {}, "required": ["missing"]})


@pytest.mark.parametrize("tools", [
    None, {}, [], {"tools": []}, [None], [{}], [{"name": "test"}],
    [{"name": "", "inputSchema": {"type": "object", "properties": {}}}],
    [{"name": "test", "inputSchema": {"type": "string"}}],
    [_tool({"type": "boolean"})] * 2,
])
def test_wire_contract(tools):
    with pytest.raises(ValueError):
        validate_tools(tools)


def test_nested_nullable_and_deep_enum_mutation():
    values = ["one", "two"]
    node = {"anyOf": [
        {"type": "null"},
        {"type": "array", "items": {"type": "object", "properties": {
            "choice": {"anyOf": [{"type": "number"}, {"type": "string", "enum": values}]},
        }, "required": ["choice"]}},
    ], "default": None}
    validate_tools({"tools": [_tool(node)]})
    values.append("")
    with pytest.raises(ValueError) as error:
        validate_schema(node, "arg")
    assert "arg.anyOf[1].items.properties.choice.anyOf[1].enum[2]" in str(error.value)


@pytest.fixture
def catalogs(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    from app import hub_image_mcp, mcp_stdio

    # Restore the CLI's process-local settings after exercising it in-process.
    for attr in ("SCOPE", "PARENT_NAME", "DISABLED_TOOLS", "ACCESS_MODE", "ROLE", "WORKER_NAME"):
        monkeypatch.setattr(mcp_stdio, attr, getattr(mcp_stdio, attr))
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    return mcp_stdio, hub_image_mcp


def test_pre_hotfix_effort_is_detected(tmp_path, monkeypatch):
    from mcp.server.fastmcp import FastMCP

    monkeypatch.chdir(tmp_path)
    old = FastMCP("regression")

    @old.tool()
    def spawn_worker(effort: Literal["", "max", "xhigh", "persistent"] = "") -> str:
        return effort

    schema = old._tool_manager.get_tool("spawn_worker").parameters
    with pytest.raises(ValueError, match=r"spawn_worker.inputSchema.properties.effort.enum\[0\]"):
        validate_tools([{"name": "spawn_worker", "inputSchema": schema}])


@pytest.mark.asyncio
async def test_real_role_views_and_deferred_schemas(catalogs, monkeypatch, tmp_path):
    server, _ = catalogs
    views = {}
    deferred = set()
    original_list = server.mcp.list_tools
    original_describe = server.mcp.orchestra_tool_describe

    async def observe():
        tools = await original_list()
        role = "root" if server._is_orchestra_orchestrator_caller() else server.ROLE
        views[role, server.ACCESS_MODE, os.environ["ORCHESTRA_MCP_COMPACT"]] = {t.name for t in tools}
        return tools

    async def describe(name):
        deferred.add(name)
        return await original_describe(name)

    monkeypatch.setattr(server.mcp, "list_tools", observe)
    monkeypatch.setattr(server.mcp, "orchestra_tool_describe", describe)
    monkeypatch.delenv("ORCHESTRA_SKILLCACHE_CONFIG", raising=False)
    await contract._check_catalogs()
    registered = {t.name for t in server.mcp._tool_manager.list_tools()}
    assert "capsule_run" not in views["root", "full", "0"]
    assert views["root", "full", "0"] | views["root", "full", "1"] == registered - {"capsule_run"}
    assert views["root", "full", "0"] - views["root", "full", "1"] <= deferred
    assert "restart_orchestra" in deferred
    assert "restart_orchestra" not in views["orchestrator", "full", "0"]
    for compact in ("0", "1"):
        for role in ("full-cycle", "orchestrator", "sub-orchestrator"):
            assert "spawn_worker" in views[role, "full", compact]
        for role in ("worker", "reader", "reviewer", "specialist", "implementer", "reducer"):
            assert "spawn_worker" not in views[role, "full", compact]
        assert views["worker", "read-only", compact] <= server.READ_ONLY_MCP_TOOLS
        assert views["reducer", "reducer", compact] == server.REDUCER_MCP_TOOLS

    views.clear()
    deferred.clear()
    monkeypatch.setenv("ORCHESTRA_SKILLCACHE_CONFIG", str(tmp_path / "skillcache.json"))
    await contract._check_catalogs()
    assert "capsule_run" in views["root", "full", "0"]
    assert views["root", "full", "0"] | views["root", "full", "1"] == registered
    assert views["root", "full", "0"] - views["root", "full", "1"] <= deferred


@pytest.mark.parametrize("source", ["compact", "restricted", "deferred", "registry", "image"])
def test_cli_rejects_each_source_without_dumping_inputs(catalogs, monkeypatch, capsys, source):
    server, images = catalogs
    bad = _tool({"type": "string", "enum": ["payload-marker", ""]})["inputSchema"]
    if source in ("compact", "restricted"):
        original = server.mcp.list_tools

        async def changed():
            tools = await original()
            if ((source == "compact" and server.ROLE == "full-cycle" and os.environ["ORCHESTRA_MCP_COMPACT"] == "1")
                    or (source == "restricted" and server.ACCESS_MODE == "read-only")):
                tools[0] = tools[0].model_copy(update={"inputSchema": bad})
            return tools

        monkeypatch.setattr(server.mcp, "list_tools", changed)
    elif source == "deferred":
        original = server.mcp.orchestra_tool_describe

        async def changed(name):
            result = await original(name)
            if name == "restart_orchestra":
                result["inputSchema"] = bad
            return result

        monkeypatch.setattr(server.mcp, "orchestra_tool_describe", changed)
    else:
        registry = images.mcp if source == "image" else server.mcp
        target = registry._tool_manager.list_tools()[0]
        monkeypatch.setattr(target, "parameters", bad)

        async def hidden():
            pytest.fail("The invalid raw registration must fail before rendering")

        monkeypatch.setattr(registry, "list_tools", hidden)
    assert contract.main() != 0
    captured = capsys.readouterr()
    assert not captured.out and "field.enum[1]" in captured.err
    assert "payload-marker" not in captured.err and len(captured.err) < 400


def test_cli_does_not_echo_sdk_errors(monkeypatch, capsys):
    async def fail():
        raise ValueError("payload-marker")

    monkeypatch.setattr(contract, "_check_catalogs", fail)
    assert contract.main() != 0
    captured = capsys.readouterr()
    assert not captured.out and "ValueError" in captured.err and "payload-marker" not in captured.err


def test_skipped_catalog_check_cannot_report_success(monkeypatch, capsys):
    async def skipped():
        pass

    monkeypatch.setattr(contract, "_check_catalogs", skipped)
    assert contract.main() != 0
    captured = capsys.readouterr()
    assert not captured.out and captured.err


def test_cli_rejects_early_success_during_registry_import(tmp_path):
    package = tmp_path / "app"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "gemini_schema.py").write_bytes(Path(contract.__file__).read_bytes())
    (package / "hub_image_mcp.py").write_text('print("payload-marker")\nraise SystemExit(0)\n')
    result = subprocess.run(
        [sys.executable, "-B", "-m", "app.gemini_schema"],
        cwd=tmp_path, env={}, capture_output=True, timeout=15,
    )
    assert result.returncode != 0 and not result.stdout
    assert b"SystemExit" in result.stderr and b"payload-marker" not in result.stderr


def test_clean_checkout_cli():
    result = subprocess.run(
        [sys.executable, "-B", "-m", "app.gemini_schema"],
        cwd=Path(__file__).resolve().parents[1], env={}, capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == b"ORCHESTRA_MCP_SCHEMA_OK_V1\n" and not result.stderr
