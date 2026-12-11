#!/usr/bin/env python3
"""Operator CLI for isolated Antigravity (Gemini) accounts: list, preflight, status, login.

Accounts are declared in the untracked ``data/provider_accounts.json`` (override:
``ORCHESTRA_PROVIDER_ACCOUNTS_FILE``) with ``"provider": "antigravity"``. Every command
prints one sanitized JSON object and never prints credentials, OAuth tokens, e-mail
addresses or proxy authentication.

    .venv/bin/python scripts/gemini_profile_login.py list
    .venv/bin/python scripts/gemini_profile_login.py preflight --account <id>
    .venv/bin/python scripts/gemini_profile_login.py status --account <id>
    .venv/bin/python scripts/gemini_profile_login.py login --account <id>

``preflight`` is fail-closed: account valid and enabled, private 0700 ``auth_home``
disjoint from every personal home, explicit no-credit settings, the account's own
spawner latch file written, and verified residential egress through the account's
own proxy (``ALLOW_DATACENTER_OAUTH_EGRESS`` is ignored; ``expected_country`` is
enforced). ``login`` runs ``preflight`` first, refuses while Orchestra holds the
account, then runs ``agy acp --login`` with the isolated account environment only
(own HOME/XDG_*/--gemini-dir, own proxy and latch; nothing from the personal
Antigravity home, the shared ACP mux or Orchestra's ``.env``). Agents must not run
``login``.

Exit codes: 0 ok, 2 account config invalid, 3 account disabled, 4 egress refused,
5 agy CLI / login failed or account busy.
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_DISABLED = 3
EXIT_EGRESS = 4
EXIT_AGY = 5

# Only these keys are ever copied from the repository `.env` into this process: the
# account's proxy variable (named by `proxy_env`) and the upstream tunnel port.
_ENV_FILE_KEYS = ("ORCHESTRA_UPSTREAM_PROXY_PORT",)
TOKEN_RELATIVE = Path(".gemini/antigravity-acp/antigravity-oauth-token")
SETTINGS_RELATIVE = Path(".gemini/antigravity-acp/settings.json")
CONFIG_RELATIVE = Path(".gemini/config/config.json")
IPC_LAUNCHER_TARGET = Path("/usr/local/libexec/orchestra-agy-ipc.py")
SPAWNER_SOCK = "/run/orchestra-agy/spawner.sock"


class CliFailure(Exception):
    def __init__(self, code: int, stage: str, message: str):
        super().__init__(message)
        self.code = code
        self.stage = stage


def _sanitize(text: str) -> str:
    from app.secret_mask import mask_secrets

    cleaned = re.sub(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s:]+:[^/@\s]+@", r"\1***:***@", str(text))
    cleaned = re.sub(r"[^@\s'\"]{1,64}@[^@\s'\"]+\.[A-Za-z]{2,63}", "<email>", cleaned)
    return mask_secrets(cleaned)[:600]


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _read_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        from dotenv import dotenv_values
    except ImportError:  # pragma: no cover - python-dotenv is a runtime dependency
        return {}
    return {k: v for k, v in dotenv_values(path).items() if isinstance(v, str)}


def trusted_environment(account, env_file: Path | None) -> dict[str, str]:
    """This process's environment plus the account proxy variable from the service `.env`."""
    env = dict(os.environ)
    if env_file is None:
        return env
    values = _read_env_file(env_file)
    for key in (account.proxy_env, *_ENV_FILE_KEYS):
        if not env.get(key) and values.get(key):
            env[key] = values[key]
    return env


def _load_account(account_id: str):
    from app.provider_accounts import ProviderAccountError, load_provider_accounts, validate_account_id

    try:
        validate_account_id(account_id)
    except ProviderAccountError as exc:
        raise CliFailure(EXIT_CONFIG, "config", str(exc)) from exc
    snapshot = load_provider_accounts()
    account = snapshot.accounts.get(account_id)
    if account is None:
        related = [e for e in snapshot.errors if account_id in e.split(":", 1)[0]]
        detail = "; ".join(related) or f"account {account_id!r} is not declared in {snapshot.path.name}"
        raise CliFailure(EXIT_CONFIG, "config", _sanitize(detail))
    if account.provider != "antigravity":
        raise CliFailure(EXIT_CONFIG, "config", f"account {account_id!r} is a {account.provider} account, not antigravity")
    return account


def _mode(path: Path) -> str:
    return f"{stat.S_IMODE(os.lstat(path).st_mode):04o}"


def _auth_home_report(account) -> tuple[Path, dict]:
    from app.provider_accounts import ProviderAccountError, ensure_account_auth_home

    try:
        home = ensure_account_auth_home(account)
    except (ProviderAccountError, OSError, ValueError) as exc:
        raise CliFailure(EXIT_CONFIG, "auth_home", _sanitize(str(exc))) from exc
    if _mode(home) != "0700":
        raise CliFailure(EXIT_CONFIG, "auth_home", f"auth_home mode is {_mode(home)}, expected 0700")
    token = home / TOKEN_RELATIVE
    report = {"path": str(home), "mode": _mode(home), "credentials_present": token.is_file()}
    if token.is_file():
        report["credentials_mode"] = _mode(token)
    return home, report


def _write_private_json(path: Path, payload: dict) -> None:
    from app.antigravity_auth import atomic_private_write

    atomic_private_write(path, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))


def ensure_no_credit_settings(home: Path) -> dict:
    """Pin `useG1Credits=false` and `userSettings.useAiCredits=false`, keeping other keys.

    The runtime refuses to spawn without both explicit flags; this is the only place
    that writes them (operator setup), never the runtime itself.
    """
    changed = []
    settings_path = home / SETTINGS_RELATIVE
    config_path = home / CONFIG_RELATIVE
    for path in (settings_path, config_path):
        if path.is_symlink():
            raise CliFailure(EXIT_CONFIG, "settings", f"{path.name} must not be a symlink")
    try:
        settings = json.loads(settings_path.read_text()) if settings_path.is_file() else {}
        config = json.loads(config_path.read_text()) if config_path.is_file() else {}
    except (OSError, ValueError) as exc:
        raise CliFailure(EXIT_CONFIG, "settings", f"unreadable Antigravity settings ({type(exc).__name__})") from exc
    if not isinstance(settings, dict) or not isinstance(config, dict):
        raise CliFailure(EXIT_CONFIG, "settings", "Antigravity settings are not JSON objects")
    if settings.get("useG1Credits") is not False:
        settings["useG1Credits"] = False
        _write_private_json(settings_path, settings)
        changed.append("useG1Credits")
    user_settings = config.get("userSettings")
    if not isinstance(user_settings, dict):
        user_settings = {}
    if user_settings.get("useAiCredits") is not False:
        user_settings["useAiCredits"] = False
        config["userSettings"] = user_settings
        _write_private_json(config_path, config)
        changed.append("useAiCredits")
    return {"no_credit_settings": True, "updated": changed}


def _proxy_report(account, env: Mapping[str, str]) -> tuple[str, dict]:
    from app.claude_profiles import describe_proxy_url
    from app.provider_safety import EgressSafetyError, resolve_isolated_account_proxy

    try:
        proxy_url = resolve_isolated_account_proxy(account, env)
    except EgressSafetyError as exc:
        raise CliFailure(EXIT_EGRESS, "proxy", _sanitize(str(exc))) from exc
    report = describe_proxy_url(proxy_url)
    report["source"] = "proxy_url" if account.proxy_url else f"env:{account.proxy_env}"
    return proxy_url, report


def run_preflight(account, env: Mapping[str, str]) -> dict:
    """Fail-closed: enabled, private auth_home, no-credit settings, own latch, verified egress."""
    from app.provider_accounts import is_provider_account_disabled, sync_account_spawner_latch
    from app.provider_safety import EgressSafetyError, ProviderDisabledError, verify_provider_egress

    if is_provider_account_disabled(account.account_id):
        raise CliFailure(EXIT_DISABLED, "latch", f"account {account.account_id!r} is disabled (config flag or ban latch)")
    home, auth_home = _auth_home_report(account)
    settings = ensure_no_credit_settings(home)
    try:
        latch_path = sync_account_spawner_latch(account)
    except (OSError, ValueError) as exc:
        raise CliFailure(EXIT_CONFIG, "latch", f"account spawner latch unavailable ({type(exc).__name__})") from exc
    proxy_url, proxy = _proxy_report(account, env)
    try:
        egress = asyncio.run(verify_provider_egress(
            "antigravity",
            env=env,
            enforce_in_tests=True,
            proxy_url=proxy_url,
            account_id=account.account_id,
            expected_country=account.expected_country,
            require_residential_proxy=True,
        ))
    except ProviderDisabledError as exc:
        raise CliFailure(EXIT_DISABLED, "latch", _sanitize(str(exc))) from exc
    except EgressSafetyError as exc:
        raise CliFailure(EXIT_EGRESS, "egress", _sanitize(str(exc))) from exc
    return {
        "ok": True,
        "account": account.account_id,
        "auth_home": auth_home,
        "settings": settings,
        "spawner_latch": {"path": str(latch_path), "mode": _mode(latch_path)},
        "proxy": proxy,
        "require_residential_proxy": True,
        "egress": {
            key: egress.get(key)
            for key in ("mode", "ip", "country", "asn", "org", "source", "expected_country")
            if key in egress
        },
    }


def run_status(account, env: Mapping[str, str]) -> dict:
    """Preflight plus credential presence only: no token read, refresh or vendor call."""
    preflight = run_preflight(account, env)
    home = Path(preflight["auth_home"]["path"])
    token = home / TOKEN_RELATIVE
    problems = []
    if not token.is_file():
        problems.append("not logged in (no cached Antigravity credential)")
    else:
        if token.is_symlink():
            problems.append("credential is a symlink")
        if _mode(token) != "0600":
            problems.append(f"credential mode is {_mode(token)}, expected 0600")
    report = {
        "ok": not problems,
        "account": account.account_id,
        "logged_in": token.is_file() and not token.is_symlink(),
        "auth_home": preflight["auth_home"],
        "spawner_latch": preflight["spawner_latch"],
        "egress": preflight["egress"],
    }
    if problems:
        report["error"] = "; ".join(problems)
    return report


def _agy_binary(explicit: str | None) -> tuple[str, bool]:
    """(binary, via_ipc_launcher). Production goes through the kernel-killswitch spawner."""
    if explicit:
        return explicit, Path(explicit).resolve() == IPC_LAUNCHER_TARGET
    launcher = Path.home() / ".local/bin/agy.real"
    if launcher.exists() and launcher.resolve() == IPC_LAUNCHER_TARGET:
        return str(launcher), True
    candidate = os.environ.get("ANTIGRAVITY_BIN") or shutil.which("agy") or ""
    if not candidate:
        raise CliFailure(EXIT_AGY, "agy_cli", "agy CLI not found (set --agy-bin or ANTIGRAVITY_BIN)")
    return candidate, False


def _isolated_env(account, env: Mapping[str, str]) -> dict[str, str]:
    from app.backend_antigravity import account_cli_environment
    from app.provider_safety import EgressSafetyError

    try:
        return account_cli_environment(account, base_env=env)
    except EgressSafetyError as exc:
        raise CliFailure(EXIT_EGRESS, "env", _sanitize(str(exc))) from exc


def login_command(binary: str, home: Path) -> list[str]:
    return [
        binary, "acp", "--login", "--disable-telemetry",
        "--gemini-dir", str(home / ".gemini"),
        "--app-data-dir", "antigravity-acp",
    ]


def run_login(account, env: Mapping[str, str], agy_bin: str | None) -> dict:
    preflight = run_preflight(account, env)  # fail-closed BEFORE any OAuth traffic
    home = Path(preflight["auth_home"]["path"])
    binary, via_launcher = _agy_binary(agy_bin)
    child_env = _isolated_env(account, env)
    # The proxy pinned into the child must be the one egress was just verified for.
    if child_env.get("ANTIGRAVITY_PROXY_URL") != _proxy_report(account, env)[0]:
        raise CliFailure(EXIT_EGRESS, "env", "isolated env proxy differs from the verified proxy")
    if via_launcher:
        child_env["ORCHESTRA_AGY_SPAWNER_SOCK"] = SPAWNER_SOCK
    # Refuse while Orchestra's ACP owner holds this account (its lifetime lock).
    lock_fd = os.open(home / ".orchestra-acp.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise CliFailure(EXIT_AGY, "busy", "account is in use by Orchestra; stop its sessions first") from exc
        try:
            completed = subprocess.run(
                login_command(binary, home), env=child_env, cwd=str(home), check=False,
            )
        except OSError as exc:
            raise CliFailure(EXIT_AGY, "agy_cli", f"agy login failed to start: {type(exc).__name__}") from exc
    finally:
        os.close(lock_fd)
    if completed.returncode != 0:
        raise CliFailure(EXIT_AGY, "agy_cli", f"agy login exited with {completed.returncode}")
    status = run_status(account, env)
    status["login_exit_code"] = completed.returncode
    status["via_ipc_launcher"] = via_launcher
    return status


def run_list() -> dict:
    from app.provider_accounts import account_logged_in, is_provider_account_disabled, load_provider_accounts

    snapshot = load_provider_accounts()
    accounts = [a for _, a in sorted(snapshot.accounts.items()) if a.provider == "antigravity"]
    return {
        "ok": not snapshot.errors,
        "file": str(snapshot.path),
        "accounts": [
            {
                "account": a.account_id,
                "display_name": a.display_name,
                "badge": a.badge,
                "disabled": is_provider_account_disabled(a.account_id),
                "logged_in": account_logged_in(a),
                "models": [f"{a.account_id}/{m.underlying}" for m in a.models],
                "default_model": f"{a.account_id}/{a.default_model}",
                "allow_dashboard": a.allow_dashboard,
                "allow_agents": a.allow_agents,
                "allowed_scopes": list(a.allowed_scopes),
                "require_residential_proxy": True,
                "expected_country": a.expected_country,
                "use_external_mux": False,
            }
            for a in accounts
        ],
        "errors": [_sanitize(e) for e in snapshot.errors],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Isolated Antigravity (Gemini) account operator CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="show configured Antigravity accounts and validation errors")
    for name in ("preflight", "status", "login"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--account", required=True)
        cmd.add_argument(
            "--env-file", default=str(REPO_ROOT / ".env"),
            help="service .env to read ONLY the account proxy variable from ('' to skip)",
        )
        if name == "login":
            cmd.add_argument("--agy-bin", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "list":
            payload = run_list()
            _emit({"command": "list", **payload})
            return EXIT_OK if payload["ok"] else EXIT_CONFIG
        account = _load_account(args.account)
        env = trusted_environment(account, Path(args.env_file) if args.env_file else None)
        if args.command == "preflight":
            payload = run_preflight(account, env)
        elif args.command == "status":
            payload = run_status(account, env)
        else:
            payload = run_login(account, env, args.agy_bin)
        _emit({"command": args.command, **payload})
        return EXIT_OK if payload.get("ok") else EXIT_AGY
    except CliFailure as failure:
        _emit({
            "command": args.command,
            "ok": False,
            "account": getattr(args, "account", None),
            "stage": failure.stage,
            "error": _sanitize(str(failure)),
        })
        return failure.code


if __name__ == "__main__":
    sys.exit(main())
