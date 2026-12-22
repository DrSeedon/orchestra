"""CLI entrypoint for `python -m app.runner`."""
from __future__ import annotations
import asyncio, logging, os, signal
from .daemon import RunnerDaemon
async def _run() -> None:
    daemon = RunnerDaemon()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop_event.set)
    try:
        await daemon.start()
        await stop_event.wait()
    finally:
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(signum)
        await daemon.stop(kill_children=True)
def main() -> None:
    level = os.environ.get("ORCHESTRA_RUNNER_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(level=getattr(logging, level, logging.INFO), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(_run())
if __name__ == "__main__":
    main()
