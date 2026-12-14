"""Offline stream/card regressions, with negative mutation controls (V-1288)."""

import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from app import acp_tools, backend_antigravity as agy
from app.session_turns import TurnManager
from tests.test_antigravity_acp import end, stand, turn


ROOT = Path(__file__).resolve().parents[1]


def tool_call(name="read_file", args=None, *, tool_id="file-1", status="in_progress", **fields):
    return {"sessionUpdate": "tool_call", "toolCallId": tool_id, "name": name,
            "status": status, "rawInput": args, **fields}


def tool_update(tool_id="file-1", *, status="completed", **fields):
    return {"sessionUpdate": "tool_call_update", "toolCallId": tool_id, "status": status, **fields}


async def consume(stand, monkeypatch, rows, *, resume=None, secret=""):
    backend = stand.backend(resume=resume)
    if secret:
        backend._secrets = [secret]
    update = backend._update

    def replace_fake_tool_frames(frame, **kwargs):
        # Keep the mock peer's real stdio turn, replacing only the tool frames.
        if frame["sessionUpdate"] == "tool_call":
            for tool_frame in rows:
                update(tool_frame, **kwargs)
        elif frame["sessionUpdate"] != "tool_call_update":
            update(frame, **kwargs)

    monkeypatch.setattr(backend, "_update", replace_fake_tool_frames)
    return await turn(backend, "synthetic tool turn")


def tools(events):
    return [event for event in events if event.type in {"tool_use", "tool_result"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{}, {"Path": "/пример.py", "StartLine": 3}, None, []])
async def test_persistable_unicode_arguments_and_result_metadata(stand, monkeypatch, args):
    use, result = tools(await consume(stand, monkeypatch, [
        tool_call(args=args), tool_update(rawOutput="file body"),
    ]))
    expected = {} if args is None else args
    assert use.content == f"read_file: {json.dumps(expected, ensure_ascii=False)}"
    assert result.content == "file body"
    assert use.metadata["tool_use_id"] == result.metadata["tool_use_id"]
    for event in (use, result):
        assert event.metadata["native_tool_call_id"] == "file-1"
        assert event.metadata["tool_name"] == "read_file"
        assert event.metadata["raw_input"] == expected
        assert event.metadata["is_error"] is False
    assert result.metadata["tool_status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args,canonical,expected", [
    ("call_mcp_tool", {"ServerName": "orchestra", "ToolName": "send_message",
                       "Arguments": {"to": "parent", "message": "Полный отчёт"}},
     "mcp__orchestra__send_message", {"to": "parent", "message": "Полный отчёт"}),
    ("call_mcp_tool", {"ServerName": "orchestra_a1b2", "ToolName": "list_agents", "Arguments": {}},
     "mcp__orchestra__list_agents", {}),
    ("mcp_orchestra_notify_user", {"reason": "review"}, "mcp__orchestra__notify_user", {"reason": "review"}),
    ("call_mcp_tool", {"ServerName": "docs_extra", "ToolName": "read_resource", "Arguments": {"uri": "test"}},
     "mcp__docs_extra__read_resource", {"uri": "test"}),
    ("mcp_docs_extra_read_resource", {"uri": "test"}, "mcp_docs_extra_read_resource", {"uri": "test"}),
    ("mcp_unknown_read_resource", {}, "mcp_unknown_read_resource", {}),
    ("mcp__orchestra__list_agents", {}, "mcp__orchestra__list_agents", {}),
])
async def test_lazy_eager_mcp_identity_and_inputs(stand, monkeypatch, name, args, canonical, expected):
    use, result = tools(await consume(stand, monkeypatch, [
        tool_call(name, args), tool_update(rawOutput="Message sent"),
    ]))
    assert use.content == f"{canonical}: {json.dumps(expected, ensure_ascii=False)}"
    for event in (use, result):
        assert event.metadata["tool_name"] == canonical
        assert event.metadata["raw_input"] == expected
    if canonical == "mcp__orchestra__send_message":
        session = SimpleNamespace(parent_name="parent", parent_id="p-id", last_task_sender=None,
                                  _report_calls={}, _turn_gen=4, _did_report=False)
        manager = TurnManager(session)
        manager.track_parent_report(use, canonical)
        manager.track_parent_report(result, canonical)
        assert session._did_report is True


@pytest.mark.asyncio
@pytest.mark.parametrize("bad,retains_envelope", [
    ({"ServerName": "", "ToolName": "x", "Arguments": {}}, False),
    ({"ServerName": " ", "ToolName": "x", "Arguments": {}}, False),
    ({"ServerName": 1, "ToolName": "x", "Arguments": {}}, True),
    ({"ServerName": "orchestra", "ToolName": "", "Arguments": {}}, False),
    ({"ServerName": "orchestra", "ToolName": "x", "Arguments": []}, False),
    ({"ServerName": "orchestra", "ToolName": "x"}, True),
])
async def test_malformed_lazy_envelopes_remain_visible(stand, monkeypatch, bad, retains_envelope):
    use, result = tools(await consume(stand, monkeypatch, [
        tool_call("call_mcp_tool", bad, status="completed", rawOutput="raw"),
    ]))
    assert use.metadata["tool_name"] == result.metadata["tool_name"]
    assert acp_tools.canonical_orchestra_tool_name(use.metadata["tool_name"]) is None
    expected = bad if retains_envelope else bad["Arguments"]
    assert use.metadata["raw_input"] == result.metadata["raw_input"] == expected
    assert json.loads(use.content.partition(":")[2]) == expected
    assert result.content == "raw"


@pytest.mark.asyncio
async def test_repeated_updates_terminal_only_and_distinct_call_ids(stand, monkeypatch):
    first = tool_call(args={"Path": "a.py"})
    completed = tool_update(rawOutput="a")
    events = await consume(stand, monkeypatch, [
        first, first, completed, completed,
        tool_call(tool_id="file-2", status="completed", rawOutput="b"),
        tool_call(tool_id="file-3", status="failed", rawOutput={"message": "edit failed"}),
    ])
    emitted = tools(events)
    assert [event.type for event in emitted] == ["tool_use", "tool_result"] * 3
    assert len({event.metadata["tool_use_id"] for event in emitted}) == 3
    for use, result in zip(emitted[::2], emitted[1::2]):
        assert use.metadata["tool_use_id"] == result.metadata["tool_use_id"]
    assert emitted[1].metadata["raw_input"] == {"Path": "a.py"}
    assert emitted[-1].metadata["is_error"] is True
    assert "edit failed" in emitted[-1].content
    assert not any(event.type == "error" for event in events)
    terminal = end(events)
    assert terminal.metadata["ok"] is True
    assert terminal.metadata["stop_reason"] == "end_turn"
    assert "model_error" not in terminal.metadata


@pytest.mark.asyncio
@pytest.mark.parametrize("resume,expected_session_id", [(None, "mock-session-1"), ("resumed", "resumed")])
async def test_tool_id_is_fenced_to_native_session_and_turn(stand, monkeypatch, resume, expected_session_id):
    first = tools(await consume(stand, monkeypatch, [tool_call(status="completed")], resume=resume))
    assert first[0].metadata["tool_use_id"] == first[1].metadata["tool_use_id"]
    session_id, turn_id, native_id = first[0].metadata["tool_use_id"].removeprefix("acp:").split(":")
    assert session_id == expected_session_id and turn_id and native_id == "file-1"
    second = tools(await consume(stand, monkeypatch, [tool_call(status="completed")], resume=session_id))
    assert second[0].metadata["tool_use_id"] != first[0].metadata["tool_use_id"]


@pytest.mark.asyncio
async def test_unicode_redaction_applies_to_content_and_both_metadata(stand, monkeypatch):
    secret = "секрет-тест"
    use, result = tools(await consume(stand, monkeypatch, [
        tool_call(args={"Path": secret}), tool_update(rawOutput=secret),
    ], secret=secret))
    assert use.metadata["raw_input"] == result.metadata["raw_input"] == {"Path": "[redacted]"}
    assert secret not in json.dumps([vars(use), vars(result)], ensure_ascii=False)


def run_frontend(scenario="all", mutations=None):
    node = shutil.which("node")
    assert node, "Node is required for offline dashboard renderer checks"
    return subprocess.run(
        [node, str(ROOT / "tests/antigravity_tools_v1288_node.cjs"), scenario],
        input=json.dumps(mutations or {}), text=True, capture_output=True,
        cwd=ROOT, timeout=20,
    )


@pytest.mark.parametrize("scenario", ["aliases", "mcp", "bash", "read", "edit", "legacy", "universal_wave7"])
def test_frontend_production_renderers(scenario):
    result = run_frontend(scenario)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("module,attribute,before,after,probe", [
    (acp_tools, "ToolReducer", 'name+": "+body', "name", "serialization"),
    (agy, "AntigravityBackend", 'else meta["tool_use_id"]', 'else "lost-native-id"', "identity"),
    (acp_tools, "ToolReducer", "if self.emitted.get(tid)==digest:return []", "if False:return []", "deduplication"),
    (acp_tools, "ToolReducer", 'return "mcp__"+server+"__"+tool', 'return "call_mcp_tool"', "mcp"),
])
async def test_backend_mutation_controls(stand, monkeypatch, module, attribute, before, after, probe):
    rows = [
        tool_call("call_mcp_tool", {"ServerName": "orchestra", "ToolName": "list_agents", "Arguments": {}}),
        tool_update(rawOutput="ok"), tool_update(rawOutput="ok"),
    ]

    def contract(events):
        use = events[0]
        if probe == "serialization":
            assert use.content == "mcp__orchestra__list_agents: {}"
        elif probe == "identity":
            assert use.metadata["tool_use_id"].endswith(":file-1")
        elif probe == "deduplication":
            assert len(events) == 2
        else:
            assert use.metadata["tool_name"] == "mcp__orchestra__list_agents"

    contract(tools(await consume(stand, monkeypatch, rows)))
    source = Path(module.__file__).read_text()
    assert before in source
    namespace = vars(module).copy()
    exec(compile(source.replace(before, after, 1), module.__file__, "exec"), namespace)
    monkeypatch.setattr(module, attribute, namespace[attribute])
    events = tools(await consume(stand, monkeypatch, rows))
    with pytest.raises(AssertionError):
        contract(events)


@pytest.mark.parametrize("scenario,filename,before,after", [
    ("aliases", "tool-renderers.js", "'run_command': 'Bash'", "'run_command': 'Other'"),
    ("mcp", "tool-renderers.js", "name === 'call_mcp_tool'", "name === 'disabled_call_mcp_tool'"),
    ("bash", "chat.js", "exitCode: match ? Number(match[1]) : null", "exitCode: null"),
    ("read", "chat.js", "if (readResult.stat)", "if (false)"),
    ("edit", "chat.js", "const isToolError = Boolean(toolErrorMatch) || payload?.tool_is_error === true || payload?.tool_is_error === 1;",
     "const isToolError = Boolean(toolErrorMatch);"),
    ("aliases", "live-activity.js", "input = call.input;", "input = {};"),
])
def test_frontend_mutation_controls(scenario, filename, before, after):
    result = run_frontend(scenario, {filename: [before, after]})
    assert result.returncode != 0, f"mutation survived: {filename}: {before}"
    assert "AssertionError" in result.stderr, result.stdout + result.stderr
