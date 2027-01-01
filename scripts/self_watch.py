"""Private 14-day shadow trial. No automatic transition to live delivery.

Examples:
  scripts/self_watch.py --probe all --json
  scripts/self_watch.py --enroll-fix ID REV SCOPE 'literal error' journal independent
  scripts/self_watch.py --await-approval INCIDENT_ID EVIDENCE_REF
"""

from __future__ import annotations

import argparse
import copy
import fcntl
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from app import self_watch_collectors as watch

PROBES = {
    "overlay": (watch.probe_overlay_delivery, 3600, 15),
    "host": (watch.probe_host_and_disk, 900, 3),
    "activation": (watch.probe_activation_and_regressions, 900, 5),
    "proof": (watch.probe_proof_integrity, watch.WEEK, 10),
}


class Deadline(BaseException):
    """Pass through production helpers' broad fallback handlers."""


@contextmanager
def alarm(deadline):
    def expired(*_):
        raise Deadline

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Deadline
    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, remaining)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state-dir", type=Path, default=ROOT / "data/self-watch")
    parser.add_argument("--db", type=Path, default=os.getenv("ORCHESTRA_DB_PATH") or ROOT / "data/orchestra.db")
    parser.add_argument("--overlay-dir", type=Path)
    parser.add_argument("--disk-watch-path", type=Path)
    parser.add_argument("--canary-dir", type=Path)
    parser.add_argument("--probe", choices=["all", *PROBES], default="all")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--deadline", type=float, default=15)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--status", action="store_true")
    modes.add_argument("--enroll-fix", nargs=6, metavar=("ID", "REV", "SCOPE", "SIGNATURE", "SOURCE", "PROOF"))
    modes.add_argument("--await-approval", nargs=2, metavar=("INCIDENT_ID", "EVIDENCE_REF"))
    modes.add_argument("--review-advice", nargs=3, metavar=("ADVICE_ID", "confirmed|dismissed", "EVIDENCE_REF"))
    args = parser.parse_args(argv)
    if not 0 < args.deadline <= 15:
        parser.error("deadline must be in (0,15]")
    args.disk_watch_path = args.disk_watch_path or args.db.parent / "disk_watch.json"
    args.canary_dir = args.canary_dir or args.db.parent
    if args.enroll_fix:
        _name, rev, _scope, signature, source, proof = args.enroll_fix
        if (
            not all(x.strip() for x in args.enroll_fix)
            or not re.fullmatch("[0-9a-f]{7,40}", rev)
            or len(signature) > 2048
            or source not in ("logs", "journal")
            or proof not in ("author_tested", "independent")
        ):
            parser.error(
                "invalid enrollment, expected REV, literal signature, journal/logs and independent/author_tested"
            )
    return args


def _save(directory, state, packets):
    # The directory flock serializes writers even across atomic replacements.
    fd = os.open(
        directory / "shadow-events.jsonl", os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(fd, "a") as out:
        os.fchmod(fd, 0o600)
        for packet in packets:
            out.write(json.dumps(packet, separators=(",", ":")) + "\n")
        if packets:
            out.flush()
            os.fsync(fd)
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", delete=False) as tmp:
        json.dump(state, tmp, separators=(",", ":"))
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, directory / "state.json")


def _summary(state, packets):
    return {
        "shadow": True,
        "events": len(packets),
        "runs": state["runs"],
        "open": {key: item["code"] for key, item in state["open"].items()},
        "fixes": {key: item["verdict"] for key, item in state["fixes"].items()},
        "scopes": state.get("overlay", {}).get("scopes"),
        "projects": len(state.get("proof", {}).get("projects", {})),
        "journal": state.get("host", {}).get("journal"),
        "sources": {k: state.get("activation", {}).get(k) for k in ("journal", "logs", "canary", "identity")},
    }


def _run(args, now, deadline):
    path = args.state_dir / "state.json"
    if path.is_symlink():
        raise ValueError
    state = (
        json.loads(path.read_text())
        if path.exists()
        else {
            "shadow": True,
            "started": now,
            "runs": {},
            "open": {},
            "closed": {},
            "urgent_times": [],
            "fixes": {},
            "advisories": {},
        }
    )
    if args.status:
        return _summary(state, [])
    state["closed"] = {k: v for k, v in state["closed"].items() if now - v["closed"] <= 45 * watch.DAY}
    state["urgent_times"] = [t for t in state["urgent_times"] if now - t < watch.DAY]
    packets = []
    for key, event in list(state["open"].items()):
        if (
            event["code"] in {"CANARY_FAILURE", "PROOF_CONTRADICTION", "REGRESSION"}
            and now - event["at"] > watch.WEEK
        ):
            watch.Tick(args, state, now, deadline).close(key)
    if args.review_advice:
        key, verdict, evidence = args.review_advice
        if (
            key not in state.get("issued", {})
            or verdict not in ("confirmed", "dismissed")
            or not evidence.strip()
        ):
            raise ValueError
        item = state["issued"].pop(key)
        reviews = state.setdefault("reviews", {}).setdefault(item["code"], [])
        reviews.append(verdict)
        del reviews[:-5]
        if verdict == "dismissed":
            watch.Tick(args, state, now, deadline).advise("DISMISSED", key, evidence)
    elif args.await_approval:
        key, evidence = args.await_approval
        if key not in state["open"] or not evidence.strip():
            raise ValueError
        state["open"][key].update(status="AWAITING_APPROVAL", until=now + watch.WEEK, proof=watch.ref(evidence))
        watch.Tick(args, state, now, deadline).advise("AWAITING_APPROVAL", key, evidence)
    elif args.enroll_fix:
        name, rev, scope, signature, source, proof = args.enroll_fix
        key = watch.ref(name, rev, scope, signature, source)
        state["fixes"].setdefault(
            key,
            {
                "rev": rev,
                "scope": watch.ref(scope.rstrip("/")),
                "signature": signature,
                "source": source,
                "proof": proof,
                "verdict": "PENDING",
                "enrolled": now,
            },
        )
    if not args.await_approval and not args.review_advice:
        for name, (probe, interval, budget) in PROBES.items():
            if args.probe not in ("all", name) or (args.enroll_fix and name != "activation"):
                continue
            last = state["runs"].get(name, {})
            if not args.force and not args.enroll_fix:
                if name == "proof":
                    date = watch.utc(now)
                    if date.weekday() or date.hour >= 6:
                        continue
                    if last.get("week") == date.strftime("%G-%V") and (
                        last["status"] == "OK" or now - last["at"] < 900
                    ):
                        continue
                elif last and now - last["at"] < interval:
                    continue
            started = time.monotonic()
            stop = min(deadline, started + budget)
            status = "OK"
            try:
                with alarm(stop):
                    tick = watch.Tick(args, copy.deepcopy(state), now, stop)
                    probe(tick)
                state = tick.state
                packets.extend(tick.packets)
            except (Deadline, TimeoutError, subprocess.TimeoutExpired):
                status = "TIMEOUT"
            except Exception as exc:  # noqa: BLE001 - isolate probes, never relay exception text
                status = "TIMEOUT" if time.monotonic() >= stop else "FAILED"
                if (
                    isinstance(exc, sqlite3.Error)
                    and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT
                ):
                    status = "TIMEOUT"
            if name == "activation" and status != "OK":
                for fix in state["fixes"].values():
                    if "start" in fix and not fix.get("finished"):
                        fix["covered"] = False
            state["runs"][name] = {
                "at": now,
                "status": status,
                "count": last.get("count", 0) + 1,
                "week": watch.utc(now).strftime("%G-%V"),
                "ms": round((time.monotonic() - started) * 1000),
                "consecutive_failures": 0 if status == "OK" else last.get("consecutive_failures", 0) + 1,
            }
        watch.Tick(args, state, now, deadline, packets).digest()
    _save(args.state_dir, state, packets)
    return _summary(state, packets)


def main(argv=None, *, now=None):
    args = parse(argv)
    deadline = time.monotonic() + args.deadline
    directory = args.state_dir
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    previous = os.environ.get("ORCHESTRA_OVERLAY_DIR")
    log_level = logging.root.manager.disable
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Never chmod an unrelated directory passed by mistake.
        if (
            set(os.listdir(fd)) - {"state.json", "shadow-events.jsonl"}
            and not (directory / "state.json").exists()
        ):
            raise ValueError
        os.fchmod(fd, 0o700)
        if args.overlay_dir:
            os.environ["ORCHESTRA_OVERLAY_DIR"] = str(args.overlay_dir.resolve())
        logging.disable(logging.CRITICAL)
        result = _run(args, time.time() if now is None else now, deadline)
    finally:
        os.close(fd)
        logging.disable(log_level)
        if previous is None:
            os.environ.pop("ORCHESTRA_OVERLAY_DIR", None)
        else:
            os.environ["ORCHESTRA_OVERLAY_DIR"] = previous
    print(json.dumps(result, indent=None if args.json else 2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError):
        print('{"shadow":true,"status":"UNKNOWN"}')
