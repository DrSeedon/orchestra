#!/usr/bin/env python3
"""Send an authenticated reply directly to Kesha's local HTTP inbox (127.0.0.1:18081/inbox)."""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

import httpx

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.kesha_handoff_callback import DEFAULT_INBOX, accepted, loopback_url

ENV_PATH = Path(__file__).resolve().parents[1] / ".env"


def _load_env_value(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    if ENV_PATH.exists():
        for raw in ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    return ""


def _ack_reply(client, sender, key, chat_id):
    """The inbox already accepted the answer. An ack failure must not resend it."""
    try:
        token = _load_env_value("INTERNAL_TOKEN")
        if not token:
            raise ValueError("missing internal credentials")
        base = loopback_url(_load_env_value("ORCHESTRA_URL") or "http://127.0.0.1:8888", inbox=False)
        response = client.post(
            base.join(f"/api/sessions/{quote(sender, safe='')}/send"),
            headers={"Authorization": f"Bearer {token}", "X-Orchestra-Kesha-Handoff": "1"},
            json={"message_kind": "kesha_reply_ack", "delivery_id": key,
                  "chat_id": chat_id, "message": "", "scope": ""},
            timeout=3,
        )
        if not accepted(response):
            print(f"warning: reply ack failed (HTTP {response.status_code})", file=sys.stderr)
    except (OSError, ValueError, httpx.HTTPError, httpx.InvalidURL) as exc:
        print(f"warning: reply ack failed ({type(exc).__name__})", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Send a message to Kesha's HTTP inbox")
    parser.add_argument("--sender", required=True, help="Sender agent name")
    parser.add_argument("--message", default="", help="Reply text (or pipe via stdin)")
    parser.add_argument("--handoff-id", help="Receipt UUID for a correlated reply")
    parser.add_argument("--chat-id", default=None, help='Forward <id> or all as JSON "chat_id"')
    parser.add_argument("--to", default=None, help='Forward <alias|id|all> as JSON "target"')
    args = parser.parse_args(argv)

    message = args.message.strip()
    if not message and not sys.stdin.isatty():
        message = sys.stdin.read().strip()
    if not message:
        print("error: empty message (pass --message or pipe stdin)", file=sys.stderr)
        return 2

    payload_obj: dict[str, object] = {"sender": args.sender, "message": message}
    if args.chat_id is not None:
        raw_chat_id = args.chat_id.strip()
        if raw_chat_id.lower() == "all":
            payload_obj["chat_id"] = "all"
        elif re.fullmatch(r"-?\d+", raw_chat_id):
            try:
                payload_obj["chat_id"] = int(raw_chat_id)
            except ValueError:
                print("error: --chat-id is too long", file=sys.stderr)
                return 2
        else:
            print("error: --chat-id must be an integer or all", file=sys.stderr)
            return 2
    if args.to is not None:
        target = args.to.strip()
        if not target:
            print("error: --to requires a non-empty target", file=sys.stderr)
            return 2
        payload_obj["target"] = target

    if args.handoff_id is not None:
        chat_id = payload_obj.get("chat_id")
        if type(chat_id) is not int or not 0 < chat_id < 2**63 or args.to is not None:
            print("error: --handoff-id requires one positive --chat-id without --to", file=sys.stderr)
            return 2
        try:
            key = str(UUID(args.handoff_id))
        except ValueError:
            print("error: --handoff-id must be a UUID", file=sys.stderr)
            return 2
        digest = hashlib.sha256(f"{chat_id}\n{message}".encode()).hexdigest()[:16]
        payload_obj["event_id"] = f"kesha-reply:{key}:{digest}"

    token = _load_env_value("KESHA_INBOX_TOKEN") or _load_env_value("INTERNAL_TOKEN")
    if not token:
        print("error: INTERNAL_TOKEN / KESHA_INBOX_TOKEN not found", file=sys.stderr)
        return 1

    try:
        url = loopback_url(_load_env_value("KESHA_INBOX_URL")
                           or _load_env_value("ORCHESTRA_KESHA_INBOX_URL") or DEFAULT_INBOX)
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=10) as client:
            response = client.post(url, json=payload_obj, headers={"Authorization": f"Bearer {token}"})
            if not response.is_success or (args.handoff_id is not None and not accepted(response)):
                print(f"HTTP {response.status_code}: {response.text}", file=sys.stderr)
                return 1
            if args.handoff_id is not None:
                _ack_reply(client, args.sender, key, chat_id)
            print(f"OK {response.status_code}: {response.text}")
            return 0
    except (ValueError, httpx.HTTPError, httpx.InvalidURL) as exc:
        print(f"ERROR: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
