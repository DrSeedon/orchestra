"""ACP mux profile policy & routing: personal OAuth vs dedicated Hub Gemini relay.

Single source of truth for:
- `ProfilePolicy`: separates personal/Kesha `agy-acp-mux.service` (`mode="oauth"`)
  from dedicated `agy-hub-mux.service` (`mode="hub_relay"`).
- `hub_acp_mux_enabled()`: feature flag `ORCHESTRA_HUB_ACP_MUX` (default `"0"`).
- `mux_home_for_session()`: maps Hub Gemini sessions to `relay_home`, isolated
  provider-account sessions to their own `auth_home` and OAuth sessions to
  `canonical_profile(profile)` for both `AntigravityBackend` and
  `app/routes/system.py:acp_mcp_turn_active`.
- `ORCHESTRA_ACP_ISOLATED_PROJECTS`: comma-separated project roots whose Hub relay
  sessions get their own home next to `relay_home` (default empty: shared home).
  A session already bound to a home keeps it, so changing the list never strands a
  conversation. Personal OAuth stays on its one token owner. The dedicated hub mux
  serves only `relay_home`, so an isolated project fails closed while it is enabled.
- Isolated provider accounts (`data/provider_accounts.json`) never use an external
  mux: no per-account mux daemon exists and the shared personal mux socket must
  never carry another account's traffic.
- `verify_relay_boundary()`: fail-closed loopback reachability check for the
  Hub Antigravity HTTPS proxy (`127.0.0.1:<port>`), never falling back to
  personal OAuth egress.

NOTE: Imported by standalone `agy_acp_mux_daemon.py`; MUST NOT import FastAPI,
Starlette, or Uvicorn.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

MUX_MODE_OAUTH = "oauth"
MUX_MODE_HUB_RELAY = "hub_relay"
_VALID_MODES = frozenset({MUX_MODE_OAUTH, MUX_MODE_HUB_RELAY})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

STATE_DB_FILENAME = ".acp-mux-state.db"
SAFETY_FILENAME = ".acp-mux-safety.json"
PROJECT_HOMES_DIRNAME = "antigravity-project-homes"  # Also in scripts/vps_retention.py.


def _env_truthy(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


def hub_acp_mux_enabled() -> bool:
    """Return True when Hub Gemini sessions route through dedicated `agy-hub-mux`."""
    return _env_truthy("ORCHESTRA_HUB_ACP_MUX", "0")


def parse_mux_mode(raw: str | None = None) -> str:
    """Parse `AGY_ACP_MUX_MODE` (`oauth` | `hub-relay` / `hub_relay`)."""
    value = (os.environ.get("AGY_ACP_MUX_MODE", MUX_MODE_OAUTH) if raw is None else raw)
    normalized = str(value or MUX_MODE_OAUTH).strip().lower().replace("-", "_")
    if normalized not in _VALID_MODES:
        raise ValueError(
            f"Invalid AGY_ACP_MUX_MODE={value!r}; expected 'oauth' or 'hub-relay'"
        )
    return normalized


def is_hub_antigravity_model(model: str | None) -> bool:
    """Return True when `model` routes to direct Hub Antigravity relay."""
    from app.hub_relay import direct_backend_type

    return direct_backend_type(str(model or "")) == "antigravity"


def isolated_account_for_model(model: str | None) -> str | None:
    """Isolated provider account id owning `model` (registered or not), else None."""
    if not model:
        return None
    from app.models import provider_account_for_model

    return provider_account_for_model(str(model))


def use_external_mux_for_model(model: str | None) -> bool:
    """Return True when `model` should use an external ACP mux daemon."""
    if isolated_account_for_model(model):
        return False
    if is_hub_antigravity_model(model):
        return hub_acp_mux_enabled()
    from app.acp_mux_client import external_acp_mux_enabled

    return external_acp_mux_enabled()


def relay_home_path(*, relay_spec: dict | None = None) -> Path:
    """Return resolved Hub Antigravity relay home path."""
    if relay_spec is None:
        from app.hub_relay import relay_cli_spec

        relay_spec = relay_cli_spec("antigravity")
    return Path(relay_spec["relay_home"]).resolve()


def _field(row_or_session: Any, name: str) -> str:
    value = (row_or_session.get(name) if isinstance(row_or_session, dict)
             else getattr(row_or_session, name, ""))
    return value if isinstance(value, str) else ""


def isolated_projects() -> frozenset[Path]:
    """Return project roots enrolled in per-project relay homes (default: none)."""
    raw = os.environ.get("ORCHESTRA_ACP_ISOLATED_PROJECTS", "")
    roots = set()
    for item in filter(None, (part.strip() for part in raw.split(","))):
        path = Path(item).expanduser()
        if not path.is_absolute():
            raise ValueError("ORCHESTRA_ACP_ISOLATED_PROJECTS requires comma-separated absolute paths")
        roots.add(path.resolve())
    return frozenset(roots)


def is_project_home(home: Path) -> bool:
    return Path(home).parent.name == PROJECT_HOMES_DIRNAME


def isolated_limit(name: str, default: float) -> float:
    """Zero opts out of a guard. Malformed settings retain the safe default."""
    try:
        value = float(os.environ.get("ORCHESTRA_ACP_ISOLATED_" + name, default))
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default


def _proc_text(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def process_rss_mib(pid: int, proc: Path = Path("/proc")) -> float | None:
    status = _proc_text(proc / str(pid) / "status")
    match = re.search(r"^VmRSS:\s+(\d+) kB$", status, re.MULTILINE)
    return int(match[1]) / 1024 if match else None


def host_memory_pressure(proc: Path = Path("/proc")) -> tuple[float | None, float | None]:
    """Used swap percent and memory PSI some avg10, independently optional."""
    mem = _proc_text(proc / "meminfo")
    swap = dict(re.findall(r"^Swap(Total|Free):\s+(\d+) kB$", mem, re.MULTILINE))
    total, free = int(swap.get("Total", 0)), int(swap.get("Free", -1))
    used = 100 * (total - free) / total if total and 0 <= free <= total else None
    pressure = _proc_text(proc / "pressure" / "memory")
    match = re.search(r"^some\s+avg10=(\d+(?:\.\d+)?)(?:\s|$)", pressure, re.MULTILINE)
    return used, float(match[1]) if match else None


def _relay_home_for_project(base: Path, project: str) -> Path:
    if not project:
        return base
    root = Path(project).expanduser().resolve()
    if root not in isolated_projects():
        return base
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", root.name).strip(".-")[:40] or "project"
    digest = hashlib.sha256(str(root).encode()).hexdigest()[:12]
    return base.parent / PROJECT_HOMES_DIRNAME / f"{slug}-{digest}"


def mux_home_for_session(row_or_session: Any, *, project: str | None = None) -> Path:
    """Single source of truth mapping a session/row/context to its ACP mux home.

    - Hub Gemini sessions (`direct_backend_type(model) == "antigravity"`):
      the home already bound to the native session, else the isolated home of an
      enrolled `project` (default: the row's `scope`), else the shared `relay_home`
    - Personal OAuth Antigravity sessions:
      `canonical_profile(profile)`
    """
    model, profile = _field(row_or_session, "model"), _field(row_or_session, "profile")
    account_id = isolated_account_for_model(model)
    if account_id:
        # Never fall back to the personal home: a removed/invalid/non-Antigravity
        # account raises (ValueError) instead of reaching canonical_profile().
        from app.provider_accounts import require_provider_account

        account = require_provider_account(account_id, provider="antigravity")
        return Path(account.auth_home).resolve()
    if is_hub_antigravity_model(model):
        from app.native_requests import bound_session_home

        base = relay_home_path()
        native_id = _field(row_or_session, "session_id") or _field(row_or_session, "resume_session_id")
        bound = bound_session_home(native_id, _field(row_or_session, "id"), known=(base,))
        if bound is not None and (
            bound == base or (is_project_home(bound) and bound.parent.parent == base.parent)
        ):
            return bound
        return _relay_home_for_project(base, _field(row_or_session, "scope") if project is None else project)
    from app.backend_antigravity import canonical_profile

    return canonical_profile(profile)


def _personal_oauth_homes() -> set[Path]:
    from app.backend_antigravity import ANTIGRAVITY_AUTH_HOME, canonical_profile

    forbidden = {Path(ANTIGRAVITY_AUTH_HOME).resolve()}
    try:
        forbidden.add(canonical_profile().resolve())
    except ValueError:
        pass
    return forbidden


@dataclass(frozen=True)
class ProfilePolicy:
    """Explicit operational boundary for an ACP mux listener instance."""

    mode: str
    allow_kesha: bool
    publish_quota: bool
    enforce_oauth_egress: bool
    enforce_oauth_quota: bool
    provider_name: str
    allowed_homes: tuple[Path, ...] = ()
    relay_spec: dict | None = None
    state_db_path: Path | None = None
    safety_file_path: Path | None = None

    @property
    def is_hub_relay(self) -> bool:
        return self.mode == MUX_MODE_HUB_RELAY

    @property
    def is_oauth(self) -> bool:
        return self.mode == MUX_MODE_OAUTH

    def allows_peer_role(self, role: str | None) -> bool:
        if role == "orchestra":
            return True
        if role == "kesha":
            return self.allow_kesha
        return False

    def validate_home(self, home: Path) -> Path:
        resolved = Path(home).resolve()
        if self.allowed_homes and resolved not in self.allowed_homes:
            raise ValueError(
                f"ACP mux home {resolved} is not in allowed_homes for mode={self.mode}"
            )
        if self.is_hub_relay:
            if resolved in _personal_oauth_homes():
                raise ValueError(
                    "ACP hub-relay mux must not serve personal OAuth profile home"
                )
        return resolved


def oauth_policy(allowed_homes: Iterable[Path] = ()) -> ProfilePolicy:
    """Build the personal/Kesha OAuth mux policy (default, backward compatible)."""
    resolved = tuple(dict.fromkeys(Path(h).resolve() for h in allowed_homes))
    return ProfilePolicy(
        mode=MUX_MODE_OAUTH,
        allow_kesha=True,
        publish_quota=True,
        enforce_oauth_egress=True,
        enforce_oauth_quota=True,
        provider_name="antigravity",
        allowed_homes=resolved,
        relay_spec=None,
        state_db_path=None,
        safety_file_path=None,
    )


def hub_relay_policy(
    allowed_homes: Iterable[Path] = (),
    *,
    relay_spec: dict | None = None,
    state_db_path: Path | None = None,
    safety_file_path: Path | None = None,
    strict_relay_home: bool = True,
) -> ProfilePolicy:
    """Build the dedicated Hub Gemini relay mux policy (`agy-hub-mux.service`).

    Enforces:
    - `allow_kesha=False` (v1 Kesha clients are unconditionally rejected)
    - `publish_quota=False` (zero OAuth quota snapshots or DB writes)
    - `enforce_oauth_egress=False` / `enforce_oauth_quota=False` (isolated from
      personal OAuth residential egress & personal cooldown)
    - Strict home scoping (never overlaps personal OAuth home)
    - Dedicated private state DB & safety file inside relay home
    """
    if relay_spec is None:
        from app.hub_relay import relay_cli_spec

        spec = relay_cli_spec("antigravity")
    else:
        spec = dict(relay_spec)
    expected_home = Path(spec["relay_home"]).resolve()
    resolved_homes = tuple(dict.fromkeys(Path(h).resolve() for h in allowed_homes))
    if not resolved_homes:
        resolved_homes = (expected_home,)

    forbidden = _personal_oauth_homes()
    for home in resolved_homes:
        if home in forbidden:
            raise ValueError(
                f"ACP hub-relay mux forbids personal OAuth profile home: {home}"
            )
        if strict_relay_home and home != expected_home:
            raise ValueError(
                f"ACP hub-relay mux home {home} does not match configured relay_home {expected_home}"
            )

    primary_home = resolved_homes[0]
    if state_db_path is None:
        configured_db = os.environ.get("AGY_ACP_MUX_STATE_DB", "").strip()
        resolved_db = Path(configured_db).expanduser().resolve() if configured_db else (primary_home / STATE_DB_FILENAME)
    else:
        resolved_db = Path(state_db_path).resolve()

    if safety_file_path is None:
        configured_safety = os.environ.get("AGY_ACP_MUX_SAFETY_FILE", "").strip()
        resolved_safety = (
            Path(configured_safety).expanduser().resolve()
            if configured_safety
            else (primary_home / SAFETY_FILENAME)
        )
    else:
        resolved_safety = Path(safety_file_path).resolve()

    return ProfilePolicy(
        mode=MUX_MODE_HUB_RELAY,
        allow_kesha=False,
        publish_quota=False,
        enforce_oauth_egress=False,
        enforce_oauth_quota=False,
        provider_name="hub",
        allowed_homes=resolved_homes,
        relay_spec=spec,
        state_db_path=resolved_db,
        safety_file_path=resolved_safety,
    )


def policy_from_env(
    *,
    mode: str | None = None,
    homes: Iterable[Path] | None = None,
) -> ProfilePolicy:
    """Construct `ProfilePolicy` from `AGY_ACP_MUX_MODE` and `AGY_ACP_MUX_HOMES`."""
    resolved_mode = parse_mux_mode(mode)
    if homes is None:
        raw_homes = os.environ.get("AGY_ACP_MUX_HOMES", "").strip()
        parsed_homes: list[Path] = []
        if raw_homes:
            for item in raw_homes.split(","):
                p = Path(item.strip()).expanduser()
                if not p.is_absolute():
                    raise ValueError(
                        "AGY_ACP_MUX_HOMES requires comma-separated absolute paths"
                    )
                resolved = p.resolve()
                if resolved not in parsed_homes:
                    parsed_homes.append(resolved)
        home_tuple: tuple[Path, ...] = tuple(parsed_homes)
    else:
        home_tuple = tuple(dict.fromkeys(Path(h).resolve() for h in homes))

    if resolved_mode == MUX_MODE_HUB_RELAY:
        return hub_relay_policy(home_tuple, strict_relay_home=True)
    return oauth_policy(home_tuple)


def record_policy_safety_event(policy: ProfilePolicy, event: str, **details: Any) -> None:
    """Write a private per-mux safety marker without touching `orchestra.db`."""
    path = policy.safety_file_path
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "mode": policy.mode,
            "event": event,
            "ts": time.time(),
            "details": details,
        }
        data = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=".acp-mux-safety.", dir=str(path.parent))
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_name, path)
    except OSError:
        pass


async def verify_relay_boundary(policy: ProfilePolicy, *, timeout: float = 2.0) -> None:
    """Verify the Hub Antigravity relay proxy endpoint is loopback & reachable.

    Fail-closed: never falls back to personal OAuth egress when the relay tunnel
    or proxy port is down.
    """
    from app.antigravity_acp import AcpError

    if not policy.is_hub_relay or not policy.relay_spec:
        raise AcpError("ACP hub-relay policy is missing relay specification")

    proxy_url = str(policy.relay_spec.get("proxy_url") or "").strip()
    parsed = urlparse(proxy_url)
    host = (parsed.hostname or "").strip().lower()
    port = parsed.port
    if parsed.scheme not in ("http", "https") or host not in _LOOPBACK_HOSTS or not port:
        record_policy_safety_event(policy, "relay_proxy_invalid", proxy_url=proxy_url)
        raise AcpError("ACP hub-relay proxy must be a loopback http(s) endpoint")

    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout,
        )
    except (OSError, TimeoutError) as exc:
        record_policy_safety_event(
            policy,
            "relay_proxy_unreachable",
            host=host,
            port=port,
            error=type(exc).__name__,
        )
        raise AcpError(
            f"Hub Antigravity relay proxy {host}:{port} is unreachable; fail-closed without personal OAuth fallback"
        ) from None
    else:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
        except (OSError, TimeoutError):
            pass


_ACP_STATE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS acp_profile_epochs (
  profile_key TEXT PRIMARY KEY, epoch TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS acp_session_bindings (
  profile_key TEXT, native_id TEXT, owner_id TEXT, epoch TEXT,
  PRIMARY KEY(profile_key,native_id));
CREATE TABLE IF NOT EXISTS acp_mcp_credentials (
  profile_key TEXT NOT NULL, native_id TEXT NOT NULL, token TEXT NOT NULL,
  legacy_proof INTEGER NOT NULL, replacement INTEGER NOT NULL,
  PRIMARY KEY(profile_key,native_id));
CREATE TABLE IF NOT EXISTS acp_native_requests (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, native_id TEXT NOT NULL,
  profile_key TEXT NOT NULL, epoch TEXT NOT NULL, transport TEXT NOT NULL,
  turn_id TEXT NOT NULL, rpc_id TEXT NOT NULL, binding TEXT NOT NULL,
  kind TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL,
  expires REAL NOT NULL, decision TEXT, created REAL NOT NULL,
  UNIQUE(transport,rpc_id));
"""


def migrate_relay_acp_state(
    source_db: Path | str,
    target_db: Path | str,
    relay_home: Path | str,
) -> dict[str, Any]:
    """Migrate relay-scoped ACP bindings, epoch, and MCP credentials safely.

    Reads `source_db` strictly read-only (`mode=ro`, never copying live DB files)
    and atomically migrates ONLY rows for `profile_key(relay_home)` into `target_db`
    (`0o600`, WAL, `busy_timeout=30000`), syncing `acp_profile_epochs` so existing
    resumed Hub Gemini sessions never fail with `Unbound ACP resume` or stale epoch.
    """
    import sqlite3
    from urllib.parse import quote

    src = Path(source_db).resolve()
    dst = Path(target_db).resolve()
    home = Path(relay_home).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"source DB not found: {src}")

    key = hashlib.sha256(str(home).encode()).hexdigest()
    ro_uri = f"file:{quote(str(src), safe='/')}?mode=ro"

    src_epoch: str | None = None
    src_bindings: list[tuple[str, str, str, str]] = []
    src_creds: list[tuple[str, str, str, int, int]] = []

    src_conn = sqlite3.connect(ro_uri, uri=True, timeout=5.0)
    try:
        tables = {
            row[0]
            for row in src_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "acp_profile_epochs" in tables:
            row = src_conn.execute(
                "SELECT epoch FROM acp_profile_epochs WHERE profile_key=?",
                (key,),
            ).fetchone()
            if row is not None:
                src_epoch = str(row[0])
        if "acp_session_bindings" in tables:
            src_bindings = [
                (str(r[0]), str(r[1]), str(r[2]), str(r[3]))
                for r in src_conn.execute(
                    "SELECT profile_key, native_id, owner_id, epoch "
                    "FROM acp_session_bindings WHERE profile_key=?",
                    (key,),
                ).fetchall()
            ]
        if "acp_mcp_credentials" in tables:
            src_creds = [
                (str(r[0]), str(r[1]), str(r[2]), int(r[3]), int(r[4]))
                for r in src_conn.execute(
                    "SELECT profile_key, native_id, token, legacy_proof, replacement "
                    "FROM acp_mcp_credentials WHERE profile_key=?",
                    (key,),
                ).fetchall()
            ]
    finally:
        src_conn.close()

    dst.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(dst), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)

    dst_conn = sqlite3.connect(str(dst), timeout=30.0)
    try:
        dst_conn.execute("PRAGMA busy_timeout=30000")
        dst_conn.execute("PRAGMA journal_mode=WAL")
        dst_conn.executescript(_ACP_STATE_SCHEMA_SQL)
        dst_conn.execute("BEGIN IMMEDIATE")
        if src_epoch is not None:
            dst_conn.execute(
                "INSERT OR REPLACE INTO acp_profile_epochs(profile_key, epoch) VALUES (?, ?)",
                (key, src_epoch),
            )
        inserted_bindings = 0
        for row in src_bindings:
            inserted_bindings += dst_conn.execute(
                "INSERT OR IGNORE INTO acp_session_bindings(profile_key, native_id, owner_id, epoch) "
                "VALUES (?, ?, ?, ?)",
                row,
            ).rowcount
        inserted_creds = 0
        for row in src_creds:
            inserted_creds += dst_conn.execute(
                "INSERT OR IGNORE INTO acp_mcp_credentials"
                "(profile_key, native_id, token, legacy_proof, replacement) "
                "VALUES (?, ?, ?, ?, ?)",
                row,
            ).rowcount
        dst_conn.commit()

        # Post-commit readback verification
        dst_epoch_row = dst_conn.execute(
            "SELECT epoch FROM acp_profile_epochs WHERE profile_key=?",
            (key,),
        ).fetchone()
        dst_epoch = str(dst_epoch_row[0]) if dst_epoch_row is not None else None
        dst_bindings_count = int(
            dst_conn.execute(
                "SELECT COUNT(*) FROM acp_session_bindings WHERE profile_key=?",
                (key,),
            ).fetchone()[0]
        )
        dst_creds_count = int(
            dst_conn.execute(
                "SELECT COUNT(*) FROM acp_mcp_credentials WHERE profile_key=?",
                (key,),
            ).fetchone()[0]
        )
    finally:
        dst_conn.close()

    if src_epoch is not None and dst_epoch != src_epoch:
        raise RuntimeError(
            f"relay ACP epoch verification failed: expected {src_epoch!r}, found {dst_epoch!r}"
        )
    if dst_bindings_count < len(src_bindings):
        raise RuntimeError(
            f"relay ACP bindings verification failed: target {dst_bindings_count} < source {len(src_bindings)}"
        )
    if dst_creds_count < len(src_creds):
        raise RuntimeError(
            f"relay ACP credentials verification failed: target {dst_creds_count} < source {len(src_creds)}"
        )

    return {
        "ok": True,
        "profile_key": key,
        "source_epoch": src_epoch,
        "target_epoch": dst_epoch,
        "source_bindings": len(src_bindings),
        "target_bindings": dst_bindings_count,
        "inserted_bindings": inserted_bindings,
        "source_credentials": len(src_creds),
        "target_credentials": dst_creds_count,
        "inserted_credentials": inserted_creds,
    }


def _cli_main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="ACP mux policy & relay state migration helper")
    parser.add_argument("--migrate-relay-state", action="store_true")
    parser.add_argument("--source-db", required=True)
    parser.add_argument("--target-db", required=True)
    parser.add_argument("--relay-home", required=True)
    args = parser.parse_args(argv)
    if not args.migrate_relay_state:
        parser.error("specify --migrate-relay-state")
    summary = migrate_relay_acp_state(args.source_db, args.target_db, args.relay_home)
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
