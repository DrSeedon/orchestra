"""AgentLoop — the OpenAI tool-loop that drives one turn to completion.

run(user_msg) yields AgentEvents (text / tool_use / tool_result / file_change) for a
whole turn and RETURNS normally when the turn is done (model stops requesting tools, or
a ceiling/abort/error is hit). It does NOT emit turn_end — the backend wraps run() and
emits exactly one terminal turn_end (plan B2), reading the loop's final state:

    loop.stop_reason   — "end_turn" | "tool_calls"(unreachable as terminal) | "max_turns"
                         | "aborted" | "context_limit" | "error"
    loop.ok            — False on error/limit paths
    loop.last_usage    — {prompt_tokens, completion_tokens, cost} from the last LLM call
    loop.error_detail  — human string when ok is False

Invariants:
- A round's assistant message is appended to history BEFORE dispatching its tools, and
  every tool_call gets a matching tool result message (same tool_call_id) — never leave a
  tool_call dangling (breaks the next request).
- content + tool_calls in one message: keep both, but tool_calls win — we keep looping.
- Invalid tool-argument JSON → tool error result, loop continues (never crash, plan B4).
- Context guard before each request: estimate tokens, truncate the middle, and if still
  over → terminal context_limit (plan B6).
"""

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import AsyncIterator, Callable

import httpx

from app.events import AgentEvent
from app.harness_guards import LoopDetector, fingerprint
from app.runaway_guard import WrapUpAtLimits
from app.runtime_history import PrefixCacheTracker
from app.tool_output_compactor import TOOL_RESULTS, tool_result_preview
from app.harness import tools as builtin
from app.harness.llm import OpenRouterClient, _IMAGE_TAG
from app.harness.mcp import MCPClient
from app.harness.prompts import transcript_edit_guidance
from app.harness.sessions import EditableTranscript, validate_transcript

logger = logging.getLogger(__name__)

# V-636: GigaChat re-sent one task_create 23 times in a turn and every call made a new task.
# An identical repeat of a creating call within one turn reuses the first result instead.
ONCE_PER_TURN_TOOLS = frozenset({"task_create", "spawn_worker", "send_message", "bg_create"})
# V-636: GigaChat sent send_message to itself 32 times with a new text each time; every call
# was refused, so the verbatim-repeat guard never fired and the turn was lost. An Orchestra
# tool refused this many times in one turn is withdrawn for the rest of that turn.
MCP_ERRORS_OFF = 2
MAX_TOOL_ROUNDS = 100         # ceiling on tool-call rounds in a single turn (#367):
                              # 2× the highest observed demand (>50, censored) on the OLD
                              # lying tools; measured defect-fixes cut rounds up to 4×;
                              # worst case = 10% of the daily OpenRouter budget per turn.
REVIEW_MAX_ROUNDS = 15        # tighter ceiling for a reviewer sub-loop (#126)
CONTEXT_GUARD_RATIO = 0.85    # compact when estimated tokens exceed this × max_context
CARRIED_OVER_PREFIX = "[carried over from the previous turn — not the latest instruction] "
BYTES_PER_TOKEN = 3.5         # conservative across ASCII/Cyrillic; no tokenizer dependency


def _wire_size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _with_note(result: str, note: str) -> str:
    if note and tool_result_preview(result) != result:
        envelope = json.loads(result)
        envelope["preview"] += note
        return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    return result + note


def _short_result(text: str, owner: str, budget: int) -> str | None:
    """Shrink a result to fit its JSON byte share. Reuse an existing archive verbatim."""
    preview = tool_result_preview(text)
    if preview == text:
        archived = TOOL_RESULTS.present(text, owner=owner, budget=32, hard_limit=True)
        if tool_result_preview(archived) == archived:
            return None
    else:
        archived = text
    envelope = json.loads(archived)
    result_id = envelope["result_id"]
    reader = ("read_log_result_page" if str(envelope.get("read_with")).startswith("read_log_result_page")
              else "read_tool_result_page")
    # Preserve the status even when almost no preview fits.
    match = re.match(r"exit_code=-?\d+|\[[^\]\n]{1,60}\]", preview)
    status = match.group() if match else "[ok]"
    body = preview[match.end():].lstrip() if match else preview

    def render(length: int) -> str:
        return json.dumps({"preview": (status + " " + body[:length]).rstrip(),
                           "result_id": result_id, "complete": False,
                           "read_with": reader},
                          ensure_ascii=False, separators=(",", ":"))

    if _wire_size(render(0)) > budget:
        stub = f"{status} result_id={result_id} {reader}"
        return stub if _wire_size(stub) <= budget else None
    low, high = 0, min(len(body), budget)
    while low < high:
        mid = (low + high + 1) // 2
        if _wire_size(render(mid)) <= budget:
            low = mid
        else:
            high = mid - 1
    return render(low)


def _is_context_overflow(error: Exception) -> bool:
    """Only an explicit HTTP 400 context overflow permits history recovery."""
    if not isinstance(error, httpx.HTTPStatusError) or error.response.status_code != 400:
        return False
    # The client truncates str(error) to 500 chars; provider metadata may be later.
    detail = error.response.text.lower()
    if re.search(r"context[_ -]length[_ -]exceeded", detail):
        return True
    context = r"(?:context[ _-](?:length|window)|maximum context)"
    return bool(re.search(
        rf"{context}.{{0,100}}(?:exceed|too (?:long|large))|"
        rf"exceed.{{0,100}}{context}|"
        r"maximum context(?: length)?.{0,200}requested",
        detail,
    ))


def _is_invalid_request(error: Exception) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in (400, 422)
    code = getattr(error, "code", None)
    return (str(code).lower() in {"400", "422", "invalid_request", "invalid_request_error"}
            or bool(re.search(r"invalid[_ ]request|request failed \((?:400|422)\)", str(error), re.I)))


_TEMPLATE_EXTS = (".md", ".txt", ".html", ".json", ".csv", ".yaml", ".yml")


def _has_shell_template(args: dict) -> bool:
    """V-637: a worker "did an audit" by writing $(uname -r) into a report and reported success."""
    path = str(args.get("path", "")).lower()
    return path.endswith(_TEMPLATE_EXTS) and re.search(r"\$\([a-z]", str(args.get("content", "")))


class _NoopMCP:
    """MCP stand-in for the read-only reviewer sub-loop — no tools reachable (#126). Ensures the
    reviewer physically cannot call mutating MCP tools (spawn_worker, etc.), beyond the read-only
    schema + dispatch guard (defense in depth)."""
    def has_tool(self, name: str) -> bool:
        return False

    def display_name(self, name: str) -> str:
        return name

    def is_tool_untrusted(self, name: str) -> bool:
        return False

    def is_tool_read_only(self, name: str) -> bool:
        return False

    async def call(self, name: str, args: dict) -> str:
        return "[review] MCP tools are not available to the reviewer"


class ReviewCtx:
    """Immutable holder of what the reviewer sub-loop needs (NO mcp — it uses _NoopMCP)."""
    __slots__ = ("llm", "cwd", "max_context")

    def __init__(self, llm, cwd: str, max_context: int):
        self.llm = llm
        self.cwd = cwd
        self.max_context = max_context


class AgentLoop:
    def __init__(self, llm: OpenRouterClient, mcp: MCPClient, cwd: str,
                 history: list[dict], tool_schemas: list[dict], max_context: int,
                 abort: Callable[[], bool] | None = None, effort: str | None = None,
                 todo_store=None, allow_review: bool = False, review_ctx=None,
                 readonly_mode: bool = False, max_rounds: int = MAX_TOOL_ROUNDS,
                 drain_injected: Callable[[], list[str]] | None = None,
                 carried_over: list[str] | None = None,
                 prefix_tracker: PrefixCacheTracker | None = None,
                 wrap_up: WrapUpAtLimits | None = None,
                 take_guard_hint: Callable[[], str] | None = None,
                 status_line: bool = True, self_edit_transcript: bool = False,
                 session_dir: str | Path | None = None, session_id: str | None = None):
        if self_edit_transcript and session_dir is None:
            raise ValueError("self_edit_transcript requires session_dir")
        self.status_line = status_line
        self.self_edit_transcript = self_edit_transcript and not readonly_mode
        self.transcript = EditableTranscript(session_dir) if self.self_edit_transcript else None
        self._transcript_guidance = transcript_edit_guidance(session_dir) if session_dir is not None else None
        self.history_rewritten = False
        self._completed_steps = 0
        self._meter_usage_start = 0
        self._turn_started = 0.0
        self._meter_reserve = 0
        self.llm = llm
        self.mcp = mcp
        self.cwd = cwd
        self.session_id = session_id or (str(Path(session_dir).resolve()) if session_dir else None)
        self.result_owner = (f"harness:{self.session_id}" if self.session_id
                             else str(Path(cwd).resolve()))
        self.history = history            # full OpenAI-format message list (shared, mutated)
        self.tool_schemas = tool_schemas
        self.prefix_tracker = prefix_tracker or PrefixCacheTracker()
        self.prefix_cache_changes: set[str] = set()
        self.wrap_up = wrap_up or WrapUpAtLimits()
        self._take_guard_hint = take_guard_hint or (lambda: "")
        self._unrun_code: list[str] = []
        self._unrun_nudged = False
        self._created: dict[tuple[str, str], str] = {}
        self._mcp_errors: dict[str, int] = {}
        self._withdrawn: set[str] = set()
        self.max_context = max_context
        self._abort = abort or (lambda: False)
        self.effort = effort              # OpenRouter reasoning effort for this turn (or None)
        self.todo_store = todo_store      # per-session TodoStore, or None (todo_write not offered)
        # sub-agent reviewer (#126)
        self.allow_review = allow_review  # parent loop → True; reviewer sub-loop → False (depth-1)
        self.review_ctx = review_ctx      # ReviewCtx(llm, cwd, max_context) for the sub-loop, or None
        self.readonly_mode = readonly_mode  # reviewer sub-loop: dispatch rejects non-READONLY tools
        self.max_rounds = max_rounds      # round ceiling (reviewer gets a tighter one)
        # Mid-turn steering: returns messages that arrived while this turn was running.
        # Drained at the TOP of a round, never between an assistant tool_calls message
        # and its tool results — a gap there makes the next request malformed.
        self._drain_injected = drain_injected or (lambda: [])
        # Steering the PREVIOUS turn never drained. It was written BEFORE this turn's user
        # message, so it goes into history first and labelled: the last position is the
        # recency slot and belongs to the newest instruction, not to a stale one.
        self.carried_over = list(carried_over or [])
        # terminal state read by the backend after run() exhausts
        self.stop_reason = "end_turn"
        self.ok = True
        self.last_usage: dict = {}          # usage of the LAST round (for context_pct)
        # round_usages = the usage dict of EVERY round (a tool turn has many
        # /chat/completions calls). The backend accumulates each round independently so a
        # round with native cost and a round with only tokens are each handled correctly.
        self.round_usages: list[dict] = []
        self.error_detail = ""
        self.truncated_history = False     # set by _fit_context; surfaced as a warning event
        self.truncated_dropped = 0
        self._round_hint: dict | None = None
        self.new_messages: list[dict] = []  # messages produced this turn (for persistence)
        self._turn_start: dict | None = None

    async def run(self, user_msg: str) -> AsyncIterator[AgentEvent]:
        context_retried = False
        self._completed_steps = 0
        self._meter_usage_start = len(self.round_usages)
        self._turn_started = time.monotonic()
        if self.transcript:
            guidance = self._transcript_guidance
            if self.history and self.history[0].get("role") == "system":
                if guidance not in self.history[0]["content"]:
                    self.history[0] = {**self.history[0], "content":
                                       self.history[0]["content"] + "\n\n" + guidance}
                    self.history_rewritten = True
            else:
                self.history.insert(0, {"role": "system", "content": guidance})
                self.history_rewritten = True
        elif self._transcript_guidance and self.history and self.history[0].get("role") == "system":
            # An A/B toggle on a reused session must not keep advertising a disabled file.
            content = self.history[0]["content"]
            if content == self._transcript_guidance:
                del self.history[0]
                self.history_rewritten = True
            elif content.endswith("\n\n" + self._transcript_guidance):
                self.history[0] = {**self.history[0], "content":
                                   content.removesuffix("\n\n" + self._transcript_guidance)}
                self.history_rewritten = True
        detector = LoopDetector()
        start = len(self.history)
        for stale in self.carried_over:
            entry = {"role": "user", "content": CARRIED_OVER_PREFIX + stale}
            self.history.append(entry)
            self.new_messages.append(entry)
            yield AgentEvent("status", "steering carried over from the previous turn")

        user_entry = {"role": "user", "content": user_msg}
        self.history.append(user_entry)
        self.new_messages.append(user_entry)
        self._turn_start = self.history[start]

        try:
            for round_no in range(self.max_rounds):
                self._round_hint = None
                remaining = self.max_rounds - round_no
                if self._abort():
                    self._terminal("aborted", ok=False, detail="aborted by interrupt")
                    return

                external_hint = self._take_guard_hint()
                if external_hint:
                    self._round_hint = {"role": "user", "content": external_hint}
                elif self.wrap_up.check((round_no, self.max_rounds)):
                    msg = f"[round guard] {remaining} rounds remain. {self.wrap_up.reminder()}"
                    self._round_hint = {"role": "user", "content": msg}
                    logger.warning("turn_wrap_up_warned rounds_remaining=%s", remaining)
                    yield AgentEvent("warning", msg, metadata={
                        "guard_event": "turn_wrap_up_warned", "rounds_remaining": remaining,
                    })

                for _ in self._absorb_injected():
                    yield AgentEvent("status", "message steered into active turn")

                changes = getattr(self.mcp, "capability_changes", lambda: "")()
                if changes:
                    self._append_harness_note(changes)

                if self.transcript:
                    edited, note = self.transcript.prepare(self.history)
                    self.history_rewritten |= edited or bool(note)
                    if note:
                        self._append_harness_note(note)
                        yield AgentEvent("warning", note)

                self._meter_reserve = self._estimate_messages(
                    [{"role": "user", "content": self._status_meter()}]
                ) + 1 if self.status_line and self._completed_steps else 0
                if not self._fit_context():
                    if self.transcript and self.transcript.rollback is not None:
                        self.transcript.reject(self.history)
                        note = "[harness] transcript edit reverted: context limit"
                        self._append_harness_note(note)
                        self.transcript.publish(self.history)
                        yield AgentEvent("warning", note)
                        fitted = self._fit_context()
                    else:
                        fitted = False
                    if not fitted:
                        self._terminal("context_limit", ok=False,
                                       detail="history exceeds context window even after truncation")
                        return
                if self.truncated_history:
                    self.truncated_history = False
                    msg = (f"[context guard] history truncated: {self.truncated_dropped} middle "
                           f"messages dropped to fit the window")
                    logger.warning(msg)
                    yield AgentEvent("warning", msg)
                    # Include the notice for the model only when it also fits.
                    if (self._estimate_tokens() + self._meter_reserve
                            + self._estimate_messages([{"role": "user", "content": msg}]) + 1
                            <= int(self.max_context * CONTEXT_GUARD_RATIO)):
                        self._append_harness_note(msg)

                if self.transcript and self.transcript.rollback is None:
                    self.transcript.publish(self.history)
                # Each recovery has its own one-shot budget; an edited transcript can
                # be rejected before the ordinary provider overflow retry is needed.
                for attempt in range(3 if self.transcript else 2):
                    if attempt and self._abort():
                        self._terminal("aborted", ok=False, detail="aborted by interrupt")
                        return
                    assistant_msg = {"role": "assistant", "content": None}
                    streamed = False
                    self._llm_completed = False
                    try:
                        async for ev in self._one_round(assistant_msg):
                            streamed |= ev.type in ("stream", "text")
                            yield ev
                        if self.transcript:
                            if self._llm_completed:
                                self.transcript.accept(self.history)
                            elif self.transcript.rollback is not None:
                                self.transcript.reject(self.history)
                                self.transcript.publish(self.history)
                        self._completed_steps += 1
                        break
                    except Exception as e:
                        if self.transcript and self.transcript.rollback is not None:
                            self.transcript.reject(self.history)
                            reason = ("provider rejected edited transcript" if _is_invalid_request(e)
                                      else "edited transcript was not accepted")
                            note = f"[harness] transcript edit reverted: {reason}"
                            self._append_harness_note(note)
                            self.transcript.publish(self.history)
                            yield AgentEvent("warning", note)
                            if _is_invalid_request(e) and not streamed and self._fit_context():
                                continue
                        overflow = _is_context_overflow(e)
                        if overflow and not context_retried and not streamed:
                            context_retried = True
                            # Halve the actual estimate, even when below the proactive guard.
                            # Anchors remain inviolable; remove complete assistant/tool units.
                            anchors = [m for m in self.history
                                       if m.get("role") in ("system", "user")]
                            anchor_tokens = self._estimate_messages(anchors)
                            if self._round_hint:
                                anchor_tokens += self._estimate_messages([self._round_hint])
                            anchor_tokens += self._meter_reserve
                            budget = max(anchor_tokens, self._estimate_tokens() // 2)
                            before = self._estimate_tokens()
                            fitted = self._fit_context(token_budget=budget)
                            if fitted and self._estimate_tokens() < before:
                                self.truncated_history = False
                                msg = ("[context guard] provider context overflow: history "
                                       "compacted; retrying once")
                                logger.warning(msg)
                                yield AgentEvent("warning", msg)
                                continue
                            detail = "provider context overflow: no history can be safely reduced"
                        elif overflow:
                            detail = "provider context overflow after one compaction retry"
                        else:
                            detail = str(e) or type(e).__name__
                        logger.error(f"harness loop round failed: {detail}")
                        yield AgentEvent("error", f"llm round failed: {detail}")
                        self._terminal("context_limit" if overflow else "error", ok=False,
                                       detail=f"llm_error: {detail}")
                        return

                self.history.append(assistant_msg)
                self.new_messages.append(assistant_msg)

                tool_calls = assistant_msg.get("tool_calls") or []
                if not tool_calls:
                    # Steering that landed while this round was streaming has no later drain
                    # point — ending here would strand it. Answer it in this turn instead.
                    absorbed = self._absorb_injected()
                    for _ in absorbed:
                        yield AgentEvent("status", "message steered into active turn")
                    if absorbed:
                        continue
                    # V-637: a GigaChat worker wrote tests calling functions that do not exist,
                    # never ran them and reported "all tests pass"; the orchestrator then
                    # rewrote the user's script to fit them. One reminder per turn.
                    if self._unrun_code and not self._unrun_nudged:
                        self._unrun_nudged = True
                        entry = {"role": "user", "content": (
                            "[harness] You wrote " + ", ".join(self._unrun_code) + " in this turn "
                            "but never ran it. Run it (or its tests) with bash now and report the "
                            "real output; if it fails, fix it first.")}
                        self.history.append(entry)
                        self.new_messages.append(entry)
                        continue
                    # No tools requested → turn is done. Normalize the OpenAI "stop"/""
                    # finish to "end_turn" (parity with other backends); pass through other
                    # explicit reasons (e.g. "length", "content_filter").
                    fr = self.stop_reason
                    stop = "end_turn" if fr in ("stop", "tool_calls", "") else fr
                    self._terminal(stop, ok=True)
                    return

                # Abort that arrives AFTER tool_calls are known: do NOT execute the tools
                # (could be destructive). Append synthetic aborted tool results so the
                # assistant tool_calls message is never left dangling (else the next request
                # is rejected), then end the turn.
                if self._abort():
                    for tc in tool_calls:
                        self._append_tool_result(tc.get("id", ""), "[aborted by interrupt]")
                    _sanitize_tool_args(tool_calls)
                    self._terminal("aborted", ok=False, detail="aborted before tool dispatch")
                    return

                # Dispatch tools sequentially, preserving tool_call ids.
                for index, tc in enumerate(tool_calls):
                    output = None
                    async for ev in self._dispatch_tool(tc):
                        if ev.type == "tool_result" and ev.metadata.get("tool_use_id") == tc.get("id", ""):
                            output = fingerprint((ev.content, bool(ev.metadata.get("is_error"))))
                        yield ev
                    fn = tc.get("function") or {}
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        args = json.loads(raw_args)
                    except (TypeError, ValueError):
                        args = raw_args
                    observation = detector.observe(fn.get("name", ""), fingerprint(args), output)
                    if observation.warn:
                        msg = observation.reminder(same_result=output is not None)
                        entry = self.new_messages[-1]
                        entry["content"] = _with_note(entry["content"], "\n[harness] " + msg)
                        logger.warning("loop_detected tool=%s streak=%s", fn.get("name"), observation.streak)
                        yield AgentEvent("warning", msg, metadata={
                            "guard_event": "loop_detected", "tool_name": fn.get("name"),
                            "streak": observation.streak,
                        })
                    if observation.stop:
                        for skipped in tool_calls[index + 1:]:
                            self._append_tool_result(skipped.get("id", ""), "[loop_limit] skipped")
                        _sanitize_tool_args(tool_calls)
                        self._terminal("loop_limit", ok=False,
                                       detail=f"{observation.streak} identical calls to {fn.get('name')}")
                        return
                # Дальше этот же assistant-месседж уезжает в КАЖДЫЙ следующий запрос.
                # Строгий провайдер (Cohere) отвергает весь запрос, если аргументы хоть
                # одного вызова — не объект JSON: «invalid tool call provided in
                # messages[42].tool_calls[0]». Один кривой вызов модели убивал остаток
                # сессии. Дефект уже отработан выше и лежит в tool_result, поэтому в
                # истории аргументы обезвреживаем.
                _sanitize_tool_args(tool_calls)

            # ran out of rounds
            self._terminal("max_turns", ok=False,
                           detail=f"exceeded {self.max_rounds} tool rounds")
        finally:
            self._round_hint = None
            self._meter_reserve = 0
            if self.transcript:
                if self.transcript.rollback is not None:
                    self.transcript.reject(self.history)
                    self.transcript.publish(self.history)
                # Never publish a partial tool-call group on cancellation.
                try:
                    validate_transcript(self.history)
                except ValueError:
                    logger.warning("harness transcript not published: incomplete history")
                else:
                    # If the last tool edited the file but a round limit/abort
                    # prevented a next call, leave that edit pending for next turn.
                    if not self.transcript.has_edit():
                        self.transcript.publish(self.history)

    def _append_harness_note(self, note: str) -> None:
        entry = {"role": "user", "content": note}
        self.history.append(entry)
        self.new_messages.append(entry)

    def _status_meter(self) -> str:
        tokens = self._estimate_tokens()
        usages = self.round_usages[self._meter_usage_start:]
        input_tokens = sum(int(u.get("prompt_tokens") or 0) for u in usages)
        output_tokens = sum(int(u.get("completion_tokens") or 0) for u in usages)
        cost = sum(float(u.get("cost") or 0) for u in usages)
        elapsed = time.monotonic() - self._turn_started
        return (f"[harness] turn step={self._completed_steps} context~{tokens} tokens "
                f"({100 * tokens / max(1, self.max_context):.1f}%) "
                f"input={input_tokens} output={output_tokens} cost=${cost:.6f} elapsed={elapsed:.1f}s")

    def _absorb_injected(self) -> list[str]:
        """Move steering that arrived mid-turn into history; returns what was absorbed."""
        taken = self._drain_injected()
        for injected in taken:
            entry = {"role": "user", "content": injected}
            self.history.append(entry)
            self.new_messages.append(entry)
        return taken

    async def _one_round(self, assistant_msg: dict) -> AsyncIterator[AgentEvent]:
        """Stream one LLM completion. Yields text AgentEvents LIVE (so the session sees
        tokens as they arrive, not buffered to round-end) and fills `assistant_msg`
        in place with content + tool_calls. Accumulates this round's usage into the
        turn totals (every round counts toward the cumulative cost contract)."""
        text_parts: list[str] = []
        tool_calls: list[dict] = []
        reasoning_details: list = []
        finish_reason = "stop"

        # Wind-down hints belong to this request, not persisted conversation history.
        messages = self.history + ([self._round_hint] if self._round_hint else [])
        if self.status_line and self._completed_steps:
            meter = self._status_meter()
            # Request-local only: don't anchor stale telemetry in history or alter
            # tool results (image references and exact tool-result protocols).
            if (messages and messages[-1]["role"] == "user"
                    and isinstance(messages[-1]["content"], str)
                    and not _IMAGE_TAG.search(messages[-1]["content"])):
                messages[-1] = {**messages[-1], "content": messages[-1]["content"] + "\n" + meter}
            else:
                messages.append({"role": "user", "content": meter})
        # Pass effort only when set — keeps the call signature-compatible with stream() stubs
        # that don't accept the kwarg (real backwards compatibility, not just body-identical).
        tools = [
            schema for schema in self.tool_schemas
            if schema.get("function", {}).get("name") not in self._withdrawn
        ]
        self.prefix_cache_changes.update(self.prefix_tracker.observe(
            system_prompt='\n'.join(str(message.get('content') or '') for message in self.history
                                    if message.get('role') in {'system', 'developer'}),
            tool_schemas=tools,
            history=[message for message in self.history if message.get('role') not in {'system', 'developer'}],
        ))
        options = {}
        if self.effort is not None:
            options["effort"] = self.effort
        if isinstance(self.llm, OpenRouterClient) and "image" in self.llm.input_modalities:
            # Compaction keeps user anchors but shifts their indices. Recompute on
            # every retry. If transcript editing replaced the anchor, stay strict.
            options["replay_count"] = next(
                (i for i, msg in enumerate(self.history) if msg is self._turn_start), 0)
        gen = self.llm.stream(messages, tools, abort=self._abort, **options)
        async for ev in gen:
            if ev.kind == "text_delta":
                text_parts.append(ev.text)
                if ev.text:
                    yield AgentEvent("stream", ev.text)
            elif ev.kind == "tool_call_done":
                tool_calls.append({
                    "id": ev.tool_id,
                    "type": "function",
                    "function": {"name": ev.tool_name, "arguments": ev.arguments or "{}"},
                })
            elif ev.kind == "final":
                self._llm_completed = True
                finish_reason = ev.finish_reason or "stop"
                reasoning_details = ev.reasoning_details or []
                self.last_usage = ev.usage or {}
                self.round_usages.append(self.last_usage)

        content = "".join(text_parts)
        if content:
            yield AgentEvent("text", content)
        assistant_msg["content"] = content or None
        if tool_calls:
            assistant_msg["tool_calls"] = tool_calls
            finish_reason = "tool_calls"   # tool_calls win over any other finish reason
        # Replay reasoning blocks UNMODIFIED on the next request (they go into history via
        # assistant_msg) — required for reasoning models across tool rounds. Only reasoning_details
        # (structured, verbatim), never the plaintext `reasoning` too — sending both corrupts the
        # signature (OpenRouter reasoning-tokens docs).
        if reasoning_details:
            assistant_msg["reasoning_details"] = reasoning_details
        self.stop_reason = finish_reason

    async def _dispatch_tool(self, tc: dict) -> AsyncIterator[AgentEvent]:
        fn = tc.get("function") or {}
        name = fn.get("name", "")
        raw_args = fn.get("arguments", "") or "{}"
        call_id = tc.get("id", "")
        is_builtin_owner = (
            (name == builtin.REVIEW_TOOL_NAME and self.allow_review and self.review_ctx is not None and not self.mcp.has_tool(name))
            or (name == builtin.TODO_TOOL_NAME and self.todo_store is not None and not self.mcp.has_tool(name))
            or (name in builtin.BUILTIN_NAMES)
        )
        canonical_name = name if is_builtin_owner else self.mcp.display_name(name)
        metadata = {"tool_name": canonical_name, "short_name": _short(canonical_name), "tool_use_id": call_id}
        if not is_builtin_owner and getattr(self.mcp, "is_tool_untrusted", lambda _n: False)(name):
            metadata["mcp_untrusted"] = True

        # Parse arguments here (plan B4) — invalid JSON → tool error, never a crash.
        try:
            args = json.loads(raw_args) if raw_args.strip() else {}
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
        except (ValueError, TypeError) as e:
            result = f"[error] invalid tool arguments for {name}: {e}"
            yield AgentEvent("tool_use", f"{name}: {raw_args[:200]}",
                             metadata=metadata)
            yield AgentEvent("tool_result", result, metadata={**metadata, "is_error": True})
            self._append_tool_result(call_id, result)
            return

        try:
            arg_summary = json.dumps(args, ensure_ascii=False)
        except (TypeError, ValueError):
            arg_summary = str(args)
        # V-636: bare "task_create" missed the dashboard's Russian cards for Orchestra tools
        # and showed raw JSON fields; the card is keyed by the Claude-style mcp__ name.
        yield AgentEvent("tool_use", f"{canonical_name}: {arg_summary}",
                         metadata=metadata)

        # Reviewer sub-loop is READ-ONLY (#126): reject any non-read tool (incl. a hallucinated
        # `review` → enforces depth-1) BEFORE builtin/mcp/review dispatch. Structural guarantee.
        if self.readonly_mode and name not in builtin.READONLY_NAMES:
            result = f"[read-only] reviewer cannot use '{name}' — only read/glob/grep are allowed"
            yield AgentEvent("tool_result", result, metadata={**metadata, "is_error": True})
            self._append_tool_result(call_id, result)
            return

        # review spawns a read-only reviewer sub-loop; it streams its own subagent_* events and
        # appends exactly one tool_result (try/finally inside _run_review). Handled here (stateful).
        if (name == builtin.REVIEW_TOOL_NAME and self.allow_review and self.review_ctx is not None
                and not self.mcp.has_tool(name)):
            async for ev in self._run_review(call_id, args.get("focus", "")):
                yield ev
            return

        # todo_write is stateful (per-session store) — handled here, not in the stateless dispatch.
        # Only OUR tool: require a store AND that no MCP server owns the name (never shadow MCP).
        if (name == builtin.TODO_TOOL_NAME and self.todo_store is not None
                and not self.mcp.has_tool(name)):
            result = self.todo_store.write(args.get("todos"))
            is_file_change = False
        elif name in builtin.BUILTIN_NAMES:
            tool_cwd = self.cwd
            if self.transcript and name in ("read", "write", "edit"):
                # Only this session's exact transcript path is added to the file
                # tool scope; never grant access to sibling sessions or .state.
                path = args.get("path")
                if isinstance(path, str) and Path(path) == self.transcript.path and not self.transcript.path.is_symlink():
                    tool_cwd = str(self.transcript.path.parent)
            with builtin.result_scope(self.result_owner):
                result, is_file_change = await builtin.dispatch(name, args, tool_cwd)
            if is_file_change and not result.startswith("["):
                path = args.get("path", "")
                verb = "add" if name == "write" else "update"
                yield AgentEvent("file_change", f"{verb} {path}")
        elif name in self._withdrawn:
            result = (f"[error] {name} is not available for the rest of this turn: it was refused "
                      "repeatedly. Use another tool or answer the user.")
            is_file_change = False
        elif self.mcp.has_tool(name):
            once_key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
            result = self._created.get(once_key) if name in ONCE_PER_TURN_TOOLS else None
            if result is None:
                with builtin.result_scope(self.result_owner):
                    result = await self.mcp.call(name, args)
                if name in ONCE_PER_TURN_TOOLS and not tool_result_preview(result).startswith("[mcp error]"):
                    self._created[once_key] = result
            is_file_change = False
        else:
            result = f"[error] unknown tool: {name}"

        if name in ("write", "edit") and is_file_change and not result.startswith("["):
            path = str(args.get("path", ""))
            if path.endswith((".py", ".sh")) and path not in self._unrun_code:
                self._unrun_code.append(path)
        elif name == "bash":
            self._unrun_code.clear()
        if name == "write" and is_file_change and not result.startswith("[") and _has_shell_template(args):
            result += ("\n[harness] This file contains $(...) command substitutions. write stores "
                       "text as is and runs nothing, so they stay unexpanded. Run the commands with "
                       "bash and write their real output instead.")

        # Bash owns its status header; text printed by the command follows that header.
        status_result = tool_result_preview(result)
        failed = status_result.startswith((f"[{name} error]", "[error]", "[mcp error]"))
        if name == "bash" and status_result.startswith("exit_code="):
            failed = status_result.splitlines()[0] != "exit_code=0"
        yield AgentEvent("tool_result", result, metadata={**metadata, "is_error": failed})
        self._append_tool_result(call_id, _with_note(result, self._refusal_note(name, status_result)))

    def _refusal_note(self, name: str, result: str) -> str:
        if not result.startswith("[mcp error]"):
            return ""
        self._mcp_errors[name] = self._mcp_errors.get(name, 0) + 1
        if self._mcp_errors[name] < MCP_ERRORS_OFF:
            return ""
        self._withdrawn.add(name)
        return (f"\n[harness] {name} was refused {self._mcp_errors[name]} times in this turn and is "
                "withdrawn for the rest of this turn. Do the task with other tools "
                "(write, read, edit, glob, bash) or answer the user.")

    def _append_tool_result(self, call_id: str, content: str) -> None:
        entry = {"role": "tool", "tool_call_id": call_id, "content": content}
        self.history.append(entry)
        self.new_messages.append(entry)

    async def _run_review(self, sub_id: str, focus: str) -> AsyncIterator[AgentEvent]:
        """Run a READ-ONLY reviewer sub-loop (#126) with a clean context; stream its events UP as
        subagent_* (subagent_id lives IN THE CONTENT so it survives the DB/SSE path and the frontend
        groups it). try/finally guarantees exactly one subagent_end, one tool_result for sub_id, and
        the sub-loop's usage billed exactly once — even on abort/error."""
        ctx = self.review_ctx
        focus = (focus or "").strip() or "Review the recent changes for correctness and clarity."
        yield AgentEvent("subagent_start", f"subagent_id={sub_id} | type=reviewer | {focus[:120]}",
                         metadata={"subagent_id": sub_id})
        sub = AgentLoop(
            llm=ctx.llm, mcp=_NoopMCP(), cwd=ctx.cwd, session_id=self.session_id,
            history=[{"role": "system", "content": builtin.REVIEWER_PROMPT}],  # clean context
            tool_schemas=builtin.readonly_tool_schemas(
                vision_enabled="image" in getattr(ctx.llm, "input_modalities", ())),
            max_context=ctx.max_context,
            abort=self._abort, allow_review=False, readonly_mode=True, max_rounds=REVIEW_MAX_ROUNDS,
            status_line=self.status_line,
        )
        text_parts: list[str] = []
        folded = False
        status = "failed"
        try:
            async for ev in sub.run(focus):
                if ev.type == "text":
                    text_parts.append(ev.content)
                # surface the reviewer's activity live, nested under the accordion by subagent_id
                if ev.type in ("stream", "text", "tool_use", "tool_result", "thinking", "thinking_stream"):
                    yield AgentEvent(
                        "subagent_stream",
                        f"subagent_id={sub_id} | {ev.content[:300]}",
                        metadata={
                            "subagent_id": sub_id,
                            "event_type": ev.type,
                            "item_id": ev.metadata.get("item_id") or ev.metadata.get("tool_use_id") or "",
                            "tool_use_id": ev.metadata.get("tool_use_id") or "",
                            "tool_name": ev.metadata.get("tool_name") or "",
                        },
                    )
            status = "aborted" if self._abort() else ("completed" if sub.ok else "failed")
        except Exception as e:
            logger.error(f"[review] sub-loop failed: {e}")
            text_parts.append(f"[review error] {e}")
            status = "failed"
        finally:
            if not folded:
                self.round_usages.extend(sub.round_usages)   # bill sub-loop rounds exactly once
                folded = True
            review_text = "".join(text_parts).strip() or "(reviewer produced no findings)"
            if status == "aborted":
                review_text = f"[review aborted]\n{review_text}"
            yield AgentEvent("subagent_end",
                             f"subagent_id={sub_id} | status={status} | {review_text[:160]}",
                             metadata={"subagent_id": sub_id})
            yield AgentEvent("tool_result", review_text, metadata={
                "tool_use_id": sub_id,
                "tool_name": builtin.REVIEW_TOOL_NAME,
                "short_name": _short(builtin.REVIEW_TOOL_NAME),
                "is_error": status != "completed",
            })
            self._append_tool_result(sub_id, review_text)

    # ── context management (plan B6) ──

    @staticmethod
    def _estimate_messages(messages: list[dict]) -> int:
        total = sum(map(_wire_size, messages))
        return int(total / BYTES_PER_TOKEN)

    def _estimate_tokens(self) -> int:
        return self._estimate_messages(self.history + ([self._round_hint] if self._round_hint else []))

    def _fit_batch(self, unit: list[int], anchors: list[dict], guard: int) -> bool:
        """Water-fill in serialized bytes, preserving call order and all small results."""
        assistant, *results = unit
        remaining = int(guard * BYTES_PER_TOKEN) - sum(map(_wire_size, anchors))
        remaining -= _wire_size(self.history[assistant])
        sizes = {}
        for i in results:
            message = self.history[i]
            sizes[i] = _wire_size(message["content"])
            remaining -= _wire_size(message) - sizes[i]
        replacements = {}
        for count, i in enumerate(sorted(results, key=sizes.get)):
            share = remaining // (len(results) - count)
            if sizes[i] <= share:
                remaining -= sizes[i]
                continue
            short = _short_result(self.history[i]["content"], self.result_owner, share)
            if short is None:
                return False
            remaining -= _wire_size(short)
            replacements[i] = short
        # Commit only a complete fit. Earlier request snapshots keep their old bodies.
        for i, short in replacements.items():
            self.history[i] = {**self.history[i], "content": short}
        if replacements:
            self.history_rewritten = True
        return True

    def _fit_context(self, *, token_budget: int | None = None) -> bool:
        """Compact old assistant/tool rounds while preserving instructions and protocol.

        Every system/user message is an anchor: dropping the task to keep an old tool result
        is backwards. Assistant tool calls and all immediately following tool results are
        indivisible units, so compaction never creates an orphan result. Newest units win.
        Returns False if instructions and the newest tool exchange cannot fit safely.
        """
        guard = int(self.max_context * CONTEXT_GUARD_RATIO)
        if token_budget is not None:
            guard = min(guard, token_budget)
        guard -= self._meter_reserve
        if self._round_hint:
            guard -= self._estimate_messages([self._round_hint]) + 1
        if self._estimate_messages(self.history) <= guard:
            return True

        anchor_indices = {
            i for i, message in enumerate(self.history)
            if message.get("role") in ("system", "user")
        }
        anchors = [m for i, m in enumerate(self.history) if i in anchor_indices]
        if self._estimate_messages(anchors) > guard:
            return False

        units: list[list[int]] = []
        i = 0
        while i < len(self.history):
            message = self.history[i]
            if message.get("role") != "assistant":
                i += 1
                continue
            unit = [i]
            calls = message.get("tool_calls") or []
            wanted = {tc.get("id") for tc in calls if tc.get("id")}
            answered: set[str] = set()
            j = i + 1
            while j < len(self.history) and self.history[j].get("role") == "tool":
                tool_id = self.history[j].get("tool_call_id")
                if tool_id:
                    answered.add(tool_id)
                unit.append(j)
                j += 1
            # A broken/incomplete tool round is never copied into the compacted snapshot.
            if not calls or (len(wanted) == len(calls) and answered == wanted):
                units.append(unit)
            i = j

        keep = set(anchor_indices)
        # Reserve the newest complete tool exchange first. Never send the model
        # back to the same instructions without the results it just requested.
        if units and self.history[units[-1][0]].get("tool_calls"):
            newest = units.pop()
            keep.update(newest)
            if not self._fit_batch(newest, anchors, guard):
                return False
        for unit in reversed(units):
            candidate_indices = keep | set(unit)
            candidate = [m for idx, m in enumerate(self.history) if idx in candidate_indices]
            if self._estimate_messages(candidate) <= guard:
                keep.update(unit)

        compacted = [m for idx, m in enumerate(self.history) if idx in keep]
        dropped = len(self.history) - len(compacted)
        if dropped <= 0:
            return self._estimate_messages(compacted) <= guard
        self.history[:] = compacted
        self.truncated_history = True
        self.truncated_dropped += dropped
        return self._estimate_messages(self.history) <= guard

    def _terminal(self, stop_reason: str, ok: bool, detail: str = "") -> None:
        self.stop_reason = stop_reason
        self.ok = ok
        self.error_detail = detail


def _sanitize_tool_args(tool_calls: list[dict]) -> None:
    """Сделать аргументы каждого вызова строкой-объектом JSON, на месте.

    Провайдеры расходятся в строгости: одни принимают в истории любой мусор в
    `arguments`, Cohere отвергает весь запрос. Разбор и сообщение об ошибке уже
    произошли при вызове инструмента — здесь остаётся только не тащить негодное
    значение в следующие запросы.
    """
    for tc in tool_calls:
        fn = tc.get("function")
        if not isinstance(fn, dict):
            continue
        raw = fn.get("arguments")
        if not isinstance(raw, str) or not raw.strip():
            fn["arguments"] = "{}"
            continue
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            fn["arguments"] = "{}"
            continue
        if not isinstance(parsed, dict):
            fn["arguments"] = "{}"


def _short(name: str) -> str:
    # strip an mcp__server__ prefix or orchestra_ prefix for compact UI labels
    if name.startswith("mcp__"):
        return name.rsplit("__", 1)[-1]
    if name.startswith("orchestra_"):
        return name.split("_", 1)[-1]
    return name
