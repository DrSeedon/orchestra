"""Private, opt-in failure notices for the local handoff inbox."""
from __future__ import annotations

import asyncio
import logging
import os

import httpx

logger = logging.getLogger(__name__)
DEFAULT_INBOX = "http://127.0.0.1:18081/inbox"
BACKOFF = (0.25, 1.0)


def enabled() -> bool:
    return os.getenv("ORCHESTRA_KESHA_HANDOFF_FAILED_CALLBACKS", "0").strip().lower() in {
        "1", "true", "yes", "on",
    }


def loopback_url(value: str, *, inbox: bool = True) -> httpx.URL:
    """Validate with the transport's parser, then pin localhost to a literal."""
    url = httpx.URL(value)
    if (url.scheme not in {"http", "https"} or url.host not in {"127.0.0.1", "::1", "localhost"}
            or url.userinfo or url.query or url.fragment
            or url.path.rstrip("/") not in ({"", "/inbox"} if inbox else {""})):
        raise ValueError("expected a direct loopback URL")
    return url.copy_with(host="127.0.0.1" if url.host == "localhost" else url.host,
                         path="/inbox" if inbox else "/")


def accepted(response: httpx.Response) -> bool:
    if response.status_code != 200:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("ok") is True


async def notify(row, *, still_pending) -> str | None:
    if not enabled():
        logger.debug("Handoff failure callbacks disabled")
        return None
    key = row["delivery_id"]
    token = os.getenv("KESHA_INBOX_TOKEN") or os.getenv("INTERNAL_TOKEN")
    try:
        url = loopback_url(os.getenv("KESHA_INBOX_URL") or os.getenv("ORCHESTRA_KESHA_INBOX_URL")
                           or DEFAULT_INBOX)
    except (ValueError, httpx.InvalidURL):
        logger.error("Handoff %s rejected unsafe inbox URL", key)
        return "dead"
    if not token or type(row["reply_chat_id"]) is not int or row["reply_chat_id"] <= 0:
        logger.error("Handoff %s missing valid destination or credentials", key)
        return "dead"
    # Provider errors can contain prompts, credentials or local paths.
    payload = {
        "kind": "handoff_failed", "event_id": f"handoff-failed:{key}",
        "chat_id": row["reply_chat_id"], "sender": row["target_name"] or "orchestra",
        "message": ("Не удалось передать запрос агенту: он не начал его выполнять. Попробуйте отправить запрос ещё раз."
                    if row["state"] == "FAILED_BEFORE_SUBMIT"
                    else "Агент получил запрос, но работа прервалась до отправки ответа. "
                         "Часть действий могла выполниться — проверьте результат, прежде чем повторять запрос."),
    }
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5) as client:
        for attempt, delay in enumerate((0, *BACKOFF), 1):
            if delay:
                await asyncio.sleep(delay)
            if not enabled() or not await still_pending():
                return None
            try:
                response = await client.post(url, json=payload, headers={"Authorization": f"Bearer {token}"})
            except httpx.TransportError as exc:
                reason = type(exc).__name__
            else:
                if accepted(response):
                    return "failed_notified"
                status = response.status_code
                if status != 429 and not 500 <= status < 600:
                    logger.error("Handoff %s failure notice rejected or invalid ack (HTTP %d)", key, status)
                    return "dead"
                reason = f"HTTP {status}"
            logger.warning("Handoff %s failure notice attempt %d failed (%s)", key, attempt, reason)
    logger.error("Handoff %s failure notice retries exhausted", key)
    return "dead"
