"""Offline Gemini input-schema contract for the MCP catalogs.

Run with `python -B -m app.gemini_schema` in a fresh process. Only the CLI
imports the servers and changes their process-local role and access settings.
"""

import asyncio
import contextlib
import json
import math
import os
import re
import sys
import tempfile


class _SchemaError(ValueError):
    """Only these diagnostics are safe to print at the restart boundary."""


_METADATA = {"title", "description", "default"}
_KEYWORDS = {
    "object": {"properties", "required", "additionalProperties"},
    "array": {"items", "minItems", "maxItems"},
    "string": {"enum", "minLength", "maxLength"},
    "integer": {"minimum", "maximum"},
    "number": {"minimum", "maximum"},
    "boolean": set(),
    "null": set(),
}


def _label(name):
    return name if isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_.$-]{1,128}", name) else "?"


def _strings(values, path):
    if not isinstance(values, list) or not values:
        raise _SchemaError(f"{path}: expected a nonempty list")
    seen = set()
    for i, value in enumerate(values):
        if not isinstance(value, str) or not value.strip() or value in seen:
            raise _SchemaError(f"{path}[{i}]: expected a unique nonempty string")
        seen.add(value)


def _bounds(schema, path, low, high):
    for key in (low, high):
        if key not in schema:
            continue
        value = schema[key]
        if low == "minimum":
            if type(value) is not int and not (type(value) is float and math.isfinite(value)):
                raise _SchemaError(f"{path}.{key}: expected a finite number")
        elif type(value) is not int or value < 0:
            raise _SchemaError(f"{path}.{key}: expected a nonnegative integer")
    if low in schema and high in schema and schema[low] > schema[high]:
        raise _SchemaError(f"{path}.{low}: greater than {high}")


def _validate(schema, path, *, root=False, branch=False):
    if not isinstance(schema, dict):
        raise _SchemaError(f"{path}: expected a schema object")
    for key in ("title", "description"):
        if key in schema and not isinstance(schema[key], str):
            raise _SchemaError(f"{path}.{key}: expected a string")

    kind = schema.get("type")
    if "anyOf" in schema:
        allowed = {"anyOf"}
    elif isinstance(kind, str) and kind in _KEYWORDS and (branch or kind != "null"):
        allowed = {"type"} | _KEYWORDS[kind]
    else:
        raise _SchemaError(f"{path}.type: missing or unsupported type")
    for key in schema:
        if key not in allowed and key not in _METADATA:
            raise _SchemaError(f"{path}.{_label(key)}: unsupported keyword for this schema")

    if "anyOf" in schema:
        choices = schema["anyOf"]
        if not isinstance(choices, list) or len(choices) < 2:
            raise _SchemaError(f"{path}.anyOf: expected at least two alternatives")
        for i, choice in enumerate(choices):
            _validate(choice, f"{path}.anyOf[{i}]", branch=True)
        if all(choice.get("type") == "null" for choice in choices):
            raise _SchemaError(f"{path}.anyOf: missing a non-null alternative")
    elif kind == "object":
        # FastMCP uses additionalProperties=true for arbitrary argument maps.
        # Zero-argument tools have explicit empty properties instead.
        if type(schema.get("additionalProperties", True)) is not bool:
            raise _SchemaError(f"{path}.additionalProperties: expected a boolean")
        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            raise _SchemaError(f"{path}.properties: expected an object")
        if not properties and not (root and "properties" in schema) and not schema.get("additionalProperties"):
            raise _SchemaError(f"{path}.properties: missing object properties")
        for name, child in properties.items():
            if not isinstance(name, str) or not name.strip():
                raise _SchemaError(f"{path}.properties: expected a nonempty property name")
            _validate(child, f"{path}.properties.{_label(name)}")
        if "required" in schema:
            _strings(schema["required"], f"{path}.required")
            for i, name in enumerate(schema["required"]):
                if name not in properties:
                    raise _SchemaError(f"{path}.required[{i}]: unknown property")
    elif kind == "array":
        _validate(schema.get("items"), f"{path}.items")
        _bounds(schema, path, "minItems", "maxItems")
    elif kind == "string":
        if "enum" in schema:
            _strings(schema["enum"], f"{path}.enum")
        _bounds(schema, path, "minLength", "maxLength")
    elif kind in ("integer", "number"):
        _bounds(schema, path, "minimum", "maximum")

    if "default" in schema:
        from jsonschema import Draft202012Validator

        try:
            json.dumps(schema["default"], allow_nan=False)
        except (ValueError, TypeError):
            raise _SchemaError(f"{path}.default: expected a JSON value") from None
        if not Draft202012Validator(schema).is_valid(schema["default"]):
            raise _SchemaError(f"{path}.default: does not match schema")


def validate_schema(schema, path="$"):
    """Check a schema fragment without changing it. Raise ValueError with its field path."""
    try:
        _validate(schema, path, root=True)
    except RecursionError:
        raise _SchemaError(f"{path}: cyclic or excessively deep schema") from None


def validate_tools(tools):
    """Check the wire dictionaries in a tools/list result, including the object root."""
    if isinstance(tools, dict):
        tools = tools.get("tools")
    if not isinstance(tools, list) or not tools:
        raise _SchemaError("tools: expected a nonempty list")
    seen = set()
    for i, tool in enumerate(tools):
        name = tool.get("name") if isinstance(tool, dict) else None
        if not isinstance(name, str) or not name.strip() or name in seen:
            raise _SchemaError(f"tools[{i}].name: expected a unique nonempty name")
        seen.add(name)
        schema = tool.get("inputSchema")
        path = f"{_label(name)}.inputSchema"
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise _SchemaError(f"{path}: expected an object schema")
        validate_schema(schema, path)


async def _check_catalogs() -> bool:
    from app import hub_image_mcp, mcp_stdio as server
    from app.tool_scoping import NARROW_TOOL_ROLES, NON_SPAWNING_WORKER_ROLES, WORKFLOW_ROLES

    async def check(registry, profile):
        tools = await registry.list_tools()
        wire = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]
        try:
            validate_tools(wire)
        except _SchemaError as exc:
            raise _SchemaError(f"{profile} {exc}") from None
        return {tool["name"] for tool in wire}

    # Inspect unfiltered registrations too, even if a policy hides a tool in every view.
    for registry in (server.mcp, hub_image_mcp.mcp):
        validate_tools([
            {"name": t.name, "inputSchema": t.parameters}
            for t in registry._tool_manager.list_tools()
        ])
    await check(hub_image_mcp.mcp, "images")

    roles = WORKFLOW_ROLES | NON_SPAWNING_WORKER_ROLES | NARROW_TOOL_ROLES
    server.SCOPE = server.ORCHESTRA_SCOPE
    server.PARENT_NAME = ""
    server.DISABLED_TOOLS = []
    # list_tools applies the real access filter before role and compact selection.
    for access in ("full", "read-only", "reducer"):
        server.ACCESS_MODE = access
        for role in [*sorted(roles), "root"]:
            server.ROLE = "orchestrator" if role == "root" else role
            server.WORKER_NAME = server.ORCHESTRA_ORCHESTRATOR if role == "root" else role
            os.environ["ORCHESTRA_MCP_COMPACT"] = "0"
            full = await check(server.mcp, f"{role}/{access}/full")
            os.environ["ORCHESTRA_MCP_COMPACT"] = "1"
            compact = await check(server.mcp, f"{role}/{access}/compact")
            for name in sorted(full - compact):
                validate_tools([await server.mcp.orchestra_tool_describe(name)])
    return True


def main():
    try:
        # FastMCP settings look for a dotenv file in the current directory.
        with (
            tempfile.TemporaryDirectory() as workdir,
            contextlib.chdir(workdir),
            open(os.devnull, "w") as sink,
            contextlib.redirect_stderr(sink),
            contextlib.redirect_stdout(sink),
        ):
            if asyncio.run(_check_catalogs()) is not True:
                raise _SchemaError("catalog validation did not complete")
    except _SchemaError as exc:
        print(f"Gemini MCP schema: {str(exc)[:320]}", file=sys.stderr)
        return 1
    except ModuleNotFoundError as exc:
        print(f"Gemini MCP: missing {_label(exc.name)} in checkout or virtual environment", file=sys.stderr)
        return 1
    except (Exception, SystemExit) as exc:
        # SDK validation errors can contain the entire input.
        print(f"Gemini MCP catalog load failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    print("ORCHESTRA_MCP_SCHEMA_OK_V1")
    return 0


if __name__ == "__main__":
    sys.exit(main())
