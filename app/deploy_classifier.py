"""Pure stdlib deploy classifier — decides whether a diff needs a service restart.

Zero imports from ``app.*`` so standalone CLI scripts and deploy gates can import
this module without pulling in FastAPI, SQLite, or runtime state.

Fail-closed policy: any unrecognized path conservatively forces
``requires_web_restart=True`` and is recorded in both ``unknown_paths`` and
``restart_triggers``.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable

# Strictly hot-reloaded or non-runtime directory prefixes (forward slashes).
_HOT_RELOAD_PREFIXES: tuple[str, ...] = (
    "app/static/",
    "app/templates/",
    ".orchestra/pipelines/",
    ".orchestra/kb/",
    ".orchestra/tasks/",
    ".orchestra/workers/",
    "docs/",
    "tests/",
)

# Strictly non-runtime top-level files (exact names or fnmatch patterns).
_HOT_RELOAD_ROOT_PATTERNS: tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    "README*.md",
    "CHANGELOG.md",
    "TODO.md",
    "STATE.md",
    "BUGS.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "NOTICE",
)

# Files imported/executed by the standalone Antigravity ACP mux daemon(s) or their units.
_MUX_RESTART_PATTERNS: tuple[str, ...] = (
    "app/acp_mux*.py",
    "app/antigravity_acp.py",
    "app/agy_acp_mux_daemon.py",
    "app/native_requests.py",
    "app/backend_antigravity.py",
    "app/provider_safety.py",
    "deploy/agy-*",
    "deploy/systemd/*agy*",
    "pyproject.toml",
    "uv.lock",
)

# Exact top-level files that force a web service restart.
_WEB_RESTART_EXACT: frozenset[str] = frozenset({
    "pyproject.toml",
    "uv.lock",
    ".env",
    ".env.example",
})


def _normalize_path(raw: str) -> str:
    path = raw.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def _is_unsafe_path(path: str) -> bool:
    if not path or path.startswith("/"):
        return True
    return ".." in path.split("/")


def _is_app_python(path: str) -> bool:
    return path.startswith("app/") and path.endswith(".py")


def _is_app_sql(path: str) -> bool:
    return path.startswith("app/") and path.endswith(".sql")


def _is_hot_reload_path(path: str) -> bool:
    if _is_unsafe_path(path):
        return False
    # Guard against Python or SQL files ever placed under static/templates.
    if _is_app_python(path) or _is_app_sql(path):
        return False
    if any(path.startswith(prefix) for prefix in _HOT_RELOAD_PREFIXES):
        return True
    if "/" not in path:
        return any(fnmatch.fnmatchcase(path, pat) for pat in _HOT_RELOAD_ROOT_PATTERNS)
    return False


def _is_mux_trigger(path: str) -> bool:
    if _is_unsafe_path(path):
        return False
    return any(fnmatch.fnmatchcase(path, pat) for pat in _MUX_RESTART_PATTERNS)


def _is_web_trigger(path: str) -> bool:
    if _is_unsafe_path(path):
        return False
    if _is_app_python(path) or _is_app_sql(path):
        return True
    if path in _WEB_RESTART_EXACT or fnmatch.fnmatchcase(path, ".env.*"):
        return True
    if path.startswith("deploy/"):
        # Dedicated deploy/agy-* files govern the standalone mux unit(s), not web.
        if fnmatch.fnmatchcase(path, "deploy/agy-*"):
            return False
        return True
    return False


def classify_changed_paths(paths: Iterable[str]) -> dict[str, object]:
    """Classify changed repository paths into restart vs hot-reload buckets.

    Returns a JSON-serializable dict with keys:
      - ``requires_web_restart``: bool
      - ``requires_mux_restart``: bool
      - ``hot_reload_only``: bool
      - ``restart_triggers``: list[str]
      - ``mux_triggers``: list[str]
      - ``hot_reload_paths``: list[str]
      - ``unknown_paths``: list[str]
    """
    normalized = sorted({p for raw in paths if (p := _normalize_path(raw))})

    requires_web_restart = False
    requires_mux_restart = False
    restart_triggers: list[str] = []
    mux_triggers: list[str] = []
    hot_reload_paths: list[str] = []
    unknown_paths: list[str] = []

    for path in normalized:
        is_web = _is_web_trigger(path)
        is_mux = _is_mux_trigger(path)
        if is_web or is_mux:
            if is_web:
                requires_web_restart = True
            if is_mux:
                requires_mux_restart = True
                mux_triggers.append(path)
            restart_triggers.append(path)
            continue

        if _is_hot_reload_path(path):
            hot_reload_paths.append(path)
            continue

        # Fail-closed: unrecognized path conservatively forces a web restart.
        requires_web_restart = True
        unknown_paths.append(path)
        restart_triggers.append(path)

    hot_reload_only = not requires_web_restart and not requires_mux_restart

    return {
        "requires_web_restart": requires_web_restart,
        "requires_mux_restart": requires_mux_restart,
        "hot_reload_only": hot_reload_only,
        "restart_triggers": restart_triggers,
        "mux_triggers": mux_triggers,
        "hot_reload_paths": hot_reload_paths,
        "unknown_paths": unknown_paths,
    }
