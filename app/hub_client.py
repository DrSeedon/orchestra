"""Small client for the Relay Hub's official streamable HTTP MCP endpoint."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import httpx

from app.antigravity_acp import is_request_too_large

PROTOCOL_VERSION = "2025-06-18"
DEFAULT_INSTANCE = "claudeAgent"
DEFAULT_MODEL = "claude-sonnet-5-5"
CLIENT_INFO = {"name": "orchestra", "version": "1.0.0"}


def _invalid_params(detail: str) -> bool:
    return any(marker in detail.lower() for marker in (
        "invalid argument", "invalid_argument", "invalid params", "invalid_params",
        "validation", "expected value", "-32602"))


class HubError(RuntimeError):
    """A safe-to-display Hub transport or protocol error."""

    def __init__(self, message: str, *, retryable: bool = False,
                 invalid_params: bool = False, remote_code: str = "",
                 remote_resource_id: str = ""):
        super().__init__(message)
        # Retry only read operations: a failed send may already have reached the hub.
        self.retryable = retryable
        # A rejected payload says nothing about whether the existing thread is usable.
        self.invalid_params = invalid_params
        self.remote_code = remote_code
        self.remote_resource_id = remote_resource_id


def _missing_thread_id(detail: str, requested_id: object) -> str:
    if not isinstance(requested_id, str) or not requested_id:
        return ""
    try:
        payload = json.loads(detail)
    except (TypeError, json.JSONDecodeError):
        return ""
    if (not isinstance(payload, dict)
            or payload.get("_tag") != "OrchestratorMcpFailure"
            or payload.get("code") != "thread_not_found"):
        return ""
    message = payload.get("message")
    prefix, suffix = "Thread ", " is no longer available."
    if (not isinstance(message, str) or not message.startswith(prefix)
            or not message.endswith(suffix)):
        return ""
    resource_id = message[len(prefix):-len(suffix)]
    return resource_id if resource_id == requested_id else ""


class HubClient:
    def __init__(self, base_url: str, token: str, *, timeout: float = 30.0,
                 client: httpx.AsyncClient | None = None):
        if not base_url.strip():
            raise ValueError("ORCHESTRA_HUB_MCP_BASE is required")
        if not token.strip():
            raise ValueError("ORCHESTRA_HUB_MCP_TOKEN is required")
        self.base_url = base_url.rstrip("/") + "/mcp"
        self._token = token
        self._timeout = timeout
        self._client = client
        self._owns_client = client is None
        self._session_id: str | None = None
        self._next_id = 1
        self._initialized = False
        self._initialize_lock = asyncio.Lock()

    @classmethod
    def from_env(cls) -> "HubClient":
        # ORCHESTRA_HUB_MCP_TOKEN_FILE is re-read on every construction, so a token renewed on
        # disk (30-day OAuth) reaches the next hub turn without a restart.
        token = os.environ.get("ORCHESTRA_HUB_MCP_TOKEN", "")
        token_file = os.environ.get("ORCHESTRA_HUB_MCP_TOKEN_FILE", "").strip()
        if not token and token_file:
            try:
                token = Path(token_file).read_text().strip()
            except OSError:
                token = ""
        return cls(os.environ.get("ORCHESTRA_HUB_MCP_BASE", ""), token)

    async def __aenter__(self) -> "HubClient":
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _post(self, message: dict[str, Any], *,
                    _retry_session: bool = True) -> tuple[dict[str, Any] | None, httpx.Headers]:
        if self._client is None:
            raise HubError("Hub client must be used as an async context manager")
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        session_id = self._session_id
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        try:
            response = await self._client.post(self.base_url, headers=headers, json=message)
        except httpx.HTTPError as exc:
            raise HubError(
                f"Hub MCP request failed: {type(exc).__name__}",
                retryable=isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError,
                                           httpx.ConnectError, httpx.TimeoutException)),
            ) from None
        if response.status_code == 413:
            raise HubError("Hub MCP returned HTTP 413", invalid_params=True)
        if response.status_code >= 400:
            body = response.text
            session_expired = "Mcp-Session-Id" in headers and (
                response.status_code == 404 or (
                    response.status_code == 400 and
                    any(marker in body.lower() for marker in ("session", "not initialized"))))
            if session_expired:
                if self._session_id == session_id:
                    self._session_id = None
                    self._initialized = False
                if _retry_session:
                    await self.initialize()
                    return await self._post(message, _retry_session=False)
            # Redact before truncating: slicing a token first could expose its prefix.
            detail = self._redact(body)[:300]
            raise HubError(
                f"Hub MCP returned HTTP {response.status_code}: {detail}",
                retryable=session_expired or 500 <= response.status_code < 600,
                invalid_params=response.status_code in (400, 422) and _invalid_params(body),
            )
        # A late response from an old session must not overwrite a renewed session.
        if self._session_id == session_id:
            self._session_id = response.headers.get("Mcp-Session-Id", session_id)
        if not response.content:
            return None, response.headers
        content_type = response.headers.get("content-type", "")
        if "text/event-stream" in content_type:
            data = [line[5:].strip() for line in response.text.splitlines()
                    if line.startswith("data:") and line[5:].strip() != "[DONE]"]
            if not data:
                return None, response.headers
            raw = data[-1]
        else:
            raw = response.text
        try:
            result = json.loads(raw)
        except json.JSONDecodeError:
            raise HubError("Hub MCP returned invalid JSON") from None
        if not isinstance(result, dict):
            raise HubError("Hub MCP returned an invalid JSON-RPC response")
        if result.get("error"):
            error = result["error"]
            if is_request_too_large(error=error):
                raise HubError("Hub MCP returned HTTP 413", invalid_params=True)
            raise HubError(f"Hub MCP error {error.get('code', 'unknown')}: "
                                 f"{self._redact(str(error.get('message', 'request failed')))}",
                                 invalid_params=error.get("code") == -32602)
        return result, response.headers

    async def initialize(self) -> None:
        if self._initialized:
            return
        async with self._initialize_lock:
            if self._initialized:
                return
            self._session_id = None  # Discard any session left by an interrupted handshake.
            request_id = self._next_id
            self._next_id += 1
            result, _ = await self._post({
                "jsonrpc": "2.0", "id": request_id, "method": "initialize",
                "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                           "clientInfo": CLIENT_INFO},
            }, _retry_session=False)
            if not result or result.get("id") != request_id or not isinstance(result.get("result"), dict):
                raise HubError("Hub MCP initialize handshake failed")
            await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"},
                             _retry_session=False)
            self._initialized = True

    async def tool_call(self, name: str, arguments: dict[str, Any]) -> Any:
        await self.initialize()
        request_id = self._next_id
        self._next_id += 1
        response, _ = await self._post({
            "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        if not response or response.get("id") != request_id:
            raise HubError(f"Hub MCP {name} returned no result")
        result = response.get("result")
        if not isinstance(result, dict):
            raise HubError(f"Hub MCP {name} returned an invalid result")
        if result.get("isError"):
            detail = " ".join(item.get("text", "") for item in result.get("content", [])
                               if isinstance(item, dict))
            if (is_request_too_large(error=result.get("structuredContent"))
                    or is_request_too_large(error=detail)):
                raise HubError("Hub tool returned HTTP 413", invalid_params=True)
            missing_thread = (_missing_thread_id(detail, arguments.get("threadId"))
                              if name == "t3_thread_read" else "")
            raise HubError(f"Hub tool {name} failed: "
                                 f"{self._redact(detail) if detail else 'tool error'}",
                                 invalid_params=_invalid_params(detail),
                                 remote_code="thread_not_found" if missing_thread else "",
                                 remote_resource_id=missing_thread)
        if "structuredContent" in result:
            return self._redact_value(result["structuredContent"])
        content = result.get("content", [])
        texts = [item["text"] for item in content if isinstance(item, dict) and
                 item.get("type") == "text" and isinstance(item.get("text"), str)]
        if len(texts) == 1:
            try:
                return self._redact_value(json.loads(texts[0]))
            except json.JSONDecodeError:
                return self._redact(texts[0])
        return [self._redact(item) for item in texts]

    def _redact(self, text: str) -> str:
        return text.replace(self._token, "[redacted]") if self._token else text

    def _redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._redact(value)
        if isinstance(value, list):
            return [self._redact_value(item) for item in value]
        if isinstance(value, dict):
            return {key: self._redact_value(item) for key, item in value.items()}
        return value

    async def run(self, prompt: str, *, title: str = "Orchestra task",
                  timeout_ms: int = 300_000, wait_slice_ms: int = 10_000,
                  instance: str | None = None, model: str | None = None,
                  effort: str | None = None) -> str:
        if not prompt.strip():
            raise ValueError("prompt is required")
        if timeout_ms <= 0 or wait_slice_ms <= 0:
            raise ValueError("timeouts must be positive")
        selection: dict[str, Any] = {
            "instanceId": instance or os.environ.get("ORCHESTRA_HUB_MCP_INSTANCE") or DEFAULT_INSTANCE,
            "model": model or os.environ.get("ORCHESTRA_HUB_MCP_MODEL") or DEFAULT_MODEL,
        }
        if effort:
            option_key = "effort" if selection["instanceId"] == "claudeAgent" else "reasoningEffort"
            selection["options"] = {option_key: effort}
        launched = await self.tool_call("t3_thread_launch", {
            "title": title, "message": prompt, "scratch": True,
            "runtimeMode": "approval-required", "modelSelection": selection,
        })
        thread_id = launched.get("threadId") if isinstance(launched, dict) else None
        if not isinstance(thread_id, str) or not thread_id:
            raise HubError("Hub launch returned no threadId")
        remaining = timeout_ms
        while remaining > 0:
            current_wait = min(wait_slice_ms, remaining)
            waited = await self.tool_call("t3_thread_wait", {
                "threadId": thread_id, "timeoutMs": current_wait,
            })
            if not isinstance(waited, dict) or not waited.get("timedOut"):
                break
            remaining -= current_wait
        else:
            raise HubError(f"Hub thread {thread_id} timed out")
        read_result = await self.tool_call("t3_thread_read", {
            "threadId": thread_id, "view": "messages", "limit": 100,
        })
        reply = _last_assistant_text(read_result)
        if reply is None:
            raise HubError("Hub thread has no assistant reply")
        await self.tool_call("t3_thread_organize", {"threadId": thread_id, "action": "archive"})
        return self._redact(reply)

    async def send_follow_up(self, thread_id: str, message: str) -> Any:
        if not thread_id.strip() or not message.strip():
            raise ValueError("thread_id and message are required")
        return await self.tool_call("t3_thread_send", {
            "threadId": thread_id, "message": message, "mode": "queue",
        })


def _last_assistant_text(value: Any, run_id: str | None = None) -> str | None:
    items = value.get("items", value.get("messages", [])) if isinstance(value, dict) else value
    if isinstance(items, dict):
        items = items.get("items", [])
    if not isinstance(items, list):
        return None
    for item in reversed(items):
        if not isinstance(item, dict) or item.get("createdBy") == "user" or item.get("role") == "user":
            continue
        # Live shape: user messages sent over MCP also say createdBy "agent"; `type` tells them apart.
        if item.get("type") not in (None, "assistant_message"):
            continue
        if run_id is not None and item.get("runId") != run_id:
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            content = item.get("content")
            if isinstance(content, list):
                text = "".join(
                    part["text"] for part in content
                    if isinstance(part, dict) and part.get("type") == "text"
                    and isinstance(part.get("text"), str)
                )
        if isinstance(text, str) and text.strip():
            return text
    return None
