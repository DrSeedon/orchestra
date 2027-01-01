"""Worker Templates — Markdown recipes with closed frontmatter, gated discovery, and delta index.

Three storage tiers (no silent shadowing — duplicate IDs across accessible tiers fail loudly):
  1. ``<scope>/.orchestra/worker-templates/<id>.md`` (``project``)
  2. ``$ORCHESTRA_OVERLAY_DIR/global/worker-templates/<id>.md`` (``overlay-global``)
  3. ``$ORCHESTRA_OVERLAY_DIR/projects/<pid>/worker-templates/<id>.md`` (``overlay-project``)

Overlay tiers are admitted strictly through ``app.overlay.should_inject_overlay_context()``.
Rendered templates are prepended to ``initial_deliveries.message`` (never ``system_prompt``)
and never modify ``MessageProvenance.origin_detail``.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path, PurePosixPath
import re
from typing import TYPE_CHECKING, Any, Literal

import yaml

from app import forbidden_strings, overlay, publication_secrets
from app.secret_mask import mask_secrets

if TYPE_CHECKING:
    from fastapi import Request

logger = logging.getLogger(__name__)

TemplateTier = Literal["project", "overlay-global", "overlay-project"]

TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
TEMPLATE_SHA8_RE = re.compile(r"^[a-f0-9]{8}$")
INPUT_KEY_RE = re.compile(r"^[^\s:\x00-\x1f\x7f<>]+$")
RENDERED_HEADER_RE = re.compile(
    r"^\[Template:\s*([a-z0-9][a-z0-9_-]{0,47})@([a-f0-9]{8})\s+"
    r"\((project|overlay-global|overlay-project)\)\](?:\r?\n|$)"
)

MAX_TEMPLATE_BYTES = 8192
MAX_SUMMARY_CHARS = 100
INDEX_MAX_ENTRIES = 12
INDEX_MAX_CHARS = 1500

ALLOWED_FRONTMATTER_KEYS: frozenset[str] = frozenset({
    "summary",
    "inputs",
    "description",
    "owned_dirs",
    "models",
    "accept_criterion",
})

_INDEX_OPEN = "<worker-templates-index>\n"
_INDEX_CLOSE = "\n</worker-templates-index>"
_INDEX_HEADER = "## Worker templates"
_INDEX_BLOCK_RE = re.compile(
    r"\n*(^<worker-templates-index>\n.*?\n</worker-templates-index>(?=\n|$))",
    re.DOTALL | re.MULTILINE,
)
_INDEX_TAGS = ("<worker-templates-index>", "</worker-templates-index>")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


class WorkerTemplateError(ValueError):
    """Base error for worker template loading, validation, or rendering."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_template",
        status_code: int = 400,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class TemplateNotFoundError(WorkerTemplateError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="template_not_found", status_code=404)


class TemplateChangedError(WorkerTemplateError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="TEMPLATE_CHANGED", status_code=409)


class TemplateAccessDeniedError(WorkerTemplateError):
    def __init__(self, message: str, *, code: str = "overlay_template_forbidden") -> None:
        super().__init__(message, code=code, status_code=403)


class TemplateInputError(WorkerTemplateError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="invalid_template_inputs", status_code=400)


@dataclass(frozen=True)
class WorkerTemplate:
    id: str
    sha8: str
    tier: TemplateTier
    path: Path
    summary: str
    inputs: tuple[str, ...]
    body: str
    description: str = ""
    owned_dirs: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    accept_criterion: str = ""

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "sha8": self.sha8,
            "tier": self.tier,
            "summary": self.summary,
            "inputs": list(self.inputs),
            "description": self.description,
            "owned_dirs": list(self.owned_dirs),
            "models": list(self.models),
            "accept_criterion": self.accept_criterion,
            "body": self.body,
        }


@dataclass(frozen=True)
class TemplateIndexEntry:
    id: str
    valid: bool
    tier: str
    summary: str = ""
    inputs: tuple[str, ...] = ()
    error: str = ""


def parse_template_ref(ref: str) -> tuple[str, str | None]:
    """Parse ``<id>`` or ``<id>@<sha8>`` strictly."""
    raw = str(ref or "").strip()
    if not raw:
        raise WorkerTemplateError("template reference must not be empty")
    if "@" in raw:
        tid, pin = raw.split("@", 1)
        if not TEMPLATE_ID_RE.fullmatch(tid):
            raise WorkerTemplateError(
                f"invalid template id {tid!r} (expected ^[a-z0-9][a-z0-9_-]{{0,47}}$)"
            )
        if not TEMPLATE_SHA8_RE.fullmatch(pin):
            raise WorkerTemplateError(
                f"invalid template version pin {pin!r} (expected 8 lowercase hex characters)"
            )
        return tid, pin
    if not TEMPLATE_ID_RE.fullmatch(raw):
        raise WorkerTemplateError(
            f"invalid template id {raw!r} (expected ^[a-z0-9][a-z0-9_-]{{0,47}}$)"
        )
    return raw, None


def _project_templates_dir(scope: str) -> tuple[Path | None, Path | None]:
    """Return ``(scope_resolved, templates_dir)`` for the project tier, rejecting symlink escapes."""
    raw = str(scope or "").strip()
    if not raw or "\x00" in raw:
        return None, None
    scope_path = Path(raw)
    if not scope_path.exists():
        return None, None
    try:
        scope_resolved = scope_path.resolve()
    except OSError:
        return None, None
    candidate = scope_resolved / ".orchestra" / "worker-templates"
    if not candidate.exists() and not candidate.is_symlink():
        return scope_resolved, None
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise WorkerTemplateError(f"unresolvable project worker-templates directory: {exc}") from exc
    if not resolved.is_relative_to(scope_resolved):
        raise WorkerTemplateError(
            "project worker-templates directory escapes project scope via symlink"
        )
    if not resolved.is_dir():
        raise WorkerTemplateError("project worker-templates path must be a directory")
    return scope_resolved, resolved


def _accessible_tier_dirs(
    scope: str,
    *,
    allow_overlay: bool,
) -> list[tuple[TemplateTier, Path, Path]]:
    """Return ordered ``(tier, tier_root_resolved, containment_root_resolved)`` tuples."""
    dirs: list[tuple[TemplateTier, Path, Path]] = []
    scope_resolved, project_dir = _project_templates_dir(scope)
    if project_dir is not None and scope_resolved is not None:
        dirs.append(("project", project_dir, project_dir))
    if allow_overlay:
        ov_root = overlay.overlay_root()
        ov_root_resolved = ov_root.resolve() if ov_root is not None else None
        g_dir = overlay.overlay_global_worker_templates_dir()
        if g_dir is not None and g_dir.is_dir():
            g_res = g_dir.resolve()
            if ov_root_resolved is not None and not g_res.is_relative_to(ov_root_resolved):
                raise WorkerTemplateError("overlay global worker-templates escapes overlay root")
            dirs.append(("overlay-global", g_res, g_res))
        p_dir = overlay.overlay_project_worker_templates_dir(scope)
        if p_dir is not None and p_dir.is_dir():
            p_res = p_dir.resolve()
            if ov_root_resolved is not None and not p_res.is_relative_to(ov_root_resolved):
                raise WorkerTemplateError("overlay project worker-templates escapes overlay root")
            dirs.append(("overlay-project", p_res, p_res))
    return dirs


def template_exists_in_overlay(scope: str, template_id: str) -> bool:
    """Return True if ``template_id`` exists in any overlay tier for ``scope`` (presence check only)."""
    if not TEMPLATE_ID_RE.fullmatch(template_id):
        return False
    for directory in (
        overlay.overlay_global_worker_templates_dir(),
        overlay.overlay_project_worker_templates_dir(scope),
    ):
        if directory is None or not directory.is_dir():
            continue
        candidate = directory / f"{template_id}.md"
        if candidate.exists() or candidate.is_symlink():
            return True
    return False


def _is_public_repo_scope(scope: str) -> bool:
    if not scope:
        return False
    if overlay.is_public_core_scope(scope):
        return True
    try:
        if (Path(scope) / forbidden_strings.PUBLIC_REL_PATH).is_file():
            return True
    except OSError:
        pass
    try:
        return forbidden_strings.is_public_repository(scope)
    except (RuntimeError, OSError):
        return False


def _collect_forbidden_rules(scope: str) -> list[tuple[str, str]]:
    """Load applicable forbidden-string rules for a project-tier template without crashing on absent files."""
    rules: list[tuple[str, str]] = []
    seen_paths: set[Path] = set()

    def _add_file(path: Path | None, *, label_prefix: str) -> None:
        if path is None:
            return
        try:
            if not path.is_file():
                return
            resolved = path.resolve()
        except OSError:
            return
        if resolved in seen_paths:
            return
        seen_paths.add(resolved)
        try:
            rules.extend(
                forbidden_strings._parse_rule_file(
                    resolved,
                    label_prefix=label_prefix,
                    required=False,
                )
            )
        except (RuntimeError, OSError, UnicodeError) as exc:
            logger.warning("worker_templates: skipping unreadable forbidden-strings file %s: %s", resolved, exc)

    env_l1 = os.environ.get(forbidden_strings.ENV_VAR, "").strip()
    if env_l1:
        _add_file(Path(env_l1), label_prefix="forbidden-string")
    if scope:
        _add_file(Path(scope) / forbidden_strings.REL_PATH, label_prefix="forbidden-string")

    env_pub = os.environ.get(forbidden_strings.PUBLIC_ENV_VAR, "").strip()
    if env_pub:
        _add_file(Path(env_pub), label_prefix="public-forbidden-string")
    if scope:
        _add_file(Path(scope) / forbidden_strings.PUBLIC_REL_PATH, label_prefix="public-forbidden-string")

    if _is_public_repo_scope(scope):
        _add_file(
            publication_secrets.PLATFORM_ROOT / forbidden_strings.REL_PATH,
            label_prefix="forbidden-string",
        )
        _add_file(
            publication_secrets.PLATFORM_ROOT / forbidden_strings.PUBLIC_REL_PATH,
            label_prefix="public-forbidden-string",
        )
        _add_file(overlay.overlay_security_forbidden_file(), label_prefix="public-forbidden-string")
        try:
            rules.extend(forbidden_strings.load_public_rules(scope))
        except (RuntimeError, OSError):
            pass

    return list(dict.fromkeys(rules))


def _split_frontmatter(raw_text: str, tid: str) -> tuple[dict[str, Any], str]:
    """Extract and parse closed YAML frontmatter and static Markdown body."""
    if not (raw_text.startswith("---\n") or raw_text.startswith("---\r\n")):
        raise WorkerTemplateError(
            f"template '{tid}' must begin with YAML frontmatter delimited by '---'"
        )
    lines = raw_text.splitlines(keepends=True)
    closing_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            closing_idx = idx
            break
    if closing_idx is None:
        raise WorkerTemplateError(
            f"template '{tid}' is missing closing frontmatter delimiter '---'"
        )
    fm_text = "".join(lines[1:closing_idx])
    body_text = "".join(lines[closing_idx + 1 :])
    try:
        parsed = yaml.safe_load(fm_text)
    except yaml.YAMLError as exc:
        raise WorkerTemplateError(f"template '{tid}' has invalid YAML frontmatter: {exc}") from exc
    if not isinstance(parsed, dict):
        raise WorkerTemplateError(f"template '{tid}' frontmatter must be a YAML mapping")
    return parsed, body_text


def _validate_frontmatter(meta: dict[str, Any], tid: str) -> dict[str, Any]:
    unknown = set(meta.keys()) - ALLOWED_FRONTMATTER_KEYS
    if unknown:
        raise WorkerTemplateError(
            f"template '{tid}' contains disallowed frontmatter key(s): {', '.join(sorted(unknown))}"
        )

    raw_summary = meta.get("summary")
    if not isinstance(raw_summary, str):
        raise WorkerTemplateError(f"template '{tid}' requires a string 'summary'")
    summary = raw_summary.strip()
    if not summary:
        raise WorkerTemplateError(f"template '{tid}' 'summary' must not be empty")
    if len(summary) > MAX_SUMMARY_CHARS:
        raise WorkerTemplateError(
            f"template '{tid}' 'summary' exceeds {MAX_SUMMARY_CHARS} characters ({len(summary)})"
        )
    if _CONTROL_CHARS_RE.search(summary) or any(tag in summary for tag in _INDEX_TAGS):
        raise WorkerTemplateError(
            f"template '{tid}' 'summary' must be single-line plain text without index tags"
        )

    if "inputs" not in meta:
        raise WorkerTemplateError(f"template '{tid}' requires 'inputs' list")
    raw_inputs = meta.get("inputs")
    if not isinstance(raw_inputs, list):
        raise WorkerTemplateError(f"template '{tid}' 'inputs' must be a list of non-empty strings")
    inputs: list[str] = []
    seen_inputs: set[str] = set()
    for item in raw_inputs:
        if not isinstance(item, str):
            raise WorkerTemplateError(f"template '{tid}' 'inputs' entries must be strings")
        key = item.strip()
        if not key or not INPUT_KEY_RE.fullmatch(key):
            raise WorkerTemplateError(f"template '{tid}' has invalid input key {item!r}")
        if key in seen_inputs:
            raise WorkerTemplateError(f"template '{tid}' declares duplicate input key {key!r}")
        seen_inputs.add(key)
        inputs.append(key)

    description = ""
    if "description" in meta and meta["description"] is not None:
        if not isinstance(meta["description"], str):
            raise WorkerTemplateError(f"template '{tid}' 'description' must be a string")
        description = meta["description"].strip()

    owned_dirs: list[str] = []
    if "owned_dirs" in meta and meta["owned_dirs"] is not None:
        raw_owned = meta["owned_dirs"]
        if not isinstance(raw_owned, list):
            raise WorkerTemplateError(f"template '{tid}' 'owned_dirs' must be a list of strings")
        for entry in raw_owned:
            if not isinstance(entry, str) or not entry.strip():
                raise WorkerTemplateError(
                    f"template '{tid}' 'owned_dirs' entries must be non-empty strings"
                )
            cleaned = entry.strip()
            if "\x00" in cleaned or cleaned.startswith("/") or "\\" in cleaned:
                raise WorkerTemplateError(f"template '{tid}' has unsafe owned_dirs path {entry!r}")
            posix = PurePosixPath(cleaned)
            if ".." in posix.parts:
                raise WorkerTemplateError(f"template '{tid}' has path traversal in owned_dirs: {entry!r}")
            norm = cleaned.strip("/")
            if norm and norm not in owned_dirs:
                owned_dirs.append(norm)

    models: list[str] = []
    if "models" in meta and meta["models"] is not None:
        raw_models = meta["models"]
        if not isinstance(raw_models, list):
            raise WorkerTemplateError(f"template '{tid}' 'models' must be a list of strings")
        for item in raw_models:
            if not isinstance(item, str) or not item.strip():
                raise WorkerTemplateError(
                    f"template '{tid}' 'models' entries must be non-empty strings"
                )
            models.append(item.strip())

    accept_criterion = ""
    if "accept_criterion" in meta and meta["accept_criterion"] is not None:
        if not isinstance(meta["accept_criterion"], str):
            raise WorkerTemplateError(f"template '{tid}' 'accept_criterion' must be a string")
        accept_criterion = meta["accept_criterion"].strip()

    return {
        "summary": summary,
        "inputs": tuple(inputs),
        "description": description,
        "owned_dirs": tuple(owned_dirs),
        "models": tuple(models),
        "accept_criterion": accept_criterion,
    }


def _load_template_file(
    tid: str,
    tier: TemplateTier,
    tier_root_resolved: Path,
    candidate: Path,
    *,
    scope: str,
) -> WorkerTemplate:
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise WorkerTemplateError(f"template '{tid}' cannot be resolved: {exc}") from exc
    if not resolved.is_relative_to(tier_root_resolved):
        raise WorkerTemplateError(
            f"template '{tid}' escapes worker-templates root via symlink: {candidate}"
        )
    if tier != "project":
        ov_root = overlay.overlay_root()
        if ov_root is None or not resolved.is_relative_to(ov_root.resolve()):
            raise WorkerTemplateError(f"template '{tid}' escapes overlay root")
    if not resolved.is_file():
        raise WorkerTemplateError(f"template '{tid}' must be a regular file")

    try:
        st_size = resolved.stat().st_size
    except OSError as exc:
        raise WorkerTemplateError(f"template '{tid}' cannot be stat'd: {exc}") from exc
    if st_size > MAX_TEMPLATE_BYTES:
        raise WorkerTemplateError(
            f"template '{tid}' exceeds {MAX_TEMPLATE_BYTES} byte limit ({st_size} bytes)"
        )
    try:
        raw_bytes = resolved.read_bytes()
    except OSError as exc:
        raise WorkerTemplateError(f"template '{tid}' cannot be read: {exc}") from exc
    if len(raw_bytes) > MAX_TEMPLATE_BYTES:
        raise WorkerTemplateError(
            f"template '{tid}' exceeds {MAX_TEMPLATE_BYTES} byte limit ({len(raw_bytes)} bytes)"
        )
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WorkerTemplateError(f"template '{tid}' is not valid UTF-8: {exc}") from exc

    sha8 = hashlib.sha256(raw_bytes).hexdigest()[:8]

    if mask_secrets(raw_text) != raw_text:
        raise WorkerTemplateError(
            f"template '{tid}' rejected: contains secret-like material detected by secret masker",
            code="template_secret_rejected",
        )

    if tier == "project":
        rules = _collect_forbidden_rules(scope)
        if rules:
            findings = forbidden_strings.scan_text(raw_text, f"{tid}.md", rules)
            if findings:
                raise WorkerTemplateError(
                    f"template '{tid}' rejected by forbidden-string policy ({findings[0]})",
                    code="template_forbidden_string",
                )

    meta, body_raw = _split_frontmatter(raw_text, tid)
    validated = _validate_frontmatter(meta, tid)
    body = body_raw.strip()
    if not body:
        raise WorkerTemplateError(f"template '{tid}' body must not be empty")

    return WorkerTemplate(
        id=tid,
        sha8=sha8,
        tier=tier,
        path=resolved,
        summary=validated["summary"],
        inputs=validated["inputs"],
        body=body,
        description=validated["description"],
        owned_dirs=validated["owned_dirs"],
        models=validated["models"],
        accept_criterion=validated["accept_criterion"],
    )


def load_template(
    scope: str,
    template_ref: str,
    *,
    allow_overlay: bool = False,
) -> WorkerTemplate:
    """Resolve and validate ``template_ref`` (``id`` or ``id@sha8``) across accessible tiers.

    Raises:
      - ``WorkerTemplateError`` on bad ID, duplicate ID across accessible tiers, schema/security error
      - ``TemplateNotFoundError`` if absent from all accessible tiers
      - ``TemplateChangedError`` if ``@sha8`` pin mismatches current file digest
    """
    tid, expected_sha8 = parse_template_ref(template_ref)
    tier_dirs = _accessible_tier_dirs(scope, allow_overlay=allow_overlay)
    matches: list[tuple[TemplateTier, Path, Path]] = []
    for tier, tier_root_resolved, _containment in tier_dirs:
        candidate = tier_root_resolved / f"{tid}.md"
        if candidate.exists() or candidate.is_symlink():
            matches.append((tier, tier_root_resolved, candidate))

    if not matches:
        raise TemplateNotFoundError(f"worker template '{tid}' not found")
    if len(matches) > 1:
        locations = ", ".join(f"{tier}:{cand}" for tier, _root, cand in matches)
        raise WorkerTemplateError(
            f"duplicate worker template id '{tid}' across accessible tiers: {locations}",
            code="duplicate_template_id",
        )

    tier, tier_root_resolved, candidate = matches[0]
    template = _load_template_file(tid, tier, tier_root_resolved, candidate, scope=scope)
    if expected_sha8 is not None and template.sha8 != expected_sha8:
        raise TemplateChangedError(
            f"template '{tid}' changed: requested @{expected_sha8}, current is @{template.sha8}"
        )
    return template


def parse_template_inputs(task: str, declared_inputs: Sequence[str]) -> dict[str, str]:
    """Parse ``task`` against declared input keys (``^key:`` through next declared ``^other_key:`` or EOF)."""
    raw_task = task if isinstance(task, str) else ""
    if not declared_inputs:
        if not raw_task.strip():
            raise TemplateInputError("task must not be empty when using a template")
        return {}

    escaped = "|".join(re.escape(k) for k in sorted(declared_inputs, key=len, reverse=True))
    key_re = re.compile(rf"^({escaped}):(.*)$")

    collected: dict[str, list[str]] = {}
    current_key: str | None = None
    for line in raw_task.splitlines():
        match = key_re.match(line)
        if match:
            key = match.group(1)
            rest = match.group(2)
            if key in collected:
                raise TemplateInputError(f"duplicate template input key '{key}' in task")
            collected[key] = [rest]
            current_key = key
        elif current_key is not None:
            collected[current_key].append(line)

    missing = [k for k in declared_inputs if k not in collected]
    if missing:
        raise TemplateInputError(
            f"missing required template input(s): {', '.join(missing)}"
        )

    parsed: dict[str, str] = {}
    for key in declared_inputs:
        value = "\n".join(collected[key]).strip()
        if not value:
            raise TemplateInputError(f"empty value for required template input '{key}'")
        parsed[key] = value
    return parsed


def parse_rendered_template_header(text: str) -> tuple[str, str, str] | None:
    """Extract ``(template_id, sha8, tier)`` if ``text`` starts with a rendered template header."""
    if not isinstance(text, str) or not text:
        return None
    match = RENDERED_HEADER_RE.match(text)
    if not match:
        return None
    return match.group(1), match.group(2), match.group(3)


def format_template_inputs(
    inputs_or_task: str | Mapping[str, Any],
    declared_inputs: Sequence[str] = (),
) -> str:
    """Format a raw task string or ``dict[str, str | list[str]]`` deterministically as ``key: value`` lines."""
    if isinstance(inputs_or_task, str):
        return inputs_or_task
    if not isinstance(inputs_or_task, Mapping):
        raise TemplateInputError(
            "template inputs must be a string or mapping of key -> str | list[str]"
        )

    normalized: dict[str, Any] = {}
    for raw_key, value in inputs_or_task.items():
        if not isinstance(raw_key, str):
            raise TemplateInputError("template input keys must be strings")
        key = raw_key.strip()
        if not key or not INPUT_KEY_RE.fullmatch(key):
            raise TemplateInputError(f"invalid template input key {raw_key!r}")
        if key in normalized:
            raise TemplateInputError(f"duplicate template input key '{key}' in task")
        normalized[key] = value

    ordered_keys = [k for k in declared_inputs if k in normalized]
    extra_keys = sorted(k for k in normalized if k not in set(ordered_keys))
    blocks: list[str] = []
    for key in (*ordered_keys, *extra_keys):
        val = normalized[key]
        if val is None:
            blocks.append(f"{key}:")
        elif isinstance(val, str):
            text = val.replace("\r\n", "\n").replace("\r", "\n")
            if "\n" in text:
                blocks.append(f"{key}:\n{text}" if text.strip() else f"{key}:")
            else:
                blocks.append(f"{key}: {text}" if text else f"{key}:")
        elif isinstance(val, (list, tuple)):
            items: list[str] = []
            for item in val:
                if not isinstance(item, str):
                    raise TemplateInputError(
                        f"template input '{key}' list items must be strings"
                    )
                item_text = item.replace("\r\n", "\n").replace("\r", "\n").strip()
                if not item_text:
                    raise TemplateInputError(
                        f"empty list item for template input '{key}'"
                    )
                items.append(f"- {item_text}")
            if items:
                blocks.append(f"{key}:\n" + "\n".join(items))
            else:
                blocks.append(f"{key}:")
        else:
            raise TemplateInputError(
                f"template input '{key}' must be a string or list of strings"
            )
    return "\n".join(blocks)


def render_template_message(template: WorkerTemplate, raw_task: str) -> str:
    """Validate ``raw_task`` against ``template.inputs`` and render the initial delivery message."""
    parse_template_inputs(raw_task, template.inputs)
    return (
        f"[Template: {template.id}@{template.sha8} ({template.tier})]\n\n"
        f"{template.body}\n\n"
        f"## Входные данные\n"
        f"{raw_task}"
    )


def render_template_payload(
    payload: Mapping[str, Any],
    inputs_or_task: str | Mapping[str, Any],
) -> tuple[str, str]:
    """Validate ``inputs_or_task`` against an API template payload and return ``(rendered_message, raw_task)``."""
    raw_inputs = payload.get("inputs") or ()
    declared_inputs = tuple(str(item) for item in raw_inputs)
    raw_task = format_template_inputs(inputs_or_task, declared_inputs)
    tpl = WorkerTemplate(
        id=str(payload["id"]),
        sha8=str(payload["sha8"]),
        tier=payload["tier"],
        path=Path(""),
        summary=str(payload.get("summary") or ""),
        inputs=declared_inputs,
        body=str(payload["body"]),
        description=str(payload.get("description") or ""),
        owned_dirs=tuple(str(d) for d in (payload.get("owned_dirs") or ())),
        models=tuple(str(m) for m in (payload.get("models") or ())),
        accept_criterion=str(payload.get("accept_criterion") or ""),
    )
    return render_template_message(tpl, raw_task), raw_task


# ── Caller- & child-gated server access (R3 Defect 7) ─────────────────────


def resolve_template_for_request(
    request: "Request | None",
    template_ref: str,
    *,
    raw_scope: str | None = None,
    target_role: str = "",
    target_is_orchestrator: bool | None = None,
    pipeline: str = "default",
) -> tuple[WorkerTemplate, str]:
    """Authenticate caller via workflow grant, MCP proof, or owner cookie and gate overlay access.

    Enforces ``should_inject_overlay_context()`` for BOTH caller (or workflow parent) AND target
    child session. Returns ``(template, resolved_scope)``. Raises ``WorkerTemplateError`` subclasses
    on failure.
    """
    from app import db
    from app.auth import validate_session
    from app.mcp_proof import (
        ACP_MCP_TOKEN_HEADER,
        PROOF_HEADER,
        _verified_live_mcp_caller,
        resolve_and_authorize_scope,
    )
    from app.prompting import is_orchestrator_role

    if request is None:
        raise TemplateAccessDeniedError(
            "caller identity is required for worker template resolution",
            code="mcp_proof_required",
        )

    workflow_run = getattr(getattr(request, "state", None), "workflow_run", None)
    if isinstance(workflow_run, dict):
        req_headers = getattr(request, "headers", None) or {}
        if any(
            key in req_headers
            for key in ("authorization", "cookie", "x-orchestra-session-id", PROOF_HEADER, ACP_MCP_TOKEN_HEADER)
        ):
            raise TemplateAccessDeniedError(
                "mixed workflow credentials are forbidden",
                code="workflow_grant_denied",
            )
        run_scope = str(workflow_run.get("scope") or "").strip()
        if not run_scope:
            raise TemplateAccessDeniedError(
                "workflow run scope is missing",
                code="workflow_grant_denied",
            )
        requested_scope = (raw_scope or "").strip()
        if requested_scope and requested_scope != run_scope:
            raise TemplateAccessDeniedError(
                f"requested scope '{requested_scope}' does not match workflow scope",
                code="cross_scope_forbidden",
            )
        resolved_scope = run_scope
        parent = db.get_session(str(workflow_run.get("parent_session_id") or ""))
        if (
            not parent
            or parent.get("status") in {"archived", "closed"}
            or parent.get("scope") != run_scope
            or parent.get("name") != workflow_run.get("parent_name")
        ):
            raise TemplateAccessDeniedError(
                "workflow parent session is unavailable",
                code="workflow_grant_denied",
            )
        parent_role_str = str(
            parent.get("role") or ("orchestrator" if parent.get("is_orchestrator") else "worker")
        )
        parent_is_orch = bool(parent.get("is_orchestrator"))
        caller_allow_overlay = overlay.should_inject_overlay_context(
            role=parent_role_str,
            scope=resolved_scope,
            is_orchestrator=parent_is_orch,
        )
        eff_pipeline = str(parent.get("pipeline") or pipeline or "default")
        eff_role = (target_role or "").strip() or "worker"
        eff_is_orch = (
            bool(target_is_orchestrator)
            if target_is_orchestrator is not None
            else (_role_is_orchestrator(eff_pipeline, eff_role) or is_orchestrator_role(eff_role))
        )
        if eff_is_orch:
            raise TemplateAccessDeniedError(
                f"workflow children cannot target orchestrator role '{eff_role}'",
                code="workflow_target_forbidden",
            )
        child_allow_overlay = overlay.should_inject_overlay_context(
            role=eff_role,
            scope=resolved_scope,
            is_orchestrator=False,
        )
    else:
        has_headers, caller = _verified_live_mcp_caller(request)
        if has_headers:
            if caller is None:
                raise TemplateAccessDeniedError(
                    "valid Orchestra MCP session proof is required",
                    code="mcp_proof_required",
                )
            effective_raw_scope = (raw_scope or "").strip() or str(caller.get("scope") or "").strip()
            resolved_scope, status_code, err = resolve_and_authorize_scope(request, effective_raw_scope)
            if err is not None:
                raise WorkerTemplateError(
                    str(err.get("error") or "scope authorization failed"),
                    code=str(err.get("code") or "cross_scope_forbidden"),
                    status_code=status_code,
                )
            caller_allow_overlay = overlay.should_inject_overlay_context(
                role=str(caller.get("role") or ""),
                scope=resolved_scope,
                is_orchestrator=bool(caller.get("is_orchestrator")),
            )
        elif validate_session(request.cookies.get("session", "")):
            effective_raw_scope = (raw_scope or "").strip()
            if not effective_raw_scope:
                raise WorkerTemplateError("scope is required", code="invalid_argument", status_code=400)
            resolved_scope, status_code, err = resolve_and_authorize_scope(request, effective_raw_scope)
            if err is not None:
                raise WorkerTemplateError(
                    str(err.get("error") or "scope authorization failed"),
                    code=str(err.get("code") or "cross_scope_forbidden"),
                    status_code=status_code,
                )
            caller_allow_overlay = overlay.overlay_root() is not None
        else:
            raise TemplateAccessDeniedError(
                "valid Orchestra MCP session proof or owner session is required",
                code="mcp_proof_required",
            )

        if target_role or target_is_orchestrator is not None:
            eff_role = target_role or ("orchestrator" if target_is_orchestrator else "worker")
            if target_is_orchestrator is not None:
                eff_is_orch = bool(target_is_orchestrator)
            else:
                eff_is_orch = _role_is_orchestrator(pipeline or "default", eff_role) or is_orchestrator_role(eff_role)
            child_allow_overlay = overlay.should_inject_overlay_context(
                role=eff_role,
                scope=resolved_scope,
                is_orchestrator=eff_is_orch,
            )
        else:
            child_allow_overlay = caller_allow_overlay

    tid, _pin = parse_template_ref(template_ref)

    if not caller_allow_overlay:
        try:
            tpl = load_template(resolved_scope, template_ref, allow_overlay=False)
        except TemplateNotFoundError:
            if template_exists_in_overlay(resolved_scope, tid):
                raise TemplateAccessDeniedError(
                    f"overlay template '{tid}' is forbidden for callers without overlay context"
                ) from None
            raise
        return tpl, resolved_scope

    if not child_allow_overlay:
        try:
            tpl = load_template(resolved_scope, template_ref, allow_overlay=False)
        except TemplateNotFoundError:
            if template_exists_in_overlay(resolved_scope, tid):
                raise TemplateAccessDeniedError(
                    f"overlay template '{tid}' cannot be injected into a target session without overlay context"
                ) from None
            raise
        return tpl, resolved_scope

    tpl = load_template(resolved_scope, template_ref, allow_overlay=True)
    return tpl, resolved_scope


# ── Index & delta prompt helpers (R3 Defect 4) ────────────────────────────


def _role_is_orchestrator(pipeline: str, role: str) -> bool:
    try:
        from app.pipeline import get_role

        rr = get_role(pipeline or "default", role)
        if rr is not None:
            return rr.is_orchestrator
    except Exception:
        pass
    return role in {"orchestrator", "sub-orchestrator"}


def role_can_spawn(pipeline: str, role: str) -> bool:
    """True when ``role`` has non-empty ``can_spawn`` in ``pipeline``."""
    try:
        from app.pipeline import get_role

        rr = get_role(pipeline or "default", role)
        if rr is not None:
            return bool(rr.can_spawn)
    except Exception:
        pass
    return role in {"orchestrator", "sub-orchestrator", "full-cycle"}


def discover_templates(
    scope: str,
    *,
    allow_overlay: bool = False,
) -> list[TemplateIndexEntry]:
    """Discover all worker templates across accessible tiers, marking broken/duplicate entries invalid."""
    try:
        tier_dirs = _accessible_tier_dirs(scope, allow_overlay=allow_overlay)
    except WorkerTemplateError as exc:
        logger.warning("worker_templates discovery skipped for %s: %s", scope, exc)
        return []

    by_id: dict[str, list[tuple[TemplateTier, Path, Path]]] = {}
    for tier, tier_root_resolved, _containment in tier_dirs:
        try:
            entries = sorted(tier_root_resolved.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            logger.warning("worker_templates unreadable dir %s: %s", tier_root_resolved, exc)
            continue
        for entry in entries:
            if entry.name.startswith(".") or entry.name == "README.md":
                continue
            if entry.suffix.lower() != ".md":
                continue
            tid = entry.stem
            by_id.setdefault(tid, []).append((tier, tier_root_resolved, entry))

    results: list[TemplateIndexEntry] = []
    for tid in sorted(by_id):
        matches = by_id[tid]
        if not TEMPLATE_ID_RE.fullmatch(tid):
            results.append(
                TemplateIndexEntry(
                    id=tid,
                    valid=False,
                    tier=matches[0][0],
                    error="invalid template id",
                )
            )
            continue
        if len(matches) > 1:
            results.append(
                TemplateIndexEntry(
                    id=tid,
                    valid=False,
                    tier="conflict",
                    error="duplicate template id across accessible tiers",
                )
            )
            continue
        tier, tier_root_resolved, candidate = matches[0]
        try:
            tpl = _load_template_file(tid, tier, tier_root_resolved, candidate, scope=scope)
            results.append(
                TemplateIndexEntry(
                    id=tpl.id,
                    valid=True,
                    tier=tpl.tier,
                    summary=tpl.summary,
                    inputs=tpl.inputs,
                )
            )
        except WorkerTemplateError as exc:
            results.append(
                TemplateIndexEntry(
                    id=tid,
                    valid=False,
                    tier=tier,
                    error=str(exc),
                )
            )
    return results


def index_block(
    scope: str,
    *,
    pipeline: str = "default",
    role: str = "",
    is_orchestrator: bool | None = None,
    allow_overlay_context: bool = False,
) -> str:
    """Build ``<worker-templates-index>...</worker-templates-index>`` or ``""`` when omitted."""
    if not scope or not role_can_spawn(pipeline, role):
        return ""
    allow_overlay = overlay.should_inject_overlay_context(
        role=role,
        scope=scope,
        is_orchestrator=is_orchestrator,
        allow_overlay_context=allow_overlay_context,
    )
    entries = discover_templates(scope, allow_overlay=allow_overlay)
    if not entries:
        return ""

    overhead = len(_INDEX_OPEN) + len(_INDEX_HEADER) + len(_INDEX_CLOSE)
    lines: list[str] = [_INDEX_HEADER]
    used_chars = overhead
    count = 0
    for entry in entries:
        if count >= INDEX_MAX_ENTRIES:
            break
        if entry.valid:
            inputs_str = ", ".join(entry.inputs)
            line = f"- {entry.id} — {entry.summary} ({inputs_str})"
        else:
            safe_id = _CONTROL_CHARS_RE.sub("", entry.id).replace("<", "").replace(">", "")[:48]
            line = f"- ⚠ {safe_id}: invalid"
        addition = 1 + len(line)  # leading newline + line
        if used_chars + addition > INDEX_MAX_CHARS:
            break
        lines.append(line)
        used_chars += addition
        count += 1

    if count == 0:
        return ""
    return _INDEX_OPEN + "\n".join(lines) + _INDEX_CLOSE


def strip_index_block(prompt: str) -> str:
    return _INDEX_BLOCK_RE.sub("", prompt or "")


def with_index_block(
    prompt: str,
    *,
    scope: str,
    pipeline: str = "default",
    role: str = "",
    is_orchestrator: bool | None = None,
    allow_overlay_context: bool = False,
) -> str:
    """Replace any ``<worker-templates-index>`` block with the current live one."""
    base = strip_index_block(prompt)
    block = index_block(
        scope,
        pipeline=pipeline,
        role=role,
        is_orchestrator=is_orchestrator,
        allow_overlay_context=allow_overlay_context,
    )
    return f"{base}\n\n{block}" if block else base


def current_index_block(prompt: str) -> str:
    found = _INDEX_BLOCK_RE.search(prompt or "")
    return found.group(1) if found else ""


def index_block_fingerprint(prompt: str) -> str:
    """Lightweight fingerprint of the rendered index block (IDs + summaries + inputs + invalid status only)."""
    block = current_index_block(prompt)
    return hashlib.md5(block.encode("utf-8")).hexdigest()[:8] if block else ""


def index_fingerprint(
    *,
    scope: str,
    pipeline: str = "default",
    role: str = "",
    is_orchestrator: bool | None = None,
    allow_overlay_context: bool = False,
) -> str:
    """Compute lightweight live index fingerprint (excludes template bodies and file digests)."""
    block = index_block(
        scope,
        pipeline=pipeline,
        role=role,
        is_orchestrator=is_orchestrator,
        allow_overlay_context=allow_overlay_context,
    )
    return index_block_fingerprint(block)
