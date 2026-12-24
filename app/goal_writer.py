"""Opt-in acceptance v2 authoring. Only read Git objects here, never run a check."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import subprocess

from app.acceptance import PYTEST_CONFIG_NAMES, parse_acceptance_command


def enabled() -> bool:
    return os.environ.get("ORCHESTRA_GOAL_V2_WRITES") == "1"


def require_enabled() -> None:
    if not enabled():
        raise ValueError("acceptance v2 is read-only while writes are disabled")


def command_alias(legacy: str, requested: str) -> str:
    legacy, requested = (legacy or "").strip(), requested.strip()
    if legacy and requested and legacy != requested:
        raise ValueError("conflicting acceptance commands")
    return requested or legacy


@dataclass(frozen=True)
class Source:
    repo: str
    ref: str = "HEAD"
    requested_branch: str = ""
    requested_repo: str = ""
    requested_env: str = ""


def _git(repo: str, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "--literal-pathspecs", *args],
            cwd=repo, capture_output=True, timeout=10, check=True,
            env={"PATH": os.defpath, "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
                 "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        )
        return result.stdout.decode("utf-8")
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot read acceptance base from local Git") from exc


def _path(raw: str) -> str:
    path = PurePosixPath(raw)
    if (path.is_absolute() or not path.parts or ".." in path.parts
            or any(part.lower() == ".git" for part in path.parts)
            or any(c in raw for c in "\\:*?[]") or not raw.isprintable()
            or raw.strip() != raw):
        raise ValueError("invalid acceptance input path")
    return str(path)


def _selectors(command: str) -> set[str]:
    argv = parse_acceptance_command(command)
    paths = set()
    if (len(argv) >= 2 and argv[1] in {"-c", "-lc"}
            and PurePosixPath(argv[0]).name in {"sh", "bash", "python", "python3"}):
        return paths
    pytest = any(PurePosixPath(arg).name in {"pytest", "py.test"} for arg in argv)
    for index, arg in enumerate(argv[1:], 1):
        if pytest and argv[index - 1] in {"-c", "--config-file"}:
            paths.add(_path(arg))
            continue
        if pytest and arg.startswith("--config-file="):
            paths.add(_path(arg.split("=", 1)[1]))
            continue
        if arg.startswith("-"):
            continue
        path, _, node = arg.partition("::")
        if (node or path.endswith(".py") or path.removeprefix("./").startswith("tests/")
                or path.removeprefix("./") == "tests" or PurePosixPath(path).name in PYTEST_CONFIG_NAMES):
            paths.add(_path(path))
    return paths


def resolve_inputs(*, repo: str, base_sha: str, command: str, manifest_paths: list[str]) -> dict:
    """Derive the same file identities at authoring and at independent verification."""
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", base_sha):
        raise ValueError("invalid acceptance base")
    roots = {_path(p) for p in manifest_paths} | _selectors(command)
    configs = {*PYTEST_CONFIG_NAMES, "conftest.py"}
    for root in roots:
        for directory in PurePosixPath(root).parents:
            configs.update(str(directory / name) for name in (*PYTEST_CONFIG_NAMES, "conftest.py"))
    entries = _git(repo, "ls-tree", "-rtz", base_sha, "--", *sorted(roots | configs))
    pinned = {}
    found = {"."}
    for entry in entries.split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, kind, oid = meta.split()
        if kind == "tree":
            if path in configs:
                raise ValueError("invalid test configuration path")
            found.add(path)
            continue
        if mode not in {"100644", "100755"} or kind != "blob":
            raise ValueError("acceptance inputs must be regular Git files")
        pinned[_path(path)] = oid
        found.add(path)

    absent = sorted(roots - found)
    for path in absent:
        file = PurePosixPath(path)
        # A symlink or gitlink in a parent component must not be mistaken
        # for a new file under a directory that is genuinely absent.
        for parent in reversed(file.parents):
            if str(parent) not in found:
                if _git(repo, "ls-tree", "-z", base_sha, "--", str(parent)):
                    raise ValueError("invalid acceptance input directory")
                break
        if not (file.suffix == ".py" and (file.name.startswith("test_") or file.name.endswith("_test.py"))):
            raise ValueError("only new test files may be absent from the acceptance base")
    return {"pinned_inputs": pinned, "absent_at_base": absent}


def resolve(acceptance: dict, source: Source) -> dict:
    require_enabled()
    if not acceptance["criterion"] and not acceptance["command"]:
        raise ValueError("a goal needs a criterion or command")
    if acceptance["env"] != "default":
        raise ValueError("unsupported acceptance profile")
    marker = Path(source.repo, ".git")
    if not marker.exists() or marker.is_symlink():
        raise ValueError("acceptance requires a scoped Git repository root")
    base = _git(source.repo, "rev-parse", "--verify", "--end-of-options", source.ref + "^{commit}").strip()
    inputs = resolve_inputs(repo=source.repo, base_sha=base, command=acceptance["command"],
                            manifest_paths=acceptance["manifest_paths"])
    return {**acceptance, "base_sha": base, **inputs}


def check_acceptance_write(previous: dict | None, incoming: dict) -> None:
    """Enforce the switch at the Git boundary, allowing unchanged projection writes."""
    if not isinstance(incoming, dict):
        raise ValueError("invalid acceptance contract")
    if previous == incoming:
        return
    previous_v2 = previous and previous.get("version") == 2
    if not previous_v2 and incoming.get("version") != 2:
        return
    require_enabled()
    if incoming.get("version") != 2:
        raise ValueError("cannot downgrade acceptance v2")
    if previous_v2 and previous.get("base_sha") != incoming.get("base_sha"):
        raise ValueError("cannot replace the acceptance base")
    if (incoming.get("env") != "default"
            or incoming.get("updated_by", {}).get("role") not in {"orchestrator", "sub-orchestrator"}
            or not {"criterion", "base_sha", "pinned_inputs", "absent_at_base"} <= incoming.keys()
            or not (incoming["criterion"] or incoming["command"])
            or incoming.get("revision") != (previous or {}).get("revision", 0) + 1):
        raise ValueError("invalid acceptance v2 write")
