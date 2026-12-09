"""Standalone owner of the Antigravity ACP listeners."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import signal
import socket
from pathlib import Path

logger = logging.getLogger(__name__)


def _notify(message):
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
            client.settimeout(1)
            client.sendto(message.encode(), address)
    except OSError as exc:
        logger.warning("ACP systemd notification failed (%s)", type(exc).__name__)


def _profile_homes():
    from app.acp_mux_policy import MUX_MODE_HUB_RELAY, parse_mux_mode, relay_home_path
    from app.backend_antigravity import canonical_profile

    resolved_mode = parse_mux_mode()
    configured = os.environ.get("AGY_ACP_MUX_HOMES", "")
    if not configured.strip():
        if resolved_mode == MUX_MODE_HUB_RELAY:
            return (relay_home_path().resolve(strict=True),)
        return (canonical_profile(),)
    homes = []
    for value in configured.split(","):
        path = Path(value.strip()).expanduser()
        if not path.is_absolute():
            raise ValueError("AGY_ACP_MUX_HOMES requires comma-separated absolute paths")
        home = path.resolve(strict=True)
        if home not in homes:
            homes.append(home)
    return tuple(homes)


def _configure_private_state_db(policy) -> None:
    """Bind hub-relay daemon identity tables to its private state DB, never `orchestra.db`."""
    state_db = policy.state_db_path
    if state_db is None:
        return
    state_db.parent.mkdir(parents=True, exist_ok=True)
    os.environ["ORCHESTRA_DB_PATH"] = str(state_db)
    import sys

    db_mod = sys.modules.get("app.db")
    if db_mod is not None:
        db_mod.DB_PATH = state_db
    nr_mod = sys.modules.get("app.native_requests")
    if nr_mod is not None and hasattr(nr_mod, "_schema_initialized"):
        nr_mod._schema_initialized.clear()


def _environment():
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    os.environ.update(ALLOW_DATACENTER_OAUTH_EGRESS="0", AGY_ALLOW_WHEN_DISABLED="0")


def _drain_timeout():
    value = float(os.environ.get("AGY_ACP_MUX_DRAIN_TIMEOUT_S", "60"))
    if not math.isfinite(value) or value < 0:
        raise ValueError("Invalid AGY_ACP_MUX_DRAIN_TIMEOUT_S")
    return value


async def run_daemon():
    _environment()
    from app.acp_mux_policy import parse_mux_mode, policy_from_env, record_policy_safety_event

    mode = parse_mux_mode()
    timeout = _drain_timeout()
    homes = _profile_homes()
    policy = policy_from_env(mode=mode, homes=homes)
    if policy.is_hub_relay:
        _configure_private_state_db(policy)

    from app.acp_mux import AcpMux, _native_boundary
    from app.antigravity_acp import shutdown_profiles
    from app.backend_antigravity import hydrate_antigravity_quota

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    muxes = []

    def request_stop():
        for mux in muxes:
            mux.begin_drain()
        stop.set()

    signals = (signal.SIGTERM, signal.SIGINT)
    for signum in signals:
        loop.add_signal_handler(signum, request_stop)
    try:
        if policy.enforce_oauth_egress:
            _native_boundary()
        if policy.publish_quota:
            hydrate_antigravity_quota()
        if policy.is_hub_relay:
            record_policy_safety_event(policy, "daemon_start", homes=[str(h) for h in homes])
        for home in homes:
            if stop.is_set():
                break
            mux = AcpMux(home, standalone=True, policy=policy)
            await mux.start()
            muxes.append(mux)
            if stop.is_set():
                mux.begin_drain()
        if not stop.is_set():
            _notify("READY=1")
            await stop.wait()
        _notify("STOPPING=1")
        drained = await asyncio.gather(*(mux.drain(timeout) for mux in muxes))
        if not all(drained):
            logger.warning("ACP mux drain timed out")
    finally:
        try:
            await asyncio.gather(*(mux.close() for mux in muxes))
        finally:
            try:
                await shutdown_profiles()
            finally:
                for signum in signals:
                    loop.remove_signal_handler(signum)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_daemon())
