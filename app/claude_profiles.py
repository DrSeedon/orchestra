"""Config-driven isolated Claude subscription profiles (fail-closed).

An isolated profile is a separate Claude subscription login that lives in its own
``CLAUDE_CONFIG_DIR`` and reaches the provider only through a verified residential
proxy. Profiles are declared in the untracked operator file ``data/claude_profiles.json``
(path override: ``ORCHESTRA_CLAUDE_PROFILES_FILE``) or as ``provider: "claude"``
accounts in ``data/provider_accounts.json`` (``app.provider_accounts``); tracked code
carries no profile names, organizations or credentials.

Contract:
- Missing or empty file means zero profiles and zero behavior change.
- Every profile is validated strictly; an invalid profile is never loaded and its
  models are never registered (fail-closed). Unknown keys are rejected so a typo
  such as ``"disable": true`` cannot silently leave a profile enabled.
- ``config_dir`` must resolve (symlinks included) to an absolute directory that is
  neither the personal ``~/.claude`` (nor inside it), nor ``$HOME`` or an ancestor of it,
  nor shared with another profile.
- Each profile has its own disable/ban latch ``claude-profile:<id>``, independent of
  the personal ``claude`` provider latch.

This module imports only the standard library at module level: ``app.models``
imports it while registering profile models.
"""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger("orchestra.claude_profiles")

PROFILES_FILE_ENV = "ORCHESTRA_CLAUDE_PROFILES_FILE"
PROFILES_FILE_NAME = "claude_profiles.json"
DEFAULT_PROXY_ENV = "ORCHESTRA_RESIDENTIAL_PROXY_URL"
OPUS55_MODEL = "claude-opus-5-5[1m]"
OPUS56_MODEL = "claude-opus-5-6[1m]"
OPUS55_IDS = frozenset({OPUS55_MODEL, OPUS55_MODEL.removesuffix("[1m]")})
SONNET55_MODEL = "claude-sonnet-5-5[1m]"
SONNET56_MODEL = "claude-sonnet-5-6[1m]"
SONNET55_IDS = frozenset({SONNET55_MODEL, SONNET55_MODEL.removesuffix("[1m]")})
DEFAULT_PROFILE_MODEL = OPUS56_MODEL
LATCH_PREFIX = "claude-profile:"

PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MODEL_SUFFIX_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
UNDERLYING_MODEL_RE = re.compile(r"^claude-[a-z0-9][a-z0-9.-]{0,63}(\[1m\])?$")
PROXY_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,62}_PROXY_URL$")
COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,253}\.[A-Za-z]{2,63}$")

# Exact ids that would shadow Orchestra identities, aliases or legacy profile names.
FORBIDDEN_PROFILE_IDS: frozenset[str] = frozenset({
    "personal", "claude", "default", "all", "none", "local", "free", "harness",
    "openrouter", "hub", "cerebras", "groq", "aistudio", "mistral", "gigachat",
    "savant", "sol", "astra", "luna", "terra", "spark", "opus", "sonnet", "haiku",
    "fable", "mythos",
})
# Prefixes that existing routing code inspects with ``startswith`` (``hub-``,
# ``antigravity/``, ``claude-``, ``gpt-`` ...). A profile id with such a prefix could
# be misclassified by those checks, so it is refused outright.
RESERVED_PROFILE_ID_PREFIXES: tuple[str, ...] = (
    "hub", "claude", "anthropic", "gpt", "codex", "openai", "grok", "xai",
    "gemini", "antigravity", "agy", "opencode", "google",
)

# Profile ``env_overrides`` may carry locale/time-zone values only. Everything else
# (proxy, TLS, linker, Node, auth, Orchestra, HOME/PATH) is refused at load time and
# stripped again at process-environment build time.
SAFE_ENV_OVERRIDE_KEYS: frozenset[str] = frozenset({
    "TZ", "LANG", "LANGUAGE", "LC_ALL", "LC_ADDRESS", "LC_COLLATE", "LC_CTYPE",
    "LC_IDENTIFICATION", "LC_MEASUREMENT", "LC_MESSAGES", "LC_MONETARY", "LC_NAME",
    "LC_NUMERIC", "LC_PAPER", "LC_TELEPHONE", "LC_TIME",
})
_SAFE_ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9_.:/+@-]{1,128}$")

_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})

_PROFILE_KEYS: frozenset[str] = frozenset({
    "display_name", "config_dir", "proxy_url", "proxy_env", "require_residential_proxy",
    "expected_country", "expected_org_id", "allow_dashboard", "allow_agents",
    "allowed_scopes", "default_model", "models", "env_overrides", "disabled",
})
_MODEL_KEYS: frozenset[str] = frozenset({"underlying", "suffix", "name"})

_SUFFIX_HINTS: tuple[str, ...] = ("opus", "sonnet", "haiku", "fable")


class ClaudeProfileError(ValueError):
    """A profile declaration or its runtime use violates the isolation contract."""


@dataclass(frozen=True)
class ClaudeProfileModel:
    underlying: str
    suffix: str
    name: str


@dataclass(frozen=True)
class ClaudeProfile:
    profile_id: str
    display_name: str
    config_dir: str
    proxy_url: str = ""
    proxy_env: str = DEFAULT_PROXY_ENV
    require_residential_proxy: bool = True
    expected_country: str = ""
    expected_org_id: str = ""
    allow_dashboard: bool = True
    allow_agents: bool = True
    allowed_scopes: tuple[str, ...] = ()
    default_model: str = DEFAULT_PROFILE_MODEL
    models: tuple[ClaudeProfileModel, ...] = ()
    env_overrides: dict[str, str] = field(default_factory=dict)
    disabled: bool = False
    recovery_model: ClaudeProfileModel | None = None

    @property
    def latch_key(self) -> str:
        return claude_profile_latch_key(self.profile_id)

    def model_for_underlying(self, underlying: str) -> ClaudeProfileModel | None:
        return next((m for m in self.models if m.underlying == underlying), None)


@dataclass(frozen=True)
class ClaudeProfilesSnapshot:
    path: Path
    profiles: dict[str, ClaudeProfile]
    errors: tuple[str, ...] = ()


# ── identifiers & latch keys ─────────────────────────────────────────────────


def is_reserved_profile_id(profile_id: str) -> bool:
    return profile_id in FORBIDDEN_PROFILE_IDS or profile_id.startswith(RESERVED_PROFILE_ID_PREFIXES)


def validate_profile_id(profile_id: object) -> str:
    if not isinstance(profile_id, str) or not PROFILE_ID_RE.fullmatch(profile_id):
        raise ClaudeProfileError(
            "profile id must match ^[a-z0-9][a-z0-9_-]{0,31}$"
        )
    if is_reserved_profile_id(profile_id):
        raise ClaudeProfileError(f"profile id {profile_id!r} is reserved")
    return profile_id


def claude_profile_latch_key(profile_id: str) -> str:
    return f"{LATCH_PREFIX}{validate_profile_id(profile_id)}"


# ── paths ────────────────────────────────────────────────────────────────────


def claude_profiles_file() -> Path:
    override = os.environ.get(PROFILES_FILE_ENV, "").strip()
    if override:
        return Path(override)
    from app import db

    return Path(db.DB_PATH).parent / PROFILES_FILE_NAME


def _real(path: str | Path) -> Path:
    return Path(os.path.realpath(os.path.expanduser(str(path))))


def _personal_claude_roots() -> tuple[Path, ...]:
    roots = [_real(Path.home() / ".claude")]
    ambient = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if ambient:
        roots.append(_real(ambient))
    try:
        from app.hub_relay import relay_root

        roots.append(_real(relay_root() / "claude-home"))
    except Exception:  # pragma: no cover - optional relay metadata
        pass
    return tuple(roots)


def resolve_isolated_config_dir(raw: object) -> Path:
    """Resolve ``config_dir`` and refuse any personal/shared Claude location.

    Symlinks are resolved first, so a link pointing into ``~/.claude`` is refused too.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ClaudeProfileError("config_dir is required")
    expanded = os.path.expanduser(raw.strip())
    if not os.path.isabs(expanded):
        raise ClaudeProfileError("config_dir must be an absolute path")
    resolved = _real(expanded)
    home = _real(Path.home())
    if resolved == home or resolved in home.parents or resolved == Path(resolved.anchor):
        raise ClaudeProfileError("config_dir must not be $HOME, an ancestor of it, or /")
    for personal in _personal_claude_roots():
        if resolved == personal or personal in resolved.parents:
            raise ClaudeProfileError(
                "config_dir must not be the personal/shared Claude config directory or inside it"
            )
        if resolved in personal.parents:
            raise ClaudeProfileError(
                "config_dir must not contain the personal/shared Claude config directory"
            )
    return resolved


def ensure_isolated_config_dir(profile: ClaudeProfile) -> Path:
    """Create/verify the profile config dir with 0700 and an owner-only credentials file."""
    path = resolve_isolated_config_dir(profile.config_dir)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ClaudeProfileError("config_dir must be a real directory")
    if st.st_uid != os.getuid():
        raise ClaudeProfileError("config_dir must be owned by the Orchestra service user")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(path, 0o700)
    # Re-resolve after creation: a symlink swapped in meanwhile must not slip through.
    if resolve_isolated_config_dir(str(path)) != path:
        raise ClaudeProfileError("config_dir changed while being prepared")
    credentials = path / ".credentials.json"
    try:
        cst = os.lstat(credentials)
    except FileNotFoundError:
        cst = None
    if cst is not None:
        if stat.S_ISLNK(cst.st_mode):
            raise ClaudeProfileError("profile credentials file must not be a symlink")
        if stat.S_IMODE(cst.st_mode) & 0o077:
            os.chmod(credentials, 0o600)
    return path


# ── active organization ─────────────────────────────────────────────────────


def parse_profile_auth_json(raw: str) -> object:
    """Keep ambiguous identity fields invalid instead of trusting the last JSON key."""
    def decode(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result = {}
        for key, value in pairs:
            if key in result and key in {"orgId", "organizationUuid", "oauthAccount"}:
                value = None
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=decode)


def check_status_org(profile: ClaudeProfile, status: Mapping) -> str:
    """Only direct active-account fields count. Every reported UUID must agree."""
    if not profile.expected_org_id:
        return "not_configured"
    values = [status[key] for key in ("orgId", "organizationUuid") if key in status]
    if not values:
        return "not_reported"
    for value in values:
        if not isinstance(value, str):
            return "not_reported"
        try:
            org_id = str(uuid.UUID(value))
        except ValueError:
            return "mismatch"
        if org_id != value.lower() or org_id != profile.expected_org_id:
            return "mismatch"
    return "match"


def require_profile_org(profile: ClaudeProfile) -> None:
    """Recheck the isolated login before use. Initial login needs no existing state."""
    if not profile.expected_org_id:
        return
    path = resolve_isolated_config_dir(profile.config_dir) / ".claude.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise ValueError("Unsafe isolated account file")
            data = parse_profile_auth_json(stream.read())
    except (OSError, ValueError, RecursionError):
        raise ClaudeProfileError("Cannot verify isolated account organization") from None
    account = data.get("oauthAccount") if isinstance(data, dict) else None
    if (
        not isinstance(account, dict)
        or "organizationUuid" not in account
        or check_status_org(profile, account) != "match"
    ):
        raise ClaudeProfileError("Isolated account organization missing or mismatched")


# ── validation ───────────────────────────────────────────────────────────────


def _require_bool(data: Mapping, key: str, default: bool) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ClaudeProfileError(f"{key} must be a boolean")
    return value


def _require_str(data: Mapping, key: str, default: str = "", *, max_len: int = 256) -> str:
    value = data.get(key, default)
    if not isinstance(value, str):
        raise ClaudeProfileError(f"{key} must be a string")
    value = value.strip()
    if len(value) > max_len or any(ord(ch) < 32 for ch in value):
        raise ClaudeProfileError(f"{key} is too long or contains control characters")
    return value


def validate_proxy_url(raw: str, *, label: str = "proxy_url") -> str:
    """Validate a proxy URL without ever echoing it (it may embed credentials)."""
    value = (raw or "").strip()
    if not value:
        return ""
    parsed = urlparse(value)
    try:
        port = parsed.port
    except ValueError:
        port = None
    if parsed.scheme.lower() not in _ALLOWED_PROXY_SCHEMES or not parsed.hostname or not port:
        raise ClaudeProfileError(f"{label} must be scheme://host:port (http, https, socks5, socks5h)")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ClaudeProfileError(f"{label} must not carry a path, query or fragment")
    return value


def describe_proxy_url(raw: str) -> dict:
    """Sanitized proxy metadata safe for logs and operator output."""
    value = (raw or "").strip()
    if not value:
        return {"configured": False}
    parsed = urlparse(value)
    try:
        port = parsed.port
    except ValueError:
        port = None
    return {
        "configured": True,
        "scheme": parsed.scheme.lower(),
        "host": parsed.hostname or "",
        "port": port,
        "has_auth": bool(parsed.username or parsed.password),
    }


def sanitize_profile_env_overrides(env: Mapping[str, object] | None) -> dict[str, str]:
    """Keep only allowlisted locale/TZ keys with conservative values."""
    cleaned: dict[str, str] = {}
    for key, value in (env or {}).items():
        name = str(key)
        if name not in SAFE_ENV_OVERRIDE_KEYS:
            logger.warning("Stripped non-locale env override key %r from isolated Claude profile", name)
            continue
        text = str(value)
        if not _SAFE_ENV_VALUE_RE.fullmatch(text):
            logger.warning("Stripped unsafe value for env override key %r", name)
            continue
        cleaned[name] = text
    return cleaned


def _validate_env_overrides(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ClaudeProfileError("env_overrides must be an object")
    for key, value in raw.items():
        if not isinstance(key, str) or key not in SAFE_ENV_OVERRIDE_KEYS:
            raise ClaudeProfileError(
                f"env_overrides key {key!r} is not allowed (locale/TZ keys only)"
            )
        if not isinstance(value, str) or not _SAFE_ENV_VALUE_RE.fullmatch(value):
            raise ClaudeProfileError(f"env_overrides value for {key!r} is not a safe locale/TZ value")
    return dict(raw)


def _derive_suffix(underlying: str) -> str:
    return next((hint for hint in _SUFFIX_HINTS if hint in underlying), "default")


def profile_family_upgrades(declared: set[str]) -> dict[str, tuple[frozenset[str], str]]:
    """Map each dual-version family to its legacy IDs and preferred declared 5.6 ID."""
    upgrades = {}
    for family, legacy, current in (
        ("opus", OPUS55_IDS, OPUS56_MODEL),
        ("sonnet", SONNET55_IDS, SONNET56_MODEL),
    ):
        if declared.isdisjoint(legacy):
            continue
        for candidate in (current, current.removesuffix("[1m]")):
            if candidate in declared:
                upgrades[family] = (legacy, candidate)
                break
    return upgrades


def _validate_models(raw: object, default_model: str | None) -> tuple[tuple[ClaudeProfileModel, ...], str]:
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ClaudeProfileError("models must be a list")
    # A profile may declare both generations in either order. Keep explicit
    # suffixes intact, including the versioned ones used by existing sessions.
    upgrades = profile_family_upgrades({
        item["underlying"] for item in raw
        if isinstance(item, Mapping) and isinstance(item.get("underlying"), str)
    })
    models: list[ClaudeProfileModel] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise ClaudeProfileError(f"models[{index}] must be an object")
        unknown = set(item) - _MODEL_KEYS
        if unknown:
            raise ClaudeProfileError(f"models[{index}] has unknown keys: {sorted(unknown)}")
        underlying = item.get("underlying")
        if not isinstance(underlying, str) or not UNDERLYING_MODEL_RE.fullmatch(underlying):
            raise ClaudeProfileError(f"models[{index}].underlying must be a Claude model id")
        suffix = item.get("suffix", _derive_suffix(underlying))
        if "suffix" not in item and suffix in upgrades:
            legacy, current = upgrades[suffix]
            if underlying in legacy:
                suffix += "-55"
            elif underlying == current:
                suffix += "-56"
        if not isinstance(suffix, str) or not MODEL_SUFFIX_RE.fullmatch(suffix):
            raise ClaudeProfileError(f"models[{index}].suffix must match ^[a-z0-9][a-z0-9-]{{0,31}}$")
        name = _require_str(item, "name", underlying, max_len=96) or underlying
        models.append(ClaudeProfileModel(underlying=underlying, suffix=suffix, name=name))
    if not models:
        underlying = default_model or DEFAULT_PROFILE_MODEL
        if not UNDERLYING_MODEL_RE.fullmatch(underlying):
            raise ClaudeProfileError("default_model must be a Claude model id")
        models.append(ClaudeProfileModel(
            underlying=underlying, suffix=_derive_suffix(underlying), name=underlying,
        ))
    if len({m.underlying for m in models}) != len(models):
        raise ClaudeProfileError("models[].underlying must be unique within a profile")
    if len({m.suffix for m in models}) != len(models):
        raise ClaudeProfileError("models[].suffix must be unique within a profile")
    resolved_default = default_model or models[0].underlying
    if resolved_default not in {m.underlying for m in models}:
        raise ClaudeProfileError("default_model must be one of models[].underlying")
    for legacy, current in upgrades.values():
        if resolved_default in legacy:
            resolved_default = current
    return tuple(models), resolved_default


def parse_claude_profile(profile_id: object, raw: object) -> ClaudeProfile:
    """Validate one ``profiles.<id>`` entry; raises ``ClaudeProfileError``."""
    pid = validate_profile_id(profile_id)
    if not isinstance(raw, Mapping):
        raise ClaudeProfileError("profile must be an object")
    unknown = set(raw) - _PROFILE_KEYS
    if unknown:
        raise ClaudeProfileError(f"unknown keys: {sorted(unknown)}")
    display_name = _require_str(raw, "display_name", max_len=64)
    if not display_name:
        raise ClaudeProfileError("display_name is required")
    config_dir = str(resolve_isolated_config_dir(raw.get("config_dir")))
    proxy_url = validate_proxy_url(_require_str(raw, "proxy_url", max_len=512))
    proxy_env = _require_str(raw, "proxy_env", DEFAULT_PROXY_ENV, max_len=64) or DEFAULT_PROXY_ENV
    if not PROXY_ENV_NAME_RE.fullmatch(proxy_env):
        raise ClaudeProfileError("proxy_env must name an *_PROXY_URL variable")
    expected_country = _require_str(raw, "expected_country", max_len=2).upper()
    if expected_country and not COUNTRY_RE.fullmatch(expected_country):
        raise ClaudeProfileError("expected_country must be an ISO-3166 alpha-2 code")
    expected_org_id = _require_str(raw, "expected_org_id", max_len=64)
    if expected_org_id:
        try:
            expected_org_id = str(uuid.UUID(expected_org_id))
        except ValueError as exc:
            raise ClaudeProfileError("expected_org_id must be a UUID") from exc
    scopes_raw = raw.get("allowed_scopes", [])
    if not isinstance(scopes_raw, list) or not all(isinstance(s, str) and s.strip() for s in scopes_raw):
        raise ClaudeProfileError("allowed_scopes must be a list of non-empty strings")
    allowed_scopes = tuple(dict.fromkeys(normalize_scope(s) for s in scopes_raw))
    default_model_raw = raw.get("default_model")
    if default_model_raw is not None and (
        not isinstance(default_model_raw, str) or not UNDERLYING_MODEL_RE.fullmatch(default_model_raw)
    ):
        raise ClaudeProfileError("default_model must be a Claude model id")
    models, default_model = _validate_models(raw.get("models"), default_model_raw)
    # Before 5.6, a profile with no model configuration saved the canonical
    # 5.5 ID. Keep that ID separate from the account's configured models.
    recovery_model = None
    if not raw.get("models") and default_model_raw is None:
        recovery_model = ClaudeProfileModel(underlying=OPUS55_MODEL, suffix="opus-55", name=OPUS55_MODEL)
    return ClaudeProfile(
        profile_id=pid,
        display_name=display_name,
        config_dir=config_dir,
        proxy_url=proxy_url,
        proxy_env=proxy_env,
        require_residential_proxy=_require_bool(raw, "require_residential_proxy", True),
        expected_country=expected_country,
        expected_org_id=expected_org_id,
        allow_dashboard=_require_bool(raw, "allow_dashboard", True),
        allow_agents=_require_bool(raw, "allow_agents", True),
        allowed_scopes=allowed_scopes,
        default_model=default_model,
        models=models,
        recovery_model=recovery_model,
        env_overrides=_validate_env_overrides(raw.get("env_overrides")),
        disabled=_require_bool(raw, "disabled", False),
    )


def normalize_scope(scope: str | None) -> str:
    value = (scope or "").strip()
    return value.rstrip("/") or value


# ── loading (mtime-cached) ───────────────────────────────────────────────────

_cache_lock = threading.Lock()
_cache: dict[str, object] = {"key": None, "snapshot": None}


def _cache_key(path: Path) -> tuple:
    try:
        st = path.stat()
        file_key: tuple = (st.st_ino, st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        file_key = ("missing",)
    except OSError as exc:
        file_key = ("error", type(exc).__name__)
    return (
        str(path), file_key, str(Path.home()), os.environ.get("CLAUDE_CONFIG_DIR", ""),
        os.environ.get("T3_VPS_ROOT", ""),
    )


def _parse_profiles_file(path: Path) -> ClaudeProfilesSnapshot:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ClaudeProfilesSnapshot(path=path, profiles={})
    except OSError as exc:
        return ClaudeProfilesSnapshot(
            path=path, profiles={}, errors=(f"cannot read profiles file: {type(exc).__name__}",),
        )
    if not text.strip():
        return ClaudeProfilesSnapshot(path=path, profiles={})
    try:
        data = json.loads(text)
    except ValueError:
        return ClaudeProfilesSnapshot(path=path, profiles={}, errors=("profiles file is not valid JSON",))
    if not isinstance(data, Mapping):
        return ClaudeProfilesSnapshot(path=path, profiles={}, errors=("profiles file must be an object",))
    raw_profiles = data.get("profiles", {})
    if raw_profiles is None:
        raw_profiles = {}
    if not isinstance(raw_profiles, Mapping):
        return ClaudeProfilesSnapshot(path=path, profiles={}, errors=("'profiles' must be an object",))
    profiles: dict[str, ClaudeProfile] = {}
    errors: list[str] = []
    for profile_id, raw in raw_profiles.items():
        label = profile_id if isinstance(profile_id, str) and PROFILE_ID_RE.fullmatch(profile_id) else "<invalid id>"
        try:
            profiles[str(profile_id)] = parse_claude_profile(profile_id, raw)
        except ClaudeProfileError as exc:
            errors.append(f"profile {label}: {exc}")
    # Config directories must be pairwise disjoint: shared state is shared credentials.
    rejected: set[str] = set()
    items = sorted(profiles.items())
    for i, (pid_a, prof_a) in enumerate(items):
        dir_a = Path(prof_a.config_dir)
        for pid_b, prof_b in items[i + 1:]:
            dir_b = Path(prof_b.config_dir)
            if dir_a == dir_b or dir_a in dir_b.parents or dir_b in dir_a.parents:
                rejected.update({pid_a, pid_b})
                errors.append(f"profiles {pid_a} and {pid_b}: config_dir must not overlap")
    for pid in rejected:
        profiles.pop(pid, None)
    for message in errors:
        logger.error("Isolated Claude profile config rejected: %s", message)
    return ClaudeProfilesSnapshot(path=path, profiles=profiles, errors=tuple(errors))


def load_claude_profiles(*, path: Path | None = None) -> ClaudeProfilesSnapshot:
    """Return validated profiles; invalid entries are reported in ``errors`` and skipped.

    Without ``path`` this is the Claude view of the unified account registry
    (``app.provider_accounts``): legacy ``claude_profiles.json`` profiles plus
    ``provider: "claude"`` accounts from ``provider_accounts.json``, with auth homes
    checked for overlap across every provider. An explicit ``path`` parses only that
    legacy file.
    """
    if path is None:
        from app.provider_accounts import load_provider_accounts

        view = load_provider_accounts().claude_view
        if view is not None:
            return view
    target = Path(path) if path is not None else claude_profiles_file()
    key = _cache_key(target)
    with _cache_lock:
        if _cache["key"] == key and _cache["snapshot"] is not None:
            return _cache["snapshot"]  # type: ignore[return-value]
    snapshot = _parse_profiles_file(target)
    with _cache_lock:
        _cache["key"] = key
        _cache["snapshot"] = snapshot
    return snapshot


def reset_claude_profiles_cache_for_tests() -> None:
    with _cache_lock:
        _cache["key"] = None
        _cache["snapshot"] = None
    with _process_latches_lock:
        _process_latches.clear()
    from app.provider_accounts import reset_provider_accounts_cache_for_tests

    reset_provider_accounts_cache_for_tests()


def get_claude_profile(profile_id: str | None) -> ClaudeProfile | None:
    if not isinstance(profile_id, str) or not profile_id:
        return None
    return load_claude_profiles().profiles.get(profile_id)


def require_claude_profile(profile_id: str) -> ClaudeProfile:
    profile = get_claude_profile(profile_id)
    if profile is None:
        raise ClaudeProfileError(f"isolated Claude profile {profile_id!r} is not configured or invalid")
    return profile


def resolve_profile_proxy_url(profile: ClaudeProfile, env: Mapping[str, str] | None = None) -> str:
    """Explicit ``proxy_url`` wins; otherwise the trusted operator variable ``proxy_env``."""
    if profile.proxy_url:
        return validate_proxy_url(profile.proxy_url)
    source = os.environ if env is None else env
    return validate_proxy_url(str(source.get(profile.proxy_env) or ""), label=profile.proxy_env)


def profile_scope_allowed(profile: ClaudeProfile, scope: str | None) -> bool:
    if not profile.allowed_scopes:
        return True
    normalized = normalize_scope(scope)
    return bool(normalized) and normalized in profile.allowed_scopes


# ── disable / ban latch ──────────────────────────────────────────────────────

# Latches set in this process. A ban is recorded here before it is persisted, so a
# failed latch write (disk full, permissions) still keeps the profile closed until
# restart instead of silently re-admitting a banned account.
_process_latches: set[str] = set()
_process_latches_lock = threading.Lock()


def is_claude_profile_disabled(profile_id: str | None) -> bool:
    """True when the profile is unknown/invalid, disabled in config, or latched.

    The personal ``claude`` provider latch is deliberately NOT consulted: personal
    Claude can stay disabled while an isolated profile works, and vice versa.
    """
    if not isinstance(profile_id, str):
        return True
    try:
        key = claude_profile_latch_key(profile_id)
    except ClaudeProfileError:
        return True
    profile = get_claude_profile(profile_id)
    if profile is None or profile.disabled:
        return True
    with _process_latches_lock:
        if key in _process_latches:
            return True
    from app.models import list_claude_profile_latches

    latches, readable = list_claude_profile_latches()
    if not readable:
        return True
    return key in latches


def set_claude_profile_disabled(profile_id: str, disabled: bool) -> list[str]:
    """Persist/clear the profile latch only; never touches any provider latch.

    Disabling latches the profile in-process first, so it stays closed even if the
    persistent write then fails. Clearing persists first and releases the in-process
    latch only after success. Clearing the latch does not enable a profile that its
    config marks ``disabled``.
    """
    from app.models import set_claude_profile_latch

    key = claude_profile_latch_key(profile_id)
    if disabled:
        with _process_latches_lock:
            _process_latches.add(key)
        return set_claude_profile_latch(key, True)
    updated = set_claude_profile_latch(key, False)
    with _process_latches_lock:
        _process_latches.discard(key)
    return updated
