#!/usr/bin/env python3
"""Classify git diff between base and head to decide if a restart is needed.

Usage:
    scripts/check_restart_needed.py [--base <rev>] [--head <rev>] [--json]

Default base resolution order:
  1. Live Orchestra ``code_rev`` from ``/api/restart/pending`` (if reachable and
     present in the target git repository).
  2. ``refs/tags/last-known-good`` (if present in the target git repository).
  3. ``<head>~1`` (if present).
  4. Git empty tree (for single-commit repositories).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.deploy_classifier import classify_changed_paths  # noqa: E402

_EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_DEFAULT_ORCHESTRA_URL = "http://127.0.0.1:8888"


def _default_status_url() -> str:
    explicit = os.environ.get("ORCHESTRA_STATUS_URL", "").strip()
    if explicit:
        return explicit
    base = os.environ.get("ORCHESTRA_URL", _DEFAULT_ORCHESTRA_URL).strip().rstrip("/")
    if not base:
        return ""
    return f"{base}/api/restart/pending"


def _probe_live_code_rev(status_url: str, timeout: float = 0.5) -> str | None:
    if not status_url:
        return None
    req = urllib.request.Request(status_url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            raw = resp.read(65536)
    except (OSError, urllib.error.URLError, ValueError):
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    process = payload.get("process")
    if isinstance(process, dict):
        rev = process.get("code_rev")
        if isinstance(rev, str) and rev.strip():
            return rev.strip()
    rev = payload.get("code_rev")
    if isinstance(rev, str) and rev.strip():
        return rev.strip()
    return None


def _git_resolve_commit(repo: Path, rev: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def _resolve_base(
    repo: Path,
    explicit_base: str | None,
    head_sha: str,
    status_url: str,
    allow_live: bool,
) -> tuple[str, str]:
    if explicit_base is not None:
        sha = _git_resolve_commit(repo, explicit_base)
        if sha is None:
            raise RuntimeError(f"Invalid --base revision: {explicit_base!r}")
        return sha, "arg"

    if allow_live:
        live_rev = _probe_live_code_rev(status_url)
        if live_rev:
            sha = _git_resolve_commit(repo, live_rev)
            if sha is not None:
                return sha, "live_code_rev"

    lkg = _git_resolve_commit(repo, "refs/tags/last-known-good")
    if lkg is not None:
        return lkg, "last-known-good"

    parent = _git_resolve_commit(repo, f"{head_sha}~1")
    if parent is not None:
        return parent, "HEAD~1"

    return _EMPTY_TREE_SHA, "empty_tree"


def _git_diff_names(repo: Path, base_sha: str, head_sha: str) -> list[str]:
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "diff",
            "--name-only",
            "--no-renames",
            "-z",
            base_sha,
            head_sha,
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff failed: {err}")
    raw = proc.stdout.decode("utf-8", errors="surrogateescape")
    return [entry for entry in raw.split("\x00") if entry]


def _format_human(result: dict[str, object]) -> str:
    base_short = str(result["base"])[:12]
    head_short = str(result["head"])[:12]
    base_source = result["base_source"]
    changed = result["changed_files"]
    count = len(changed) if isinstance(changed, list) else 0

    lines = [f"diff: {base_short}..{head_short} ({base_source}, {count} file(s))"]
    if result["hot_reload_only"]:
        lines.append("decision: HOT_RELOAD_ONLY (no restart needed)")
    else:
        web = "yes" if result["requires_web_restart"] else "no"
        mux = "yes" if result["requires_mux_restart"] else "no"
        lines.append(f"decision: RESTART_REQUIRED (web={web}, mux={mux})")

    for label, key in (
        ("restart_triggers", "restart_triggers"),
        ("mux_triggers", "mux_triggers"),
        ("unknown_paths", "unknown_paths"),
        ("hot_reload_paths", "hot_reload_paths"),
    ):
        items = result[key]
        if isinstance(items, list) and items:
            lines.append(f"{label} ({len(items)}):")
            for item in items:
                lines.append(f"  - {item}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Classify git diff to determine whether Orchestra/mux restart is needed."
    )
    parser.add_argument("--base", default=None, help="Base git revision (default: live code_rev -> last-known-good -> HEAD~1)")
    parser.add_argument("--head", default="HEAD", help="Head git revision (default: HEAD)")
    parser.add_argument("--repo", default=".", help="Path to git repository (default: current directory)")
    parser.add_argument("--status-url", default=None, help="Override live Orchestra status URL for code_rev probe")
    parser.add_argument("--no-live", action="store_true", help="Skip live HTTP probe for code_rev")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    head_sha = _git_resolve_commit(repo, args.head)
    if head_sha is None:
        print(f"error: invalid --head revision {args.head!r} in {repo}", file=sys.stderr)
        return 2

    status_url = _default_status_url() if args.status_url is None else args.status_url
    try:
        base_sha, base_source = _resolve_base(
            repo=repo,
            explicit_base=args.base,
            head_sha=head_sha,
            status_url=status_url,
            allow_live=not args.no_live,
        )
        changed_files = _git_diff_names(repo, base_sha, head_sha)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    classification = classify_changed_paths(changed_files)
    result: dict[str, object] = {
        "base": base_sha,
        "base_source": base_source,
        "head": head_sha,
        "changed_files": changed_files,
        **classification,
    }

    if args.as_json:
        print(json.dumps(result, indent=2, sort_keys=False))
    else:
        print(_format_human(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
