"""HarnessBackend — Orchestra's own agent backend (BackendLike), no daemon.

A persistent in-process object: it owns an OpenRouter HTTP client, an MCP stdio client,
a JSONL session store, and session-level token counters. Each send()/events() pair runs
ONE turn through AgentLoop and emits EXACTLY ONE turn_end (plan B2) carrying the full
15-key metadata parity of the other backends.

Cost is a per-turn sum of OpenRouter's request-level `usage.cost` values. It is emitted as
a delta because each API call reports only its own request cost; treating this sum as a
session-cumulative value would compare it with a persisted baseline after backend restart.
Exact `:free` routes must report zero when cost is present; the HTTP client rejects a
non-zero charge before tool dispatch.
"""

import asyncio
import contextlib
import logging
import os
import re
import time
from pathlib import Path
from typing import AsyncIterator, Optional
from uuid import uuid4

from app.events import AgentEvent
from app.runtime_history import PrefixCacheTracker
from app.runaway_guard import WrapUpAtLimits
from app.usage_contract import AggregateUsage, TurnUsage, current_context
from app.harness import prompts, tools as builtin
from app.harness.llm import GigaChatClient, OpenRouterClient
from app.harness.gemini_web import GeminiWebClient
from app.tool_scoping import parse_disabled_tools, role_tool_names
from app.harness.loop import AgentLoop, ReviewCtx
from app.harness.mcp import MCPClient
from app.harness.sessions import SessionStore

logger = logging.getLogger(__name__)

# Ступень рассуждения приходит из манифеста пайплайна (карта модель → effort,
# `pipeline.resolve_effort`), как у Claude, Codex и Grok. До 19.09.2026 харнес угадывал
# её регуляркой по тексту сообщения: на 12 реальных сообщениях она выдала `medium`
# одиннадцать раз, то есть решения не принимала. Модель знает про себя больше, чем
# поиск подстроки про задачу, и у карты есть один владелец и замеры в комментариях.

DEFAULT_CONTEXT = 200000


def _cached_prompt_tokens(usage: dict) -> int | None:
    """A reported zero is a cache miss. An omitted or invalid counter is unknown."""
    details = usage.get("prompt_tokens_details")
    value = details.get("cached_tokens") if isinstance(details, dict) else None
    if value is None:
        value = usage.get("prompt_cache_hit_tokens")
    if value is None or isinstance(value, bool):
        return None
    try:
        count = int(value)
        return count if count >= 0 and count == float(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _cache_hit_pct(prompt_tokens: int, cached_tokens: int | None) -> float | None:
    if cached_tokens is None:
        return None
    if prompt_tokens <= 0:
        return 0.0
    return round(100 * min(cached_tokens, prompt_tokens) / prompt_tokens, 2)


def _elapsed_ms(started: float | None) -> int | None:
    if started is None:
        return None
    return max(0, round((time.perf_counter() - started) * 1000))


def _reasoning_tokens(usage: dict) -> int | None:
    details = usage.get("completion_tokens_details") or {}
    value = usage.get("reasoning_tokens")
    if value is None and isinstance(details, dict):
        value = details.get("reasoning_tokens")
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value) if int(value) == float(value) and int(value) >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _billing_mode(model: str) -> str:
    from app.models import PAID_HARNESS_ROUTES

    if model in PAID_HARNESS_ROUTES:
        return "openrouter_credit"
    if model.endswith(":free"):
        return "free"
    return "subscription"


def _source_records(round_usages: list[dict]) -> list[dict]:
    return [
        dict(usage["_provider_source_record"])
        for usage in round_usages
        if isinstance(usage.get("_provider_source_record"), dict)
    ]


def _reasoning_tokens_total(round_usages: list[dict]) -> int | None:
    counts = [_reasoning_tokens(usage) for usage in round_usages]
    if not counts or any(count is None for count in counts):
        return None
    return sum(count for count in counts if count is not None)


def _request_duration(records: list[dict], rounds: int) -> int | None:
    values = [record.get("api_duration_ms") for record in records]
    if not rounds or len(values) != rounds or any(type(v) is not int or v < 0 for v in values):
        return None
    return sum(values)


class HarnessBackend:
    def __init__(self, model: str, cwd: str, system_prompt: str = "",
                 resume_session_id: str | None = None,
                 mcp_servers: dict | None = None,
                 is_orchestrator: bool = False,
                 effort: str | None = None):
        self.model = model
        self.cwd = cwd
        self.system_prompt = system_prompt
        self._mcp_servers = mcp_servers or {}
        self._is_orchestrator = is_orchestrator
        self._effort = effort
        self._resume_session_id = resume_session_id

        self._llm: OpenRouterClient | GigaChatClient | GeminiWebClient | None = None
        self._mcp: Optional[MCPClient] = None
        self._store: Optional[SessionStore] = None
        self._history: list[dict] = []
        self._tool_schemas: list[dict] = []
        self._full_system_prompt: str = ""
        self._single_call = False
        self._prefix_tracker = PrefixCacheTracker()
        self.turn_wrap_up = WrapUpAtLimits()
        self._turn_guard_hint = ""

        self._pending_msg: Optional[str] = None
        self._turn_active = False
        self._unattended_turn = False
        self._abort_flag = False
        self._injected: list[str] = []   # steering messages awaiting the next round

        self._turn_cost_usd: float = 0.0
        self._cumulative_input: int = 0
        self._cumulative_cached: int = 0
        self._cumulative_output: int = 0
        # Cost stays cumulative (session_cost takes its own delta), tokens do NOT: they are
        # added verbatim to the session totals and to the per-turn turn_usage row. Same
        # normalization CodexBackend does with _usage_baseline.
        self._usage_baseline: tuple[int, int, int] = (0, 0, 0)
        self._turn_started_at: float | None = None
        self._turn_cost_unaccounted = False
        self._turn_cache_complete = True
        self._turn_output_complete = True

        # Gated planning (#125) — a per-session todo list; the todo_write tool is hard-gated onto
        # complex (effort=="high") turns only (_turn_tool_schemas). Simple turns never see it.
        self._todos = builtin.TodoStore()

    def _turn_tool_schemas(self, effort: str, allow_review: bool = True) -> list[dict]:
        """Tool schemas for THIS turn. `review` (read-only reviewer, #126) is added on parent turns;
        complex turns additionally get todo_write (#125). We never shadow a same-named MCP tool.
        The base set is capability-filtered per selected runtime before optional tools are added."""
        vision_enabled = "image" in getattr(self._llm, "input_modalities", ())
        schemas = (self._tool_schemas if vision_enabled else [
            schema for schema in self._tool_schemas
            if schema.get("function", {}).get("name") != "read_image"
        ])
        names = {s.get("function", {}).get("name") for s in schemas}
        env = (self._mcp_servers.get("orchestra") or {}).get("env") or {}
        offered = role_tool_names(names, str(env.get("ORCHESTRA_ROLE") or ""))
        schemas = [schema for schema in schemas if schema.get("function", {}).get("name") in offered]
        if str(self.model or "").startswith("local/"):
            from app.harness.free_pool import _compact_local_tools
            return _compact_local_tools(schemas)
        extra: list[dict] = []
        # V-636: GigaChat answered "which tasks exist?" by calling review, whose English
        # reviewer replied in the chat; a policy naming "review" switches it off like MCP tools.
        if (allow_review and builtin.REVIEW_TOOL_NAME not in names
                and builtin.REVIEW_TOOL_NAME not in self._disabled_tools()):
            extra.append(builtin.review_schema())
        if effort == "high":
            if builtin.TODO_TOOL_NAME in names:
                logger.warning("todo_write already provided by another tool source — not adding the gated one")
            else:
                extra.append(builtin.todo_write_schema())
        return schemas + extra if extra else schemas

    def _drain_injected(self) -> list[str]:
        """Hand the running loop everything that arrived mid-turn, and forget it here.
        One owner of the queue at a time — the loop appends them to history itself."""
        if not self._injected:
            return []
        taken, self._injected = self._injected, []
        return taken

    def build_handoff_manifest(self, prepared, *, validation_profile: bool):
        """What the model will actually see after a runtime switch.

        Required by session.py's model-change preflight for EVERY runtime — a backend
        without it blocks the switch with a bare AttributeError, which is what happened
        the first time a harness agent was moved to another model.
        """
        from app.runtime_history import build_model_visible_manifest

        return build_model_visible_manifest(
            runtime="harness",
            model=self.model,
            effective_window=self._max_context(),
            system_prompt=self.system_prompt,
            prepared=prepared,
            validation_profile=validation_profile,
            project_docs=getattr(prepared, "project_docs", ()),
            mcp_servers=self._mcp_servers,
        )

    def _review_ctx(self) -> ReviewCtx:
        return ReviewCtx(llm=self._llm, cwd=self.cwd, max_context=self._max_context())

    @property
    def session_id(self) -> Optional[str]:
        return self._store.session_id if self._store else self._resume_session_id

    def retarget_model(self, model: str) -> None:
        """Retarget later OpenRouter requests while keeping local history intact."""
        if self._turn_active:
            raise RuntimeError("cannot retarget harness model while a turn is active")
        from app.models import get_model_spec, validate_harness_model_spec

        spec = get_model_spec(model)
        validate_harness_model_spec(spec)
        if self._llm is not None:
            if ((spec.provider == "gemini-web") != isinstance(self._llm, GeminiWebClient)):
                raise RuntimeError("cannot retarget an active harness session across Gemini Web providers")
            if spec.provider == "gigachat" and not isinstance(self._llm, GigaChatClient):
                raise RuntimeError("cannot retarget an active OpenRouter session to GigaChat")
            if spec.provider != "gigachat" and isinstance(self._llm, GigaChatClient):
                raise RuntimeError("cannot retarget an active GigaChat session to OpenRouter")
            if isinstance(self._llm, GigaChatClient):
                self._llm.retarget(model, spec.supported_parameters)
            elif isinstance(self._llm, GeminiWebClient):
                self._llm.retarget(model, spec.supported_parameters, spec.input_modalities)
            else:
                from app.harness.free_pool import create_free_pool_llm_client

                free_client = create_free_pool_llm_client(
                    model,
                    supported_parameters=spec.supported_parameters,
                    input_modalities=spec.input_modalities,
                    workspace_root=self.cwd,
                )
                if free_client is not None:
                    self._llm = free_client
                elif type(self._llm) is OpenRouterClient:
                    self._llm.retarget(model, spec.supported_parameters, spec.input_modalities)
                else:
                    api_key = (os.environ.get("OPENROUTER_API_KEY")
                               or os.environ.get("OPENROUTER_KEY", ""))
                    if not api_key:
                        raise RuntimeError("No API key found (checked OPENROUTER_API_KEY, OPENROUTER_KEY)")
                    base_url = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
                    if base_url and not base_url.endswith("/v1"):
                        base_url = base_url.rstrip("/") + "/v1"
                    self._llm = OpenRouterClient(
                        api_key=api_key,
                        model=model,
                        base_url=base_url,
                        supported_parameters=spec.supported_parameters,
                        input_modalities=spec.input_modalities,
                        workspace_root=self.cwd,
                    )
        self.model = model

    # ── lifecycle ──

    async def connect(self) -> None:
        from app.models import get_model_spec, validate_harness_model_spec

        spec = get_model_spec(self.model)
        validate_harness_model_spec(spec)
        if spec.provider == "gigachat":
            self._llm = GigaChatClient(model=self.model)
        elif spec.provider == "gemini-web":
            self._llm = GeminiWebClient(model=self.model)
        else:
            from app.harness.free_pool import create_free_pool_llm_client

            free_client = create_free_pool_llm_client(
                self.model,
                supported_parameters=spec.supported_parameters,
                input_modalities=spec.input_modalities,
                workspace_root=self.cwd,
            )
            if free_client is not None:
                self._llm = free_client
            else:
                api_key = (os.environ.get("OPENROUTER_API_KEY")
                           or os.environ.get("OPENROUTER_KEY", ""))
                if not api_key:
                    raise RuntimeError("No API key found (checked OPENROUTER_API_KEY, OPENROUTER_KEY)")
                base_url = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
                if base_url and not base_url.endswith("/v1"):
                    base_url = base_url.rstrip("/") + "/v1"
                self._llm = OpenRouterClient(
                    api_key=api_key,
                    model=self.model,
                    base_url=base_url,
                    supported_parameters=spec.supported_parameters,
                    input_modalities=spec.input_modalities,
                    workspace_root=self.cwd,
                )

        # MCP must NEVER break backend startup. connect() is atomic (clears its own state on
        # a hard error), and merge_tool_schemas can itself raise on a builtin↔MCP name
        # collision — so connect + merge live in ONE guard. On any failure we tear down any
        # children that did start and fall back to built-in tools only.
        self._mcp = MCPClient()
        try:
            await self._mcp.connect(self._mcp_servers)
            self._tool_schemas = prompts.merge_tool_schemas(
                builtin.tool_schemas(), self._offered_mcp_schemas())
        except Exception as e:
            logger.warning(f"MCP unavailable, built-in tools only: {e}")
            with contextlib.suppress(Exception):
                await self._mcp.disconnect()
            self._tool_schemas = prompts.merge_tool_schemas(builtin.tool_schemas(), [])
        self._single_call = spec.provider == "gigachat"
        self._full_system_prompt = prompts.build_system_prompt(
            self.system_prompt, cwd=self.cwd, single_call=self._single_call)

        # Alongside the DB, not /tmp: a reboot must not erase agent history.
        session_dir = str(Path(__file__).parent.parent / "data" / "harness-sessions")
        self._store = SessionStore(session_dir, session_id=self._resume_session_id)
        if self._resume_session_id:
            self._history = self._store.load()
        self._reset_system_message()
        logger.info(f"HarnessBackend connected: model={self.model}, session={self.session_id}, "
                    f"tools={len(self._tool_schemas)}, history={len(self._history)}")

    def _offered_mcp_schemas(self) -> list[dict]:
        """MCP schemas minus the Orchestra tools this agent's policy refuses.

        The Orchestra server lists disabled tools and rejects them only when called.
        A model offered them spends rounds on refusals; GigaChat also degraded with a
        long function list and stopped reaching bash/glob at all (V-636).
        """
        disabled = self._disabled_tools()
        return [schema for schema in self._mcp.tool_schemas()
                if schema.get("function", {}).get("name") not in disabled]

    def _disabled_tools(self) -> set[str]:
        env = (self._mcp_servers.get("orchestra") or {}).get("env") or {}
        return set(parse_disabled_tools(env.get("ORCHESTRA_DISABLED_TOOLS", "[]")))

    def _refresh_system_prompt(self) -> None:
        # Правила проекта перечитываются на каждом ходу: правка AGENTS.md доходит со
        # следующего хода, а не после переподключения. Без изменений системное
        # сообщение остаётся байт-в-байт тем же и не сбивает кеш провайдера.
        fresh = prompts.build_system_prompt(
            self.system_prompt, cwd=self.cwd, single_call=self._single_call)
        if fresh != self._full_system_prompt:
            self._full_system_prompt = fresh
            self._reset_system_message()

    def _reset_system_message(self) -> None:
        sys_msg = {"role": "system", "content": self._full_system_prompt}
        if str(self.model or "").startswith("local/"):
            from app.harness.free_pool import _compact_local_messages
            sys_msg = _compact_local_messages([sys_msg])[0]
            if self._history:
                self._history = _compact_local_messages(self._history)
        if self._history and self._history[0].get("role") == "system":
            self._history[0] = sys_msg
        else:
            self._history.insert(0, sys_msg)

    # ── messaging ──

    async def send(self, message: str) -> None:
        if self._llm is None:
            raise RuntimeError("HarnessBackend not connected")
        from app.models import get_model_spec, validate_harness_model_spec
        validate_harness_model_spec(get_model_spec(self.model))
        if str(self.model or "").startswith("local/"):
            from app.harness.free_pool import _compact_local_messages
            message = _compact_local_messages([{"role": "user", "content": message}])[0]["content"]
        if self._turn_active:
            # Steering, not an error: the running loop picks this up at the top of its
            # next round. Without it a correction waits for the whole turn to finish —
            # up to MAX_TOOL_ROUNDS rounds of work done against stale instructions.
            self._injected.append(message)
            return
        self.turn_wrap_up = WrapUpAtLimits()
        self._turn_guard_hint = ""
        self._pending_msg = message
        self._abort_flag = False
        self._turn_active = True

    async def send_turn_guard_hint(self, message: str) -> None:
        if self._turn_active:
            self._turn_guard_hint = message

    def _take_turn_guard_hint(self) -> str:
        hint, self._turn_guard_hint = self._turn_guard_hint, ""
        return hint

    async def events(self) -> AsyncIterator[AgentEvent]:
        if self._llm is None or self._mcp is None or self._store is None:
            return
        if not self._turn_active or self._pending_msg is None:
            return

        user_msg = self._pending_msg
        self._pending_msg = None
        self._turn_started_at = time.perf_counter()
        self._turn_cost_usd = 0.0
        self._turn_cost_unaccounted = False
        self._turn_cache_complete = True
        self._turn_output_complete = True
        self._refresh_system_prompt()
        self._usage_baseline = (self._cumulative_input, self._cumulative_output,
                                self._cumulative_cached)
        # Leftovers are steering the previous turn never drained (it ended or aborted past
        # its last drain point) — session.py already marked them SUBMITTED, so dropping them
        # loses the text silently. They predate `user_msg`, so the loop puts them AHEAD of it
        # and labels them: delivered late, but never in the recency slot as the latest word.
        carried_over = self._drain_injected()
        effort = self._effort   # ступень задана манифестом на весь разговор
        loop = AgentLoop(
            llm=self._llm, mcp=self._mcp, cwd=self.cwd, history=self._history,
            tool_schemas=self._turn_tool_schemas(effort), max_context=self._max_context(),
            abort=lambda: self._abort_flag, effort=effort, todo_store=self._todos,
            allow_review=True, review_ctx=self._review_ctx(),
            drain_injected=self._drain_injected, carried_over=carried_over,
            prefix_tracker=self._prefix_tracker, wrap_up=self.turn_wrap_up,
            take_guard_hint=self._take_turn_guard_hint, session_id=self.session_id,
        )

        error_out: str | None = None
        from app.shell_policy import unattended_shell_policy

        gen = loop.run(user_msg)
        try:
            while True:
                if getattr(self, "_unattended_turn", False):
                    with unattended_shell_policy(True):
                        try:
                            ev = await gen.__anext__()
                        except StopAsyncIteration:
                            break
                else:
                    try:
                        ev = await gen.__anext__()
                    except StopAsyncIteration:
                        break
                yield ev
        except asyncio.CancelledError:
            # Hard cancel — session.py's finally sets IDLE. Do not yield after this
            # (the generator is closing). No turn_end is emitted on this path.
            # Persist only a CONSISTENT prefix: an assistant message with tool_calls whose
            # tool results never arrived would make the next request invalid, so drop it.
            with contextlib.suppress(Exception):
                await self._persist_loop(loop, cancelled=True)
            self._turn_active = False
            raise
        except Exception as e:
            logger.error(f"HarnessBackend events() error: {e}")
            error_out = f"loop_error: {e}"
        finally:
            with contextlib.suppress(Exception):
                await gen.aclose()
            self._turn_active = False

        # Persist the turn's messages (best-effort) before emitting the terminal event.
        with contextlib.suppress(Exception):
            await self._persist_loop(loop)

        # ── terminal turn_end (exactly one, on every non-cancel path) ──
        # Accumulate EACH round independently: a round with native cost uses it; a round
        # with only tokens is estimated. (Counting whatever was spent, error path too.)
        for usage in loop.round_usages:
            self._accumulate(usage)
        if error_out is not None:
            yield self._error_turn_end(error_out, loop)
            return
        yield self._turn_end(loop, ok=loop.ok, stop_reason=loop.stop_reason,
                             detail=loop.error_detail if not loop.ok else "")

    async def _persist(self, messages: list[dict]) -> None:
        if self._store and messages:
            await self._store.append_messages(messages)

    async def _persist_loop(self, loop: AgentLoop, *, cancelled: bool = False) -> None:
        """Persist one loop without resurrecting history discarded by context compaction."""
        if self._store is None:
            return
        if loop.truncated_dropped or getattr(loop, "history_rewritten", False):
            await self._store.replace_messages(_consistent_prefix(self._history))
            return
        messages = _consistent_prefix(loop.new_messages) if cancelled else loop.new_messages
        await self._persist(messages)

    # ── usage accounting ──

    def _accumulate(self, usage: dict) -> None:
        """Add session token totals and this turn's request-level cost."""
        cached = _cached_prompt_tokens(usage)
        completion = usage.get("completion_tokens")
        if type(completion) is not int or completion < 0:
            self._turn_output_complete = False
        prompt = usage.get("prompt_tokens")
        if cached is None or type(prompt) is not int or prompt < cached:
            self._turn_cache_complete = False
        if cached is not None:
            self._cumulative_cached += cached
        if type(prompt) is int and prompt >= 0:
            self._cumulative_input += prompt
        if type(completion) is int and completion >= 0:
            self._cumulative_output += completion
        cost = usage.get("cost")
        if cost is not None:
            self._turn_cost_usd += float(cost)
        elif "_provider_source_record" in usage:
            from app.models import PAID_HARNESS_ROUTES

            if self.model in PAID_HARNESS_ROUTES:
                self._turn_cost_unaccounted = True

    @property
    def provider_account(self) -> str | None:
        return self._llm.provider_account if isinstance(self._llm, GeminiWebClient) else None

    def _max_context(self) -> int:
        from app.models import CONTEXT_LIMITS

        return CONTEXT_LIMITS.get(self.model) or DEFAULT_CONTEXT

    def _turn_end(self, loop: AgentLoop, ok: bool, stop_reason: str,
                  detail: str = "") -> AgentEvent:
        usage = loop.last_usage or {}
        turn_input = usage.get("prompt_tokens")
        max_tokens = self._max_context()
        prompt_turn = self._cumulative_input - self._usage_baseline[0]
        cached_turn = self._cumulative_cached - self._usage_baseline[2]
        # Legacy event/DB counters remain integers. A partial sum cannot describe
        # the turn's cache hit rate or its split between fresh and cached input.
        complete = bool(usage) and self._turn_cache_complete
        # OpenRouter's prompt_tokens INCLUDES cached reads; split them so input stays the
        # fresh portion and cache_read carries the discount, like every other runtime.
        # The provider already billed cost with the cache discount applied.
        # The last round's prompt_tokens IS the live context: the loop re-sends the whole
        # history each round, so the final prompt carries everything the model still holds.
        turn_usage = TurnUsage(
            AggregateUsage.normalized(
                input_tokens=prompt_turn - cached_turn,
                accuracy="reported" if complete and self._turn_output_complete else "unknown",
                output_tokens=self._cumulative_output - self._usage_baseline[1],
                cache_read_tokens=cached_turn,
            ),
            current_context(
                turn_input or None,
                max_tokens,
                unknown_reason="the model provider returned no usage for the final round",
            ),
        )
        content = f"stop_reason={stop_reason}" + (f" ({detail})" if detail else "")
        round_usages = getattr(loop, "round_usages", [])
        source_records = _source_records(round_usages)
        api_ms = _request_duration(source_records, len(round_usages))
        reasoning_tokens = _reasoning_tokens_total(round_usages)
        billing_mode = _billing_mode(self.model)
        from app.models import PAID_HARNESS_ROUTES
        cost_unaccounted = self._turn_cost_unaccounted or (
            self.model in PAID_HARNESS_ROUTES and (not source_records or len(source_records) != len(round_usages))
        )
        prefix_tracker = getattr(loop, "prefix_tracker", None)
        return AgentEvent("turn_end", content, metadata={
            "event_id": str(uuid4()),
            "session_id": self.session_id,
            "ok": ok,
            "stop_reason": stop_reason,
            "num_turns": 1,
            "cost_usd": None if cost_unaccounted else self._turn_cost_usd,
            "cost_usd_cached": None if cost_unaccounted else self._turn_cost_usd,
            "cost_is_delta": True,
            "cache_hit": _cache_hit_pct(prompt_turn, cached_turn if complete else None),
            "billing_mode": billing_mode,
            "cost_unaccounted": cost_unaccounted,
            "provider_source_records": source_records,
            "prefix_cache_shape": prefix_tracker.shape.as_dict() if prefix_tracker and prefix_tracker.shape else None,
            "prefix_cache_changes": sorted(getattr(loop, "prefix_cache_changes", ())),
            "turn_duration_ms": _elapsed_ms(self._turn_started_at),
            "api_duration_ms": api_ms,
            "reasoning_tokens": reasoning_tokens,
            "duration_basis": (
                "api" if api_ms else "turn" if self._turn_started_at is not None else None
            ),
            **turn_usage.metadata(output_complete=self._turn_output_complete),
        }, usage=turn_usage)

    def _error_turn_end(self, reason: str, loop: AgentLoop | None = None) -> AgentEvent:
        # A paid error has no complete request-cost report, so the per-turn amount is unknown.
        prompt_turn = self._cumulative_input - self._usage_baseline[0]
        cached_turn = self._cumulative_cached - self._usage_baseline[2]
        complete = bool(loop and loop.round_usages) and self._turn_cache_complete
        turn_usage = TurnUsage(
            AggregateUsage.normalized(
                input_tokens=prompt_turn - cached_turn,
                accuracy="reported" if complete and self._turn_output_complete else "unknown",
                output_tokens=self._cumulative_output - self._usage_baseline[1],
                cache_read_tokens=cached_turn,
            ),
            current_context(
                None, self._max_context(),
                unknown_reason=f"turn ended on {reason} before a usage report",
            ),
        )
        round_usages = loop.round_usages if loop is not None else []
        source_records = _source_records(round_usages)
        from app.models import PAID_HARNESS_ROUTES
        paid_openrouter = self.model in PAID_HARNESS_ROUTES
        api_ms = _request_duration(source_records, len(round_usages))
        reasoning_tokens = _reasoning_tokens_total(round_usages)
        return AgentEvent("turn_end", f"stop_reason={reason}", metadata={
            "event_id": str(uuid4()),
            "session_id": self.session_id,
            "ok": False,
            "stop_reason": reason,
            "num_turns": 1,
            "cost_usd": None if (self._turn_cost_unaccounted or paid_openrouter) else self._turn_cost_usd,
            "cost_usd_cached": None if (self._turn_cost_unaccounted or paid_openrouter) else self._turn_cost_usd,
            "cost_is_delta": True,
            "cache_hit": _cache_hit_pct(prompt_turn, cached_turn if complete else None),
            "billing_mode": _billing_mode(self.model),
            "cost_unaccounted": self._turn_cost_unaccounted or paid_openrouter,
            "provider_source_records": source_records,
            "turn_duration_ms": _elapsed_ms(self._turn_started_at),
            "api_duration_ms": api_ms,
            "reasoning_tokens": reasoning_tokens,
            "duration_basis": (
                "api" if api_ms else "turn" if self._turn_started_at is not None else None
            ),
            **turn_usage.metadata(output_complete=self._turn_output_complete),
        }, usage=turn_usage)

    # ── teardown ──

    async def interrupt(self) -> None:
        self._abort_flag = True

    async def reconnect(self) -> None:
        # one-shot backend — never reconnected by session.py (excluded in hibernate),
        # but keep it safe: full re-init.
        await self.disconnect()
        await asyncio.sleep(0.5)
        await self.connect()

    async def disconnect(self) -> None:
        self._abort_flag = True
        self._turn_active = False
        if self._mcp is not None:
            with contextlib.suppress(Exception):
                await self._mcp.disconnect()
            self._mcp = None
        if self._llm is not None:
            with contextlib.suppress(Exception):
                await self._llm.aclose()
            self._llm = None
        if self._store is not None:
            with contextlib.suppress(Exception):
                await self._store.close()


def _consistent_prefix(messages: list[dict]) -> list[dict]:
    """Return the longest prefix in which every assistant tool_calls message has a tool
    result for EACH of its tool_call ids. A turn interrupted mid-dispatch can leave the
    last assistant tool_calls message with only SOME results (e.g. asst(c1,c2) + tool c1);
    persisting that would make the resumed conversation an invalid OpenAI request, so we
    drop the whole incomplete round (the assistant message + its partial results)."""
    if not messages:
        return messages
    # Walk back to the last assistant-with-tool_calls; check its ids are all answered.
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            wanted = {tc.get("id") for tc in m["tool_calls"]}
            answered = {messages[j].get("tool_call_id")
                        for j in range(i + 1, len(messages))
                        if messages[j].get("role") == "tool"}
            if wanted.issubset(answered):
                return messages          # round complete → keep everything
            return messages[:i]          # incomplete → drop this round entirely
        if m.get("role") in ("user", "assistant"):
            return messages              # a clean assistant/user tail with no open tools
    return messages
