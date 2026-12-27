#!/usr/bin/env python3
"""Send an authenticated reply directly to Kesha's local HTTP inbox (127.0.0.1:18081/inbox)."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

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


def _inbox_url() -> str:
    url = (_load_env_value("KESHA_INBOX_URL") or "http://127.0.0.1:18081/inbox").rstrip("/")
    if not url.endswith("/inbox"):
        url += "/inbox"
    return url


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Send a message to Kesha's HTTP inbox")
    parser.add_argument("--sender", required=True, help="Sender agent name (e.g. University-orchestrator)")
    parser.add_argument("--message", default="", help="Reply text (or pipe via stdin)")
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

    token = _load_env_value("KESHA_INBOX_TOKEN") or _load_env_value("INTERNAL_TOKEN")
    if not token:
        print("error: INTERNAL_TOKEN / KESHA_INBOX_TOKEN not found", file=sys.stderr)
        return 1

    url = _inbox_url()
    payload = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            print(f"OK {resp.status}: {body}")
            return 0
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        print(f"HTTP {exc.code}: {body}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
