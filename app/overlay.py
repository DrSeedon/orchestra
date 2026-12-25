"""Private Overlay loader (ORCHESTRA_OVERLAY_DIR) for Public Core + Private Overlay architecture.

When ORCHESTRA_OVERLAY_DIR is unset or empty, Orchestra runs 100% autonomously on public
defaults with zero errors. When configured, the overlay is validated strictly before use
(schema version, YAML/JSON syntax, path containment / symlink escape checks, unique
canonical scope mapping, allowlisted declarative UI widgets).

Fail-safe guarantee: any overlay validation error logs a clear structured diagnostic,
records health state exposed via ``overlay_status()``, and falls back cleanly to the
last-known-good validated snapshot (or base public defaults if none) without ever
crashing startup or losing operator control.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import threading
from typing import Any

import yaml

logger = logging.getLogger(__name__)

ENV_VAR = "ORCHESTRA_OVERLAY_DIR"
SUPPORTED_SCHEMA_VERSION = 1

MAX_OVERLAY_FILE_BYTES = 256 * 1024
MAX_OVERLAY_SNIPPET_BYTES = 16 * 1024
MAX_OVERLAY_PROMPT_CHARS = 32 * 1024
MAX_OVERLAY_WIDGETS = 32

ALLOWED_WIDGET_TYPES = frozenset({"metric_badge", "link_chip", "status_pill", "quota_slot"})
ALLOWED_WIDGET_TONES = frozenset({"neutral", "ok", "info", "warn", "err"})
ALLOWED_STATUS_VALUES = frozenset({"ok", "warn", "err", "info", "idle", "unknown"})

_WIDGET_BASE_FIELDS = frozenset({"id", "type", "slot", "label", "order", "tone", "scope"})
_WIDGET_TYPE_FIELDS: dict[str, frozenset[str]] = {
    "metric_badge": frozenset({"value", "unit"}),
    "link_chip": frozenset({"href"}),
    "status_pill": frozenset({"status", "detail"}),
    "quota_slot": frozenset({"provider", "metric"}),
}

_SAFE_PROJECT_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SAFE_WIDGET_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_SLOT = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_SAFE_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

_KB_ENTRY_RE = re.compile(r"- \[[^\]]+\]\(([^)]+)\) — (.+)")
_DANGEROUS_TEXT_RE = re.compile(
    r"(<|>|javascript:|vbscript:|data:|[\x00-\x1f\x7f]|\bon[a-z]{2,}\s*=)",
    re.IGNORECASE,
)
_SAFE_HREF_RE = re.compile(r"^(?:/(?!/)[^\s<>\"'\x00-\x1f\x7f]*|https?://[^\s<>\"'\x00-\x1f\x7f]+)$")

_ORCHESTRATOR_ROLES = frozenset({"orchestrator", "sub-orchestrator"})
_THIS_CHECKOUT_ROOT = Path(__file__).resolve().parents[1]


class OverlayValidationError(ValueError):
    """Raised internally when overlay configuration fails validation."""


@dataclass(frozen=True)
class ProjectOverlayDirs:
    project_id: str | None = None
    rules_dir: Path | None = None
    prompts_dir: Path | None = None
    kb_dir: Path | None = None
    worker_templates_dir: Path | None = None

    def __bool__(self) -> bool:
        return any((self.rules_dir, self.prompts_dir, self.kb_dir, self.worker_templates_dir))


@dataclass(frozen=True)
class OverlaySnippet:
    name: str
    source: Path
    text: str


@dataclass(frozen=True)
class OverlayKbEntry:
    path: Path
    rel_path: str
    description: str
    layer: str  # "global" or "project:<project_id>"


@dataclass(frozen=True)
class OverlaySnapshot:
    root: Path
    schema_version: int
    projects_file: Path | None
    temp_rules_file: Path | None
    global_rules_dir: Path | None
    global_prompts_dir: Path | None
    global_kb_dir: Path | None
    pipelines_dir: Path | None
    security_forbidden_file: Path | None
    project_scope_map: dict[str, str]
    project_dirs: dict[str, ProjectOverlayDirs]
    global_rules_snippets: tuple[OverlaySnippet, ...]
    global_prompts_snippets: tuple[OverlaySnippet, ...]
    project_rules_snippets: dict[str, tuple[OverlaySnippet, ...]]
    project_prompts_snippets: dict[str, tuple[OverlaySnippet, ...]]
    global_kb_entries: tuple[OverlayKbEntry, ...]
    project_kb_entries: dict[str, tuple[OverlayKbEntry, ...]]
    widgets: tuple[dict[str, Any], ...]
    rejected_widgets: tuple[dict[str, str], ...]
    widget_error: str | None = None
    layout_file: Path | None = None
    global_worker_templates_dir: Path | None = None


@dataclass(frozen=True)
class _OverlayState:
    configured: bool
    active: bool
    healthy: bool
    degraded: bool
    fallback: str  # "none" | "last_known_good" | "base"
    schema_version: int | None
    error: str | None
    snapshot: OverlaySnapshot | None
    stamp: tuple[Any, ...]


_LOCK = threading.Lock()
_CACHED_DIR: str = ""
_CACHED_STATE: _OverlayState | None = None
_LAST_KNOWN_GOOD: dict[str, OverlaySnapshot] = {}
_LAST_LOGGED_ERROR: dict[str, str] = {}


def reset_cache() -> None:
    """Clear in-memory overlay caches and last-known-good snapshots (for tests)."""
    global _CACHED_DIR, _CACHED_STATE
    with _LOCK:
        _CACHED_DIR = ""
        _CACHED_STATE = None
        _LAST_KNOWN_GOOD.clear()
        _LAST_LOGGED_ERROR.clear()


def _configured_dir() -> str:
    return os.environ.get(ENV_VAR, "").strip()


def _canonical_scope_keys(scope: str) -> tuple[str, ...]:
    """Return canonical exact-match keys for an absolute scope path."""
    raw = str(scope or "").strip()
    if not raw or "\x00" in raw:
        return ()
    if not raw.startswith("/"):
        return ()
    norm = os.path.normpath(raw).rstrip("/") or "/"
    keys = [norm]
    try:
        resolved = str(Path(norm).resolve()).rstrip("/") or "/"
    except OSError:
        resolved = norm
    if resolved not in keys:
        keys.append(resolved)
    return tuple(keys)


def _check_safe_component(value: str, *, label: str) -> str:
    if not isinstance(value, str) or not value or value in {".", ".."}:
        raise OverlayValidationError(f"invalid {label}: {value!r}")
    if "/" in value or "\\" in value or "\x00" in value:
        raise OverlayValidationError(f"path traversal in {label}: {value!r}")
    return value


def _check_safe_rel_path(rel: str, *, label: str) -> PurePosixPath:
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel:
        raise OverlayValidationError(f"unsafe {label}: {rel!r}")
    if rel.startswith("/"):
        raise OverlayValidationError(f"absolute path not allowed for {label}: {rel!r}")
    posix = PurePosixPath(rel)
    if ".." in posix.parts or "." in posix.parts:
        raise OverlayValidationError(f"path traversal not allowed in {label}: {rel!r}")
    return posix


def safe_overlay_subpath(root: Path, *parts: str) -> Path:
    """Resolve ``root / parts`` while strictly forbidding traversal and symlink escapes."""
    root_resolved = root.resolve()
    current = root_resolved
    for part in parts:
        rel = _check_safe_rel_path(part, label="overlay subpath")
        for seg in rel.parts:
            candidate = current / seg
            try:
                resolved = candidate.resolve()
            except OSError as exc:
                raise OverlayValidationError(f"unresolvable overlay path {candidate}: {exc}") from exc
            if not resolved.is_relative_to(root_resolved):
                raise OverlayValidationError(
                    f"symlink/path escape outside overlay root: {part!r}"
                )
            current = candidate
    final_resolved = current.resolve()
    if not final_resolved.is_relative_to(root_resolved):
        raise OverlayValidationError(f"resolved path escapes overlay root: {parts!r}")
    return final_resolved


def _assert_subtree_contained(root_resolved: Path, target: Path) -> None:
    """Verify ``target`` and any nested entries do not escape ``root_resolved`` via symlinks."""
    if not target.exists() and not target.is_symlink():
        return
    try:
        resolved = target.resolve()
    except OSError as exc:
        raise OverlayValidationError(f"unresolvable path inside overlay: {target.name}") from exc
    if not resolved.is_relative_to(root_resolved):
        raise OverlayValidationError(f"symlink escape outside overlay root: {target.name}")
    if resolved.is_dir():
        for dirpath, dirnames, filenames in os.walk(resolved, followlinks=False):
            base = Path(dirpath)
            for name in list(dirnames) + list(filenames):
                entry = base / name
                try:
                    entry_resolved = entry.resolve()
                except OSError as exc:
                    raise OverlayValidationError(
                        f"unresolvable entry inside overlay: {entry.name}"
                    ) from exc
                if not entry_resolved.is_relative_to(root_resolved):
                    raise OverlayValidationError(
                        f"symlink escape outside overlay root: {entry.relative_to(root_resolved)}"
                    )


def _read_bounded_text(path: Path, max_bytes: int, *, label: str) -> str:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise OverlayValidationError(f"cannot stat {label}: {exc}") from exc
    if size > max_bytes:
        raise OverlayValidationError(f"{label} exceeds size limit ({size} > {max_bytes} bytes)")
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise OverlayValidationError(f"cannot read {label}: {exc}") from exc


def _load_manifest(root: Path) -> tuple[dict[str, Any], int]:
    yaml_candidate = root / "overlay.yaml"
    json_candidate = root / "overlay.json"
    manifest_name: str | None = None
    if yaml_candidate.exists() or yaml_candidate.is_symlink():
        manifest_name = "overlay.yaml"
    elif json_candidate.exists() or json_candidate.is_symlink():
        manifest_name = "overlay.json"
    if manifest_name is None:
        raise OverlayValidationError("missing required overlay.yaml (or overlay.json) manifest")

    manifest_path = safe_overlay_subpath(root, manifest_name)
    if not manifest_path.is_file():
        raise OverlayValidationError(f"{manifest_name} must be a regular file")
    raw = _read_bounded_text(manifest_path, MAX_OVERLAY_FILE_BYTES, label=manifest_name)
    try:
        if manifest_name.endswith(".json"):
            data = json.loads(raw)
        else:
            data = yaml.safe_load(raw)
    except (yaml.YAMLError, json.JSONDecodeError) as exc:
        raise OverlayValidationError(f"syntax error in {manifest_name}: {exc}") from exc

    if not isinstance(data, dict):
        raise OverlayValidationError(f"{manifest_name} must be a mapping")

    version = data.get("overlay_schema_version")
    if type(version) is not int or version != SUPPORTED_SCHEMA_VERSION:
        raise OverlayValidationError(
            f"unsupported or missing overlay_schema_version: {version!r} "
            f"(expected integer {SUPPORTED_SCHEMA_VERSION})"
        )
    return data, version


def _validate_safe_text(value: Any, *, field: str, max_len: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"field '{field}' must be a string")
    cleaned = value.strip()
    if not allow_empty and not cleaned:
        raise ValueError(f"field '{field}' must not be empty")
    if len(cleaned) > max_len:
        raise ValueError(f"field '{field}' exceeds max length {max_len}")
    if _DANGEROUS_TEXT_RE.search(cleaned):
        raise ValueError(f"field '{field}' contains disallowed HTML/script/control content")
    return cleaned


def _validate_widget(raw: Any, seen_ids: set[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("widget descriptor must be a JSON object")

    wtype = raw.get("type")
    if not isinstance(wtype, str) or wtype not in ALLOWED_WIDGET_TYPES:
        raise ValueError(f"unsupported widget type: {wtype!r}")

    allowed_fields = _WIDGET_BASE_FIELDS | _WIDGET_TYPE_FIELDS[wtype]
    unknown = set(raw.keys()) - allowed_fields
    if unknown:
        raise ValueError(f"disallowed widget fields: {', '.join(sorted(unknown))}")

    wid = raw.get("id")
    if not isinstance(wid, str) or not _SAFE_WIDGET_ID.fullmatch(wid):
        raise ValueError(f"invalid widget id: {wid!r}")
    if wid in seen_ids:
        raise ValueError(f"duplicate widget id: {wid!r}")

    slot = raw.get("slot", "header")
    if not isinstance(slot, str) or not _SAFE_SLOT.fullmatch(slot):
        raise ValueError(f"invalid widget slot: {slot!r}")

    label = _validate_safe_text(raw.get("label"), field="label", max_len=80)

    order = raw.get("order", 100)
    if type(order) is not int or order < -10000 or order > 10000:
        raise ValueError("field 'order' must be an integer between -10000 and 10000")

    tone = raw.get("tone", "neutral")
    if not isinstance(tone, str) or tone not in ALLOWED_WIDGET_TONES:
        raise ValueError(f"invalid widget tone: {tone!r}")

    result: dict[str, Any] = {
        "id": wid,
        "type": wtype,
        "slot": slot,
        "label": label,
        "order": order,
        "tone": tone,
    }

    if "scope" in raw and raw["scope"] is not None:
        result["scope"] = _validate_safe_text(raw["scope"], field="scope", max_len=256)

    if wtype == "metric_badge":
        val = raw.get("value")
        if isinstance(val, bool) or val is None:
            raise ValueError("metric_badge requires string or numeric 'value'")
        if isinstance(val, (int, float)):
            result["value"] = str(val)
        else:
            result["value"] = _validate_safe_text(val, field="value", max_len=120)
        if "unit" in raw and raw["unit"] is not None:
            result["unit"] = _validate_safe_text(raw["unit"], field="unit", max_len=24, allow_empty=True)
    elif wtype == "link_chip":
        href = raw.get("href")
        if not isinstance(href, str) or len(href) > 512 or not _SAFE_HREF_RE.fullmatch(href):
            raise ValueError(f"invalid or unsafe link_chip href: {href!r}")
        if _DANGEROUS_TEXT_RE.search(href):
            raise ValueError("unsafe link_chip href")
        result["href"] = href
    elif wtype == "status_pill":
        status = _validate_safe_text(raw.get("status"), field="status", max_len=32)
        if status.lower() not in ALLOWED_STATUS_VALUES:
            raise ValueError(f"invalid status_pill status: {status!r}")
        result["status"] = status.lower()
        if "detail" in raw and raw["detail"] is not None:
            result["detail"] = _validate_safe_text(raw["detail"], field="detail", max_len=120, allow_empty=True)
    elif wtype == "quota_slot":
        provider = raw.get("provider")
        if not isinstance(provider, str) or not _SAFE_SLUG.fullmatch(provider):
            raise ValueError(f"invalid quota_slot provider: {provider!r}")
        result["provider"] = provider
        if "metric" in raw and raw["metric"] is not None:
            metric = raw["metric"]
            if not isinstance(metric, str) or not _SAFE_SLUG.fullmatch(metric):
                raise ValueError(f"invalid quota_slot metric: {metric!r}")
            result["metric"] = metric

    seen_ids.add(wid)
    return result


def _load_widgets(root: Path) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, str], ...], str | None]:
    ui_dir = root / "ui"
    widgets_candidate = ui_dir / "widgets.json"
    if not widgets_candidate.exists() and not widgets_candidate.is_symlink():
        return (), (), None
    widgets_path = safe_overlay_subpath(root, "ui", "widgets.json")
    if not widgets_path.is_file():
        return (), (), "ui/widgets.json must be a regular file"
    try:
        raw_text = _read_bounded_text(widgets_path, MAX_OVERLAY_FILE_BYTES, label="ui/widgets.json")
        data = json.loads(raw_text)
    except (OverlayValidationError, json.JSONDecodeError) as exc:
        logger.warning("overlay_widgets_invalid reason=%s", exc)
        return (), (), f"invalid ui/widgets.json: {exc}"

    if not isinstance(data, dict):
        return (), (), "ui/widgets.json root must be a JSON object"
    if "schema_version" in data:
        sv = data["schema_version"]
        if type(sv) is not int or sv != SUPPORTED_SCHEMA_VERSION:
            return (), (), f"unsupported ui/widgets.json schema_version: {sv!r}"
    raw_widgets = data.get("widgets", [])
    if not isinstance(raw_widgets, list):
        return (), (), "ui/widgets.json 'widgets' must be a list"

    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_widgets):
        if len(accepted) >= MAX_OVERLAY_WIDGETS:
            rejected.append({"id": f"index:{idx}", "reason": f"exceeds max widget limit ({MAX_OVERLAY_WIDGETS})"})
            continue
        try:
            accepted.append(_validate_widget(item, seen_ids))
        except ValueError as exc:
            item_id = str(item.get("id")) if isinstance(item, dict) and item.get("id") else f"index:{idx}"
            logger.warning("overlay_widget_rejected id=%s reason=%s", item_id, exc)
            rejected.append({"id": item_id, "reason": str(exc)})
    accepted.sort(key=lambda w: (w["order"], w["slot"], w["id"]))
    return tuple(accepted), tuple(rejected), None


def _load_snippets_dir(root_resolved: Path, directory: Path | None) -> tuple[OverlaySnippet, ...]:
    if directory is None or not directory.is_dir():
        return ()
    snippets: list[OverlaySnippet] = []
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or entry.suffix.lower() != ".md":
            continue
        resolved = entry.resolve()
        if not resolved.is_relative_to(root_resolved):
            raise OverlayValidationError(f"symlink escape in snippet directory: {entry.name}")
        if not resolved.is_file():
            continue
        raw = resolved.read_bytes()
        if len(raw) > MAX_OVERLAY_SNIPPET_BYTES:
            logger.warning(
                "overlay_snippet_truncated path=%s bytes=%d limit=%d",
                entry.name, len(raw), MAX_OVERLAY_SNIPPET_BYTES,
            )
            text = raw[:MAX_OVERLAY_SNIPPET_BYTES].decode("utf-8", errors="ignore").strip()
            text += "\n[... truncated by overlay snippet size limit ...]"
        else:
            text = raw.decode("utf-8", errors="replace").strip()
        if text:
            snippets.append(OverlaySnippet(name=entry.name, source=resolved, text=text))
    return tuple(snippets)


def _first_heading(path: Path) -> str:
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[:15]:
            stripped = line.strip()
            if stripped.startswith("#"):
                heading = stripped.lstrip("#").strip()
                if heading:
                    return heading
    except OSError:
        pass
    return path.stem


def _load_kb_dir(root_resolved: Path, kb_dir: Path | None, *, layer: str) -> tuple[OverlayKbEntry, ...]:
    if kb_dir is None or not kb_dir.is_dir():
        return ()
    kb_resolved = kb_dir.resolve()
    if not kb_resolved.is_relative_to(root_resolved):
        raise OverlayValidationError(f"kb directory escapes overlay root: {kb_dir}")

    topic_files: dict[str, Path] = {}
    for entry in sorted(kb_resolved.rglob("*.md"), key=lambda p: p.as_posix()):
        if entry.name.startswith("."):
            continue
        resolved = entry.resolve()
        if not resolved.is_relative_to(kb_resolved) or not resolved.is_relative_to(root_resolved):
            raise OverlayValidationError(f"kb topic symlink escape: {entry.name}")
        if not resolved.is_file():
            continue
        rel = entry.relative_to(kb_resolved).as_posix()
        if rel == "README.md":
            continue
        topic_files[rel] = resolved

    ordered: list[OverlayKbEntry] = []
    seen: set[str] = set()
    readme = kb_resolved / "README.md"
    if readme.is_file():
        readme_resolved = readme.resolve()
        if not readme_resolved.is_relative_to(root_resolved):
            raise OverlayValidationError("kb README.md escapes overlay root")
        try:
            lines = readme_resolved.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("overlay_kb_readme_unreadable path=%s reason=%s", readme, exc)
            lines = []
        for line in lines:
            match = _KB_ENTRY_RE.fullmatch(line.strip())
            if not match:
                continue
            rel_path, desc = match.groups()
            if rel_path.startswith("../") or rel_path.startswith("/"):
                continue
            if rel_path not in topic_files or rel_path in seen:
                continue
            seen.add(rel_path)
            ordered.append(
                OverlayKbEntry(
                    path=topic_files[rel_path],
                    rel_path=rel_path,
                    description=desc.strip(),
                    layer=layer,
                )
            )
    for rel_path in sorted(topic_files):
        if rel_path in seen:
            continue
        seen.add(rel_path)
        ordered.append(
            OverlayKbEntry(
                path=topic_files[rel_path],
                rel_path=rel_path,
                description=_first_heading(topic_files[rel_path]),
                layer=layer,
            )
        )
    return tuple(ordered)


def _register_scope_mapping(
    scope_map: dict[str, str],
    scope: str,
    project_id: str,
    *,
    source: str,
) -> None:
    if not _SAFE_PROJECT_ID.fullmatch(project_id):
        raise OverlayValidationError(f"{source}: invalid project_id {project_id!r}")
    keys = _canonical_scope_keys(scope)
    if not keys:
        raise OverlayValidationError(
            f"{source}: project {project_id!r} must declare an absolute scope path"
        )
    for key in keys:
        existing = scope_map.get(key)
        if existing is not None and existing != project_id:
            raise OverlayValidationError(
                f"{source}: scope {scope!r} conflicts between projects "
                f"{existing!r} and {project_id!r}"
            )
        scope_map[key] = project_id


def _load_project_mappings(
    root: Path,
    manifest: dict[str, Any],
    projects_file: Path | None,
) -> tuple[dict[str, str], set[str]]:
    scope_map: dict[str, str] = {}
    project_ids: set[str] = set()

    # 1. Manifest `projects` declarations (mapping or list).
    manifest_projects = manifest.get("projects")
    if manifest_projects is not None:
        if isinstance(manifest_projects, dict):
            for pid, spec in manifest_projects.items():
                if not isinstance(pid, str) or not _SAFE_PROJECT_ID.fullmatch(pid):
                    raise OverlayValidationError(f"overlay.yaml: invalid project id {pid!r}")
                project_ids.add(pid)
                if isinstance(spec, str):
                    _register_scope_mapping(scope_map, spec, pid, source="overlay.yaml")
                elif isinstance(spec, dict):
                    scope = spec.get("scope")
                    if scope:
                        _register_scope_mapping(scope_map, str(scope), pid, source="overlay.yaml")
                else:
                    raise OverlayValidationError(f"overlay.yaml: invalid project spec for {pid!r}")
        elif isinstance(manifest_projects, list):
            for item in manifest_projects:
                if not isinstance(item, dict):
                    raise OverlayValidationError("overlay.yaml: projects list item must be a mapping")
                pid = str(item.get("id") or item.get("tag") or "").strip()
                scope = str(item.get("scope") or "").strip()
                if not pid:
                    raise OverlayValidationError("overlay.yaml: project entry missing id/tag")
                project_ids.add(pid)
                if scope:
                    _register_scope_mapping(scope_map, scope, pid, source="overlay.yaml")
        else:
            raise OverlayValidationError("overlay.yaml: 'projects' must be a mapping or list")

    # 2. Overlay projects.yaml catalog entries.
    if projects_file is not None:
        raw = _read_bounded_text(projects_file, MAX_OVERLAY_FILE_BYTES, label="projects.yaml")
        try:
            pdata = yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            raise OverlayValidationError(f"syntax error in projects.yaml: {exc}") from exc
        if not isinstance(pdata, dict):
            raise OverlayValidationError("projects.yaml must be a mapping")
        entries = pdata.get("projects")
        if entries is not None:
            if not isinstance(entries, list):
                raise OverlayValidationError("projects.yaml: 'projects' must be a list")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise OverlayValidationError("projects.yaml: project entry must be a mapping")
                pid = str(entry.get("tag") or entry.get("id") or "").strip()
                scope = str(entry.get("scope") or "").strip()
                if pid and _SAFE_PROJECT_ID.fullmatch(pid):
                    project_ids.add(pid)
                    if scope:
                        _register_scope_mapping(scope_map, scope, pid, source="projects.yaml")

    # 3. Per-project manifests: projects/<project_id>/project.yaml
    projects_dir_candidate = root / "projects"
    if projects_dir_candidate.exists() or projects_dir_candidate.is_symlink():
        projects_dir = safe_overlay_subpath(root, "projects")
        if not projects_dir.is_dir():
            raise OverlayValidationError("projects must be a directory")
        for child in sorted(projects_dir.iterdir(), key=lambda p: p.name):
            if child.name.startswith("."):
                continue
            pid = child.name
            if not _SAFE_PROJECT_ID.fullmatch(pid):
                raise OverlayValidationError(f"invalid project directory name: {pid!r}")
            child_resolved = safe_overlay_subpath(root, "projects", pid)
            if not child_resolved.is_dir():
                continue
            project_ids.add(pid)
            p_yaml_cand = child_resolved / "project.yaml"
            if p_yaml_cand.exists() or p_yaml_cand.is_symlink():
                p_yaml = safe_overlay_subpath(root, "projects", pid, "project.yaml")
                if not p_yaml.is_file():
                    raise OverlayValidationError(f"projects/{pid}/project.yaml must be a file")
                raw = _read_bounded_text(
                    p_yaml, MAX_OVERLAY_FILE_BYTES, label=f"projects/{pid}/project.yaml"
                )
                try:
                    meta = yaml.safe_load(raw) or {}
                except yaml.YAMLError as exc:
                    raise OverlayValidationError(
                        f"syntax error in projects/{pid}/project.yaml: {exc}"
                    ) from exc
                if not isinstance(meta, dict):
                    raise OverlayValidationError(f"projects/{pid}/project.yaml must be a mapping")
                scope = str(meta.get("scope") or "").strip()
                if scope:
                    _register_scope_mapping(
                        scope_map, scope, pid, source=f"projects/{pid}/project.yaml"
                    )

    return scope_map, project_ids


def _optional_file(root: Path, *parts: str) -> Path | None:
    candidate = root.joinpath(*parts)
    if not candidate.exists() and not candidate.is_symlink():
        return None
    resolved = safe_overlay_subpath(root, *parts)
    if not resolved.is_file():
        raise OverlayValidationError(f"{'/'.join(parts)} must be a regular file")
    return resolved


def _optional_dir(root: Path, *parts: str) -> Path | None:
    candidate = root.joinpath(*parts)
    if not candidate.exists() and not candidate.is_symlink():
        return None
    resolved = safe_overlay_subpath(root, *parts)
    if not resolved.is_dir():
        raise OverlayValidationError(f"{'/'.join(parts)} must be a directory")
    return resolved


def _compute_overlay_stamp(raw_dir: str) -> tuple[Any, ...]:
    root = Path(raw_dir)
    if not root.exists():
        return ("missing", raw_dir)
    entries: list[tuple[str, int, int, bool]] = []
    try:
        st = root.stat()
        entries.append((".", st.st_mtime_ns, st.st_size, root.is_symlink()))
    except OSError:
        return ("unreadable", raw_dir)

    watch_files = (
        "overlay.yaml",
        "overlay.json",
        "projects.yaml",
        "temp-rules.yaml",
        "ui/widgets.json",
        "security/public-forbidden-strings.txt",
    )
    for rel in watch_files:
        p = root / rel
        try:
            ls = p.lstat()
            entries.append((rel, ls.st_mtime_ns, ls.st_size, p.is_symlink()))
        except OSError:
            pass

    for subtree in ("global", "projects", "pipelines"):
        base = root / subtree
        if not base.exists() and not base.is_symlink():
            continue
        try:
            ls = base.lstat()
            entries.append((subtree, ls.st_mtime_ns, ls.st_size, base.is_symlink()))
            if base.is_dir() and not base.is_symlink():
                for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
                    dirnames.sort()
                    filenames.sort()
                    cur = Path(dirpath)
                    for name in dirnames + filenames:
                        item = cur / name
                        try:
                            ist = item.lstat()
                            entries.append((
                                item.relative_to(root).as_posix(),
                                ist.st_mtime_ns,
                                ist.st_size,
                                item.is_symlink(),
                            ))
                        except OSError:
                            pass
        except OSError:
            pass
    return tuple(entries)


def _load_and_validate_snapshot(raw_dir: str) -> OverlaySnapshot:
    candidate = Path(raw_dir)
    if "\x00" in raw_dir or ".." in Path(raw_dir).parts:
        raise OverlayValidationError(f"unsafe {ENV_VAR} path: {raw_dir!r}")
    if not candidate.exists():
        raise OverlayValidationError(f"{ENV_VAR} directory does not exist: {raw_dir}")
    if not candidate.is_dir():
        raise OverlayValidationError(f"{ENV_VAR} is not a directory: {raw_dir}")

    root = candidate.resolve()

    # Check manifest first (requires overlay_schema_version: 1).
    manifest, schema_version = _load_manifest(root)

    # Reject path traversal in optional `paths` block if declared in overlay.yaml.
    paths_cfg = manifest.get("paths")
    if paths_cfg is not None:
        if not isinstance(paths_cfg, dict):
            raise OverlayValidationError("overlay.yaml: 'paths' must be a mapping")
        for key, val in paths_cfg.items():
            if val is not None:
                safe_overlay_subpath(root, str(val))

    # Containment audit across all known overlay subtrees (prevents symlink escapes).
    for name in ("global", "projects", "pipelines", "ui", "security"):
        _assert_subtree_contained(root, root / name)

    projects_file = _optional_file(root, "projects.yaml")
    temp_rules_file = _optional_file(root, "temp-rules.yaml")
    layout_file = _optional_file(root, "layout.json")
    security_forbidden_file = _optional_file(root, "security", "public-forbidden-strings.txt")
    pipelines_dir = _optional_dir(root, "pipelines")

    global_rules_dir = _optional_dir(root, "global", "rules.d")
    global_prompts_dir = _optional_dir(root, "global", "prompts.d")
    global_kb_dir = _optional_dir(root, "global", "kb.d")
    global_worker_templates_dir = _optional_dir(root, "global", "worker-templates")

    scope_map, project_ids = _load_project_mappings(root, manifest, projects_file)

    project_dirs: dict[str, ProjectOverlayDirs] = {}
    project_rules_snippets: dict[str, tuple[OverlaySnippet, ...]] = {}
    project_prompts_snippets: dict[str, tuple[OverlaySnippet, ...]] = {}
    project_kb_entries: dict[str, tuple[OverlayKbEntry, ...]] = {}

    for pid in sorted(project_ids):
        p_rules = _optional_dir(root, "projects", pid, "rules.d")
        p_prompts = _optional_dir(root, "projects", pid, "prompts.d")
        p_kb = _optional_dir(root, "projects", pid, "kb.d")
        p_worker_templates = _optional_dir(root, "projects", pid, "worker-templates")
        project_dirs[pid] = ProjectOverlayDirs(
            project_id=pid,
            rules_dir=p_rules,
            prompts_dir=p_prompts,
            kb_dir=p_kb,
            worker_templates_dir=p_worker_templates,
        )
        project_rules_snippets[pid] = _load_snippets_dir(root, p_rules)
        project_prompts_snippets[pid] = _load_snippets_dir(root, p_prompts)
        project_kb_entries[pid] = _load_kb_dir(root, p_kb, layer=f"project:{pid}")

    global_rules_snippets = _load_snippets_dir(root, global_rules_dir)
    global_prompts_snippets = _load_snippets_dir(root, global_prompts_dir)
    global_kb_entries = _load_kb_dir(root, global_kb_dir, layer="global")

    widgets, rejected_widgets, widget_error = _load_widgets(root)

    return OverlaySnapshot(
        root=root,
        schema_version=schema_version,
        projects_file=projects_file,
        temp_rules_file=temp_rules_file,
        global_rules_dir=global_rules_dir,
        global_prompts_dir=global_prompts_dir,
        global_kb_dir=global_kb_dir,
        pipelines_dir=pipelines_dir,
        security_forbidden_file=security_forbidden_file,
        project_scope_map=scope_map,
        project_dirs=project_dirs,
        global_rules_snippets=global_rules_snippets,
        global_prompts_snippets=global_prompts_snippets,
        project_rules_snippets=project_rules_snippets,
        project_prompts_snippets=project_prompts_snippets,
        global_kb_entries=global_kb_entries,
        project_kb_entries=project_kb_entries,
        widgets=widgets,
        rejected_widgets=rejected_widgets,
        widget_error=widget_error,
        layout_file=layout_file,
        global_worker_templates_dir=global_worker_templates_dir,
    )


def _current_state() -> _OverlayState:
    global _CACHED_DIR, _CACHED_STATE
    raw_dir = _configured_dir()
    if not raw_dir:
        with _LOCK:
            _CACHED_DIR = ""
            _CACHED_STATE = _OverlayState(
                configured=False,
                active=False,
                healthy=True,
                degraded=False,
                fallback="none",
                schema_version=None,
                error=None,
                snapshot=None,
                stamp=(),
            )
            return _CACHED_STATE

    stamp = _compute_overlay_stamp(raw_dir)
    with _LOCK:
        if _CACHED_STATE is not None and _CACHED_DIR == raw_dir and _CACHED_STATE.stamp == stamp:
            return _CACHED_STATE

    try:
        snapshot = _load_and_validate_snapshot(raw_dir)
    except Exception as exc:  # noqa: BLE001 — fail-safe boundary: never crash startup
        reason = str(exc) or type(exc).__name__
        with _LOCK:
            lkg = _LAST_KNOWN_GOOD.get(raw_dir)
            fallback = "last_known_good" if lkg is not None else "base"
            if _LAST_LOGGED_ERROR.get(raw_dir) != reason:
                logger.error(
                    "overlay_validation_failed fallback=%s reason=%s",
                    fallback,
                    reason,
                )
                _LAST_LOGGED_ERROR[raw_dir] = reason
            state = _OverlayState(
                configured=True,
                active=lkg is not None,
                healthy=False,
                degraded=True,
                fallback=fallback,
                schema_version=lkg.schema_version if lkg is not None else None,
                error=reason,
                snapshot=lkg,
                stamp=stamp,
            )
            _CACHED_DIR = raw_dir
            _CACHED_STATE = state
            return state

    with _LOCK:
        lkg_prev = _LAST_KNOWN_GOOD.get(raw_dir)
        # If ui/widgets.json itself is corrupt while the rest of overlay is valid,
        # keep last-known-good widgets (or empty list) and mark degraded without dropping
        # valid project/rule routing.
        if snapshot.widget_error and lkg_prev is not None and lkg_prev.widgets:
            snapshot = OverlaySnapshot(
                **{
                    **snapshot.__dict__,
                    "widgets": lkg_prev.widgets,
                }
            )
        _LAST_KNOWN_GOOD[raw_dir] = snapshot
        _LAST_LOGGED_ERROR.pop(raw_dir, None)
        degraded = bool(snapshot.widget_error)
        state = _OverlayState(
            configured=True,
            active=True,
            healthy=not degraded,
            degraded=degraded,
            fallback="last_known_good" if (degraded and lkg_prev is not None and lkg_prev.widgets) else "none",
            schema_version=snapshot.schema_version,
            error=snapshot.widget_error,
            snapshot=snapshot,
            stamp=stamp,
        )
        _CACHED_DIR = raw_dir
        _CACHED_STATE = state
        return state


# ── Public read-only accessors ─────────────────────────────────────────────


def overlay_root() -> Path | None:
    snap = _current_state().snapshot
    return snap.root if snap is not None else None


def overlay_status() -> dict[str, Any]:
    state = _current_state()
    snap = state.snapshot
    return {
        "configured": state.configured,
        "active": state.active,
        "healthy": state.healthy,
        "degraded": state.degraded,
        "fallback": state.fallback,
        "schema_version": state.schema_version,
        "error": state.error,
        "root": str(snap.root) if snap is not None else None,
        "project_count": len(snap.project_dirs) if snap is not None else 0,
        "widget_count": len(snap.widgets) if snap is not None else 0,
        "rejected_widgets": len(snap.rejected_widgets) if snap is not None else 0,
    }


def overlay_public_status() -> dict[str, Any]:
    """HTTP-safe overlay status without leaking local host filesystem paths."""
    status = overlay_status()
    status.pop("root", None)
    return status


def overlay_projects_file() -> Path | None:
    snap = _current_state().snapshot
    return snap.projects_file if snap is not None else None


def overlay_temp_rules_file() -> Path | None:
    snap = _current_state().snapshot
    return snap.temp_rules_file if snap is not None else None


def overlay_layout_file(
    scope: str | Path | None = None,
    *,
    repo_root: Path | None = None,
) -> Path | None:
    """Return overlay layout.json for the core repository checkout or its linked worktrees.

    Never applies to unrelated third-party repositories (even if their worktrees live under
    `<core>/worktrees/<other-slug>/...`): matches strictly by checkout root or Git common dir.
    """
    snap = _current_state().snapshot
    if snap is None or snap.layout_file is None:
        return None
    if scope is None:
        return snap.layout_file
    raw = str(scope).strip()
    if not raw or "\x00" in raw:
        return None
    try:
        candidate = Path(raw).resolve()
    except OSError:
        return None
    core_roots = _public_core_roots(repo_root)
    if candidate in core_roots:
        return snap.layout_file
    common = _git_common_root(candidate)
    if common is not None and common in core_roots:
        return snap.layout_file
    return None


def overlay_global_rules_dir() -> Path | None:
    snap = _current_state().snapshot
    return snap.global_rules_dir if snap is not None else None


def overlay_global_prompts_dir() -> Path | None:
    snap = _current_state().snapshot
    return snap.global_prompts_dir if snap is not None else None


def overlay_global_kb_dir() -> Path | None:
    snap = _current_state().snapshot
    return snap.global_kb_dir if snap is not None else None


def overlay_global_worker_templates_dir() -> Path | None:
    snap = _current_state().snapshot
    return snap.global_worker_templates_dir if snap is not None else None


def overlay_project_worker_templates_dir(scope: str) -> Path | None:
    return overlay_project_dirs(scope).worker_templates_dir


def overlay_pipelines_dir() -> Path | None:
    snap = _current_state().snapshot
    return snap.pipelines_dir if snap is not None else None


def overlay_security_forbidden_file() -> Path | None:
    snap = _current_state().snapshot
    return snap.security_forbidden_file if snap is not None else None


def overlay_widgets() -> list[dict[str, Any]]:
    snap = _current_state().snapshot
    if snap is None:
        return []
    return [dict(item) for item in snap.widgets]


def resolve_project_id(scope: str) -> str | None:
    """Resolve overlay project_id strictly by exact canonical scope match."""
    snap = _current_state().snapshot
    if snap is None:
        return None
    for key in _canonical_scope_keys(scope):
        pid = snap.project_scope_map.get(key)
        if pid is not None:
            return pid
    return None


def overlay_project_dirs(scope: str) -> ProjectOverlayDirs:
    """Return overlay directories strictly for the matching project_id, never another project."""
    snap = _current_state().snapshot
    if snap is None:
        return ProjectOverlayDirs()
    pid = resolve_project_id(scope)
    if pid is None:
        return ProjectOverlayDirs()
    return snap.project_dirs.get(pid, ProjectOverlayDirs(project_id=pid))


# ── Public-core worker isolation ───────────────────────────────────────────


def _git_common_root(path: Path) -> Path | None:
    """Resolve the main repository root of a checkout or linked git worktree without subprocess."""
    git_entry = path / ".git"
    try:
        if git_entry.is_dir():
            return path.resolve()
        if git_entry.is_file():
            lines = git_entry.read_text(encoding="utf-8", errors="ignore").splitlines()
            if lines and lines[0].startswith("gitdir:"):
                raw_gitdir = lines[0].split(":", 1)[1].strip()
                gitdir = Path(raw_gitdir)
                if not gitdir.is_absolute():
                    gitdir = (path / gitdir).resolve()
                else:
                    gitdir = gitdir.resolve()
                commondir_file = gitdir / "commondir"
                if commondir_file.is_file():
                    rel = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
                    common = (gitdir / rel).resolve()
                    if common.name == ".git":
                        return common.parent
                if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                    return gitdir.parent.parent.parent
    except OSError:
        return None
    return None


def _public_core_roots(repo_root: Path | None = None) -> tuple[Path, ...]:
    base = (repo_root or _THIS_CHECKOUT_ROOT).resolve()
    roots = [base]
    common = _git_common_root(base)
    if common is not None and common not in roots:
        roots.append(common)
    return tuple(roots)


def is_public_core_scope(scope: str, *, repo_root: Path | None = None) -> bool:
    """True when ``scope`` points to the public core repository itself or one of its worktrees."""
    raw = str(scope or "").strip()
    if not raw or "\x00" in raw:
        return False
    core_roots = _public_core_roots(repo_root)
    try:
        candidate = Path(raw).resolve()
    except OSError:
        return False
    for core in core_roots:
        if candidate == core or candidate.is_relative_to(core):
            return True
    common = _git_common_root(candidate)
    if common is not None and common in core_roots:
        return True
    return False


def should_inject_overlay_context(
    *,
    role: str,
    scope: str,
    is_orchestrator: bool | None = None,
    allow_overlay_context: bool = False,
    repo_root: Path | None = None,
) -> bool:
    """Enforce 2-mode worker isolation for private overlay context.

    - Ordinary coding workers (``is_orchestrator=False`` and ``allow_overlay_context=False``)
      running on the public core repo scope (or its worktrees, or unscoped) MUST NOT receive
      private overlay ``rules.d``, ``prompts.d``, or ``kb.d`` even read-only.
    - Orchestrators (``is_orchestrator=True``) and explicit incident/ops workers
      (``allow_overlay_context=True`` or non-public project scopes) receive their properly
      scoped overlay context.
    """
    if _current_state().snapshot is None:
        return False
    is_orch = bool(is_orchestrator) if is_orchestrator is not None else (role in _ORCHESTRATOR_ROLES)
    if is_orch:
        return True
    if allow_overlay_context:
        return True
    if not str(scope or "").strip():
        return False
    return not is_public_core_scope(scope, repo_root=repo_root)


def overlay_prompt_snippets(
    scope: str,
    *,
    role: str,
    is_orchestrator: bool | None = None,
    allow_overlay_context: bool = False,
    repo_root: Path | None = None,
) -> tuple[tuple[str, tuple[OverlaySnippet, ...]], ...]:
    """Return ordered ``(section_title, snippets)`` layers for prompt injection."""
    if not should_inject_overlay_context(
        role=role,
        scope=scope,
        is_orchestrator=is_orchestrator,
        allow_overlay_context=allow_overlay_context,
        repo_root=repo_root,
    ):
        return ()
    snap = _current_state().snapshot
    if snap is None:
        return ()

    sections: list[tuple[str, tuple[OverlaySnippet, ...]]] = []
    if snap.global_rules_snippets:
        sections.append(("Overlay rules (global)", snap.global_rules_snippets))
    if snap.global_prompts_snippets:
        sections.append(("Overlay prompts (global)", snap.global_prompts_snippets))

    pid = resolve_project_id(scope)
    if pid is not None:
        p_rules = snap.project_rules_snippets.get(pid, ())
        if p_rules:
            sections.append((f"Overlay rules ({pid})", p_rules))
        p_prompts = snap.project_prompts_snippets.get(pid, ())
        if p_prompts:
            sections.append((f"Overlay prompts ({pid})", p_prompts))
    return tuple(sections)


def overlay_kb_entries(
    scope: str,
    *,
    role: str = "",
    is_orchestrator: bool | None = None,
    allow_overlay_context: bool = False,
    repo_root: Path | None = None,
) -> tuple[OverlayKbEntry, ...]:
    """Return ordered overlay KB entries strictly scoped to ``scope``."""
    if not should_inject_overlay_context(
        role=role,
        scope=scope,
        is_orchestrator=is_orchestrator,
        allow_overlay_context=allow_overlay_context,
        repo_root=repo_root,
    ):
        return ()
    snap = _current_state().snapshot
    if snap is None:
        return ()

    entries: list[OverlayKbEntry] = list(snap.global_kb_entries)
    pid = resolve_project_id(scope)
    if pid is not None:
        entries.extend(snap.project_kb_entries.get(pid, ()))
    return tuple(entries)
