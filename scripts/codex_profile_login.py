#!/usr/bin/env python3
"""Operator-only isolated Codex OAuth setup. All reports are sanitized JSON.

    .venv/bin/python scripts/codex_profile_login.py --account team-codex --preflight
    .venv/bin/python scripts/codex_profile_login.py --account team-codex --login --device-auth
    .venv/bin/python scripts/codex_profile_login.py --account team-codex --status

Set the account's proxy variable in the operator environment if it has no proxy_url.
Preflight and login can start without credentials. Status and completed login require them.
The CLI handles interactive prompts on stderr.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import provider_accounts as accounts
from app import provider_safety as safety


def run_preflight(account, *, require_auth: bool = False) -> tuple[dict, dict[str, str]]:
    if accounts.is_provider_account_disabled(account.account_id):
        raise safety.ProviderDisabledError("disabled")
    env = safety.build_isolated_codex_env(account)
    present = accounts.account_logged_in(account)
    if present or require_auth:
        accounts.verify_codex_account_auth(account)
    egress = asyncio.run(safety.verify_provider_egress(
        "codex", account_id=account.account_id, proxy_url=env["CODEX_PROXY_URL"],
        enforce_in_tests=True,
    ))
    if accounts.require_provider_account(account.account_id, provider="codex") != account:
        raise accounts.ProviderAccountError("account changed during preflight")
    country = egress.get("country") or ""
    return {
        "ok": True, "account": account.account_id, "logged_in": present,
        "country": country if accounts.COUNTRY_RE.fullmatch(country) else "",
        "workspace_checked": bool(present and account.expected_workspace_id),
        "plan_checked": bool(present and account.expected_plan_type),
    }, env


def run_login(account, *, device_auth: bool) -> dict:
    _, env = run_preflight(account)
    cmd = [os.environ.get("CODEX_BIN") or "codex", "login", *accounts.CODEX_OAUTH_ARGS]
    if device_auth:
        cmd.append("--device-auth")
    result = subprocess.run(cmd, env=env, cwd=account.auth_home, stdout=sys.stderr, check=False)
    if result.returncode:
        return {"ok": False, "error": "Codex login failed", "login_exit_code": result.returncode}
    report, _ = run_preflight(account, require_auth=True)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage isolated Codex OAuth credentials")
    parser.add_argument("--account", required=True)
    actions = parser.add_mutually_exclusive_group(required=True)
    for action in ("preflight", "status", "login"):
        actions.add_argument(f"--{action}", dest="action", action="store_const", const=action)
    parser.add_argument("--device-auth", action="store_true", help="use device authorization for login")
    parser.add_argument("--json", action="store_true", help="JSON is the default output format")
    args = parser.parse_args(argv)
    if args.device_auth and args.action != "login":
        parser.error("--device-auth requires --login")
    try:
        account = accounts.require_provider_account(args.account, provider="codex")
        if args.action == "login":
            report = run_login(account, device_auth=args.device_auth)
        else:
            report, _ = run_preflight(account, require_auth=args.action == "status")
        code = 0 if report["ok"] else 5
    except safety.ProviderDisabledError:
        code, report = 3, {"ok": False, "error": "account disabled"}
    except safety.EgressSafetyError:
        code, report = 4, {"ok": False, "error": "residential proxy or country verification failed"}
    except accounts.CodexAuthError as exc:
        code, report = 2, {"ok": False, "error": str(exc)}
    except accounts.ProviderAccountError:
        code, report = 2, {"ok": False, "error": "invalid Codex account or home"}
    except (OSError, ValueError):
        code, report = 5, {"ok": False, "error": "Codex login or account preparation failed"}
    print(json.dumps({"command": args.action, **report}, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
