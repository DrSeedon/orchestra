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
    from app.backend_antigravity import canonical_profile

    configured = os.environ.get("AGY_ACP_MUX_HOMES", "")
    if not configured.strip():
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
    from app.acp_mux import AcpMux, _native_boundary
    from app.antigravity_acp import shutdown_profiles
    from app.backend_antigravity import hydrate_antigravity_quota

    timeout = _drain_timeout()
    homes = _profile_homes()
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
        _native_boundary()
        hydrate_antigravity_quota()
        for home in homes:
            if stop.is_set():
                break
            mux = AcpMux(home, standalone=True)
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
