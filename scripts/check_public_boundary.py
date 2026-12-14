#!/usr/bin/env python3
"""Public repository boundary & hygiene gate (Stage 1B, stdlib-only).

Enforces three invariants over tracked Git files:
  1. Explicit public tracked-path allowlist + private operator blocklist
     (flags STATE.md, TODO.md, .orchestra/projects.yaml, .orchestra/temp-rules.yaml,
      data/**, .orchestra/private/**, .orchestra/workers/**, .orchestra/tasks/**,
      and any path outside the allowlist).
  2. Personal absolute path guard (/home/<user>, /opt/<dir>, /Users/<user> outside
     synthetic placeholder names).
  3. Non-RFC2606 / non-localhost private host & IPv4 literal guard (allowing loopback,
     RFC 5737 doc ranges, RFC 2606 example domains, and known public API endpoints).

Exit codes:
  0 — clean
  1 — one or more public-boundary violations found
  2 — invalid invocation or git/IO failure (fail-closed)
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import re
import subprocess
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# 1. Explicit public tracked-path allowlist & private operator blocklist
# ---------------------------------------------------------------------------

PUBLIC_ROOT_FILES: frozenset[str] = frozenset({
    "AGENTS.md",
    "BUGS.md",
    "CHANGELOG.md",
    "CLAUDE.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "NOTICE",
    "README.md",
    "README.ru.md",
    "pyproject.toml",
    "uv.lock",
    "tailwind.config.js",
    ".dockerignore",
    ".env.example",
    ".gitattributes",
    ".gitignore",
})

PUBLIC_DIR_PREFIXES: tuple[str, ...] = (
    "app/",
    "scripts/",
    "tests/",
    "deploy/",
    "docs/",
    "examples/",
    "skills/",
    ".github/",
    ".orchestra/pipelines/",
    ".orchestra/kb/",
)

PRIVATE_OPERATOR_EXACT: frozenset[str] = frozenset({
    "STATE.md",
    "TODO.md",
    ".orchestra/projects.yaml",
    ".orchestra/temp-rules.yaml",
    ".env",
})

PRIVATE_OPERATOR_PREFIXES: tuple[str, ...] = (
    "data/",
    ".orchestra/private/",
    ".orchestra/workers/",
    ".orchestra/tasks/",
    ".orchestra/infra/",
    "worktrees/",
    "artifacts/",
    "_screenshots/",
    ".claude/",
    ".codex/",
)

# Stage 1 temporary transition entries still tracked until Stage 2 migrates them
# to the private overlay. Only honored with explicit --allow-legacy-migration (never --strict).
LEGACY_MIGRATION_EXACT: frozenset[str] = frozenset({
    "STATE.md",
    "TODO.md",
    ".orchestra/projects.yaml",
    ".orchestra/temp-rules.yaml",
    ".orchestra/workers/prompt-engineer.md",
    ".orchestra/layout.json",
    ".orchestra/project-context.toml",
    ".orchestra/rules-model-defaults.md",
})

LEGACY_MIGRATION_PREFIXES: tuple[str, ...] = (
    ".orchestra/archive/",
)

# ---------------------------------------------------------------------------
# 2. Personal absolute paths
# ---------------------------------------------------------------------------

_PERSONAL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(home|opt|Users)/([A-Za-z0-9._-]+)"
)

_PLACEHOLDER_USERS: dict[str, frozenset[str]] = {
    "home": frozenset({
        "exampleuser", "user", "username", "alice", "bob", "charlie", "demo",
        "bench", "ubuntu", "runner", "test", "testuser", "operator", "dev",
        "admin", "root", "nobody", "me", "you", "your-user", "your_user",
        "youruser", "sandbox", "worker", "agent", "guest", "ci", "build",
        "app", "orchestra", "foo", "bar", "x",
    }),
    "opt": frozenset({
        "orchestra", "homebrew", "local", "app", "example", "venv", "python",
        "python3", "node", "bin", "share", "var", "tmp", "test", "demo",
        "sandbox", "google", "chrome", "chromium", "nvidia", "cuda", "intel",
        "amd", "rocm", "conda", "miniconda", "anaconda", "mamba", "poetry",
        "uv", "rust", "cargo", "go", "java", "jdk", "dotnet", "sdk", "tools",
        "services", "service", "project", "projects", "work", "workspace",
    }),
    "Users": frozenset({
        "exampleuser", "user", "username", "alice", "bob", "charlie", "demo",
        "runner", "test", "testuser", "operator", "dev", "admin", "shared",
        "guest", "me", "you", "your-user", "your_user", "youruser", "foo",
        "bar", "x",
    }),
}

# ---------------------------------------------------------------------------
# 3. IPv4 & host hygiene
# ---------------------------------------------------------------------------

_IPV4_RE = re.compile(
    r"(?<![0-9A-Za-z._=-])(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})(?![0-9A-Za-z.])"
)
_VERSION_CONTEXT_RE = re.compile(
    r"(?:==|>=|<=|!=|~=|version\s*[:=]?\s*|ver\s*[:=]?\s*|release\s*[:=]?\s*|"
    r"(?:chrome|firefox|safari|webkit|applewebkit|mozilla|python|node|curl|edge|opr)/|"
    r"\bv)$",
    re.IGNORECASE,
)

_ALLOWED_IPV4_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("127.0.0.0/8"),     # loopback
    ipaddress.IPv4Network("0.0.0.0/32"),      # unspecified
    ipaddress.IPv4Network("192.0.2.0/24"),    # RFC 5737 TEST-NET-1
    ipaddress.IPv4Network("198.51.100.0/24"), # RFC 5737 TEST-NET-2
    ipaddress.IPv4Network("203.0.113.0/24"),  # RFC 5737 TEST-NET-3
)

_ALLOWED_IPV4_EXACT: frozenset[str] = frozenset({
    "255.255.255.255",
    "255.255.255.0",
    "255.255.0.0",
    "255.0.0.0",
    "1.1.1.1",
    "1.0.0.1",
    "8.8.8.8",
    "8.8.4.4",
    "9.9.9.9",
})

# Provider firewall killswitch legitimately lists public upstream CDN/provider IPs (never RFC1918).
_PROVIDER_FIREWALL_FILES: frozenset[str] = frozenset({
    "deploy/nftables/orchestra-refresh-oauth-killswitch.py",
})

_URL_HOST_RE = re.compile(
    r"\b(https?|wss?|socks5h?|ssh)://(?:[^@\s/\"'<>]+@)?([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)

_PRIVATE_HOST_SUFFIXES: tuple[str, ...] = (
    ".internal",
    ".corp",
    ".lan",
    ".home",
    ".home.arpa",
    ".vpn",
    ".ts.net",
    ".tailscale",
    ".intranet",
    ".private",
)

_SAFE_HOST_EXACT: frozenset[str] = frozenset({
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "example.com",
    "example.org",
    "example.net",
    "example.invalid",
})

_SAFE_HOST_SUFFIXES: tuple[str, ...] = (
    ".example",
    ".example.com",
    ".example.org",
    ".example.net",
    ".example.invalid",
    ".invalid",
    ".test",
    ".local",
    ".localhost",
)

_PUBLIC_API_HOST_EXACT: frozenset[str] = frozenset({
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "api.openai.com",
    "platform.openai.com",
    "chatgpt.com",
    "learn.chatgpt.com",
    "api.anthropic.com",
    "claude.ai",
    "oauth2.googleapis.com",
    "generativelanguage.googleapis.com",
    "gmail.googleapis.com",
    "api.telegram.org",
    "my.telegram.org",
    "t.me",
    "openrouter.ai",
    "api.groq.com",
    "api.cerebras.ai",
    "api.mistral.ai",
    "api.deepgram.com",
    "developers.deepgram.com",
    "api.elevenlabs.io",
    "elevenlabs.io",
    "cli-chat-proxy.grok.com",
    "api.giga.chat",
    "ngw.devices.sberbank.ru",
    "api.direct.yandex.com",
    "ipinfo.io",
    "ipwho.is",
    "opencode.ai",
    "api.openverse.org",
    "cdn.freesound.org",
    "freesound.org",
    "kenney.nl",
    "r.jina.ai",
    "schemas.openxmlformats.org",
    "scripts.sil.org",
    "cm-unicode.sourceforge.net",
    "tailwindcss.com",
    "www.chartjs.org",
    "www.w3.org",
    "www.youtube.com",
    "arxiv.org",
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "docs.python.org",
    "developer.mozilla.org",
    "json-schema.org",
    "spdx.org",
    "opensource.org",
    "host.docker.internal",
    "www.gnu.org",
    "fsf.org",
    "creativecommons.org",
    "img.shields.io",
    "docs.astral.sh",
    "ai.google.dev",
    "huggingface.co",
    "download.pytorch.org",
    "youtube.com",
    "x.ai",
})

_PUBLIC_API_HOST_SUFFIXES: tuple[str, ...] = (
    ".github.com",
    ".githubusercontent.com",
    ".openai.com",
    ".anthropic.com",
    ".claude.com",
    ".googleapis.com",
    ".google.com",
    ".google",
    ".x.ai",
    ".python.org",
    ".w3.org",
    ".arxiv.org",
)


def _is_safe_rfc2606_or_local_host(host: str) -> bool:
    h = host.lower().rstrip(".")
    if h in _SAFE_HOST_EXACT:
        return True
    if any(h.endswith(s) for s in _SAFE_HOST_SUFFIXES):
        return True
    try:
        ip = ipaddress.IPv4Address(h)
        return _is_allowed_ipv4(ip)
    except ValueError:
        return False


def _is_public_api_host(host: str) -> bool:
    h = host.lower().rstrip(".")
    if _is_safe_rfc2606_or_local_host(h):
        return True
    if h in _PUBLIC_API_HOST_EXACT:
        return True
    return any(h.endswith(s) for s in _PUBLIC_API_HOST_SUFFIXES)


def _is_allowed_ipv4(ip: ipaddress.IPv4Address, *, relpath: str = "") -> bool:
    if str(ip) in _ALLOWED_IPV4_EXACT:
        return True
    if any(ip in net for net in _ALLOWED_IPV4_NETWORKS):
        return True
    if relpath in _PROVIDER_FIREWALL_FILES and not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
    ):
        return True
    return False


def is_legacy_migration_path(relpath: str) -> bool:
    if relpath in LEGACY_MIGRATION_EXACT:
        return True
    return any(relpath.startswith(prefix) for prefix in LEGACY_MIGRATION_PREFIXES)


def check_tracked_path(
    relpath: str,
    *,
    allow_legacy_migration: bool = False,
) -> str | None:
    """Return violation reason if `relpath` is not permitted in the public repo, else None."""
    if allow_legacy_migration and is_legacy_migration_path(relpath):
        return None
    if relpath in PRIVATE_OPERATOR_EXACT:
        return f"private operator file tracked: {relpath}"
    if relpath.startswith(".env.") and relpath != ".env.example":
        return f"private env derivative tracked: {relpath}"
    for prefix in PRIVATE_OPERATOR_PREFIXES:
        if relpath.startswith(prefix) or relpath == prefix.rstrip("/"):
            return f"private operator path tracked: {relpath}"
    if relpath in PUBLIC_ROOT_FILES:
        return None
    if any(relpath.startswith(prefix) for prefix in PUBLIC_DIR_PREFIXES):
        return None
    return f"path outside public allowlist: {relpath}"


def scan_content_hygiene(
    text: str,
    relpath: str,
    *,
    strict: bool = False,
) -> list[str]:
    """Scan a single text file for personal absolute paths and private/non-RFC2606 hosts/IPs."""
    violations: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        # 1. Personal absolute paths
        for m in _PERSONAL_PATH_RE.finditer(line):
            root_kind, segment = m.group(1), m.group(2).rstrip(".")
            if not segment or segment in (".", ".."):
                continue
            if segment.lower() in _PLACEHOLDER_USERS[root_kind]:
                continue
            violations.append(
                f"{relpath}:{lineno}: personal absolute path '/{root_kind}/{segment}'"
            )

        # 2. Non-RFC5737 / non-loopback IPv4 literals
        for m in _IPV4_RE.finditer(line):
            raw_ip = m.group(1)
            prefix_window = line[max(0, m.start() - 24):m.start()]
            if _VERSION_CONTEXT_RE.search(prefix_window):
                continue
            try:
                ip = ipaddress.IPv4Address(raw_ip)
            except ValueError:
                continue
            if not _is_allowed_ipv4(ip, relpath=relpath):
                violations.append(
                    f"{relpath}:{lineno}: non-RFC5737/non-loopback IPv4 literal '{raw_ip}'"
                )

        # 3. Private / non-RFC2606 URL & SSH hosts
        for m in _URL_HOST_RE.finditer(line):
            scheme = m.group(1).lower()
            host = m.group(2).lower().rstrip(".")
            if not host or "." not in host and host != "localhost":
                continue
            if any(host.endswith(suf) for suf in _PRIVATE_HOST_SUFFIXES):
                if host == "host.docker.internal":
                    continue
                violations.append(
                    f"{relpath}:{lineno}: private host in URL '{scheme}://{host}'"
                )
                continue
            if scheme in ("ssh", "socks5", "socks5h"):
                if not _is_safe_rfc2606_or_local_host(host):
                    violations.append(
                        f"{relpath}:{lineno}: non-local/non-RFC2606 {scheme} host '{host}'"
                    )
                continue
            if strict and not _is_public_api_host(host):
                violations.append(
                    f"{relpath}:{lineno}: non-allowlisted host in URL '{scheme}://{host}' (--strict)"
                )

    return violations


def _git_ls_files(repo: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z"],
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-files failed in {repo}")
    raw = proc.stdout.split(b"\0")
    return [entry.decode("utf-8", "replace") for entry in raw if entry]


def check_repo(
    repo: Path,
    *,
    strict: bool = False,
    allow_legacy_migration: bool = False,
) -> list[str]:
    if strict and allow_legacy_migration:
        raise ValueError("--strict cannot be combined with --allow-legacy-migration")
    tracked = _git_ls_files(repo)
    violations: list[str] = []
    for relpath in tracked:
        path_err = check_tracked_path(
            relpath,
            allow_legacy_migration=allow_legacy_migration,
        )
        if path_err is not None:
            violations.append(path_err)

        # Skip content scan on temporarily waived legacy migration files if requested.
        if allow_legacy_migration and is_legacy_migration_path(relpath):
            continue

        full = repo / relpath
        if full.is_symlink():
            try:
                target = os.readlink(full)
            except OSError as exc:
                raise RuntimeError(f"cannot read symlink {relpath}: {exc}") from exc
            violations.extend(scan_content_hygiene(target, relpath, strict=strict))
            continue
        if not full.is_file():
            continue
        try:
            data = full.read_bytes()
        except OSError as exc:
            raise RuntimeError(f"cannot read tracked file {relpath}: {exc}") from exc
        if b"\x00" in data[:8192]:
            continue  # binary file
        text = data.decode("utf-8", "replace")
        violations.extend(scan_content_hygiene(text, relpath, strict=strict))
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path("."),
        help="Path to the git repository to check (default: current directory).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Strict public mode: forbid legacy migration waivers and non-allowlisted URL hosts.",
    )
    parser.add_argument(
        "--allow-legacy-migration",
        action="store_true",
        help="Temporarily waive documented Stage-1 legacy operator paths pending Stage-2 overlay migration.",
    )
    args = parser.parse_args(argv)

    if args.strict and args.allow_legacy_migration:
        print(
            "check_public_boundary: --strict cannot be combined with --allow-legacy-migration",
            file=sys.stderr,
        )
        return 2

    try:
        violations = check_repo(
            args.repo.resolve(),
            strict=args.strict,
            allow_legacy_migration=args.allow_legacy_migration,
        )
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"check_public_boundary: error: {exc}", file=sys.stderr)
        return 2

    if not violations:
        return 0

    print("PUBLIC BOUNDARY VIOLATION:", file=sys.stderr)
    for item in violations:
        print(f"  {item}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
