"""Platform-run ticket acceptance. The worker does not execute this."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import selectors
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from app.db import get_session
from app.publication_secrets import archive_safe_text, secret_name
from app.runtime_history import sanitize_sensitive_text
from app.secret_mask import _NAMED

PASSED = "passed"
FAILED = "failed"
INCONCLUSIVE = "inconclusive"
SKIPPED = "skipped"

DEFAULT_TIMEOUT_SECONDS = 180.0
_OUTPUT_TAIL = 4000
FIX_ACCEPTANCE_THEN_RETRY = "FIX_ACCEPTANCE_THEN_RETRY"
_SHELL_EXECUTABLES = {
    "bash", "sh", "/bin/bash", "/bin/sh", "/usr/bin/bash", "/usr/bin/sh",
}
PYTEST_CONFIG_NAMES = frozenset({
    "pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini",
    "pyproject.toml", "tox.ini", "setup.cfg",
})
_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?")
_PYTEST = {"pytest", "py.test"}


class AcceptanceCommandError(ValueError):
    """An acceptance command cannot honor the runner's literal-argv contract."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _apparent_shell_syntax(command: str) -> str:
    quote = ""
    index = 0
    while index < len(command):
        char = command[index]

        if quote == "'":
            if char == "'":
                quote = ""
            index += 1
            continue

        if char == "\\":
            index += 2
            continue
        if char in {"'", '"'}:
            if quote == char:
                quote = ""
            elif not quote:
                quote = char
            index += 1
            continue

        if char == "`":
            return "backtick command substitution"
        if char == "$" and index + 1 < len(command):
            following = command[index + 1]
            if following == "(":
                return "command substitution '$('"
            if following == "{":
                return "variable substitution '${...}'"
            if following in {"'", '"'}:
                return "shell-specific dollar quoting"
            if following.isalnum() or following in "_@*#?$!-":
                return "variable substitution"

        if not quote:
            pair = command[index:index + 2]
            if pair in {"&&", "||"}:
                return f"shell operator '{pair}'"
            if char in "|;&":
                return f"shell operator '{char}'"
            if char in "<>":
                return f"shell redirection '{char}'"
            if char in "\r\n":
                return "shell command separator (newline)"

        index += 1
    return ""


def parse_acceptance_command(command: str) -> list[str]:
    """Validate literal argv and translate supported uv aliases without running uv.

    Only `uv run [--frozen] python[3] ...` and `uv run [--frozen] pytest ...`
    select the existing project environment. Never install or sync dependencies.
    """
    cmd = (command or "").strip()
    if not cmd:
        return []
    try:
        argv = shlex.split(cmd)
    except ValueError as exc:
        raise AcceptanceCommandError(
            "malformed_quoting",
            "acceptance_command has malformed quoting and cannot be parsed as argv: "
            f"{exc}. Repair the quoting before retrying.",
        ) from exc
    if not argv:
        raise AcceptanceCommandError(
            "empty_argv",
            "acceptance_command produces no executable argv; use an executable command "
            "or clear the acceptance command explicitly.",
        )
    if not argv[0]:
        raise AcceptanceCommandError(
            "empty_executable",
            "acceptance_command produces an empty executable; use an executable command "
            "or clear the acceptance command explicitly.",
        )

    if re.match(r"[A-Za-z_][A-Za-z0-9_]*=", argv[0]):
        raise AcceptanceCommandError(
            "environment_assignment",
            "acceptance_command must start with an executable. Remove the KEY=VALUE "
            "prefix or set non-sensitive variables inside an explicit bash -c script.",
        )
    if argv[0] in _SHELL_EXECUTABLES:
        if len(argv) != 3 or argv[1] not in {"-c", "-lc"} or not argv[2].strip():
            raise AcceptanceCommandError(
                "invalid_shell_wrapper",
                "acceptance_command may opt in to shell execution only as exactly "
                "bash/sh -c '<script>' or bash/sh -lc '<script>'.",
            )
        return argv

    shell_syntax = _apparent_shell_syntax(cmd)
    if shell_syntax:
        raise AcceptanceCommandError(
            "shell_syntax_requires_explicit_shell",
            "acceptance_command violates the literal-argv contract: "
            f"{shell_syntax} would be passed literally because the runner uses "
            "shell=False. Rewrite it as one executable argv, or opt in visibly with "
            "bash -lc '<script>'.",
        )
    if Path(argv[0]).name == "uv":
        start = 3 if argv[2:3] == ["--frozen"] else 2
        if (argv[1:2] != ["run"] or len(argv) <= start
                or argv[start] not in {"python", "python3", *_PYTEST}):
            raise AcceptanceCommandError(
                "unsupported_uv_command",
                "Use python -m pytest <selectors> or python <script> <args> "
                "with the preinstalled project environment. Only uv run and "
                "uv run --frozen are supported before python, python3 or pytest.",
            )
        return argv[start:]
    return argv


@dataclass(frozen=True)
class AcceptanceCommand:
    argv: list[str]
    python: bool
    pytest_index: int | None

    @property
    def project_entry(self) -> bool:
        """Only conventional entry points are aliases for the project runtime."""
        if not self.argv or (not self.python and self.pytest_index is None):
            return False
        executable = self.argv[0]
        return (Path(executable).parent == Path(".venv/bin")
                or executable in {"python", "python3", *_PYTEST})

    def launch(self, interpreter: Path) -> list[str]:
        if not self.project_entry:
            return self.argv
        if self.pytest_index is not None:
            return [str(interpreter), "-m", "pytest", *self.argv[self.pytest_index:]]
        return [str(interpreter), *self.argv[1:]]


def classify_command(command: str) -> AcceptanceCommand:
    """Recognize pytest only as the executable or the Python module being run."""
    argv = parse_acceptance_command(command)
    name = Path(argv[0]).name if argv else ""
    python = bool(_PYTHON.fullmatch(name))
    index = None
    if name in _PYTEST:
        index = 1
    elif python and argv[1:3] == ["-m", "pytest"]:
        index = 3
    return AcceptanceCommand(argv, python, index)


def project_python(repo: str, *, timeout: float = 3.0) -> Path:
    """Trust only the primary Git checkout's installed venv, never a linked one.

    Caller verifies project/worktree identity. Exports and synthetic roots with
    no Git metadata use the host fallback. Keep the executable symlink intact
    so CPython discovers pyvenv.cfg next to it.
    """
    fallback = Path(sys.executable)
    marker = Path(repo) / ".git"
    if marker.is_symlink() or not marker.exists():
        return fallback
    common = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir",
                       timeout=timeout).removesuffix("\n"))
    if not common.is_absolute() or common.name != ".git":
        return fallback
    env = common.parent / ".venv"
    python = env / "bin" / "python"
    if (os.pathsep in str(env) or env.is_symlink() or python.parent.is_symlink()
            or (env / "pyvenv.cfg").is_symlink() or not (env / "pyvenv.cfg").is_file()
            or not python.is_file() or not os.access(python, os.X_OK)):
        return fallback
    return python


_CLI_OPTION = re.compile(r"(?<!-)--([\w.-]+)(?:\s*=\s*|\s+)")
_CLI_VALUE = re.compile(
    r"""(?:[^\s"'\\]|\\.|"(?:[^"\\]|\\.)*(?:"|\\?\Z)|'[^']*(?:'|\Z))+""", re.S,
)


def _redact_options(text: str) -> str:
    """Mask a sensitive option and one shell word, including quoted newlines."""
    parts = []
    start = 0
    for option in _CLI_OPTION.finditer(text):
        if option.start() < start or not secret_name(option[1]):
            continue
        value = _CLI_VALUE.match(text, option.end())
        if value:
            parts.extend((text[start:option.start()], "[redacted]"))
            start = value.end()
    return "".join(parts) + text[start:]


def redact_diagnostic(text: str) -> str:
    """Strip credential values before truncation, including the display mask's tail."""
    # Use only in-memory literals. Do not load any project or service files here.
    literals = [
        (name, value) for name, value in os.environ.items()
        if value and (secret_name(name) or name.endswith("_ACCESS_KEY"))
    ]
    text = _redact_options(archive_safe_text(text, literals))
    text = re.sub(r"://[^\s/@]+@", "://[redacted]@", text)
    text = sanitize_sensitive_text(text)
    if "PRIVATE KEY-----" in text:
        return "[redacted]"
    # Avoid quadratic matching on long runs of dashes in test separators.
    text = re.sub(r"-{128,}", "---", text)
    text = _NAMED.sub("[redacted]", text)
    text = re.sub(r"""(?im)\b(?:\w+_)?ACCESS[_-]KEY['"]?\s*[:=].*""", "[redacted]", text)
    return text[-_OUTPUT_TAIL:]


def _environment(home: str, python: Path | None = None) -> dict[str, str]:
    """Disposable service state and no inherited credentials or startup hooks."""
    return {
        "PATH": os.pathsep.join((str((python or Path(sys.executable)).parent), "/usr/local/bin", os.defpath)),
        "HOME": home, "TMPDIR": home, "LANG": "C.UTF-8",
        "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "ORCHESTRA_DB_PATH": os.path.join(home, "checks.db"),
        "ORCHESTRA_TASK_REPOSITORY": os.path.join(home, "tasks"),
        "ORCHESTRA_RUNNER_SOCKET": os.path.join(home, "runner.sock"),
        "ORCHESTRA_ACP_MUX_SOCKET": os.path.join(home, "mux.sock"),
        "ORCHESTRA_ACP_OFFLINE": "1",
    }


def _launch_argv(argv: list[str]) -> list[str]:
    if argv[0] not in _SHELL_EXECUTABLES:
        return argv
    # Some /bin/sh implementations lack pipefail. Use Bash in POSIX mode for sh.
    # Even -lc must not run a profile that resets HOME/PATH or imports secrets.
    posix = ["--posix"] if Path(argv[0]).name == "sh" else []
    return ["/bin/bash", "--noprofile", "--norc", *posix, "-o", "pipefail", *argv[1:]]


def _capture(argv: list[str], cwd: str, home: str, budget: float, *,
             python: Path | None = None) -> tuple[int | None, str]:
    """Drain both pipes fairly under one deadline, even after the leader exits."""
    deadline = time.monotonic() + budget
    proc = subprocess.Popen(
        _launch_argv(argv), cwd=cwd, env=_environment(home, python), shell=False,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
    )
    tails = [bytearray(), bytearray()]
    limit = 4 * _OUTPUT_TAIL
    code = None
    try:
        with proc.stdout, proc.stderr, selectors.DefaultSelector() as selector:
            for stream, tail in zip((proc.stdout, proc.stderr), tails):
                selector.register(stream, selectors.EVENT_READ, tail)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                for key, _ in selector.select(remaining):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    key.data.extend(chunk)
                    del key.data[:-(limit + 1)]
            else:
                code = proc.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        pass
    finally:
        # Keep the leader unreaped until EOF or timeout so its PGID cannot be
        # reused while a descendant still holds a pipe. Never wait for more EOFs.
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass

    def diagnostic(tail: bytearray) -> str:
        # The beginning of a clipped line may have held a credential label.
        if len(tail) > limit:
            tail = tail.partition(b"\n")[2]
        return redact_diagnostic(tail.decode("utf-8", "replace"))

    # Also cover a credential split between the two concatenated streams.
    return code, redact_diagnostic("".join(map(diagnostic, tails)))


def run_command(
    command: str,
    cwd: str,
    *,
    timeout: float | None = None,
) -> dict:
    """Run a registered check. Isolation covers process state, not filesystem access."""
    budget = DEFAULT_TIMEOUT_SECONDS if timeout is None else timeout
    cmd = (command or "").strip()
    if not cmd:
        return {
            "status": SKIPPED, "check_status": "unverified", "reason": "no_command",
            "exit_code": None, "output": "",
        }
    unknown = {"status": INCONCLUSIVE, "check_status": "unverified", "exit_code": None}
    try:
        parsed = classify_command(cmd)
    except AcceptanceCommandError as exc:
        return {
            **unknown, "reason": "invalid_acceptance_command",
            "validation_error": exc.reason,
            "guidance": FIX_ACCEPTANCE_THEN_RETRY,
            "output": redact_diagnostic(str(exc)),
        }
    if not cwd or not Path(cwd).is_dir():
        return {**unknown, "reason": "cwd_missing", "output": ""}
    if not math.isfinite(budget) or budget <= 0:
        return {**unknown, "reason": "timeout", "output": ""}
    try:
        argv = parsed.argv
        python = None
        # A Git-free export supplies its own explicit .venv/bin launchers.
        if parsed.project_entry and ("/" not in argv[0] or (Path(cwd) / ".git").exists()):
            start = time.monotonic()
            python = project_python(cwd, timeout=min(budget, 3.0))
            argv = parsed.launch(python)
            budget -= time.monotonic() - start
            if budget <= 0:
                return {**unknown, "reason": "timeout", "output": ""}
        with tempfile.TemporaryDirectory(prefix="acceptance-") as home:
            code, output = _capture(argv, cwd, home, budget, python=python)
    except subprocess.TimeoutExpired:
        return {**unknown, "reason": "timeout", "output": ""}
    except FileNotFoundError:
        return {**unknown, "reason": "not_found", "output": "Executable or interpreter missing."}
    except (OSError, ValueError, OverflowError):
        return {**unknown, "reason": "os_error", "output": "Cannot run acceptance check."}
    if code is None:
        return {**unknown, "reason": "timeout", "output": output}
    status = PASSED if code == 0 else FAILED
    return {
        "status": status, "check_status": status, "reason": "" if code == 0 else "exit_nonzero",
        "exit_code": code, "output": output,
    }


def _git(worktree: str, *args: str, timeout: float = 30.0) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=worktree, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={"PATH": os.defpath, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"},
        text=True, timeout=timeout, check=False,
    )
    if proc.returncode != 0:
        raise ValueError(f"git {args[0]} failed with exit {proc.returncode}")
    return proc.stdout


def _tree_entries(worktree: str, ref: str, path: str, *, recursive: bool) -> list[dict]:
    args = ["ls-tree"]
    if recursive:
        args.append("-r")
    args.extend(("-z", ref, "--", path))
    output = _git(worktree, *args)
    entries = []
    for raw in output.split("\0"):
        if not raw:
            continue
        metadata, relative = raw.split("\t", 1)
        mode, kind, blob = metadata.split(" ", 2)
        if kind == "blob":
            entries.append({"path": relative, "mode": mode, "blob": blob})
    return entries


def pin_task_oracle(
    *,
    task_id: str,
    revision: int,
    command: str,
    manifest_paths: list[str],
    updated_by: dict,
    target_ref: str,
    target_sha: str,
    worktree_path: str,
) -> dict:
    from app import tm

    parse_acceptance_command(command)
    manifest_roots = tm._normalize_acceptance_manifest(manifest_paths)
    if "tests" not in manifest_roots:
        raise ValueError("acceptance manifest must include tests")
    if not any(path in PYTEST_CONFIG_NAMES for path in manifest_roots):
        raise ValueError("acceptance manifest must include pytest config")
    resolved = _git(worktree_path, "rev-parse", "--verify", f"{target_sha}^{{commit}}")
    resolved_sha = resolved.strip()
    if resolved_sha != target_sha:
        raise ValueError("target SHA did not resolve exactly")

    expanded: dict[str, dict] = {}
    for path in manifest_roots:
        entries = _tree_entries(
            worktree_path, target_sha, path, recursive=path == "tests",
        )
        if not entries:
            raise ValueError(f"acceptance manifest path missing from target: {path}")
        for entry in entries:
            expanded[entry["path"]] = entry
    manifest = [expanded[path] for path in sorted(expanded)]
    contract = {
        "source": "task",
        "task_id": str(task_id),
        "revision": int(revision),
        "ref": target_sha,
        "target_ref": target_ref,
        "command": command.strip(),
        "manifest": manifest,
    }
    digest = hashlib.sha256(
        json.dumps(contract, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {**contract, "hash": digest, "updated_by": dict(updated_by)}


def _candidate_changed_paths(worktree: str, target_sha: str) -> set[str]:
    changed: set[str] = set()
    for args in (
        ("diff", "--name-only", f"{target_sha}...HEAD"),
        ("diff", "--name-only", "HEAD"),
        ("diff", "--cached", "--name-only"),
        ("ls-files", "--others", "--exclude-standard"),
    ):
        changed.update(
            line.strip().replace("\\", "/")
            for line in _git(worktree, *args).splitlines()
            if line.strip()
        )
    return changed


def _verify_pinned_inputs(oracle: dict, worktree: str) -> list[str]:
    expected = {
        entry["path"]: entry for entry in oracle.get("manifest", [])
        if isinstance(entry, dict) and entry.get("path")
    }
    mutated: set[str] = set()
    for path, entry in expected.items():
        head_entries = _tree_entries(worktree, "HEAD", path, recursive=False)
        if len(head_entries) != 1 or any(
            head_entries[0].get(key) != entry.get(key) for key in ("mode", "blob")
        ):
            mutated.add(path)
            continue
        local = Path(worktree) / path
        if not local.exists() or not local.is_file():
            mutated.add(path)
            continue
        local_blob = _git(
            worktree, "hash-object", "--no-filters", "--", path,
        ).strip()
        local_mode = "100755" if local.stat().st_mode & 0o111 else "100644"
        if local_blob != entry["blob"] or local_mode != entry["mode"]:
            mutated.add(path)

    expected_tests = {path for path in expected if path == "tests" or path.startswith("tests/")}
    candidate_tests = {
        entry["path"] for entry in _tree_entries(worktree, "HEAD", "tests", recursive=True)
    }
    candidate_tests.update(
        line.strip().replace("\\", "/")
        for line in _git(
            worktree, "ls-files", "--others", "--exclude-standard", "--", "tests",
        ).splitlines()
        if line.strip()
    )
    mutated.update(expected_tests ^ candidate_tests)

    for path in _candidate_changed_paths(worktree, str(oracle.get("ref") or "")):
        name = Path(path).name
        if (name == "conftest.py" or name in PYTEST_CONFIG_NAMES) and path not in expected:
            mutated.add(path)
    return sorted(mutated)


def evaluate_pinned_oracle(
    oracle: dict,
    worktree_path: str,
    *,
    timeout: float | None = None,
) -> dict:
    if not isinstance(oracle, dict) or not oracle.get("command"):
        return {
            "status": FAILED, "check_status": "unverified",
            "reason": "oracle_missing", "exit_code": None,
            "output": "", "command": "",
        }
    command = str(oracle["command"])
    unchecked = {
        "check_status": "unverified", "exit_code": None,
        "command": redact_diagnostic(command),
    }
    try:
        mutated = _verify_pinned_inputs(oracle, worktree_path)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {
            **unchecked, "status": INCONCLUSIVE, "reason": "oracle_verification_failed",
            "output": "Cannot compare the pinned inputs with the candidate.",
        }
    if mutated:
        paths = [redact_diagnostic(path) for path in mutated]
        return {
            **unchecked, "status": FAILED, "reason": "oracle_input_mutated",
            "output": ", ".join(paths)[-_OUTPUT_TAIL:], "mutated_inputs": paths,
        }
    result = run_command(command, worktree_path, timeout=timeout)
    if result["status"] == SKIPPED:
        result = {**result, "status": FAILED, "reason": "oracle_skipped"}
    result["command"] = unchecked["command"]
    return result


def command_for_session(session_id: str) -> str:
    task = task_oracle_for_session(session_id)
    return str(task.get("command") or "")


def task_oracle_for_session(session_id: str, *, explicit_ref: str = "") -> dict:
    from app import tm

    row = get_session(session_id)
    if not row:
        return {}
    ref = str(row.get("task_id") or explicit_ref).strip()
    scope = (row.get("scope") or "").rstrip("/")
    if not ref or not scope:
        return {}
    try:
        identity = tm.resolve_scoped_task_identity(scope, ref)
    except ValueError:
        return {}
    with tm._conn() as conn:
        task = tm.get_task_by_id(conn, identity["id"])
    if not task:
        return {}
    oracle = tm.parse_acceptance_oracle(task.get("acceptance_oracle_json"))
    if oracle.get("version") == 2:
        raise AcceptanceCommandError("unsupported_oracle_version", "Acceptance v2 needs a compatible verifier")
    return {
        "contract": tm.merge_contract(task),
        "task_id": ref,
        "command": str(task.get("acceptance_command") or "").strip(),
        "required": bool(oracle.get("required")),
        "revision": int(oracle.get("revision") or 0),
        "manifest_paths": list(oracle.get("manifest_paths") or []),
        "updated_by": dict(oracle.get("updated_by") or {}),
    }


def evaluate_for_merge(*, session_id: str, worktree_path: str) -> dict:
    command = command_for_session(session_id)
    result = run_command(command, worktree_path)
    result["command"] = redact_diagnostic(command)
    return result
