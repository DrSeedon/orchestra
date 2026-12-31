"""Offline checks for examples in assembled prompts and MCP docstrings."""

import ast
import json
from pathlib import Path
import re

import pytest

from app import gemini_schema, mcp_stdio as m, pipeline
from tests.test_mcp_ergonomics_pr1 import root


def check_examples(text, source):
    for example in re.findall(r"`([a-zA-Z_]\w*\([^\x60]*?\))`", text):
        if "=" not in example:  # Includes references to internal functions.
            continue
        call = ast.parse(example, mode="eval").body
        tool = m.mcp._tool_manager.get_tool(call.func.id)
        assert tool is not None, (source, example)
        unknown = {kw.arg for kw in call.keywords} - tool.parameters["properties"].keys()
        assert not unknown, (source, example, unknown)
    assert not re.search(r"\bsend_message\s*\([^)]*\bMessage\s*=", text), source
    assert not re.search(r"\bsend_files?\s*\([^)]*\bdelivery_id\s*=", text), source
    for paragraph in text.split("\n\n"):
        prose = " ".join(paragraph.replace("`", "").lower().split())
        if re.search(r"""\beffort\s*=\s*['"]?high\b""", prose):
            assert "omit" in prose and "default" in prose, (source, paragraph)
            assert not re.search(r"\b(always|must|required|mandatory)\b", prose), (source, paragraph)
    if source in {"send_file", "send_files"}:
        assert "delivery_id" not in text, source


@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator", "worker", "full-cycle"])
def test_rendered_examples(role, monkeypatch):
    monkeypatch.delenv("ORCHESTRA_OVERLAY_DIR", raising=False)
    prompt = pipeline.build_system_prompt("default", role)
    assert "`send_message(" in prompt
    check_examples(prompt, role)


def test_stdio_docstrings():
    module = ast.parse(Path(m.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(module):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            check_examples(ast.get_docstring(node) or "", getattr(node, "name", "module"))


@pytest.mark.parametrize("example", [
    "`send_message(to=..., Message=...)`", "`send_files(paths=[...], delivery_id=...)`",
    "`task_complete(task_id=...)`", 'Always use `effort="high"` for spawn_worker.',
    "Use send_file(path=..., delivery_id=...).", "send_message(to=..., Message=...)",
])
def test_reject_stale_examples(example):
    with pytest.raises(AssertionError):
        check_examples(example, "mcp-example")


@pytest.mark.asyncio
async def test_compact_wire(root):
    wire = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in await m.mcp.list_tools()]
    gemini_schema.validate_tools(wire)
    size = len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode())
    assert size < 16_000, size
