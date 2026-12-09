"""ACP mux profile policy & routing: personal OAuth vs dedicated Hub Gemini relay.

Single source of truth for:
- `ProfilePolicy`: separates personal/Kesha `agy-acp-mux.service` (`mode="oauth"`)
  from dedicated `agy-hub-mux.service` (`mode="hub_relay"`).
- `hub_acp_mux_enabled()`: feature flag `ORCHESTRA_HUB_ACP_MUX` (default `"0"`).
- `mux_home_for_session()`: maps Hub Gemini sessions to `relay_home` and OAuth
  sessions to `canonical_profile(profile)` for both `AntigravityBackend` and
  `app/routes/system.py:acp_mcp_turn_active`.
- `verify_relay_boundary()`: fail-closed loopback reachability check for the
  Hub Antigravity HTTPS proxy (`127.0.0.1:<port>`), never falling back to
  personal OAuth egress.

NOTE: Imported by standalone `agy_acp_mux_daemon.py`; MUST NOT import FastAPI,
Starlette, or Uvicorn.
"""

from __future__ import annotations

import asyncio
import json
import os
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


def use_external_mux_for_model(model: str | None) -> bool:
    """Return True when `model` should use an external ACP mux daemon."""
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


def _extract_model_and_profile(row_or_session: Any) -> tuple[str, str]:
    if isinstance(row_or_session, dict):
        model = str(row_or_session.get("model") or "")
        profile = str(row_or_session.get("profile") or "")
        return model, profile
    model = str(getattr(row_or_session, "model", "") or "")
    profile = str(getattr(row_or_session, "profile", "") or "")
    return model, profile


def mux_home_for_session(row_or_session: Any) -> Path:
    """Single source of truth mapping a session/row/context to its ACP mux home.

    - Hub Gemini sessions (`direct_backend_type(model) == "antigravity"`):
      `Path(relay_cli_spec("antigravity")["relay_home"]).resolve()`
    - Personal OAuth Antigravity sessions:
      `canonical_profile(profile)`
    """
    model, profile = _extract_model_and_profile(row_or_session)
    if is_hub_antigravity_model(model):
        return relay_home_path()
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
