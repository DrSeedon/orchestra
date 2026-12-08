#!/usr/bin/env python3
"""Independent systemd startup guard. Install outside the checkout before activation.

No Orchestra imports: this must still run when app.main cannot even be imported.
A rollback advances the current branch to a new commit with the exact known-good
tree, preserving the rejected commit, branch identity, and runtime data.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request

TAG = "refs/tags/last-known-good"
START_FAILURES = {"exit-code", "signal", "core-dump", "timeout", "watchdog", "oom-kill", "protocol"}


def git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], text=True, capture_output=True,
        check=check, timeout=30,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


@contextmanager
def repo_lock(repo: Path):
    # Same cross-process lock as app.workspace.repo_mutation_lock; intentionally
    # self-contained because candidate code may not import. Fail rather than race.
    common = (repo / git(repo, "rev-parse", "--git-common-dir")).resolve()
    digest = hashlib.sha256(os.fsencode(str(common))).hexdigest()[:24]
    fd = os.open(common / f"orchestra-repo-{digest}.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def snapshot(repo: Path) -> dict:
    return {
        "head": git(repo, "rev-parse", "--verify", "HEAD^{commit}"),
        "branch": git(repo, "symbolic-ref", "--quiet", "HEAD", check=False),
        "clean": not git(repo, "status", "--porcelain", "--untracked-files=no"),
    }


def save_marker(path: Path, marker: dict) -> None:
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as handle:
        json.dump(marker, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def load_marker(path: Path, invocation: str) -> dict | None:
    try:
        marker = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    return marker if marker["invocation"] == invocation else None


def arm(repo: Path, path: Path, invocation: str) -> None:
    with repo_lock(repo):
        marker = {
            "invocation": invocation,
            "phase": "starting",
            **snapshot(repo),
            "tag_oid": git(repo, "rev-parse", "--verify", TAG, check=False),
            "known_good": git(repo, "rev-parse", "--verify", f"{TAG}^{{commit}}", check=False),
        }
        save_marker(path, marker)
        if not marker["clean"] or not marker["branch"]:
            print("startup guard: dirty or detached checkout; promotion/rollback disabled", flush=True)
        if not marker["known_good"]:
            print("startup guard: no known-good commit; first successful readiness can establish it", flush=True)


def unchanged(repo: Path, marker: dict) -> bool:
    current = snapshot(repo)
    return bool(marker["branch"] and marker["clean"] and current["clean"]
                and current["head"] == marker["head"] and current["branch"] == marker["branch"])


def check_http(url: str, timeout: float) -> None:
    # Direct loopback, no environment proxy and no redirects to unrelated services.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("startup HTTP health check timed out")
        try:
            req = urllib.request.Request(url, method="HEAD")
            with opener.open(req, timeout=min(2, remaining)) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))


def ready(repo: Path, path: Path, invocation: str, url: str, timeout: float) -> None:
    # ExecStartPost only executes after Type=notify has received READY=1.
    marker = load_marker(path, invocation)
    if marker is None:
        raise RuntimeError("startup guard: missing current attempt")
    check_http(url, timeout)
    # Record success before promotion; inability to advance the tag is not a
    # startup failure after confirmed readiness.
    marker["phase"] = "ready"
    save_marker(path, marker)
    try:
        with repo_lock(repo):
            if not unchanged(repo, marker):
                raise RuntimeError("checkout changed or was dirty during startup")
            current_tag = git(repo, "rev-parse", "--verify", TAG, check=False)
            if current_tag == marker["head"]:  # legacy known-good app may self-tag
                return
            if current_tag != marker["tag_oid"]:
                raise RuntimeError("known-good tag changed concurrently")
            git(repo, "update-ref", TAG, marker["head"], current_tag or "0" * len(marker["head"]))
            print(f"startup guard: verified known-good {marker['head']}", flush=True)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"startup guard: readiness verified, tag NOT advanced: {exc}", file=sys.stderr, flush=True)


def failed(repo: Path, path: Path, invocation: str, service_result: str) -> None:
    marker = load_marker(path, invocation)
    if marker is None or marker["phase"] != "starting" or service_result not in START_FAILURES:
        return
    with repo_lock(repo):
        if not unchanged(repo, marker):
            raise RuntimeError("startup guard: refusing rollback of changed, dirty or detached checkout")
        good = marker["known_good"]
        if not good:
            raise RuntimeError("startup guard: no known-good commit available")
        tag = git(repo, "rev-parse", "--verify", TAG, check=False)
        if tag not in (marker["tag_oid"], marker["head"]):
            raise RuntimeError("startup guard: known-good tag changed concurrently")
        if tag != marker["tag_oid"]:
            # A legacy app can force-tag HEAD before systemd readiness. Restore
            # the exact tag the independent pre-start hook pinned.
            git(repo, "update-ref", TAG, marker["tag_oid"], tag)
        tree = git(repo, "rev-parse", f"{good}^{{tree}}")
        if tree == git(repo, "rev-parse", "HEAD^{tree}"):
            print("startup guard: already running known-good tree; no further rollback", flush=True)
            return
        # Only a forward deployment on the same history is an eligible rollback.
        subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", good, marker["head"]],
                       check=True, timeout=30)
        rollback = git(
            repo, "-c", "user.name=Orchestra Startup Guard",
            "-c", "user.email=orchestra-startup-guard@localhost",
            "commit-tree", tree, "-p", marker["head"],
            "-m", f"Startup rollback to last-known-good {good}",
        )
        # A fast-forward preserves history and leaves the original branch checked
        # out. Git refuses untracked/ignored file collisions instead of deleting data.
        git(repo, "merge", "--ff-only", "--no-overwrite-ignore", rollback)
        print(f"startup guard: rolled back {marker['head']} to tree {tree} in {rollback}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("arm", "ready", "failed"))
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--marker", type=Path, required=True)
    parser.add_argument("--health-url", default="http://127.0.0.1:8888/static/css/style.css")
    parser.add_argument("--health-timeout", type=float, default=90)
    args = parser.parse_args()
    invocation = os.environ.get("INVOCATION_ID")
    if not invocation:
        parser.error("systemd INVOCATION_ID required")
    try:
        if args.action == "arm":
            arm(args.repo, args.marker, invocation)
        elif args.action == "ready":
            ready(args.repo, args.marker, invocation, args.health_url, args.health_timeout)
        else:
            failed(args.repo, args.marker, invocation, os.environ.get("SERVICE_RESULT", ""))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"startup guard {args.action}: {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
