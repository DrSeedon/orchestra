"""Offline v2 candidate evidence. No task writes, scheduling or completion decisions.

Call only for an operator-authorized contract, with the safe acceptance runner.
Fresh Git snapshots isolate inputs. They are not a sandbox for hostile programs.
"""

from __future__ import annotations

import copy
import hashlib
import math
import os
import re
import shlex
import subprocess
import tempfile
from pathlib import Path

from app import acceptance as runner
from app import goal_pytest
from app import goal_writer

_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_REGULAR = {"100644", "100755"}
# Each export temporarily stores both the batch and the extracted files.
_MAX_TREE_BYTES = 512 * 1024 * 1024
_Tree = dict[str, tuple[str, str]]  # repo-relative path -> (mode, object ID)


class _Refusal(Exception):
    """Fixed diagnostics only. Never return command text, paths or tool output."""


def _oid(value: object) -> str:
    return value if isinstance(value, str) and _OID.fullmatch(value) else ""


def _git(repo: str, *args: str, data: bytes = b"", stdout=subprocess.PIPE) -> bytes:
    env = {
        "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
    }
    proc = subprocess.run(
        ["git", "--no-replace-objects", "-c", "core.fsmonitor=false", *args],
        cwd=repo, env=env, timeout=30, check=True, stderr=subprocess.DEVNULL,
        stdout=stdout, input=data,
    )
    return proc.stdout or b""


def _check_head(repo: str, head: str) -> None:
    if _git(repo, "rev-parse", "--show-prefix") != b"\n":
        raise _Refusal("invalid_worker_head")
    if _git(repo, "rev-parse", "--verify", "HEAD^{commit}").strip() != head.encode():
        raise _Refusal("worker_head_changed")
    if _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=normal",
            "--ignore-submodules=none"):
        raise _Refusal("dirty_worktree")


def _tree(repo: str, sha: str) -> _Tree:
    tree = {}
    remaining = _MAX_TREE_BYTES
    # Use raw blobs. Archive attributes may omit or substitute committed inputs,
    # and checking out an index can execute filters or populate external links.
    for entry in _git(repo, "ls-tree", "-rzl", sha).split(b"\0"):
        if not entry:
            continue
        meta, raw = entry.split(b"\t", 1)
        mode, kind, oid, size = meta.decode("ascii").split()
        name = raw.decode("utf-8")
        parts = name.split("/")
        if (kind != "blob" or mode not in _REGULAR | {"120000"} or not _oid(oid)
                or any(p in {"", ".", "..", ".git"} for p in parts)
                or parts[0] == ".venv" or name in tree):
            raise _Refusal("snapshot_failed")
        remaining -= int(size)
        if remaining < 0:
            raise _Refusal("snapshot_failed")
        tree[name] = (mode, oid)
    return tree


def _export(repo: str, tree: _Tree, dest: Path) -> None:
    # Batch over immutable object IDs without holding repository contents in RAM.
    links = {}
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
                if remaining > 4096:
                    raise _Refusal("snapshot_failed")
                target = batch.read(remaining).decode()
                # Create links last, only to regular files inside this export.
                relative = path.parent / target
                if (Path(target).is_absolute() or ".." in Path(target).parts
                        or tree.get(str(relative.relative_to(dest)), ("",))[0] not in _REGULAR):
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

    old, candidate = _tree(repo, base), _tree(repo, head)
    try:
        selection = goal_writer.selection(repo, head, contract)
    except ValueError as exc:
        if str(exc) in {"oracle_input_mutated", "missing_candidate_test"}:
            raise _Refusal(str(exc)) from exc
        raise _Refusal("invalid_contract") from exc
    for name, blob in pins.items():
        if name not in old or old[name][0] not in _REGULAR or old[name][1] != blob:
            raise _Refusal("invalid_contract")
        if name in selection.modified:
            old[name] = candidate[name]
        elif candidate.get(name) != old[name]:
            raise _Refusal("oracle_input_mutated")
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
        out["reason"] = str(exc)
    except (ImportError, OSError, subprocess.SubprocessError, ValueError, TypeError, OverflowError):
        out["reason"] = "snapshot_failed"
    return out
