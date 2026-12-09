"""Shared pre-execution policy for expensive recursive shell commands."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import Iterator

MAX_SHORT_SLEEP_SECONDS = 5
UNATTENDED_TURN_ENV = "ORCHESTRA_UNATTENDED_TURN"
UNATTENDED_STATE_FILE_ENV = "ORCHESTRA_UNATTENDED_STATE_FILE"

_unattended_turn_var: ContextVar[bool | None] = ContextVar(
    "orchestra_unattended_turn",
    default=None,
)

_RULES = {
    "long_sleep": (
        "Long shell sleeps are blocked (maximum 5 seconds). Use bg_create(type='run') "
        "for a process, bg_create(type='file') for a file, or "
        "bg_create(type='command') for a condition; the job will wake the session."
    ),
    "recursive_find": (
        "Recursive find searches are blocked. Use `rg --files --hidden --no-ignore` "
        "for paths or `rg` for file contents; keep the search scoped."
    ),
    "recursive_grep": (
        "Recursive grep (-r/-R) is blocked. Use `rg` for file contents or "
        "`rg --files --hidden --no-ignore` for paths."
    ),
    "shell_policy_unavailable": (
        "The shell command could not be checked safely. Submit it again after the "
        "session shell policy is available."
    ),
    "ssh_agent_oom_priority": (
        "Commands run as kesha@localhost must begin with `choom -n 1000 --` so the "
        "agent workload is selected before Orchestra during a global OOM."
    ),
    "unattended_hands_off_main": (
        "Hands Off Main: unattended worker/watchdog turns cannot push to main/master, "
        "force-push, merge PRs, create/delete/upload releases, issue mutating GitHub API "
        "requests, or use --no-verify bypass flags."
    ),
}
SHELL_POLICY_RULES = frozenset(_RULES)

# Keep find operations whose meaning cannot be reproduced by an rg path/content search.
_FIND_SEMANTIC_OPTIONS = {
    "-newer", "-anewer", "-cnewer", "-mtime", "-mmin", "-atime", "-amin",
    "-ctime", "-cmin", "-delete", "-exec", "-execdir", "-ok", "-okdir",
    "-printf", "-fprintf", "-ls", "-prune", "-maxdepth", "-mindepth", "-depth",
    "-follow", "-L", "-H", "-P", "-perm", "-user", "-group", "-uid", "-gid",
    "-size", "-empty", "-links", "-inum", "-fstype", "-samefile", "-mount", "-xdev",
}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
_TRANSPARENT = {"time", "nohup", "exec", "do", "then", "else"}
_SSH_OPTIONS_WITH_ARGUMENT = {
    "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l",
    "-m", "-O", "-o", "-p", "-Q", "-R", "-S", "-W", "-w",
}
CODEX_POLICY_WRAPPED_COMMANDS = (
    "sleep", "find", "grep", "egrep", "fgrep", "timeout", "env", "nice",
)
CODEX_UNATTENDED_WRAPPED_COMMANDS = (
    "git", "gh", "gh-clean", "curl",
)

_PROTECTED_BRANCHES = frozenset({"main", "master"})
_MUTATING_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_READONLY_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_GIT_GLOBAL_VALUE_OPTIONS = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace",
    "--config-env", "--super-prefix",
})
_GIT_GLOBAL_EQUALS_PREFIXES = (
    "--git-dir=", "--work-tree=", "--namespace=",
    "--config-env=", "--super-prefix=", "--exec-path=",
)
_GIT_PUSH_VALUE_OPTIONS = frozenset({
    "--repo", "--receive-pack", "--exec", "-o", "--push-option",
})
_GIT_COMMIT_VALUE_OPTIONS = frozenset({
    "-m", "-F", "-C", "-c", "-t", "-u", "-S",
    "--message", "--file", "--author", "--date", "--cleanup",
    "--fixup", "--squash", "--reuse-message", "--reedit-message",
    "--template", "--untracked-files", "--trailer", "--pathspec-from-file",
})
_GIT_COMMIT_VALUE_SHORT_CHARS = frozenset("mFCctuS")
_GH_MUTATING_RELEASE_SUBCOMMANDS = frozenset({
    "create", "delete", "upload", "edit", "delete-asset",
})
_GH_GLOBAL_VALUE_OPTIONS = frozenset({"-R", "--repo", "--hostname"})
_GH_API_BODY_OPTIONS = frozenset({"-f", "-F", "--field", "--raw-field", "--input"})
_CURL_BODY_OPTIONS = frozenset({
    "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode",
    "--data-ascii", "--json", "-F", "--form", "--form-string",
    "-T", "--upload-file",
})
_GITHUB_API_HOST_RE = re.compile(
    r"(?:^|[/@])api\.github\.com(?:[:/?#]|$)",
    re.IGNORECASE,
)


def is_unattended_turn_active() -> bool:
    """Return True when the current execution context is an unattended worker/watchdog turn."""
    ctx_val = _unattended_turn_var.get()
    if ctx_val is not None:
        return bool(ctx_val)
    env_val = os.environ.get(UNATTENDED_TURN_ENV, "").strip().lower()
    if env_val in {"1", "true", "yes", "on"}:
        return True
    if env_val in {"0", "false", "no", "off"}:
        return False
    state_file = os.environ.get(UNATTENDED_STATE_FILE_ENV, "").strip()
    if state_file:
        try:
            content = Path(state_file).read_text(encoding="utf-8").strip().lower()
            return content in {"1", "true", "yes", "on", ""}
        except OSError:
            return False
    return False


def set_unattended_turn(active: bool | None) -> Token[bool | None]:
    return _unattended_turn_var.set(active)


def reset_unattended_turn(token: Token[bool | None]) -> None:
    _unattended_turn_var.reset(token)


@contextmanager
def unattended_shell_policy(active: bool = True) -> Iterator[None]:
    """Temporarily set unattended Hands Off Main enforcement in the current async/thread context."""
    token = _unattended_turn_var.set(bool(active))
    try:
        yield
    finally:
        _unattended_turn_var.reset(token)


def sync_unattended_state_file(path: Path | str | None, active: bool) -> None:
    """Create or remove a per-session unattended marker file for subprocess wrappers."""
    if not path:
        return
    target = Path(path)
    try:
        if active:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            target.write_text("1\n", encoding="utf-8")
        else:
            target.unlink(missing_ok=True)
    except OSError:
        pass


def violation_message(rule: str, command: str | None = None) -> str:
    message = f"POLICY VIOLATION [{rule}]: {_RULES[rule]}"
    if rule == "ssh_agent_oom_priority":
        suggestion = _corrected_localhost_ssh_command(command or "")
        if suggestion:
            message += f" Corrected command: `{suggestion}`"
        else:
            message += (
                " Corrected form: `ssh -o BatchMode=yes kesha@localhost "
                "'choom -n 1000 -- <command>'`."
            )
    return message


def _ssh_destination_index(args: list[str]) -> int | None:
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            return index + 1 if index + 1 < len(args) else None
        if not token.startswith("-"):
            return index
        option = token[:2]
        if option in _SSH_OPTIONS_WITH_ARGUMENT:
            index += 2 if token == option else 1
        else:
            index += 1
    return None


def _remote_command_has_oom_priority(remote_command: str) -> bool:
    try:
        lexer = shlex.shlex(remote_command, posix=True, punctuation_chars=";&|()\n")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return False
    shell_separators = {";", "&&", "||", "|", "&", "(", ")", "\n"}
    return (
        len(tokens) > 4
        and Path(tokens[0]).name == "choom"
        and tokens[1:4] == ["-n", "1000", "--"]
        and not any(token in shell_separators for token in tokens[4:])
    )


def _corrected_localhost_ssh_command(command: str) -> str | None:
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if not tokens or Path(tokens[0]).name != "ssh":
        return None
    args = tokens[1:]
    destination_index = _ssh_destination_index(args)
    if destination_index is None or args[destination_index] != "kesha@localhost":
        return None
    remote_command = " ".join(args[destination_index + 1:]).strip()
    if not remote_command or _remote_command_has_oom_priority(remote_command):
        return None
    command_prefix = tokens[:destination_index + 2]
    has_batch_mode = any(
        token == "-oBatchMode=yes"
        or token == "-o" and index + 1 < destination_index + 1
        and tokens[index + 1] == "BatchMode=yes"
        for index, token in enumerate(tokens[:destination_index + 1])
    )
    if not has_batch_mode:
        command_prefix[1:1] = ["-o", "BatchMode=yes"]
    try:
        remote_tokens = shlex.split(remote_command)
    except ValueError:
        remote_tokens = []
    shell_builtins = {
        ".", "alias", "cd", "command", "eval", "exec", "export", "read",
        "set", "shift", "source", "trap", "type", "ulimit", "umask", "unset",
    }
    needs_shell = (
        not remote_tokens
        or remote_tokens[0] in shell_builtins
        or "=" in remote_tokens[0] and not remote_tokens[0].startswith("/")
        or any(token in {";", "&&", "||", "|", "&", "(", ")", "\n"}
               for token in remote_tokens)
    )
    protected_argv = ["choom", "-n", "1000", "--"]
    protected_argv.extend(["bash", "-lc", remote_command] if needs_shell else remote_tokens)
    protected_remote_command = shlex.join(protected_argv)
    return f"{shlex.join(command_prefix)} {shlex.quote(protected_remote_command)}"


def _rg_available() -> bool:
    return shutil.which("rg") is not None


def classify_shell_command(command: str, *, unattended: bool | None = None) -> str | None:
    """Return the one policy rule violated, or None for permitted commands."""
    if not isinstance(command, str) or not command.strip():
        return None
    effective_unattended = (
        is_unattended_turn_active() if unattended is None else bool(unattended)
    )
    command = _without_heredoc_bodies(command)
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
        lexer.whitespace_split = True
        lexer.commenters = "#"
        tokens = list(lexer)
    except ValueError:
        # A malformed command that visibly contains one of the guarded forms must not
        # bypass the pre-execution check because quoting failed to parse.
        sleep_match = re.search(r"\bsleep\s+([^;&|\n]*)", command)
        if sleep_match:
            try:
                duration_args = shlex.split(sleep_match.group(1))
            except ValueError:
                duration_args = []
            duration = _sleep_duration(duration_args)
            if duration is None or duration > MAX_SHORT_SLEEP_SECONDS:
                return "long_sleep"
        if _rg_available() and re.search(r"\bfind\b[^\n;&|]*", command) and not any(
            option in command for option in _FIND_SEMANTIC_OPTIONS
        ):
            return "recursive_find"
        if _rg_available() and re.search(
            r"\bgrep\b[^\n;&|]*\s-(?:[^\s]*[rR]|[rR])(?:\s|$)", command,
        ):
            return "recursive_grep"
        if _unparsed_ssh_needs_oom_priority(command):
            return "ssh_agent_oom_priority"
        if effective_unattended and _unparsed_unattended_violation(command):
            return "unattended_hands_off_main"
        return None

    segments: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in {";", "&&", "||", "|", "&", "(", ")", "\n"}:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)

    for segment in segments:
        rule = _classify_segment(segment, depth=0, unattended=effective_unattended)
        if rule:
            return rule
    return None


def _without_heredoc_bodies(command: str) -> str:
    pending: list[tuple[str, bool]] = []
    output: list[str] = []
    declaration = re.compile(
        r"(?<!<)<<(-?)\s*(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_]*))"
    )
    for line in command.splitlines(keepends=True):
        if pending:
            delimiter, strip_tabs = pending[0]
            candidate = line.rstrip("\r\n")
            if strip_tabs:
                candidate = candidate.lstrip("\t")
            if candidate == delimiter:
                pending.pop(0)
            output.append("\n" if line.endswith(("\n", "\r")) else "")
            continue
        output.append(line)
        for match in declaration.finditer(line):
            delimiter = match.group(2) or match.group(3) or match.group(4)
            pending.append((delimiter, bool(match.group(1))))
    return "".join(output)


def _unparsed_ssh_needs_oom_priority(command: str) -> bool:
    match = re.search(
        r"(?:^|[;&|()\n])\s*(?:[^\s;&|()]+/)?ssh\b(?P<args>[^;&|\n]*)",
        command,
    )
    if not match:
        return False
    args = match.group("args")
    destination = re.search(r"(?:^|\s)kesha@localhost(?:\s|$)", args)
    if not destination:
        return False
    remote_command = args[destination.end():].strip().lstrip("'\"")
    return not _remote_command_has_oom_priority(remote_command)


def _parse_git_subcommand(args: list[str]) -> tuple[str | None, list[str], bool]:
    """Return (subcommand, sub_args, hooks_bypass) after skipping git global options."""
    hooks_bypass = False
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            return None, [], hooks_bypass
        if token in _GIT_GLOBAL_VALUE_OPTIONS:
            if token == "-c" and index + 1 < len(args):
                cfg = args[index + 1].strip().lower()
                if cfg.startswith("core.hookspath="):
                    hooks_bypass = True
            index += 2
            continue
        if token.startswith(_GIT_GLOBAL_EQUALS_PREFIXES):
            index += 1
            continue
        if token.startswith("-C") and len(token) > 2:
            index += 1
            continue
        if token.startswith("-c") and len(token) > 2:
            if token[2:].strip().lower().startswith("core.hookspath="):
                hooks_bypass = True
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token, args[index + 1:], hooks_bypass
    return None, [], hooks_bypass


def _normalize_git_ref_target(refspec: str) -> str:
    target = refspec.split(":", 1)[1] if ":" in refspec else refspec
    target = target.lstrip("+")
    if target.startswith("refs/heads/"):
        target = target[len("refs/heads/"):]
    elif target.startswith("refs/remotes/"):
        parts = target.split("/", 3)
        if len(parts) == 4:
            target = parts[3]
    return target


def _git_push_blocked_unattended(sub_args: list[str]) -> bool:
    positionals: list[str] = []
    index = 0
    after_double_dash = False
    while index < len(sub_args):
        token = sub_args[index]
        if after_double_dash:
            positionals.append(token)
            index += 1
            continue
        if token == "--":
            after_double_dash = True
            index += 1
            continue
        if token in {"--no-verify", "-f", "--force", "--force-if-includes",
                     "--all", "--mirror", "--branches"} or token.startswith("--force-with-lease"):
            return True
        if token in _GIT_PUSH_VALUE_OPTIONS:
            index += 2
            continue
        if token.startswith("--"):
            index += 1
            continue
        if token.startswith("-") and len(token) > 1:
            for ch in token[1:]:
                if ch == "o":
                    break
                if ch == "f":
                    return True
            index += 1
            continue
        positionals.append(token)
        index += 1

    # Bare `git push` or `git push origin` without explicit non-main branch refspec is blocked.
    if len(positionals) < 2:
        return True
    for refspec in positionals[1:]:
        if refspec.startswith("+"):
            return True
        target = _normalize_git_ref_target(refspec)
        if target in _PROTECTED_BRANCHES or target in {"HEAD", ""}:
            return True
    return False


def _git_no_verify_flag(subcommand: str, sub_args: list[str]) -> bool:
    index = 0
    while index < len(sub_args):
        token = sub_args[index]
        if token == "--":
            break
        if token == "--no-verify":
            return True
        if subcommand == "commit":
            if token in _GIT_COMMIT_VALUE_OPTIONS:
                index += 2
                continue
            if token.startswith("-") and not token.startswith("--") and len(token) > 1:
                for ch in token[1:]:
                    if ch in _GIT_COMMIT_VALUE_SHORT_CHARS:
                        break
                    if ch == "n":
                        return True
        index += 1
    return False


def _gh_blocked_unattended(args: list[str]) -> bool:
    positionals: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            positionals.extend(args[index + 1:])
            break
        if token in _GH_GLOBAL_VALUE_OPTIONS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        positionals.append(token)
        index += 1

    if not positionals:
        return False
    top = positionals[0]
    sub = positionals[1] if len(positionals) > 1 else ""
    if top == "pr" and sub == "merge":
        return True
    if top == "release" and sub in _GH_MUTATING_RELEASE_SUBCOMMANDS:
        return True
    if top == "api":
        api_idx = args.index("api")
        api_args = args[api_idx + 1:]
        method: str | None = None
        has_body_flag = False
        body_values: list[str] = []
        endpoint: str | None = None
        i = 0
        while i < len(api_args):
            tok = api_args[i]
            if tok == "--":
                break
            if tok in {"-X", "--method"}:
                if i + 1 < len(api_args):
                    method = api_args[i + 1].upper()
                i += 2
                continue
            if tok.startswith("--method="):
                method = tok.split("=", 1)[1].upper()
                i += 1
                continue
            if tok.startswith("-X") and len(tok) > 2:
                method = tok[2:].upper()
                i += 1
                continue
            if tok in _GH_API_BODY_OPTIONS:
                has_body_flag = True
                if i + 1 < len(api_args):
                    body_values.append(api_args[i + 1])
                i += 2
                continue
            if any(tok.startswith(opt + "=") for opt in ("--field", "--raw-field", "--input")):
                has_body_flag = True
                body_values.append(tok.split("=", 1)[1])
                i += 1
                continue
            if (tok.startswith("-f") or tok.startswith("-F")) and len(tok) > 2:
                has_body_flag = True
                body_values.append(tok[2:])
                i += 1
                continue
            if tok in {"-H", "--header", "-q", "--jq", "-t", "--template", "--cache", "--hostname"}:
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            if endpoint is None:
                endpoint = tok
            i += 1

        if method is not None:
            return method in _MUTATING_HTTP_METHODS
        if has_body_flag:
            if (endpoint or "").strip("/").lower() == "graphql":
                return any(re.search(r"\bmutation\b", val, re.IGNORECASE) for val in body_values)
            return True
    return False


def _curl_blocked_unattended(args: list[str]) -> bool:
    if not any(_GITHUB_API_HOST_RE.search(token) for token in args):
        return False
    method: str | None = None
    force_get = False
    has_body = False
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            break
        if token in {"-X", "--request"}:
            if index + 1 < len(args):
                method = args[index + 1].upper()
            index += 2
            continue
        if token.startswith("--request="):
            method = token.split("=", 1)[1].upper()
            index += 1
            continue
        if token.startswith("-X") and len(token) > 2:
            method = token[2:].upper()
            index += 1
            continue
        if token in {"-G", "--get"}:
            force_get = True
            index += 1
            continue
        if token in _CURL_BODY_OPTIONS:
            has_body = True
            index += 2
            continue
        if any(
            token.startswith(opt + "=")
            for opt in (
                "--data", "--data-raw", "--data-binary", "--data-urlencode",
                "--data-ascii", "--json", "--form", "--form-string", "--upload-file",
            )
        ):
            has_body = True
            index += 1
            continue
        if (token.startswith("-d") or token.startswith("-F") or token.startswith("-T")) and len(token) > 2:
            has_body = True
            index += 1
            continue
        index += 1

    if method is not None:
        return method in _MUTATING_HTTP_METHODS
    if force_get:
        return False
    return has_body


def _unattended_segment_blocked(name: str, args: list[str]) -> bool:
    if name == "git":
        subcommand, sub_args, hooks_bypass = _parse_git_subcommand(args)
        if subcommand == "push":
            return hooks_bypass or _git_push_blocked_unattended(sub_args)
        if subcommand in {"commit", "merge", "rebase", "am"}:
            return hooks_bypass or _git_no_verify_flag(subcommand, sub_args)
        return False
    if name in {"gh", "gh-clean"}:
        return _gh_blocked_unattended(args)
    if name == "curl":
        return _curl_blocked_unattended(args)
    return False


def _unparsed_unattended_violation(command: str) -> bool:
    if re.search(r"\bgit\b[^\n;&|]*\bpush\b", command):
        if re.search(
            r"(?:--force|--no-verify|--all|--mirror|\s-f\b|\bmain\b|\bmaster\b|\bHEAD:)",
            command,
        ):
            return True
        # Bare `git push` with unbalanced quote still blocked.
        if re.search(r"\bgit\b[^\n;&|]*\bpush\s*(?:[\"'`]|$)", command):
            return True
    if re.search(r"\bgit\b[^\n;&|]*\b(?:commit|push|merge|rebase|am)\b[^\n;&|]*--no-verify\b", command):
        return True
    if re.search(r"\bgh(?:-clean)?\b[^\n;&|]*\bpr\s+merge\b", command):
        return True
    if re.search(
        r"\bgh(?:-clean)?\b[^\n;&|]*\brelease\s+(?:create|delete|upload|edit|delete-asset)\b",
        command,
    ):
        return True
    if re.search(
        r"\bgh(?:-clean)?\b[^\n;&|]*\bapi\b[^\n;&|]*(?:-X|--method)\s*=?\s*(?:POST|PUT|PATCH|DELETE)\b",
        command,
        re.IGNORECASE,
    ):
        return True
    if re.search(r"\bcurl\b[^\n;&|]*api\.github\.com", command, re.IGNORECASE) and re.search(
        r"(?:(?:-X|--request)\s*=?\s*(?:POST|PUT|PATCH|DELETE)\b|--json\b|--data(?:-[a-z]+)?\b|\s-d\b)",
        command,
        re.IGNORECASE,
    ):
        return True
    return False


def _classify_segment(tokens: list[str], depth: int, *, unattended: bool = False) -> str | None:
    if not tokens or depth > 5:
        return None
    command_index = 0
    while command_index < len(tokens):
        token = tokens[command_index]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token):
            command_index += 1
            continue
        if token == "env":
            command_index += 1
            while command_index < len(tokens) and (
                tokens[command_index].startswith("-") or "=" in tokens[command_index]
            ):
                command_index += 1
            continue
        if token == "nice":
            command_index += 1
            if command_index < len(tokens) and tokens[command_index] in {
                "-n", "--adjustment",
            }:
                command_index += 2
            continue
        if token in _TRANSPARENT | {"sudo", "command", "builtin"}:
            command_index += 1
            continue
        break
    if command_index >= len(tokens):
        return None
    name = tokens[command_index].rsplit("/", 1)[-1]
    args = tokens[command_index + 1:]

    if name == "ssh":
        destination_index = _ssh_destination_index(args)
        if destination_index is not None and args[destination_index] == "kesha@localhost":
            remote_command = " ".join(args[destination_index + 1:]).strip()
            if not _remote_command_has_oom_priority(remote_command):
                return "ssh_agent_oom_priority"

    if name in _SHELLS:
        for index, token in enumerate(args[:-1]):
            if token == "-c" or (token.startswith("-") and "c" in token[1:] and token != "--"):
                return classify_shell_command(args[index + 1], unattended=unattended)

    if name == "timeout":
        index = 0
        while index < len(args) and args[index].startswith("-"):
            index += 2 if args[index] in {"-k", "--kill-after", "-s", "--signal"} else 1
        if index + 1 < len(args):
            rule = _classify_segment(args[index + 1:], depth + 1, unattended=unattended)
            timeout_seconds = _sleep_duration([args[index]])
            if (
                rule == "long_sleep"
                and timeout_seconds is not None
                and timeout_seconds <= MAX_SHORT_SLEEP_SECONDS
            ):
                return None
            return rule

    if name == "sleep":
        duration_args = [arg for arg in args if arg != "--"]
        seconds = _sleep_duration(duration_args)
        if seconds is None or seconds > MAX_SHORT_SLEEP_SECONDS:
            return "long_sleep"

    if name == "find":
        for index, token in enumerate(args):
            if token not in {"-exec", "-execdir", "-ok", "-okdir"}:
                continue
            end = next((
                position for position in range(index + 1, len(args))
                if args[position] in {";", "+"}
            ), len(args))
            executable = [token for token in args[index + 1:end] if token != "{}"]
            rule = _classify_segment(executable, depth + 1, unattended=unattended)
            if rule:
                return rule

    if name == "find" and _rg_available() and not any(
        token in _FIND_SEMANTIC_OPTIONS
        or any(token.startswith(option + "=") for option in ("-mtime", "-mmin", "-newer"))
        for token in args
    ):
        return "recursive_find"

    if name in {"grep", "egrep", "fgrep"} and _rg_available():
        for token in args:
            if token == "--":
                break
            if (
                token.startswith("-") and not token.startswith("--")
                and any(c in token[1:] for c in "rR")
            ):
                return "recursive_grep"
            if token in {"--recursive", "--dereference-recursive"}:
                return "recursive_grep"

    if unattended and _unattended_segment_blocked(name, args):
        return "unattended_hands_off_main"
    return None


def _sleep_duration(args: list[str]) -> float | None:
    if not args:
        return None
    total = 0.0
    for arg in args:
        match = re.fullmatch(r"(\d+(?:\.\d*)?|\.\d+)([smhd]?)", arg)
        if not match:
            return None
        amount = float(match.group(1))
        multiplier = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
        total += amount * multiplier
    return total


def _codex_shell_command(argv: list[str]) -> str | None:
    if not argv or Path(argv[0]).name not in _SHELLS:
        return None
    for index, arg in enumerate(argv[:-1]):
        if arg == "--command" or arg == "-c" or (
            arg.startswith("-") and "c" in arg[1:] and arg != "--"
        ):
            return argv[index + 1]
    return None


def _is_codex_app_server(executable: str, argv: list[str]) -> bool:
    return Path(executable).name == "codex" and "app-server" in argv


def codex_wrapper_rule(
    command: str,
    process_chain: list[tuple[str, list[str]]],
    *,
    unattended: bool | None = None,
) -> str | None:
    """Guard Codex tool commands, while leaving commands from applications alone."""
    for index, (executable, argv) in enumerate(process_chain):
        if _is_codex_app_server(executable, argv):
            if index == 0:
                return classify_shell_command(command, unattended=unattended)
            shell_command = _codex_shell_command(process_chain[index - 1][1])
            return (
                classify_shell_command(shell_command, unattended=unattended)
                if shell_command is not None else None
            )
        if Path(executable).name not in _SHELLS:
            return None
    return None


def _process_info(pid: int) -> tuple[str, list[str], int] | None:
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode().rstrip("\0").split("\0")
        executable = os.readlink(f"/proc/{pid}/exe")
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    parent_line = next((line for line in status.splitlines() if line.startswith("PPid:")), None)
    if parent_line is None:
        return None
    try:
        parent_pid = int(parent_line.split(":", 1)[1].strip())
    except ValueError:
        return None
    return executable, argv, parent_pid


def _codex_wrapper_rule(command: str) -> str | None:
    info = _process_info(os.getppid())
    if info is None:
        return None
    process_chain = []
    for _ in range(16):
        executable, argv, parent_pid = info
        process_chain.append((executable, argv))
        if _is_codex_app_server(executable, argv):
            break
        if Path(executable).name not in _SHELLS:
            return None
        info = _process_info(parent_pid)
        if info is None:
            return None
    return codex_wrapper_rule(command, process_chain)


def codex_policy_wrapper_main() -> int:
    if len(sys.argv) < 3:
        print("POLICY VIOLATION [shell_policy_unavailable]: missing executable", file=sys.stderr)
        return 126
    executable, *args = sys.argv[2:]
    command = shlex.join([Path(executable).name, *args])
    rule = _codex_wrapper_rule(command)
    if rule:
        print(violation_message(rule, command), file=sys.stderr)
        return 126
    os.execv(executable, [executable, *args])
    return 126


def install_codex_policy_wrappers(directory: Path) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    script = Path(__file__).resolve()
    python = sys.executable
    for name in CODEX_POLICY_WRAPPED_COMMANDS:
        executable = shutil.which(name)
        if not executable:
            continue
        wrapper = directory / name
        wrapper.write_text(
            "#!/bin/sh\n"
            f"exec {shlex.quote(python)} {shlex.quote(str(script))} "
            f"codex-policy-wrapper {shlex.quote(executable)} \"$@\"\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o700)
    for name in CODEX_UNATTENDED_WRAPPED_COMMANDS:
        executable = shutil.which(name)
        if not executable:
            continue
        wrapper = directory / name
        wrapper.write_text(
            "#!/bin/sh\n"
            f"if [ \"${{{UNATTENDED_TURN_ENV}:-0}}\" = \"1\" ] "
            f"|| {{ [ -n \"${{{UNATTENDED_STATE_FILE_ENV}:-}}\" ] "
            f"&& [ -f \"${{{UNATTENDED_STATE_FILE_ENV}}}\" ]; }}; then\n"
            f"  exec {shlex.quote(python)} {shlex.quote(str(script))} "
            f"codex-policy-wrapper {shlex.quote(executable)} \"$@\"\n"
            "fi\n"
            f"exec {shlex.quote(executable)} \"$@\"\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o700)


if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "codex-policy-wrapper":
    raise SystemExit(codex_policy_wrapper_main())
