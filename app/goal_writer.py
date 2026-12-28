"""Opt-in acceptance v2 authoring. Only read Git objects here, never run a check."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import subprocess

from app.acceptance import PYTEST_CONFIG_NAMES, classify_command


def enabled() -> bool:
    return os.environ.get("ORCHESTRA_GOAL_V2_WRITES") == "1"


def execution_enabled() -> bool:
    return enabled() or os.environ.get("ORCHESTRA_GOAL_V2_DRAIN") == "1"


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


def _branch_tip(repo: str, branch: str) -> str:
    # Resolve exactly one direct local branch. Do not DWIM a tag, remote or
    # revision expression, or follow a symbolic branch into another namespace.
    if not branch or branch.startswith(("refs/", "-")) or branch == "HEAD":
        raise ValueError("invalid acceptance branch")
    ref = "refs/heads/" + branch
    _git(repo, "check-ref-format", ref)
    entry = _git(repo, "for-each-ref", "--format=%(refname)%00%(symref)%00%(objecttype)%00%(objectname)", ref)
    fields = entry.rstrip("\n").split("\0")
    if len(fields) != 4 or fields[:3] != [ref, "", "commit"]:
        raise ValueError("expected a direct local acceptance branch")
    return fields[3]


@dataclass(frozen=True)
class Binding:
    repo: str
    common_dir: str
    worktree: str
    branch: str
    target: str

    def tips(self) -> tuple[str, str]:
        common = Path(self.common_dir).resolve()
        if (self.branch == self.target or common != Path(self.repo).resolve() / ".git"
                or not common.is_dir() or not self.worktree):
            raise ValueError("invalid acceptance repository binding")
        root, git_dir = _git(self.worktree, "rev-parse", "--path-format=absolute",
                             "--show-toplevel", "--git-common-dir").splitlines()
        if (Path(root).resolve() != Path(self.worktree).resolve() or Path(git_dir).resolve() != common
                or _git(self.worktree, "symbolic-ref", "--no-recurse", "HEAD").strip()
                != "refs/heads/" + self.branch):
            raise ValueError("acceptance worktree binding changed")
        return _branch_tip(self.repo, self.branch), _branch_tip(self.repo, self.target)

    def pin(self, previous: str = "", requested: str = "") -> Source:
        worker, target = self.tips()
        if previous or requested:
            if (len(previous) != len(target) or requested == previous or len(requested) != len(target)
                    or not re.fullmatch("[0-9a-f]+", requested)
                    or _git(self.repo, "cat-file", "-t", requested).strip() != "commit"):
                raise ValueError("rebase_base requires a new full commit ID")
            try:
                _git(self.repo, "merge-base", "--is-ancestor", previous, requested)
                _git(self.repo, "merge-base", "--is-ancestor", requested, target)
            except ValueError as exc:
                raise ValueError("base must descend from the old base and be reachable from the target") from exc
            base = requested
        else:
            base = _git(self.repo, "merge-base", "--all", worker, target).strip()
            if not base or "\n" in base:
                raise ValueError("expected a unique acceptance merge base")
        return Source(self.repo, base)


def _path(raw: str) -> str:
    path = PurePosixPath(raw)
    if (path.is_absolute() or not path.parts or ".." in path.parts
            or any(part.lower() == ".git" for part in path.parts)
            or any(c in raw for c in "\\:*?[]") or not raw.isprintable()
            or raw.strip() != raw):
        raise ValueError("invalid acceptance input path")
    return str(path)


_CONFIG = PYTEST_CONFIG_NAMES | {"conftest.py", "__init__.py"}


def _test_file(path: PurePosixPath) -> bool:
    return path.suffix == ".py" and (path.name.startswith("test_") or path.name.endswith("_test.py"))


def _selectors(command: str, *, config_paths: set[str] | None = None) -> set[str]:
    parsed = classify_command(command)
    argv = parsed.argv
    paths = set()
    if (len(argv) >= 2 and argv[1] in {"-c", "-lc"}
            and (parsed.python or PurePosixPath(argv[0]).name in {"sh", "bash"})):
        return paths
    start = parsed.pytest_index
    pytest = start is not None
    args = iter(argv[start or 1:])
    for arg in args:
        if pytest and (arg in {"-c", "--config-file"} or arg.startswith("--config-file=")
                       or (arg.startswith("-c") and len(arg) > 2)):
            config = _path(next(args, "") if arg in {"-c", "--config-file"}
                           else arg.split("=", 1)[1] if arg.startswith("--") else arg[2:])
            paths.add(config)
            if config_paths is not None:
                config_paths.add(config)
            continue
        if pytest and arg in {
            "-k", "-m", "-p", "-o", "-r", "-W", "-n", "--override-ini", "--tb",
            "--rootdir", "--basetemp", "--ignore", "--ignore-glob", "--deselect",
            "--maxfail", "--durations", "--color", "--capture", "--import-mode",
            "--junitxml", "--junit-xml", "--confcutdir", "--verbosity",
        }:
            next(args, None)
            continue
        if arg.startswith("-"):
            continue
        path, _, node = arg.partition("::")
        if (pytest or node or path.endswith(".py") or path.removeprefix("./").startswith("tests/")
                or path.removeprefix("./") == "tests" or PurePosixPath(path).name in PYTEST_CONFIG_NAMES):
            paths.add("." if pytest and path in {".", "./"} else _path(path))
    return paths


def _support_roots(roots: set[str]) -> set[PurePosixPath]:
    """Include shared helpers above a selected subdirectory, never the entire source tree."""
    support = set()
    for root in roots:
        path = PurePosixPath(root)
        directory = path.parent if path.suffix else path
        for parent in (*reversed(directory.parents), directory):
            if parent.name in {"test", "tests"}:
                support.add(parent)
                break
        else:
            if not directory.parts and _test_file(path):
                support.update({PurePosixPath("tests"), PurePosixPath("test")})
            elif root == "." or (directory.parts and path.suffix in {"", ".py"}):
                support.add(directory)
    return support


def _support_file(path: PurePosixPath, support: set[PurePosixPath]) -> bool:
    if _test_file(path):
        return False
    if PurePosixPath(".") in support and (
        path.name in _CONFIG - {"__init__.py"} or any(p.name in {"test", "tests"} for p in path.parents)
    ):
        return True
    return any(parent.parts and parent in support for parent in path.parents)


@dataclass(frozen=True)
class TestSelection:
    targets: set[str]
    added: set[str]
    modified: set[str]

    @property
    def provenance(self) -> str:
        if self.added or self.modified:
            return "author_tested"
        return "pinned" if self.targets else "unknown"


class OracleInputMutatedError(ValueError):
    """Raised when pinned, support, or ancestor config inputs change."""

    def __init__(self, mutated_paths: Iterable[str] = ()):
        super().__init__("oracle_input_mutated")
        self.mutated_paths: tuple[str, ...] = tuple(sorted({p for p in mutated_paths if p}))


def selection(repo: str, head: str, contract: dict) -> TestSelection:
    """Reconstruct proof eligibility from immutable inputs at evaluation and admission."""
    configs = set()
    selectors = _selectors(contract["command"], config_paths=configs) - configs
    roots = {_path(p) for p in contract["manifest_paths"]} | selectors
    support = _support_roots(roots)
    ancestors = {PurePosixPath(".")}
    for root in roots:
        ancestors.update(PurePosixPath(root).parents)
    pins = contract["pinned_inputs"]
    added = set(contract["absent_at_base"])
    modified = set()
    selected = selectors or roots

    def is_target(name: str) -> bool:
        file = PurePosixPath(name)
        return (name not in configs and _test_file(file)
                and (name in selected or any(str(p) in selected for p in file.parents)))

    targets = {name for name in pins if is_target(name) or
               (name in selectors and name.endswith(".py") and PurePosixPath(name).name not in _CONFIG)}
    # Read just changed names and modes, including both sides of renames. The
    # gate runs under a transaction and must never export blobs or run tests.
    delta = _git(repo, "diff-tree", "-r", "--raw", "--no-commit-id", "--no-renames",
                 "-z", contract["base_sha"], head, "--").split("\0")
    mutated: set[str] = set()
    for index in range(0, len(delta) - 1, 2):
        before, after, *_ = delta[index].removeprefix(":").split()
        name = delta[index + 1]
        path = PurePosixPath(name)
        if name in pins:
            if (contract["required"] is not False or name not in targets or not _test_file(path)
                    or before != after or after not in {"100644", "100755"}):
                mutated.add(name)
            else:
                modified.add(name)
        elif (_support_file(path, support) or (path.name in _CONFIG and path.parent in ancestors)):
            mutated.add(name)
        elif is_target(name):
            if before != "000000" or after not in {"100644", "100755"}:
                if not mutated:
                    raise ValueError("missing_candidate_test")
                continue
            added.add(name)
    if mutated:
        raise OracleInputMutatedError(mutated)
    return TestSelection(targets | added, added, modified)


def resolve_inputs(*, repo: str, base_sha: str, command: str, manifest_paths: list[str]) -> dict:
    """Derive the same file identities at authoring and at independent verification."""
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", base_sha):
        raise ValueError("invalid acceptance base")
    roots = {_path(p) for p in manifest_paths} | _selectors(command)
    support = _support_roots(roots)
    configs = set(_CONFIG)
    for root in roots:
        for directory in PurePosixPath(root).parents:
            configs.update(str(directory / name) for name in _CONFIG)
    paths = roots | configs | set(map(str, support))
    entries = _git(repo, "ls-tree", "-rtz", base_sha, "--", *sorted(paths))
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
        file = PurePosixPath(path)
        if (path not in roots and path not in configs and not _support_file(file, support)
                and not ("." in roots and _test_file(file))
                and not any(parent.parts and str(parent) in roots for parent in file.parents)):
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
        if not _test_file(file):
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


@dataclass(frozen=True)
class Edit:
    """Explicit transition, re-derived from the canonical record at publication."""
    action: str
    actor: dict
    timestamp: str
    binding: Binding | None
    requested: str

    def apply(self, previous: dict) -> dict:
        require_enabled()
        author = previous.get("updated_by") or {}
        if (previous.get("version") != 2 or not previous.get("revision")
                or str(author.get("scope") or "").rstrip("/") != self.actor["scope"].rstrip("/")
                or self.actor.get("role") not in {"orchestrator", "sub-orchestrator"}):
            raise ValueError("expected an existing v2 contract and its parent")
        audit = dict(revision=previous["revision"] + 1, updated_at=self.timestamp,
                     updated_by={**self.actor, "action": self.action})
        if self.action == "clear" and not self.requested:
            return dict(version=1, command="", required=False, manifest_paths=[], **audit)
        if (self.action != "rebase_base" or not self.binding or not self.requested
                or not {"base_sha", "criterion", "env", "pinned_inputs", "absent_at_base"} <= previous.keys()):
            raise ValueError("expected clear or rebase_base with a bound target and base commit")
        source = self.binding.pin(previous.get("base_sha", ""), self.requested)
        return resolve({**previous, **audit}, source)


def check_acceptance_write(previous: dict | None, incoming: dict, edit: Edit | None = None) -> None:
    """Enforce the switch at the Git boundary, allowing unchanged projection writes."""
    if not isinstance(incoming, dict):
        raise ValueError("invalid acceptance contract")
    if edit:
        if not previous or edit.apply(previous) != incoming:
            raise ValueError("acceptance edit no longer matches the canonical contract")
        return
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
