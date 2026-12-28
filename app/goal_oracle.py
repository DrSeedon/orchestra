"""Offline v2 candidate evidence. No task writes, scheduling or completion decisions.

Call only for an operator-authorized contract, with the safe acceptance runner.
Fresh Git snapshots isolate inputs. They are not a sandbox for hostile programs.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
import fnmatch
import hashlib
import math
import os
import posixpath
import re
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable

from app import acceptance as runner
from app import goal_pytest
from app import goal_writer
from app import pipeline
from app import sparse_worktree

_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_REGULAR = {"100644", "100755"}
# Each export temporarily stores both the batch and the extracted files.
_MAX_TREE_BYTES = 512 * 1024 * 1024
_MAX_SYMLINK_BYTES = 4096
_Tree = dict[str, tuple[str, str]]  # repo-relative path -> (mode, object ID)
_GIT_ENV = {
    "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_OPTIONAL_LOCKS": "0", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
}


_MAX_MUTATED_PATHS = 20


class _Refusal(Exception):
    """Fixed diagnostics only, except validated mutated_paths on oracle_input_mutated."""

    def __init__(self, reason: str, mutated_paths: Iterable[str] = ()):
        super().__init__(reason)
        self.reason = reason
        self.mutated_paths: tuple[str, ...] = tuple(sorted({p for p in mutated_paths if p}))


def _oid(value: object) -> str:
    return value if isinstance(value, str) and _OID.fullmatch(value) else ""


def _git(repo: str, *args: str, data: bytes = b"", stdout=subprocess.PIPE) -> bytes:
    proc = subprocess.run(
        ["git", "--no-replace-objects", "-c", "core.fsmonitor=false", *args],
        cwd=repo, env=_GIT_ENV, timeout=30, check=True, stderr=subprocess.DEVNULL,
        stdout=stdout, input=data,
    )
    return proc.stdout or b""


def _git_probe(cmd: list[str], *, cwd: str, **_kwargs) -> subprocess.CompletedProcess[str]:
    if not cmd or cmd[0] != "git":
        raise _Refusal("snapshot_failed")
    return subprocess.run(
        ["git", "--no-replace-objects", "-c", "core.fsmonitor=false", *cmd[1:]],
        cwd=cwd, env=_GIT_ENV, timeout=30, check=False,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace",
    )


def _repo_root(repo: str) -> Path:
    try:
        common = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").decode("utf-8").strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return Path(repo).resolve()
    git_dir = Path(common)
    return git_dir.parent if git_dir.name == ".git" else Path(repo).resolve()


def _branch_name(repo: str) -> str:
    try:
        return _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD").decode("utf-8").strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return ""


def _sparse_rule(repo: str) -> sparse_worktree.Rule | None:
    try:
        cfg = pipeline.load_pipeline(pipeline.DEFAULT_PIPELINE)
    except (FileNotFoundError, OSError, ValueError):
        return None
    return sparse_worktree.resolve_rule(cfg.defaults.worktree.sparse, _repo_root(repo))


def _dir_pattern_parts(patterns: Iterable[str]) -> tuple[tuple[str, ...], ...]:
    out: list[tuple[str, ...]] = []
    for raw in patterns:
        stripped = raw.strip("/")
        if stripped:
            out.append(tuple(stripped.split("/")))
    return tuple(out)


def _parts_match_dir(parts: list[str], pat: tuple[str, ...]) -> bool:
    return len(parts) > len(pat) and all(
        fnmatch.fnmatchcase(seg, pattern) for seg, pattern in zip(parts, pat)
    )


@dataclass(frozen=True)
class _SparseFilter:
    exclude: tuple[tuple[str, ...], ...] = ()
    keep_dirs: tuple[tuple[str, ...], ...] = ()
    keep_paths: frozenset[str] = frozenset()

    def is_excluded(self, parts: list[str], name: str) -> bool:
        if not self.exclude or name in self.keep_paths:
            return False
        if not any(_parts_match_dir(parts, pat) for pat in self.exclude):
            return False
        return not any(_parts_match_dir(parts, pat) for pat in self.keep_dirs)


def _sparse_filter(
    repo: str, *, refs: Iterable[str] = (), keep_paths: Iterable[str] = (),
) -> _SparseFilter:
    rule = _sparse_rule(repo)
    if rule is None:
        return _SparseFilter()
    keep_dirs: list[str] = list(rule.include)
    task_id = sparse_worktree.task_id_from_branch(_branch_name(repo))
    if task_id:
        keep_dirs.extend(sparse_worktree.own_patterns(rule, task_id))
    if rule.reference_scan:
        seen_refs: set[str] = set()
        repo_path = Path(repo)
        for ref in refs:
            if ref and ref not in seen_refs:
                seen_refs.add(ref)
                keep_dirs.extend(sparse_worktree.referenced_dirs(rule, _git_probe, repo_path, ref))
    return _SparseFilter(
        exclude=_dir_pattern_parts(rule.exclude),
        keep_dirs=_dir_pattern_parts(keep_dirs),
        keep_paths=frozenset(keep_paths),
    )


def _changed_paths(repo: str, base: str, head: str) -> set[str]:
    raw = _git(
        repo, "diff-tree", "-r", "--name-only", "--no-commit-id", "--no-renames",
        "-z", base, head, "--",
    )
    return {entry.decode("utf-8") for entry in raw.split(b"\0") if entry}


def _tracked_dirs(tree: _Tree) -> set[str]:
    dirs: set[str] = set()
    for name in tree:
        parent = posixpath.dirname(name)
        while parent and parent not in dirs:
            dirs.add(parent)
            parent = posixpath.dirname(parent)
    return dirs


def _resolve_symlink_target(name: str, target: str, symlink_names: set[str]) -> str:
    if (not target or len(target.encode("utf-8")) > _MAX_SYMLINK_BYTES or "\x00" in target
            or target.startswith("/") or posixpath.isabs(target)):
        raise _Refusal("snapshot_failed")
    parent = posixpath.dirname(name)
    cur = parent.split("/") if parent else []
    for idx in range(1, len(cur) + 1):
        if "/".join(cur[:idx]) in symlink_names:
            raise _Refusal("snapshot_failed")
    for seg in target.split("/"):
        if seg in {"", "."}:
            continue
        if seg == "..":
            if not cur:
                raise _Refusal("snapshot_failed")
            cur.pop()
            continue
        if seg == ".git":
            raise _Refusal("snapshot_failed")
        cur.append(seg)
        if cur[0] == ".venv" or "/".join(cur) in symlink_names:
            raise _Refusal("snapshot_failed")
    if not cur:
        raise _Refusal("snapshot_failed")
    norm = "/".join(cur)
    if norm in {".", ".."} or norm.startswith("../"):
        raise _Refusal("snapshot_failed")
    return norm


def _read_symlink_targets(repo: str, symlinks: list[tuple[str, str]]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    with tempfile.TemporaryFile() as batch:
        ids = "".join(oid + "\n" for _, oid in symlinks).encode("ascii")
        _git(repo, "cat-file", "--batch", data=ids, stdout=batch)
        batch.seek(0)
        for name, oid in symlinks:
            header = batch.readline(128).split()
            if len(header) != 3:
                raise _Refusal("snapshot_failed")
            obj, kind, size_b = header
            if obj != oid.encode("ascii") or kind != b"blob":
                raise _Refusal("snapshot_failed")
            size = int(size_b)
            if size == 0 or size > _MAX_SYMLINK_BYTES:
                raise _Refusal("snapshot_failed")
            raw = batch.read(size)
            if len(raw) != size or batch.read(1) != b"\n":
                raise _Refusal("snapshot_failed")
            try:
                target = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _Refusal("snapshot_failed") from exc
            out.append((name, target))
    return out


def _check_head(repo: str, head: str) -> None:
    if _git(repo, "rev-parse", "--show-prefix") != b"\n":
        raise _Refusal("invalid_worker_head")
    if _git(repo, "rev-parse", "--verify", "HEAD^{commit}").strip() != head.encode():
        raise _Refusal("worker_head_changed")
    if _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=normal",
            "--ignore-submodules=none"):
        raise _Refusal("dirty_worktree")


def _tree(repo: str, sha: str, *, sparse_filter: _SparseFilter | None = None) -> _Tree:
    if sparse_filter is None:
        sparse_filter = _sparse_filter(repo, refs=(sha,))
    tree: _Tree = {}
    excluded_regular: dict[str, tuple[str, str, int]] = {}
    excluded_symlinks: set[str] = set()
    kept_symlinks: list[tuple[str, str]] = []
    seen: set[str] = set()
    remaining = _MAX_TREE_BYTES
    # Use raw blobs. Archive attributes may omit or substitute committed inputs,
    # and checking out an index can execute filters or populate external links.
    for entry in _git(repo, "ls-tree", "-rzl", sha).split(b"\0"):
        if not entry:
            continue
        meta, raw = entry.split(b"\t", 1)
        mode, kind, oid, size_text = meta.decode("ascii").split()
        name = raw.decode("utf-8")
        parts = name.split("/")
        if (any(p in {"", ".", "..", ".git"} for p in parts)
                or parts[0] == ".venv" or name in seen):
            raise _Refusal("snapshot_failed")
        seen.add(name)
        if sparse_filter.is_excluded(parts, name):
            if kind == "blob" and mode in _REGULAR and _oid(oid):
                excluded_regular[name] = (mode, oid, int(size_text))
            elif kind == "blob" and mode == "120000" and _oid(oid):
                excluded_symlinks.add(name)
            continue
        if kind != "blob" or mode not in _REGULAR | {"120000"} or not _oid(oid):
            raise _Refusal("snapshot_failed")
        remaining -= int(size_text)
        if remaining < 0:
            raise _Refusal("snapshot_failed")
        tree[name] = (mode, oid)
        if mode == "120000":
            kept_symlinks.append((name, oid))

    if kept_symlinks:
        all_symlinks = {name for name, _ in kept_symlinks} | excluded_symlinks
        targets = _read_symlink_targets(repo, kept_symlinks)
        resolved: list[tuple[str, str, str]] = []
        for name, target in targets:
            norm = _resolve_symlink_target(name, target, all_symlinks)
            resolved.append((name, target, norm))
            if not target.endswith("/") and norm not in tree and norm in excluded_regular:
                t_mode, t_oid, t_size = excluded_regular.pop(norm)
                remaining -= t_size
                if remaining < 0:
                    raise _Refusal("snapshot_failed")
                tree[norm] = (t_mode, t_oid)
        tracked_dirs = _tracked_dirs(tree)
        for _name, target, norm in resolved:
            is_reg = tree.get(norm, ("",))[0] in _REGULAR
            is_dir = norm in tracked_dirs
            if (target.endswith("/") and not is_dir) or not (is_reg or is_dir):
                raise _Refusal("snapshot_failed")
    return tree


def _export(repo: str, tree: _Tree, dest: Path) -> None:
    # Batch over immutable object IDs without holding repository contents in RAM.
    links = {}
    symlink_names = {name for name, (mode, _) in tree.items() if mode == "120000"}
    tracked_dirs = _tracked_dirs(tree)
    with tempfile.TemporaryFile() as batch:
        ids = "".join(oid + "\n" for _, oid in tree.values()).encode()
        _git(repo, "cat-file", "--batch", data=ids, stdout=batch)
        batch.seek(0)
        for name, (mode, oid) in tree.items():
            obj, kind, size = batch.readline(128).split()
            if obj != oid.encode() or kind != b"blob":
                raise _Refusal("snapshot_failed")
            remaining = int(size)
            path = dest / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if mode == "120000":
                if remaining == 0 or remaining > _MAX_SYMLINK_BYTES:
                    raise _Refusal("snapshot_failed")
                raw_target = batch.read(remaining)
                if len(raw_target) != remaining:
                    raise _Refusal("snapshot_failed")
                try:
                    target = raw_target.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise _Refusal("snapshot_failed") from exc
                # Create links last, only to regular files or tracked dirs inside this export.
                norm = _resolve_symlink_target(name, target, symlink_names)
                is_reg = tree.get(norm, ("",))[0] in _REGULAR
                is_dir = norm in tracked_dirs
                if (target.endswith("/") and not is_dir) or not (is_reg or is_dir):
                    raise _Refusal("snapshot_failed")
                links[path] = target
            else:
                with path.open("xb") as file:
                    while remaining:
                        chunk = batch.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise _Refusal("snapshot_failed")
                        file.write(chunk)
                        remaining -= len(chunk)
                if mode == "100755":
                    path.chmod(0o755)
            if batch.read(1) != b"\n":
                raise _Refusal("snapshot_failed")
    for path, target in links.items():
        path.symlink_to(target)

    # Expose just the trusted interpreter and pytest entry points. Never import
    # a worker's ignored environment or link a writable dependency directory.
    bin_dir = dest / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    python = runner.project_python(repo)
    for name in ("python", "python3", "pytest"):
        launcher = bin_dir / name
        args = " -m pytest" if name == "pytest" else ""
        launcher.write_text(
            f'#!/bin/sh\nexport PATH={shlex.quote(str(python.parent))}:"$PATH"\n'
            f'exec {shlex.quote(str(python))}{args} "$@"\n'
        )
        launcher.chmod(0o700)


def _resolve(repo: str, contract: dict) -> dict:
    # The reader owns shape validation. Reuse the writer's exact selector and
    # pin expansion so omitted pins cannot silently weaken verification.
    from app.task_store import validate_acceptance
    from app.goal_writer import resolve_inputs

    validate_acceptance(contract)
    return resolve_inputs(
        repo=repo, base_sha=contract["base_sha"], command=contract["command"],
        manifest_paths=contract["manifest_paths"],
    )


def _snapshots(repo: str, head: str, contract: dict) -> tuple[_Tree, _Tree, goal_writer.TestSelection]:
    base = contract["base_sha"]
    _check_head(repo, head)
    if _git(repo, "rev-parse", "--verify", base + "^{commit}").strip() != base.encode():
        raise _Refusal("invalid_contract")
    try:
        _git(repo, "merge-base", "--is-ancestor", base, head)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            raise _Refusal("base_not_ancestor") from exc
        raise

    try:
        resolved = _resolve(repo, contract)
        pins = contract["pinned_inputs"]
        absent = contract["absent_at_base"]
        if pins != resolved["pinned_inputs"] or set(absent) != set(resolved["absent_at_base"]):
            raise _Refusal("invalid_contract")
    except (ValueError, KeyError, TypeError) as exc:
        raise _Refusal("invalid_contract") from exc

    try:
        selection = goal_writer.selection(repo, head, contract)
    except ValueError as exc:
        if str(exc) in {"oracle_input_mutated", "missing_candidate_test"}:
            raise _Refusal(
                str(exc),
                mutated_paths=getattr(exc, "mutated_paths", ())
                if str(exc) == "oracle_input_mutated" else (),
            ) from exc
        raise _Refusal("invalid_contract") from exc

    keep_paths = (
        set(pins)
        | set(absent)
        | selection.targets
        | selection.added
        | selection.modified
        | _changed_paths(repo, base, head)
    )
    sparse_filter = _sparse_filter(repo, refs=(base, head), keep_paths=keep_paths)
    old = _tree(repo, base, sparse_filter=sparse_filter)
    candidate = _tree(repo, head, sparse_filter=sparse_filter)
    mutated_pins: set[str] = set()
    for name, blob in pins.items():
        if name not in old or old[name][0] not in _REGULAR or old[name][1] != blob:
            raise _Refusal("invalid_contract")
        if name in selection.modified:
            old[name] = candidate[name]
        elif candidate.get(name) != old[name]:
            mutated_pins.add(name)
    if mutated_pins:
        raise _Refusal("oracle_input_mutated", mutated_paths=sorted(mutated_pins))
    for name in selection.added:
        if name in old or any(p.startswith(name + "/") for p in old):
            raise _Refusal("invalid_contract")
        if name not in candidate or candidate[name][0] not in _REGULAR:
            raise _Refusal("missing_candidate_test")
        old[name] = candidate[name]
    return candidate, old, selection


def _command(command: str) -> tuple[str | list[str], bool]:
    parsed = runner.classify_command(command)
    if not parsed.argv:
        raise _Refusal("invalid_contract")
    if parsed.pytest_index is None:
        return shlex.join(parsed.launch(Path(".venv/bin/python"))), False
    return parsed.argv[parsed.pytest_index:], True


def _run(repo: str, head: str, tree: _Tree, command: str | list[str], timeout: float | None) -> dict:
    with tempfile.TemporaryDirectory(prefix="goal-") as private:
        root = Path(private) / "candidate"
        root.mkdir()
        directory = str(root)
        _export(repo, tree, root)
        _check_head(repo, head)
        if isinstance(command, list):
            # Only _export can supply this launcher. Its interpreter is
            # selected before any files from the snapshot can run.
            invocation = shlex.join([
                ".venv/bin/python", "-I", "-B", "-S", str(Path(goal_pytest.__file__).resolve()),
                *command,
            ])
        else:
            invocation = command
        try:
            result = runner.run_command(invocation, directory, timeout=timeout)
        except Exception as exc:
            raise _Refusal("runner_error") from exc
        if isinstance(command, list) and isinstance(result, dict):
            report = goal_pytest.read_report(root, result.get("exit_code"))
            # The runner always supplies check_status, including launch errors.
            # Only older diagnostic adapters can omit both fields.
            if report is not None or "check_status" in result:
                result = {**result, "pytest_report": report}
    _check_head(repo, head)
    if (not isinstance(result, dict) or not isinstance(result.get("output"), str)
            or (result.get("exit_code") is not None and type(result["exit_code"]) is not int)):
        raise _Refusal("runner_error")
    # Keep path normalization private. Only the digest may leave the oracle.
    output = result["output"]
    for root in (directory, os.path.abspath(repo)):
        output = output.replace(root + os.sep, "").replace(root, "<root>")
    return {**result, "output": output}


def _nodes(result: dict, label: str) -> set[str]:
    if "pytest_report" in result:
        return (result["pytest_report"] or {}).get(label, set())
    # Legacy output-only adapters support diagnostics, never a passing verdict.
    # Parametrized node IDs can contain spaces. Ignore changing assertions and
    # traceback text after the short-summary delimiter.
    nodes = set()
    summary = result["output"].rpartition(" short test summary info ")[2]
    for line in summary.splitlines():
        if line.startswith(label + " "):
            item = line[len(label) + 1:]
            node, _, detail = item.partition(" - ")
            while node.count("[") > node.count("]") and detail:
                # The delimiter may also appear inside a parameter ID.
                part, _, detail = detail.partition(" - ")
                node += " - " + part
            node = node.strip().removeprefix("./")
            if "::" in node and all(node.split("::")):
                nodes.add(node)
    return nodes


def _collection_paths(result: dict) -> set[str]:
    return (result.get("pytest_report") or {}).get("collection", set())


def _failure_signature(result: dict, pytest: bool) -> str:
    """Group failures without persisting even redacted runner output."""
    text = result["output"]
    if pytest:
        nodes = _nodes(result, "FAILED")
        if not nodes:
            return ""
        if "pytest_report" not in result:
            # A clipped legacy diagnostic can omit part of the failing set.
            counts = re.findall(r"^[= ]*(\d+) failed\b", text, re.MULTILINE)
            if ((counts and counts[-1] != str(len(nodes)))
                    or any("..." in node or "[redacted]" in node or node.startswith("/")
                           or node.count("[") != node.count("]") for node in nodes)):
                return ""
        key = "pytest\n" + "\n".join(sorted(nodes))
    else:
        # PR1 supplies only a bounded, redacted diagnostic. Normalize varying
        # process addresses and whitespace, preserving diagnostic differences.
        diagnostic = re.sub(r"\b0x[0-9a-fA-F]+\b", "<address>", text)
        diagnostic = " ".join(diagnostic.split())
        if not diagnostic.replace("[redacted]", "").strip():
            return ""
        key = "diagnostic\n" + diagnostic
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _status(result: dict, pytest: bool) -> str:
    if pytest and "pytest_report" in result and not result["pytest_report"]:
        return runner.INCONCLUSIVE
    code = result.get("exit_code")
    if type(code) is int:
        if result.get("status") == runner.PASSED and code == 0:
            return runner.PASSED
        if result.get("status") == runner.FAILED and 0 < code < 126:
            if not pytest or (code == 1 and _nodes(result, "FAILED")):
                return runner.FAILED
    return runner.INCONCLUSIVE


def _evaluate(contract: dict, repo: str, timeout: float | None, out: dict) -> None:
    head = out["worker_head"]
    if not head or not repo:
        raise _Refusal("invalid_worker_head")
    if (type(contract.get("version")) is not int or contract["version"] != 2
            or contract.get("env") != "default" or not out["base_sha"]
            or not isinstance(contract.get("criterion"), str)
            or not isinstance(contract.get("command"), str)
            or (timeout is not None and (not math.isfinite(timeout) or timeout <= 0))):
        raise _Refusal("invalid_contract")
    try:
        command, pytest = _command(contract["command"])
    except ValueError as exc:
        raise _Refusal("invalid_contract") from exc
    candidate, rollback, selection = _snapshots(repo, head, contract)
    targets = selection.targets
    out["provenance"] = selection.provenance
    control = _run(repo, head, candidate, command, timeout)
    status = _status(control, pytest)
    out.update(candidate_status=status, exit_code=control.get("exit_code"))
    if status == runner.FAILED:
        out.update(status=runner.FAILED, reason="candidate_failed")
        signature = _failure_signature(control, pytest)
        if signature:
            out["failure_signature"] = signature
        return
    if status != runner.PASSED:
        raise _Refusal("timeout" if control.get("reason") == "timeout" else "candidate_inconclusive")

    passed = _nodes(control, "PASSED") if pytest else set()
    tested = {node.split("::", 1)[0] for node in passed}
    if ((pytest and not passed) or not (selection.added | selection.modified) <= tested
            or (out["provenance"] == "pinned" and not tested <= targets)):
        raise _Refusal("candidate_inconclusive")
    probe = _run(repo, head, rollback, command, timeout)
    base_status = _status(probe, pytest)
    code = probe.get("exit_code")
    out.update(base_status=base_status, base_exit_code=code)
    if base_status == runner.PASSED:
        if selection.modified or (pytest and not passed <= _nodes(probe, "PASSED")):
            raise _Refusal("base_inconclusive")
        evidence = "invariant"
    elif candidate == rollback:
        # A different outcome on byte-identical trees is not sensitivity.
        raise _Refusal("base_inconclusive")
    elif base_status == runner.FAILED:
        # A pinned failure cannot justify weakening a different modified file.
        red = {node.split("::", 1)[0] for node in passed & _nodes(probe, "FAILED")}
        if not pytest or not red & targets or not selection.modified <= red:
            raise _Refusal("unattributed_failure")
        evidence = "red_green"
    elif (pytest and not selection.modified and probe.get("status") == runner.FAILED
          and code in (2, 4) and _collection_paths(probe) & tested & targets):
        out["base_status"] = runner.FAILED
        evidence = "red_at_collection"
    else:
        raise _Refusal("timeout" if probe.get("reason") == "timeout" else "base_inconclusive")
    if pytest and not (control.get("pytest_report") and probe.get("pytest_report")):
        raise _Refusal("base_inconclusive")
    out.update(status=runner.PASSED, reason="", evidence=evidence)


def evaluate_candidate(
    *, acceptance: dict, worktree_path: str, worker_head: str, timeout: float | None = None,
) -> dict:
    """Compare a clean committed HEAD with its base using the same declared tests.

    Timeout is per command. A passed comparison is evidence only. In particular,
    an invariant or a worker's own test cannot independently verify a change.
    """
    contract = copy.deepcopy(acceptance) if isinstance(acceptance, dict) else {}
    out = {
        "worker_head": _oid(worker_head), "base_sha": _oid(contract.get("base_sha")),
        "status": runner.INCONCLUSIVE, "reason": "", "provenance": "unknown",
        "candidate_status": runner.SKIPPED, "base_status": runner.SKIPPED,
        "exit_code": None, "base_exit_code": None, "evidence": "unknown",
    }
    try:
        _evaluate(contract, worktree_path, timeout, out)
    except _Refusal as exc:
        out["reason"] = exc.reason
        if exc.reason == "oracle_input_mutated" and exc.mutated_paths:
            out["mutated_paths"] = list(exc.mutated_paths)[:_MAX_MUTATED_PATHS]
    except (ImportError, OSError, subprocess.SubprocessError, ValueError, TypeError, OverflowError):
        out["reason"] = "snapshot_failed"
    return out
