"""Python primitives for a single native Orchestra workflow process."""

import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import jsonschema

from app import worker_templates
from app.antigravity_acp import REQUEST_TOO_LARGE, is_acp_error_banner, is_request_too_large
from app.mcp_proof import WORKFLOW_ID_HEADER, WORKFLOW_TOKEN_HEADER
from app.runner.spool import atomic_write_json
from app.session_state import RESTART_INPUTS

TURN_END = re.compile(r"turn ended \(([^,)]+)[,)]")
SUCCESS_REASONS = {"end_turn", "ok", "success", "completed", "stop"}


@dataclass
class WorkflowResult:
    ok: bool
    text: str = ""
    data: Any = None
    worker_name: str = ""
    model: str = ""
    branch: str = ""
    head: str = ""
    dirty: bool | None = None
    unmerged_commits: int | None = None
    kept: bool = True
    elapsed_s: float = 0
    error: str | None = None
    phase: str = ""
    candidate_result_receipt: dict | None = None

    def __str__(self):
        return self.text


class WorkflowError(Exception):
    result: WorkflowResult | None = None


class SchemaValidationError(WorkflowError):
    pass


class _WorkflowTemplateError(worker_templates.WorkerTemplateError, WorkflowError):
    pass


class _WorkflowTemplateNotFoundError(worker_templates.TemplateNotFoundError, WorkflowError):
    pass


class _WorkflowTemplateChangedError(worker_templates.TemplateChangedError, WorkflowError):
    pass


class _WorkflowTemplateAccessDeniedError(worker_templates.TemplateAccessDeniedError, WorkflowError):
    pass


class _WorkflowTemplateInputError(worker_templates.TemplateInputError, WorkflowError):
    pass


@dataclass
class RenderedTemplate:
    """Rendered worker template returned by ``render_template()``.

    Note: if ``accept_criterion`` is non-empty, workflow children cannot spawn with this
    template because workflow spawns do not support task goal/acceptance fields.
    """

    rendered_message: str
    template_id: str
    sha8: str
    tier: str
    summary: str = ""
    inputs: tuple[str, ...] = ()
    description: str = ""
    owned_dirs: list[str] = field(default_factory=list)
    models: list[str] = field(default_factory=list)
    accept_criterion: str = ""
    raw_task: str = ""

    @property
    def template_ref(self) -> str:
        return f"{self.template_id}@{self.sha8}"

    def __str__(self) -> str:
        return self.rendered_message


def wip_fields(wip):
    if not isinstance(wip, dict) or wip.get("error"):
        return None, None
    dirty = (wip.get("readiness") or {}).get("worker_dirty", wip.get("worker_dirty", wip.get("dirty")))
    if wip.get("uncommitted") or wip.get("dirty") or wip.get("worker_dirty"):
        dirty = True
    commits = wip.get("unmerged_commits")
    if isinstance(commits, list):
        commits = len(commits)
    return dirty, commits if type(commits) is int else None


def clean_wip(wip):
    dirty, commits = wip_fields(wip)
    return dirty is False and commits == 0 and not wip.get("uncommitted")


class Workflow:
    def __init__(self, folder, request):
        self.folder = Path(folder)
        self.request = request
        self.logs = deque(maxlen=200)
        self.phases = []
        self.agents = []
        self.results = []
        self.current_phase = ""
        self.truncated = False
        self.client = httpx.AsyncClient(
            base_url=os.environ["ORCHESTRA_URL"], trust_env=False, timeout=60,
            headers={WORKFLOW_ID_HEADER: request["run_id"], WORKFLOW_TOKEN_HEADER: os.environ["ORCHESTRA_WORKFLOW_TOKEN"]},
        )

    def record(self, kind, **fields):
        event = dict(type=kind, ts=datetime.now(timezone.utc).isoformat(), phase=self.current_phase, **fields)
        with (self.folder / "journal.jsonl").open("a", encoding="utf-8") as journal:
            print(json.dumps(event, ensure_ascii=False), file=journal)
        return event

    async def close(self):
        try:
            await asyncio.gather(*(worker.close() for worker in self.agents), return_exceptions=True)
        finally:
            await self.client.aclose()


def configure(workflow):
    global _workflow, args, RUN_ID, SCOPE, CWD, RESULTS_PATH
    _workflow = workflow
    request = workflow.request
    args = request.get("args", {})
    RUN_ID, SCOPE, CWD = request["run_id"], request["scope"], request["cwd"]
    RESULTS_PATH = str(workflow.folder / "results.json")


def phase(name):
    _workflow.current_phase = str(name)
    _workflow.phases.append(str(name))
    _workflow.record("phase")


def log(*values):
    message = " ".join(map(str, values))
    event = _workflow.record("log", message=message)
    line = f"[{event['ts']}] {message}"
    print(line, flush=True)
    if len(line) > 4000 or len(_workflow.logs) == _workflow.logs.maxlen:
        _workflow.truncated = True
    _workflow.logs.append(line[:4000])


def _check(response):
    if response.status_code == 413:
        raise WorkflowError(REQUEST_TOO_LARGE)
    if response.status_code in {502, 503, 504}:
        raise httpx.TransportError(f"HTTP {response.status_code}")
    if not response.is_success:
        raise WorkflowError(f"HTTP {response.status_code}: {response.text[:1000]}")


async def _backoff(start, attempt, error):
    delay = min(0.25 * 2 ** min(attempt, 5), 5)
    if time.monotonic() - start + delay > 90:
        raise WorkflowError(f"Orchestra unavailable: {error}") from error
    await asyncio.sleep(delay)


async def _api_raw(method, path, **kwargs):
    start = time.monotonic()
    attempt = 0
    while True:
        try:
            response = await _workflow.client.request(method, path, **kwargs)
            if response.status_code in {502, 503, 504}:
                raise httpx.TransportError(f"HTTP {response.status_code}")
            return response
        except httpx.TransportError as error:
            await _backoff(start, attempt, error)
            attempt += 1


async def _api(method, path, **kwargs):
    response = await _api_raw(method, path, **kwargs)
    _check(response)
    return response.json()


def _raise_template_http_error(response) -> None:
    code = ""
    message = ""
    try:
        body = response.json()
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                code = str(err.get("code") or body.get("code") or "")
                message = str(err.get("message") or "")
            elif isinstance(err, str):
                code = str(body.get("code") or "")
                message = err
            elif isinstance(body.get("detail"), str):
                message = body["detail"]
    except ValueError:
        pass
    text = message or response.text[:1000]
    detail = f"HTTP {response.status_code}" + (f" ({code})" if code else "") + f": {text}"
    if response.status_code == 409 and code == "TEMPLATE_CHANGED":
        raise _WorkflowTemplateChangedError(detail)
    if response.status_code == 403:
        raise _WorkflowTemplateAccessDeniedError(detail, code=code or "overlay_template_forbidden")
    if response.status_code == 404:
        raise _WorkflowTemplateNotFoundError(detail)
    raise _WorkflowTemplateError(
        detail,
        code=code or "invalid_template",
        status_code=response.status_code,
    )


async def render_template(
    template_id: str,
    inputs_or_task: str | Mapping[str, Any],
    *,
    target_role: str = "worker",
) -> RenderedTemplate:
    """Fetch a worker template via ``GET /api/worker-templates/{id}`` and render inputs cleanly.

    Supports ``template_id`` as ``<id>`` or ``<id>@<sha8>`` version pin, and accepts either a raw
    ``key: value`` task string or a ``dict[str, str | list[str]]`` formatted deterministically.
    Exposes ``accept_criterion`` on the returned ``RenderedTemplate``; workflow children cannot
    spawn with templates that declare a non-empty ``accept_criterion``.
    """
    try:
        tid, pin = worker_templates.parse_template_ref(template_id)
    except worker_templates.WorkerTemplateError as exc:
        raise _WorkflowTemplateError(str(exc), code=exc.code, status_code=exc.status_code) from exc

    ref = f"{tid}@{pin}" if pin else tid
    eff_role = (target_role or "").strip() or "worker"
    response = await _api_raw(
        "GET",
        f"/api/worker-templates/{quote(ref, safe='@')}",
        params={"scope": SCOPE, "target_role": eff_role},
    )
    if not response.is_success:
        _raise_template_http_error(response)

    payload = response.json()
    try:
        rendered_message, raw_task = worker_templates.render_template_payload(payload, inputs_or_task)
    except worker_templates.TemplateInputError as exc:
        raise _WorkflowTemplateInputError(str(exc)) from exc
    except worker_templates.WorkerTemplateError as exc:
        raise _WorkflowTemplateError(str(exc), code=exc.code, status_code=exc.status_code) from exc

    return RenderedTemplate(
        rendered_message=rendered_message,
        template_id=str(payload["id"]),
        sha8=str(payload["sha8"]),
        tier=str(payload["tier"]),
        summary=str(payload.get("summary") or ""),
        inputs=tuple(str(item) for item in (payload.get("inputs") or ())),
        description=str(payload.get("description") or ""),
        owned_dirs=[str(d) for d in (payload.get("owned_dirs") or ())],
        models=[str(m) for m in (payload.get("models") or ())],
        accept_criterion=str(payload.get("accept_criterion") or ""),
        raw_task=raw_task,
    )


def _submitted(receipt):
    state = receipt.get("delivery_state", receipt.get("state", ""))
    if state.startswith(("FAILED", "DELIVERY_UNKNOWN")) or state in {"CANCELLED", "UNKNOWN"}:
        raise WorkflowError(f"delivery {state}: {receipt.get('error')}")
    return state == "SUBMITTED"


def _parse(text, schema):
    block = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    try:
        data = json.loads(block[1] if block else text)
        jsonschema.validate(data, schema)
        return data
    except (ValueError, jsonschema.ValidationError) as error:
        raise SchemaValidationError(str(error)[:800]) from error


class WorkflowAgent:
    def __init__(self, prompt, model, name, schema, timeout, keep_branch, spawn):
        self.prompt, self.model, self.schema = prompt, model, schema
        self.timeout, self.keep_branch, self.spawn = timeout, keep_branch, spawn
        self.lock = asyncio.Lock()
        self.closed = False
        self.session_id = None
        self.cursor = 0
        self.turns = []
        self.branch = ""
        self.candidate_pending = False
        self.candidate_required = False
        slug = re.sub("[^a-z0-9]+", "-", str(name or model).lower()).strip("-")[:26]
        self.name = f"{RUN_ID}-{slug}-{len(_workflow.agents) + 1}"
        self.path = f"/api/sessions/{self.name}"
        _workflow.agents.append(self)

    def __await__(self):
        return self._turn(self.prompt, self.schema, once=True).__await__()

    async def __call__(self, turn_prompt, *, schema=None):
        return await self._turn(turn_prompt, self.schema if schema is None else schema, once=False)

    async def _turn(self, prompt, schema, once):
        async with self.lock:
            if self.closed or not isinstance(prompt, str) or not prompt.strip():
                raise WorkflowError("agent is closed or prompt is empty")
            start = time.monotonic()
            result = WorkflowResult(False, worker_name=self.name, model=self.model, phase=_workflow.current_phase)
            self.turns.append(result)
            _workflow.results.append(result)
            try:
                async with asyncio.timeout(self.timeout):
                    if schema is not None:
                        jsonschema.validators.validator_for(schema).check_schema(schema)
                        prompt += "\nReturn only JSON matching this schema: " + json.dumps(schema)
                    for attempt in range(2):
                        result.text = await self._deliver(prompt)
                        # Replayed or remote turns can still claim success with
                        # only a provider failure. Never send these for JSON repair.
                        if is_request_too_large(banner=result.text):
                            raise WorkflowError(REQUEST_TOO_LARGE)
                        if is_acp_error_banner(result.text):
                            raise WorkflowError(f"provider_error: {result.text.strip()}")
                        if _workflow.request.get("workflow") == "council" and not result.text.strip():
                            raise WorkflowError("empty council response")
                        if schema is None:
                            break
                        try:
                            result.data = _parse(result.text, schema)
                            break
                        except SchemaValidationError as error:
                            if attempt:
                                raise
                            prompt = f"Repair the JSON: {error}. Return only valid JSON for {json.dumps(schema)}"
                    if self.candidate_required:
                        self.candidate_pending = True
                        claim = dict(delivery_id=self.delivery_id,
                                     result_sha256=hashlib.sha256(result.text.encode()).hexdigest())
                        # The runner can be cut between validating a reply and receiving the ACK.
                        # Recovery treats this hint as untrusted and checks the same server logs.
                        atomic_write_json(_workflow.folder / f"candidate-{self.initial_delivery_id}.json", claim)
                        response = await _api("POST", f"/api/workflows/{RUN_ID}/candidate-result",
                                              json=dict(scope=SCOPE, name=self.name, **claim))
                        result.candidate_result_receipt = response["candidate_result_receipt"]
                        self.candidate_pending = False
                    result.ok = True
            except asyncio.CancelledError:
                result.error = "cancelled"
                raise
            except Exception as error:
                result.error = str(error) or type(error).__name__
                failure = error if isinstance(error, WorkflowError) else WorkflowError(result.error)
                failure.result = result
                raise failure
            finally:
                if once or not result.ok:
                    await self._close()
                else:
                    await self._inspect()
                result.elapsed_s = round(time.monotonic() - start, 3)
                _workflow.record("turn", worker=self.name, ok=result.ok, error=result.error)
            return result

    async def _deliver(self, prompt):
        delivery_id = str(uuid.uuid4())
        self.delivery_id = delivery_id
        initial = self.session_id is None
        parent = _workflow.request["parent_name"]
        if initial:
            self.initial_delivery_id = delivery_id
            _workflow.record("worker", worker=self.name, model=self.model)
            info = await _api("POST", "/api/sessions", json=dict(
                self.spawn, name=self.name, scope=SCOPE, parent_name=parent, model=self.model,
                initial_delivery_id=delivery_id, initial_task_title=prompt, planned_initial_turn=True,
                keep_branch=self.keep_branch, use_worktree=True,
            ))
            self.session_id = info["id"]
            self.branch = info.get("branch", "")
            self.turns[-1].branch = self.branch
            delivery_message = info.get("rendered_initial_message") or prompt
        else:
            delivery_message = prompt
        endpoint = "initial-deliveries" if initial else "send"
        receipt = await _api("POST", f"{self.path}/{endpoint}", json={
            "scope": SCOPE, "sender": parent, "delivery_id": delivery_id, "message": delivery_message,
        })
        _submitted(receipt)
        return await self._wait(delivery_id)

    async def _wait(self, delivery_id):
        path = f"/api/message-deliveries/{delivery_id}"
        baseline = self.cursor
        ended_at = None
        text = ""
        text_id = 0
        attempt = 0
        disconnected = None

        def submission(receipt):
            nonlocal baseline, text
            anchor = receipt.get("user_log_id") or 0
            if anchor > baseline:
                baseline = anchor
                if text_id <= baseline:
                    text = ""
            return _submitted(receipt)

        def waiting_for_job(receipt, status=None):
            nonlocal baseline, text, ended_at
            # Live status covers a wait marker still being written. On replay
            # the session may already be idle after a later turn.
            if status == "waiting" or receipt.get("background_wait_log_id", 0) > ended_at:
                baseline, text, ended_at = ended_at, "", None
                return True
            return False

        async def logged_reply(through):
            logs = await _api("GET", self.path + "/logs", params=dict(scope=SCOPE, after_id=baseline))
            return next((row["content"] for row in reversed(logs)
                         if row["type"] == "text" and baseline < row.get("id", through) <= through), "")

        while True:
            final = await _api("GET", path)
            submitted = submission(final)
            if submitted and ended_at is not None and ended_at > baseline and not waiting_for_job(final):
                break
            try:
                params = dict(scope=SCOPE, after_id=self.cursor, delivery_id=delivery_id, limit=1000)
                async with _workflow.client.stream("GET", self.path + "/stream", params=params,
                                                   timeout=httpx.Timeout(30, read=None)) as stream:
                    if not stream.is_success:
                        await stream.aread()
                        _check(stream)
                    async for line in stream.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        event = json.loads(line[5:])
                        if event.get("session_id", self.session_id) != self.session_id:
                            raise WorkflowError("worker session changed")
                        row_id = event.get("id") or 0
                        if row_id and row_id <= max(self.cursor, baseline):
                            continue
                        if row_id:
                            self.cursor = row_id
                            attempt, disconnected = 0, None
                        kind = event.get("type")
                        content = event.get("content", "")
                        if kind == "__delivery":
                            submitted = submission(event)
                        # The server verifies job ownership before issuing proof.
                        # Never reuse progress from before recovery or a job wake.
                        if kind == "user_message" and row_id:
                            detail = event.get("origin_detail") or {}
                            if event.get("origin") == "background_task" or detail.get("subtype") in RESTART_INPUTS:
                                baseline, text, ended_at = row_id, "", None
                        if kind == "text":
                            text, text_id = content, row_id
                        status = event.get("agent_status")
                        if status == "interrupted":
                            raise WorkflowError("interrupted_by_restart")
                        # A submitted receipt plus idle is also visible during
                        # auto-resume. Only a persisted turn end proves completion.
                        terminal = kind == "status" and row_id and TURN_END.match(content)
                        if terminal:
                            if not submitted:
                                submitted = submission(await _api("GET", path))
                            if row_id <= baseline:
                                continue
                            if terminal[1] == REQUEST_TOO_LARGE:
                                self.turns[-1].text = text
                                raise WorkflowError(REQUEST_TOO_LARGE)
                            if event.get("ok") is False or terminal[1] not in SUCCESS_REASONS:
                                if not text and submitted and terminal[1] == "provider_error":
                                    try:
                                        text = await logged_reply(row_id)
                                    except WorkflowError:
                                        pass  # The failed terminal is still authoritative.
                                self.turns[-1].text = text
                                raise WorkflowError(event.get("error") or content)
                            ended_at = row_id
                        if status in {"error", "stopped"}:
                            self.turns[-1].text = text
                            raise WorkflowError(content or "worker failed")
                        if submitted and ended_at is not None and ended_at > baseline:
                            final = await _api("GET", path)
                            if waiting_for_job(final, status):
                                continue
                            break
                    else:
                        raise httpx.RemoteProtocolError("workflow event stream interrupted")
                break
            except httpx.TransportError as error:
                disconnected = disconnected or time.monotonic()
                await _backoff(disconnected, attempt, error)
                attempt += 1
        if final.get("restart_pending"):
            raise WorkflowError("interrupted_by_restart")
        if not submission(final) or ended_at <= baseline:
            raise WorkflowError("worker completion no longer matches delivery")
        self.candidate_required = final.get("candidate_result_required", False)
        return text or await logged_reply(ended_at)

    async def _inspect(self):
        wip = await _api("GET", self.path + "/wip", params={"scope": SCOPE})
        for result in self.turns:
            result.dirty, result.unmerged_commits = wip_fields(wip)
            result.branch = wip.get("branch") or self.branch
            result.head = wip.get("worker_head") or wip.get("head") or (wip.get("readiness") or {}).get("worker_head", "")
        return wip

    async def close(self):
        async with self.lock:
            await self._close()

    async def _close(self):
        if self.closed:
            return
        self.closed = True
        if not self.session_id:
            return
        if self.candidate_pending:
            _workflow.record("cleanup_pending", worker=self.name, error="candidate receipt pending")
            return
        try:
            wip = await self._inspect()
            if wip.get("restart_pending") or wip.get("status") == "interrupted":
                _workflow.record("cleanup_pending", worker=self.name, error="interrupted_by_restart")
                return
            if wip.get("status") == "running":
                await _api("POST", self.path + "/stop", json={"scope": SCOPE})
                wip = await self._inspect()
            if not self.keep_branch and clean_wip(wip):
                await _api("DELETE", self.path, params={"scope": SCOPE})
                for result in self.turns:
                    result.kept = False
        except Exception as error:
            _workflow.record("cleanup_pending", worker=self.name, error=str(error))


def agent(prompt=None, *, model, role="worker", name=None, owned_dirs=None, schema=None,
          keep_branch=False, timeout=1800, effort=None, repo_path=None, base_branch=None,
          auto_task_title=None, task_id=None, model_reason="", template=None):
    if isinstance(prompt, RenderedTemplate):
        if prompt.accept_criterion.strip():
            raise _WorkflowTemplateAccessDeniedError(
                f"workflow children cannot use template '{prompt.template_id}' because it declares "
                "accept_criterion (workflow children do not support task goal/acceptance fields)",
                code="workflow_template_accept_criterion_forbidden",
            )
        if owned_dirs is None and prompt.owned_dirs:
            owned_dirs = list(prompt.owned_dirs)
        prompt = prompt.rendered_message
    title = f"lifecycle=one-shot [workflow {RUN_ID}] {_workflow.request['description']}"
    spawn = dict(role=role, effort=effort, repo_path=repo_path or SCOPE,
                 cwd=repo_path or SCOPE, base_branch=base_branch or "", description=title,
                 auto_task_title=auto_task_title or ("" if task_id else title), task_id=task_id or "",
                 model_reason=model_reason)
    if template:
        spawn["template"] = str(template)
        if owned_dirs is not None:
            spawn["owned_dirs"] = owned_dirs
    else:
        spawn["owned_dirs"] = owned_dirs or []
    return WorkflowAgent(prompt, model, name, schema, timeout, keep_branch, spawn)


async def parallel(items, fn, *, fail_fast=False, max_concurrency=None):
    if max_concurrency is not None and max_concurrency < 1:
        raise ValueError("max_concurrency must be positive")
    slots = asyncio.Semaphore(max_concurrency) if max_concurrency else None

    async def invoke(item):
        try:
            if slots:
                async with slots:
                    return await fn(item)
            return await fn(item)
        except Exception as error:
            if fail_fast:
                raise
            if isinstance(error, WorkflowError) and error.result is not None:
                return error.result
            return WorkflowResult(False, error=str(error) or type(error).__name__)

    tasks = [asyncio.create_task(invoke(item)) for item in items]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def pipeline(items, fn):
    return [await fn(item) for item in items]
