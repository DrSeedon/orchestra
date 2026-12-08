"""V-1353: turn-local telemetry and transactional editable context (offline)."""
import copy
import json
import re

import httpx
import pytest

from app.harness.prompts import build_system_prompt
from app.harness.sessions import EditableTranscript, SessionStore, validate_transcript


def user(text):
    return {"role": "user", "content": text}


def assistant(text):
    return {"role": "assistant", "content": text}


def tool_pair(call_id="c"):
    return [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": "read", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": call_id, "content": "result"},
    ]


def test_transcript_guidance_is_opt_in_and_session_scoped(tmp_path):
    a = SessionStore(str(tmp_path), "a")
    b = SessionStore(str(tmp_path), "b")
    assert a.transcript_dir != b.transcript_dir
    assert "transcript.json" not in build_system_prompt("rules")
    prompt = build_system_prompt("rules", self_edit_transcript=True, session_dir=a.transcript_dir)
    assert str(a.transcript_dir / "transcript.json") in prompt
    assert "next model call" in prompt


@pytest.mark.parametrize("bad", [
    {}, [], [{"role": "developer", "content": "bad"}],
    [{"role": "user", "content": 2}], tool_pair()[1:],
    tool_pair()[:1], [tool_pair()[0], user("interrupt"), tool_pair()[1]],
    tool_pair() + tool_pair()[1:],
    [{"role": "assistant", "content": None, "tool_calls": [{"id": "c"}]}],
    [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c"}]}],
    [user("hi"), {"role": "system", "content": "late"}],
])
def test_validator_rejects_orphans_and_malformed_messages(bad):
    with pytest.raises(ValueError):
        validate_transcript(bad)


def test_checkpoint_is_not_advanced_by_unaccepted_edit(tmp_path):
    t = EditableTranscript(tmp_path)
    history = [user("old"), assistant("verbose")]
    t.publish(history)
    assert not t.last_good.exists()
    t.accept(history)
    saved = t.last_good.read_bytes()
    history.extend(tool_pair())
    t.path.write_text(json.dumps([user("old"), assistant("short")]))
    edited, note = t.prepare(history)
    assert edited and not note
    assert history == [user("old"), assistant("short"), *tool_pair()]
    assert t.last_good.read_bytes() == saved
    t.reject(history)
    t.publish(history)
    assert history == [user("old"), assistant("verbose"), *tool_pair()]
    assert json.loads(t.path.read_text()) == history
    assert t.last_good.read_bytes() == saved


def test_invalid_json_rollback_retains_suffix_and_checkpoint(tmp_path):
    t = EditableTranscript(tmp_path)
    history = [user("task")]
    t.accept(history)
    saved = t.last_good.read_bytes()
    history.extend(tool_pair())
    t.path.write_text("{broken")
    edited, note = t.prepare(history)
    assert not edited and "reverted" in note
    assert history == [user("task"), *tool_pair()]
    assert json.loads(t.path.read_text()) == history
    assert t.last_good.read_bytes() == saved


class FakeMCP:
    def has_tool(self, name):
        return False

    def display_name(self, name):
        return name


class ScriptedLLM:
    def __init__(self, rounds):
        self.rounds = iter(rounds)
        self.requests = []

    async def stream(self, messages, tools, abort=None):
        from app.harness.llm import LLMEvent

        self.requests.append(copy.deepcopy(messages))
        validate_transcript(messages)
        action = next(self.rounds)
        if isinstance(action, Exception):
            raise action
        if isinstance(action, list):
            for i, args in enumerate(action):
                yield LLMEvent("tool_call_done", tool_id=f"call-{i}", tool_name="write",
                               arguments=json.dumps(args))
        else:
            yield LLMEvent("text_delta", text=action)
        yield LLMEvent("final", usage={"prompt_tokens": 100, "completion_tokens": 10, "cost": .0002})


async def run_loop(loop, prompt="continue"):
    return [event async for event in loop.run(prompt)]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_meter_is_request_local_and_after_all_tool_results(tmp_path, enabled):
    from app.harness.loop import AgentLoop

    llm = ScriptedLLM([
        [{"path": "a.txt", "content": "a"}, {"path": "b.txt", "content": "b"}],
        [{"path": "c.txt", "content": "c"}],
        "done",
    ])
    history = []
    loop = AgentLoop(llm, FakeMCP(), str(tmp_path), history, [], 100_000, status_line=enabled)
    await run_loop(loop)
    assert loop.ok
    assert not any("[harness] turn step=" in str(m) for m in history)
    assert not (tmp_path / "transcript.json").exists()
    assert len(llm.requests) == 3
    assert len(llm.requests[0]) == 1
    for step, request in enumerate(llm.requests[1:], 1):
        if enabled:
            meter = request[-1]["content"]
            assert request[-1]["role"] == "user"
            assert re.fullmatch(
                rf"\[harness\] turn step={step} context~\d+ tokens \(\d+\.\d%\) "
                rf"input={100 * step} output={10 * step} cost=\$0\.000{2 * step}00 elapsed=\d+\.\ds",
                meter,
            )
            assert request[-2]["role"] == "tool"
        else:
            assert request[-1]["role"] == "tool"


@pytest.mark.asyncio
@pytest.mark.parametrize("edit_kind", ["valid", "invalid_json", "orphan", "api_400", "invalid_request"])
async def test_midturn_edit_adoption_and_rollback(tmp_path, edit_kind):
    from app.harness.loop import AgentLoop

    session_dir = tmp_path / "session"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    history = [user("previous"), assistant("verbose old answer")]
    path = session_dir / "transcript.json"
    # This callback constructs a real write tool call from the published snapshot.
    class EditingLLM(ScriptedLLM):
        async def stream(self, messages, tools, abort=None):
            if not self.requests:
                edited = json.loads(path.read_text())
                edited[2]["content"] = "short"
                content = json.dumps(edited)
                if edit_kind == "invalid_json":
                    content = "{"
                elif edit_kind == "orphan":
                    content = json.dumps(edited + tool_pair()[1:])
                actions = [[{"path": str(path), "content": content},
                            {"path": "new.txt", "content": "separate tool"}]]
                if edit_kind == "api_400":
                    req = httpx.Request("POST", "https://example.invalid")
                    actions.append(httpx.HTTPStatusError("bad request", request=req, response=httpx.Response(400)))
                elif edit_kind == "invalid_request":
                    actions.append(RuntimeError("invalid_request_error"))
                actions.append("done")
                self.rounds = iter(actions)
            async for event in super().stream(messages, tools, abort):
                yield event

    llm = EditingLLM([])
    loop = AgentLoop(llm, FakeMCP(), str(workspace), history, [], 100_000,
                     self_edit_transcript=True, session_dir=session_dir)
    events = await run_loop(loop)
    assert loop.ok
    assert str(path) in llm.requests[0][0]["content"]
    assert (workspace / "new.txt").read_text() == "separate tool"
    assert len([m for m in history if m["role"] == "tool"]) == 2
    validate_transcript(history)
    assert json.loads(path.read_text()) == history
    assert loop.history_rewritten
    if edit_kind == "valid":
        assert history[2]["content"] == "short"
        assert not any(e.type == "warning" and "transcript edit reverted" in e.content for e in events)
    else:
        assert history[2]["content"] == "verbose old answer"
        assert any(e.type == "warning" and "transcript edit reverted" in e.content for e in events)
        assert any("transcript edit reverted" in str(m.get("content")) for m in llm.requests[-1])
    if edit_kind in ("api_400", "invalid_request"):
        assert llm.requests[1][2]["content"] == "short"
        assert len(llm.requests) == 3
    assert json.loads(loop.transcript.last_good.read_text()) == history[:-1]


@pytest.mark.asyncio
async def test_between_turns_edit_is_adopted_with_new_loop_and_refreshed_prompt(tmp_path):
    from app.harness.loop import AgentLoop

    history = [{"role": "system", "content": "old rules"}, user("first")]
    for turn in ("one", "two"):
        llm = ScriptedLLM(["done"])
        loop = AgentLoop(llm, FakeMCP(), str(tmp_path), history, [], 100_000,
                         self_edit_transcript=True, session_dir=tmp_path)
        await run_loop(loop, turn)
        assert loop.ok
        if turn == "one":
            file = tmp_path / "transcript.json"
            edited = json.loads(file.read_text())
            edited[1]["content"] = "short first"
            file.write_text(json.dumps(edited))
            history[0] = {"role": "system", "content": "new rules"}
    assert history[1] == user("short first")
    assert history[-2] == user("two")
    assert "new rules" in history[0]["content"]
    assert json.loads((tmp_path / "transcript.json").read_text()) == history


def test_system_edit_is_rejected_without_losing_refreshed_rules(tmp_path):
    t = EditableTranscript(tmp_path)
    history = [{"role": "system", "content": "rules"}, user("task")]
    t.accept(history)
    t.path.write_text(json.dumps([{"role": "system", "content": "changed"}, user("task")]))
    history[0] = {"role": "system", "content": "refreshed"}
    adopted, note = t.prepare(history)
    assert not adopted
    assert "system instructions cannot be edited" in note
    assert history[0]["content"] == "refreshed"
    assert json.loads(t.path.read_text()) == history


def test_stale_snapshot_rejected_instead_of_dropping_new_history(tmp_path):
    t = EditableTranscript(tmp_path)
    t.accept([user("old"), assistant("old answer")])
    t.path.write_text(json.dumps([user("edited")]))
    history = [user("different"), assistant("new answer")]
    adopted, note = t.prepare(history)
    assert not adopted
    assert "no longer matches" in note
    assert history == [user("different"), assistant("new answer")]


def test_deleted_transcript_rolls_back(tmp_path):
    t = EditableTranscript(tmp_path)
    history = [user("task")]
    t.accept(history)
    t.path.unlink()
    adopted, note = t.prepare(history)
    assert not adopted and "reverted" in note
    assert json.loads(t.path.read_text()) == history


@pytest.mark.asyncio
async def test_failed_retry_keeps_last_successful_checkpoint(tmp_path):
    from app.harness.loop import AgentLoop

    history = [user("prior"), assistant("verbose")]
    path = tmp_path / "transcript.json"

    class RejectingLLM(ScriptedLLM):
        async def stream(self, messages, tools, abort=None):
            if not self.requests:
                edited = json.loads(path.read_text())
                edited[2]["content"] = "short"
                req = httpx.Request("POST", "https://example.invalid")
                rejection = httpx.HTTPStatusError("bad request", request=req, response=httpx.Response(400))
                self.rounds = iter([
                    [{"path": str(path), "content": json.dumps(edited)}],
                    rejection, rejection,
                ])
            async for e in super().stream(messages, tools, abort):
                yield e

    llm = RejectingLLM([])
    loop = AgentLoop(llm, FakeMCP(), str(tmp_path), history, [], 100_000,
                     self_edit_transcript=True, session_dir=tmp_path)
    await run_loop(loop)
    assert not loop.ok
    assert len(llm.requests) == 3
    assert history[2]["content"] == "verbose"
    assert json.loads(loop.transcript.last_good.read_text()) == history[:4]
    assert json.loads(path.read_text()) == history
    validate_transcript(history)


@pytest.mark.asyncio
async def test_disabling_self_edit_on_same_session_removes_guidance(tmp_path):
    from app.harness.loop import AgentLoop

    history = [{"role": "system", "content": "rules"}]
    enabled = AgentLoop(ScriptedLLM(["done"]), FakeMCP(), str(tmp_path), history, [], 100_000,
                        self_edit_transcript=True, session_dir=tmp_path)
    await run_loop(enabled, "first")
    saved = enabled.transcript.path.read_bytes()
    llm = ScriptedLLM(["done"])
    disabled = AgentLoop(llm, FakeMCP(), str(tmp_path), history, [], 100_000,
                         self_edit_transcript=False, session_dir=tmp_path)
    await run_loop(disabled, "second")
    assert llm.requests[0][0] == {"role": "system", "content": "rules"}
    assert enabled.transcript.path.read_bytes() == saved
