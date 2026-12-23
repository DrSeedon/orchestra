#!/usr/bin/env python3
"""Operator CLI for isolated Claude profiles: list, preflight, status, login.

Profiles are declared in the untracked ``data/claude_profiles.json`` (override:
``ORCHESTRA_CLAUDE_PROFILES_FILE``). Every command prints one sanitized JSON object
and never prints credentials, OAuth tokens, e-mail addresses or proxy authentication.

    .venv/bin/python scripts/claude_profile_login.py list
    .venv/bin/python scripts/claude_profile_login.py preflight --profile <id>
    .venv/bin/python scripts/claude_profile_login.py status --profile <id>
    .venv/bin/python scripts/claude_profile_login.py login --profile <id> [--email <addr>]

``login`` runs ``preflight`` first and aborts on any failure (fail-closed); the OAuth
exchange then runs with the minimal isolated environment only: the profile's
``CLAUDE_CONFIG_DIR`` and its verified residential proxy. Agents must not run ``login``.

Exit codes: 0 ok, 2 profile config invalid, 3 profile disabled, 4 egress refused,
5 Claude CLI / account check failed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_DISABLED = 3
EXIT_EGRESS = 4
EXIT_CLAUDE = 5

_DISABLED_PROFILES_KEY = "ORCHESTRA_DISABLED_CLAUDE_PROFILES"
_BOOTSTRAP_ENV_KEYS = (
    "ORCHESTRA_DB_PATH",
    "ORCHESTRA_DISABLED_PROVIDERS_FILE",
    _DISABLED_PROFILES_KEY,
    "ORCHESTRA_PROVIDER_ACCOUNTS_FILE",
    "ORCHESTRA_CLAUDE_PROFILES_FILE",
)
_TUNNEL_PORT_KEY = "ORCHESTRA_UPSTREAM_PROXY_PORT"
_STATUS_FIELDS = ("loggedIn", "authMethod", "apiProvider", "subscriptionType", "analyticsDisabled")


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


def _read_env_file(
    path: Path, keys: tuple[str, ...], *, missing_ok: bool = False,
) -> dict[str, str] | None:
    """Read literal values so an allowed key cannot expand an unrelated variable."""
    from dotenv.parser import parse_stream

    try:
        if missing_ok:
            try:
                path.lstat()
            except FileNotFoundError:
                return None
        if not path.is_file():
            raise OSError
        with path.open(encoding="utf-8") as stream:
            values = {}
            for entry in parse_stream(stream):
                if entry.error:
                    raise CliFailure(EXIT_CONFIG, "env_file", "invalid entry in environment file")
                if entry.key in keys and entry.value is not None:
                    values[entry.key] = entry.value
    except (OSError, UnicodeError) as exc:
        raise CliFailure(EXIT_CONFIG, "env_file", "cannot read environment file") from exc
    if any("\x00" in value or "${" in value for value in values.values()):
        raise CliFailure(EXIT_CONFIG, "env_file", "selected environment file values must be literal")
    return values


@contextmanager
def _bootstrap_environment(values: Mapping[str, str]):
    """Expose approved values to registry and latch readers for this command."""
    previous = {}
    try:
        for key in _BOOTSTRAP_ENV_KEYS:
            value = values.get(key)
            if not value:
                continue
            inherited = os.environ.get(key)
            if inherited and key != _DISABLED_PROFILES_KEY:
                continue
            previous[key] = inherited
            os.environ[key] = f"{inherited},{value}" if inherited else value
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def trusted_environment(
    profile, env_file: Path | None = None, *, values: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Add the selected profile's proxy and tunnel port to the command environment."""
    env = dict(os.environ)
    keys = (profile.proxy_env, _TUNNEL_PORT_KEY)
    if values is None and env_file is not None:
        values = _read_env_file(env_file, keys, missing_ok=True)
    if values is None:
        return env
    for key in keys:
        if not env.get(key) and values.get(key):
            env[key] = values[key]
    return env


def _load_profile(profile_id: str):
    from app.claude_profiles import ClaudeProfileError, load_claude_profiles, validate_profile_id

    try:
        validate_profile_id(profile_id)
    except ClaudeProfileError as exc:
        raise CliFailure(EXIT_CONFIG, "config", str(exc)) from exc
    snapshot = load_claude_profiles()
    profile = snapshot.profiles.get(profile_id)
    if profile is None:
        related = [
            e for e in snapshot.errors
            if e.startswith(f"profile {profile_id}:")
            or (e.startswith("profiles ") and profile_id in e.split(":", 1)[0].split())
        ]
        detail = "; ".join(related) or f"profile {profile_id!r} is not declared in {snapshot.path.name}"
        raise CliFailure(EXIT_CONFIG, "config", detail)
    return profile


def _config_dir_report(profile) -> dict:
    from app.claude_profiles import ClaudeProfileError, ensure_isolated_config_dir

    try:
        path = ensure_isolated_config_dir(profile)
    except (ClaudeProfileError, OSError) as exc:
        raise CliFailure(EXIT_CONFIG, "config_dir", _sanitize(str(exc))) from exc
    mode = stat.S_IMODE(os.lstat(path).st_mode)
    if mode != 0o700:
        raise CliFailure(EXIT_CONFIG, "config_dir", f"config_dir mode is {mode:04o}, expected 0700")
    credentials = path / ".credentials.json"
    report = {"path": str(path), "mode": f"{mode:04o}", "credentials_present": credentials.is_file()}
    if credentials.is_file():
        report["credentials_mode"] = f"{stat.S_IMODE(os.lstat(credentials).st_mode):04o}"
    return report


def _proxy_report(profile, env: Mapping[str, str]) -> tuple[str, dict]:
    from app.claude_profiles import ClaudeProfileError, describe_proxy_url, resolve_profile_proxy_url

    try:
        proxy_url = resolve_profile_proxy_url(profile, env=env)
    except ClaudeProfileError as exc:
        raise CliFailure(EXIT_EGRESS, "proxy", str(exc)) from exc
    report = describe_proxy_url(proxy_url)
    report["source"] = "proxy_url" if profile.proxy_url else f"env:{profile.proxy_env}"
    return proxy_url, report


def run_preflight(profile, env: Mapping[str, str]) -> dict:
    """Fail-closed: profile enabled, safe 0700 config dir, verified residential egress."""
    from app.claude_profiles import is_claude_profile_disabled
    from app.provider_safety import EgressSafetyError, ProviderDisabledError, verify_provider_egress

    if is_claude_profile_disabled(profile.profile_id):
        raise CliFailure(EXIT_DISABLED, "latch", f"profile {profile.profile_id!r} is disabled (config flag or ban latch)")
    config_dir = _config_dir_report(profile)
    proxy_url, proxy = _proxy_report(profile, env)
    try:
        egress = asyncio.run(verify_provider_egress(
            "claude",
            env=env,
            enforce_in_tests=True,
            proxy_url=proxy_url,
            profile_id=profile.profile_id,
            expected_country=profile.expected_country,
            require_residential_proxy=profile.require_residential_proxy,
        ))
    except ProviderDisabledError as exc:
        raise CliFailure(EXIT_DISABLED, "latch", _sanitize(str(exc))) from exc
    except EgressSafetyError as exc:
        raise CliFailure(EXIT_EGRESS, "egress", _sanitize(str(exc))) from exc
    return {
        "ok": True,
        "profile": profile.profile_id,
        "config_dir": config_dir,
        "proxy": proxy,
        "require_residential_proxy": profile.require_residential_proxy,
        "egress": {
            key: egress.get(key)
            for key in ("mode", "ip", "country", "asn", "org", "source", "expected_country")
            if key in egress
        },
    }


def _claude_binary(explicit: str | None) -> str:
    candidate = explicit or os.environ.get("CLAUDE_CLI_PATH") or shutil.which("claude") or ""
    if not candidate:
        raise CliFailure(EXIT_CLAUDE, "claude_cli", "claude CLI not found (set --claude-bin or CLAUDE_CLI_PATH)")
    return candidate


def _isolated_env(profile, env: Mapping[str, str]) -> dict[str, str]:
    from app.provider_safety import EgressSafetyError, build_isolated_claude_process_env

    try:
        return build_isolated_claude_process_env(profile, base_env=env)
    except EgressSafetyError as exc:
        raise CliFailure(EXIT_EGRESS, "env", _sanitize(str(exc))) from exc


def run_status(profile, env: Mapping[str, str], claude_bin: str | None) -> dict:
    from app.claude_profiles import check_status_org, parse_profile_auth_json

    preflight = run_preflight(profile, env)
    binary = _claude_binary(claude_bin)
    child_env = _isolated_env(profile, env)
    try:
        proc = subprocess.run(
            [binary, "auth", "status", "--json"],
            env=child_env, capture_output=True, text=True, timeout=60, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CliFailure(EXIT_CLAUDE, "claude_cli", f"claude auth status failed: {type(exc).__name__}") from exc
    try:
        data = parse_profile_auth_json(proc.stdout or "{}")
    except (ValueError, RecursionError) as exc:
        raise CliFailure(EXIT_CLAUDE, "claude_cli", f"claude auth status returned non-JSON (exit {proc.returncode})") from exc
    if not isinstance(data, dict):
        raise CliFailure(EXIT_CLAUDE, "claude_cli", "claude auth status returned an unexpected payload")
    expected_dir = os.path.realpath(preflight["config_dir"]["path"])
    reported_dir = str(data.get("configDirectory") or "")
    config_matches = bool(reported_dir) and os.path.realpath(reported_dir) == expected_dir
    org_check = check_status_org(profile, data)
    logged_in = data.get("loggedIn") is True
    ok = logged_in and config_matches and org_check in {"match", "not_configured"}
    report = {
        "ok": ok,
        "profile": profile.profile_id,
        "claude_exit_code": proc.returncode,
        "config_directory_matches": config_matches,
        "org_id_check": org_check,
        "email_reported": any("email" in str(k).lower() for k in data),
        "config_dir": preflight["config_dir"],
        "egress": preflight["egress"],
    }
    for field in _STATUS_FIELDS:
        if field in data and isinstance(data[field], (str, bool)):
            report[field] = data[field]
    if not ok:
        reasons = []
        if not logged_in:
            reasons.append("not logged in")
        if not config_matches:
            reasons.append("CLI configDirectory differs from the profile config_dir")
        if org_check in {"mismatch", "not_reported"}:
            reasons.append(f"organization check {org_check}")
        report["error"] = "; ".join(reasons)
    return report


def run_login(profile, env: Mapping[str, str], claude_bin: str | None, email: str | None) -> dict:
    from app.claude_profiles import EMAIL_RE

    if email is not None and not EMAIL_RE.fullmatch(email):
        raise CliFailure(EXIT_CONFIG, "args", "--email is not a valid address")
    run_preflight(profile, env)  # fail-closed BEFORE any OAuth traffic
    binary = _claude_binary(claude_bin)
    child_env = _isolated_env(profile, env)
    cmd = [binary, "auth", "login", "--claudeai"]
    if email:
        cmd += ["--email", email]
    try:
        completed = subprocess.run(cmd, env=child_env, check=False)
    except OSError as exc:
        raise CliFailure(EXIT_CLAUDE, "claude_cli", f"claude auth login failed to start: {type(exc).__name__}") from exc
    if completed.returncode != 0:
        raise CliFailure(EXIT_CLAUDE, "claude_cli", f"claude auth login exited with {completed.returncode}")
    status = run_status(profile, env, claude_bin)
    status["login_exit_code"] = completed.returncode
    return status


def run_list() -> dict:
    from app.claude_profiles import is_claude_profile_disabled, load_claude_profiles

    snapshot = load_claude_profiles()
    return {
        "ok": not snapshot.errors,
        "file": str(snapshot.path),
        "profiles": [
            {
                "profile": pid,
                "display_name": prof.display_name,
                "disabled": is_claude_profile_disabled(pid),
                "models": [f"{pid}/{m.underlying}" for m in prof.models],
                "default_model": f"{pid}/{prof.default_model}",
                "allow_dashboard": prof.allow_dashboard,
                "allow_agents": prof.allow_agents,
                "allowed_scopes": list(prof.allowed_scopes),
                "require_residential_proxy": prof.require_residential_proxy,
                "expected_country": prof.expected_country,
                "expected_org_id_configured": bool(prof.expected_org_id),
            }
            for pid, prof in sorted(snapshot.profiles.items())
        ],
        "errors": [_sanitize(e) for e in snapshot.errors],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Isolated Claude profile operator CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("list", "preflight", "status", "login"):
        cmd = sub.add_parser(name, help="show configured profiles and validation errors" if name == "list" else None)
        cmd.add_argument(
            "--env-file",
            help="read approved settings from this file (default: repository .env if present, '' to skip)",
        )
        if name != "list":
            cmd.add_argument("--profile", required=True)
        if name in {"status", "login"}:
            cmd.add_argument("--claude-bin", default=None)
        if name == "login":
            cmd.add_argument("--email", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        use_default_env = args.env_file is None
        env_file = Path(args.env_file) if args.env_file else None
        if use_default_env:
            env_file = REPO_ROOT / ".env"
        values = None
        if env_file is not None:
            values = _read_env_file(env_file, _BOOTSTRAP_ENV_KEYS, missing_ok=use_default_env)
        with _bootstrap_environment(values or {}):
            if args.command == "list":
                payload = run_list()
                _emit({"command": "list", **payload})
                return EXIT_OK if payload["ok"] else EXIT_CONFIG
            profile = _load_profile(args.profile)
            proxy_values = None
            if env_file is not None and values is not None:
                keys = (profile.proxy_env, _TUNNEL_PORT_KEY)
                proxy_values = _read_env_file(env_file, (*_BOOTSTRAP_ENV_KEYS, *keys))
                if proxy_values is None or any(
                    values.get(key) != proxy_values.get(key) for key in _BOOTSTRAP_ENV_KEYS
                ):
                    raise CliFailure(EXIT_CONFIG, "env_file", "environment file changed during profile lookup")
            env = trusted_environment(profile, values=proxy_values)
            if args.command == "preflight":
                payload = run_preflight(profile, env)
            elif args.command == "status":
                payload = run_status(profile, env, args.claude_bin)
            else:
                payload = run_login(profile, env, args.claude_bin, args.email)
        _emit({"command": args.command, **payload})
        return EXIT_OK if payload.get("ok") else EXIT_CLAUDE
    except CliFailure as failure:
        _emit({
            "command": args.command,
            "ok": False,
            "profile": getattr(args, "profile", None),
            "stage": failure.stage,
            "error": _sanitize(str(failure)),
        })
        return failure.code


if __name__ == "__main__":
    sys.exit(main())
