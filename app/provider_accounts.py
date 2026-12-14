"""Unified config-driven isolated provider accounts (fail-closed).

One untracked operator file, ``data/provider_accounts.json`` (path override:
``ORCHESTRA_PROVIDER_ACCOUNTS_FILE``), declares isolated subscription accounts for
several providers plus optional per-project scope pins::

    {
      "accounts": {
        "<account_id>": {"provider": "antigravity" | "claude" | "codex", ...}
      },
      "scope_policies": {
        "/abs/project/path": {"allowed_accounts": ["<id>"], "deny_personal": true,
                              "deny_hub": true, "default_model": "<id>/<underlying>"}
      }
    }

The legacy ``data/claude_profiles.json`` (#V-1448) is read through unchanged: its
profiles become ``provider: "claude"`` accounts, so existing configs keep working.
Tracked code carries no account names, organizations or credentials.

Contract:
- Missing/empty files mean zero accounts, zero pins and zero behavior change.
- Every account is validated strictly and refused on any doubt (unknown keys,
  reserved ids, unsafe env overrides, invalid proxy, unknown models).
- ``auth_home`` resolves (symlinks included) to an absolute directory disjoint from
  every personal location (``~/.claude``, ``~/.codex``, ``~/.gemini``, the personal
  Antigravity auth home and its per-session homes, the relay root, ``$HOME`` and its
  ancestors) and from every other account. Overlapping accounts are both refused.
- Isolated Antigravity accounts never use the shared external ACP mux
  (``use_external_mux`` must stay ``false``) and always require a residential proxy.
- Each non-Claude account has its own disable/ban latch ``account:<id>``; Claude
  accounts keep the #V-1448 ``claude-profile:<id>`` latch. Personal provider latches
  never govern isolated accounts and vice versa.
- A scope policy that fails validation becomes a lock-down pin (nothing admitted);
  a corrupt operator file keeps the last known good pins instead of dropping them.

Only the standard library and ``app.claude_profiles`` are imported at module level:
``app.models`` imports this module while registering account models.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import stat
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from app.claude_profiles import (
    COUNTRY_RE,
    DEFAULT_PROXY_ENV,
    MODEL_SUFFIX_RE,
    PROFILE_ID_RE,
    PROXY_ENV_NAME_RE,
    _PROFILE_KEYS as _CLAUDE_PROFILE_KEYS,
    ClaudeProfile,
    ClaudeProfileError,
    ClaudeProfilesSnapshot,
    _parse_profiles_file,
    _require_bool,
    _require_str,
    _validate_env_overrides,
    claude_profiles_file,
    normalize_scope,
    parse_claude_profile,
    validate_profile_id,
    validate_proxy_url,
)

logger = logging.getLogger("orchestra.provider_accounts")

REPO_ROOT = Path(__file__).resolve().parents[1]
ACCOUNTS_FILE_ENV = "ORCHESTRA_PROVIDER_ACCOUNTS_FILE"
ACCOUNTS_FILE_NAME = "provider_accounts.json"
ACCOUNT_PROVIDERS: tuple[str, ...] = ("antigravity", "claude", "codex")
RUNTIME_SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"antigravity", "claude", "codex"})
ACCOUNT_LATCH_PREFIX = "account:"
ACCOUNT_LATCH_DIR_NAME = "account-latches"
DEFAULT_ANTIGRAVITY_ACCOUNT_MODEL = "gemini-4-neon-medium"
DEFAULT_CODEX_ACCOUNT_MODEL = "gpt-6.3-astra"
CODEX_OAUTH_ARGS = ("-c", 'cli_auth_credentials_store="file"', "-c", 'forced_login_method="chatgpt"')
SCOPE_LKG_KV_KEY = "provider_accounts:scope_policies_lkg"

ANTIGRAVITY_UNDERLYING_RE = re.compile(r"^(?:gemini|claude|gpt-oss)-[a-z0-9][a-z0-9.-]{0,63}$")
CODEX_UNDERLYING_RE = re.compile(r"^gpt-[a-z0-9][a-z0-9.-]{0,63}$")
_BADGE_RE = re.compile(r"^[A-Za-z0-9 ._+-]{1,16}$")

_COMMON_KEYS: frozenset[str] = frozenset({
    "provider", "display_name", "badge", "auth_home", "proxy_url", "proxy_env",
    "require_residential_proxy", "expected_country", "allow_dashboard", "allow_agents",
    "allowed_scopes", "default_model", "models", "env_overrides", "disabled",
})
_ANTIGRAVITY_KEYS: frozenset[str] = _COMMON_KEYS | {"use_external_mux"}
_CODEX_KEYS: frozenset[str] = _COMMON_KEYS | {"expected_workspace_id", "expected_plan_type"}
# Claude accounts keep the #V-1448 schema; `auth_home` is accepted as `config_dir`.
_CLAUDE_EXTRA_KEYS: frozenset[str] = frozenset({"provider", "badge", "auth_home", "config_dir"})
_MODEL_KEYS: frozenset[str] = frozenset({"underlying", "suffix", "name"})
_POLICY_KEYS: frozenset[str] = frozenset({"allowed_accounts", "deny_personal", "deny_hub", "default_model"})


class ProviderAccountError(ClaudeProfileError):
    """An account declaration or its runtime use violates the isolation contract."""


class CodexAuthError(ProviderAccountError):
    """Sanitized OAuth verification failure safe for an operator report."""


@dataclass(frozen=True)
class AccountModel:
    underlying: str
    suffix: str
    name: str


@dataclass(frozen=True)
class ProviderAccount:
    account_id: str
    provider: str
    display_name: str
    auth_home: str
    badge: str = ""
    proxy_url: str = ""
    proxy_env: str = DEFAULT_PROXY_ENV
    require_residential_proxy: bool = True
    expected_country: str = ""
    use_external_mux: bool = False
    allow_dashboard: bool = True
    allow_agents: bool = True
    allowed_scopes: tuple[str, ...] = ()
    default_model: str = ""
    models: tuple[AccountModel, ...] = ()
    env_overrides: dict[str, str] = field(default_factory=dict)
    disabled: bool = False
    source: str = "provider_accounts"
    claude_profile: ClaudeProfile | None = None
    expected_workspace_id: str = ""
    expected_plan_type: str = ""

    @property
    def profile_id(self) -> str:
        """Alias so ClaudeProfile-shaped helpers (proxy resolution) accept accounts."""
        return self.account_id

    @property
    def latch_key(self) -> str:
        return account_latch_key(self.account_id)

    @property
    def runtime_supported(self) -> bool:
        return self.provider in RUNTIME_SUPPORTED_PROVIDERS

    def model_for_underlying(self, underlying: str) -> AccountModel | None:
        return next((m for m in self.models if m.underlying == underlying), None)


@dataclass(frozen=True)
class ScopePolicy:
    scope: str
    allowed_accounts: tuple[str, ...] = ()
    deny_personal: bool = False
    deny_hub: bool = False
    default_model: str = ""
    # A policy that failed validation (or was restored from a corrupt file) admits
    # nothing until an operator fixes it: a broken pin must never become no pin.
    locked: bool = False
    from_last_known_good: bool = False


@dataclass(frozen=True)
class ProviderAccountsSnapshot:
    path: Path
    legacy_path: Path
    accounts: dict[str, ProviderAccount]
    scope_policies: dict[str, ScopePolicy]
    errors: tuple[str, ...] = ()
    claude_view: ClaudeProfilesSnapshot | None = None
    file_broken: bool = False


# ── identifiers, paths & latch keys ──────────────────────────────────────────


def validate_account_id(account_id: object) -> str:
    try:
        return validate_profile_id(account_id)
    except ClaudeProfileError as exc:
        raise ProviderAccountError(str(exc).replace("profile id", "account id")) from None


def account_latch_key(account_id: str) -> str:
    return f"{ACCOUNT_LATCH_PREFIX}{validate_account_id(account_id)}"


def provider_accounts_file() -> Path:
    override = os.environ.get(ACCOUNTS_FILE_ENV, "").strip()
    if override:
        return Path(override)
    from app import db

    return Path(db.DB_PATH).parent / ACCOUNTS_FILE_NAME


def account_latch_dir() -> Path:
    from app.models import _disabled_providers_file

    return _disabled_providers_file().parent / ACCOUNT_LATCH_DIR_NAME


def account_latch_file(account_id: str) -> Path:
    """Per-account spawner latch for ``ORCHESTRA_DISABLED_PROVIDERS_FILE``."""
    return account_latch_dir() / f"{validate_account_id(account_id)}.json"


def _real(path: str | Path) -> Path:
    return Path(os.path.realpath(os.path.expanduser(str(path))))


def personal_antigravity_auth_homes() -> tuple[Path, ...]:
    """Personal Antigravity OAuth home(s) and the per-session home root, never shared."""
    roots: list[Path] = [
        _real(REPO_ROOT / "data/antigravity-auth-home"),
        _real(REPO_ROOT / "data/antigravity-homes"),
    ]
    env_home = os.environ.get("ANTIGRAVITY_AUTH_HOME", "").strip()
    if env_home:
        roots.append(_real(env_home))
    backend = sys.modules.get("app.backend_antigravity")
    for attr in ("ANTIGRAVITY_AUTH_HOME", "ANTIGRAVITY_HOME_ROOT"):
        value = getattr(backend, attr, None) if backend is not None else None
        if value:
            roots.append(_real(value))
    return tuple(dict.fromkeys(roots))


def personal_roots() -> tuple[Path, ...]:
    """Every personal/shared credential location an isolated account must avoid."""
    home = _real(Path.home())
    roots: list[Path] = [home / ".claude", home / ".codex", home / ".gemini", home / ".antigravity"]
    roots.append(home / ".orchestra" / "codex-home")
    for env_name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "GEMINI_HOME"):
        value = os.environ.get(env_name, "").strip()
        if value and (env_name == "CODEX_HOME" or os.path.isabs(os.path.expanduser(value))):
            roots.append(_real(value))
    roots.extend(personal_antigravity_auth_homes())
    try:
        from app.hub_relay import relay_root

        roots.append(_real(relay_root()))
    except Exception:  # pragma: no cover - optional relay metadata
        pass
    return tuple(dict.fromkeys(_real(r) for r in roots))


def resolve_isolated_auth_home(raw: object, *, label: str = "auth_home") -> Path:
    """Resolve ``auth_home`` and refuse any personal/shared location (symlinks resolved)."""
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise ProviderAccountError(f"{label} must be a non-empty path")
    expanded = os.path.expanduser(raw.strip())
    if not os.path.isabs(expanded):
        raise ProviderAccountError(f"{label} must be an absolute path")
    path = Path(expanded)
    try:
        if any(part.is_symlink() for part in (path, *path.parents)):
            raise ProviderAccountError(f"{label} must not use a symlink")
        resolved = _real(expanded)
    except OSError:
        raise ProviderAccountError(f"{label} cannot be resolved") from None
    home = _real(Path.home())
    if resolved == home or resolved in home.parents or resolved == Path(resolved.anchor):
        raise ProviderAccountError(f"{label} must not be $HOME, an ancestor of it, or /")
    for personal in personal_roots():
        if resolved == personal or personal in resolved.parents:
            raise ProviderAccountError(
                f"{label} must not be a personal/shared provider directory or inside one"
            )
        if resolved in personal.parents:
            raise ProviderAccountError(f"{label} must not contain a personal/shared provider directory")
    return resolved


def _assert_private_tree(root: Path, rel_paths: tuple[str, ...]) -> None:
    """Create/verify 0700 real directories that stay inside ``root`` (no symlink escape)."""
    for rel in rel_paths:
        path = root / rel
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            path.mkdir(mode=0o700, exist_ok=True)
            st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ProviderAccountError(f"auth_home/{rel} must be a real directory, not a symlink")
        if st.st_uid != os.getuid():
            raise ProviderAccountError(f"auth_home/{rel} must be owned by the Orchestra service user")
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.chmod(path, 0o700)
        if _real(path) != root / rel:
            raise ProviderAccountError(f"auth_home/{rel} escapes the account directory")


ANTIGRAVITY_HOME_TREE: tuple[str, ...] = (
    ".gemini", ".gemini/antigravity-acp", ".gemini/antigravity-cli", ".gemini/config",
    ".config", ".cache", ".local", ".local/share", ".local/state",
)


def ensure_account_auth_home(account: ProviderAccount) -> Path:
    """Create/verify the account home (0700, owned, not a symlink) and re-resolve it.

    Antigravity homes additionally get their fixed private sub-tree, each component a
    real directory inside the home: a ``.gemini`` link into a personal home is refused.
    """
    path = resolve_isolated_auth_home(account.auth_home)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ProviderAccountError("auth_home must be a real directory")
    if st.st_uid != os.getuid():
        raise ProviderAccountError("auth_home must be owned by the Orchestra service user")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(path, 0o700)
    # Re-resolve after creation: a symlink swapped in meanwhile must not slip through.
    if resolve_isolated_auth_home(str(path)) != path:
        raise ProviderAccountError("auth_home changed while being prepared")
    if account.provider == "codex":
        for name in ("config.toml", "sessions", "hooks.json", "skills", "models_cache.json",
                     ".config", ".cache", ".local", "thread-writer-locks"):
            if (path / name).is_symlink():
                raise ProviderAccountError(f"auth_home/{name} must not be a symlink")
        _check_codex_auth_file(path)
    if account.provider == "antigravity":
        _assert_private_tree(path, ANTIGRAVITY_HOME_TREE)
        token = path / ".gemini/antigravity-acp/antigravity-oauth-token"
        try:
            tst = os.lstat(token)
        except FileNotFoundError:
            tst = None
        if tst is not None:
            if stat.S_ISLNK(tst.st_mode):
                raise ProviderAccountError("account OAuth token must not be a symlink")
            if stat.S_IMODE(tst.st_mode) & 0o077:
                os.chmod(token, 0o600)
    return path


def _check_codex_auth_file(home: Path) -> bool:
    try:
        info = (home / "auth.json").lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise CodexAuthError("auth.json must be a private regular file, not a link")
    return True


def _codex_token_claims(token: str) -> dict:
    """Read identity hints only. The CLI authenticates the token with the provider."""
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    encoded = token.split(".")[1]
    try:
        payload = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    except (ValueError, RecursionError):
        raise CodexAuthError("invalid Codex identity token") from None
    if not isinstance(payload, dict):
        raise CodexAuthError("invalid Codex identity token")
    # The provider uses an HTTPS URI ending in /auth as its private claim namespace.
    claims = [v for k, v in payload.items() if re.fullmatch(r"https://[^/]+/auth", k)]
    if not claims:
        return {}
    if len(claims) != 1 or not isinstance(claims[0], dict):
        raise CodexAuthError("ambiguous Codex identity claims")
    return claims[0]


def verify_codex_account_auth(account: ProviderAccount) -> None:
    """Verify local OAuth identity without exposing credentials or identity values."""
    if account.provider != "codex":
        raise CodexAuthError("expected a Codex account")
    home = ensure_account_auth_home(account)
    try:
        fd = os.open(home / "auth.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise CodexAuthError("unsafe auth.json")
            if stat.S_IMODE(info.st_mode) != 0o600:
                os.fchmod(fd, 0o600)
            auth = json.load(stream)
    except (OSError, ValueError, RecursionError):
        raise CodexAuthError("missing or invalid Codex auth.json") from None
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    if (not isinstance(tokens, dict) or not tokens
            or any(value for key, value in auth.items() if key.endswith("_API_KEY"))
            or auth.get("auth_mode") not in (None, "chatgpt")):
        raise CodexAuthError("Codex OAuth credentials required")
    if not (account.expected_workspace_id or account.expected_plan_type):
        return
    claims = [_codex_token_claims(tokens.get(k, "")) for k in ("id_token", "access_token")]
    for expected, label, values in (
        (account.expected_workspace_id, "workspace", [
            tokens.get("account_id"), *(c.get("chatgpt_account_id") for c in claims),
        ]),
        (account.expected_plan_type, "plan", [c.get("chatgpt_plan_type") for c in claims]),
    ):
        present = [v for v in values if v is not None]
        if expected and (not present or any(v != expected for v in present)):
            raise CodexAuthError(f"Codex {label} mismatch or missing identity")


def account_logged_in(account: ProviderAccount) -> bool:
    """Presence-only credential check; never reads, copies or refreshes a token."""
    try:
        home = resolve_isolated_auth_home(account.auth_home)
    except ProviderAccountError:
        return False
    relative = {
        "antigravity": ".gemini/antigravity-acp/antigravity-oauth-token",
        "claude": ".credentials.json",
        "codex": "auth.json",
    }.get(account.provider)
    return bool(relative) and not (home / relative).is_symlink() and (home / relative).is_file()


# ── validation ───────────────────────────────────────────────────────────────


def _derive_antigravity_suffix(underlying: str) -> str:
    text = underlying.removeprefix("gemini-")
    text = re.sub(r"^\d+(?:\.\d+)?-", "", text)
    return text.replace(".", "-")[:32].strip("-") or "default"


def _derive_codex_suffix(underlying: str) -> str:
    text = re.sub(r"^gpt-\d+(?:\.\d+)?-?", "", underlying)
    return text.replace(".", "-")[:32].strip("-") or "default"


def _validate_account_models(
    raw: object, default_model: str | None, *, underlying_re: re.Pattern, fallback: str, derive,
) -> tuple[tuple[AccountModel, ...], str]:
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ProviderAccountError("models must be a list")
    models: list[AccountModel] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise ProviderAccountError(f"models[{index}] must be an object")
        unknown = set(item) - _MODEL_KEYS
        if unknown:
            raise ProviderAccountError(f"models[{index}] has unknown keys: {sorted(unknown)}")
        underlying = item.get("underlying")
        if not isinstance(underlying, str) or not underlying_re.fullmatch(underlying):
            raise ProviderAccountError(f"models[{index}].underlying is not a valid model id for this provider")
        suffix = item.get("suffix", derive(underlying))
        if not isinstance(suffix, str) or not MODEL_SUFFIX_RE.fullmatch(suffix):
            raise ProviderAccountError(f"models[{index}].suffix must match ^[a-z0-9][a-z0-9-]{{0,31}}$")
        name = _require_str(item, "name", underlying, max_len=96) or underlying
        models.append(AccountModel(underlying=underlying, suffix=suffix, name=name))
    if not models:
        underlying = default_model or fallback
        if not underlying_re.fullmatch(underlying):
            raise ProviderAccountError("default_model is not a valid model id for this provider")
        models.append(AccountModel(underlying=underlying, suffix=derive(underlying), name=underlying))
    if len({m.underlying for m in models}) != len(models):
        raise ProviderAccountError("models[].underlying must be unique within an account")
    if len({m.suffix for m in models}) != len(models):
        raise ProviderAccountError("models[].suffix must be unique within an account")
    resolved_default = default_model or models[0].underlying
    if resolved_default not in {m.underlying for m in models}:
        raise ProviderAccountError("default_model must be one of models[].underlying")
    return tuple(models), resolved_default


def _common_fields(raw: Mapping) -> dict:
    display_name = _require_str(raw, "display_name", max_len=64)
    if not display_name:
        raise ProviderAccountError("display_name is required")
    badge = _require_str(raw, "badge", max_len=16)
    if badge and not _BADGE_RE.fullmatch(badge):
        raise ProviderAccountError("badge must be 1-16 plain characters")
    proxy_url = validate_proxy_url(_require_str(raw, "proxy_url", max_len=512))
    proxy_env = _require_str(raw, "proxy_env", DEFAULT_PROXY_ENV, max_len=64) or DEFAULT_PROXY_ENV
    if not PROXY_ENV_NAME_RE.fullmatch(proxy_env):
        raise ProviderAccountError("proxy_env must name an *_PROXY_URL variable")
    expected_country = _require_str(raw, "expected_country", max_len=2).upper()
    if expected_country and not COUNTRY_RE.fullmatch(expected_country):
        raise ProviderAccountError("expected_country must be an ISO-3166 alpha-2 code")
    scopes_raw = raw.get("allowed_scopes", [])
    if not isinstance(scopes_raw, list) or not all(isinstance(s, str) and s.strip() for s in scopes_raw):
        raise ProviderAccountError("allowed_scopes must be a list of non-empty strings")
    return {
        "display_name": display_name,
        "badge": badge,
        "proxy_url": proxy_url,
        "proxy_env": proxy_env,
        "expected_country": expected_country,
        "allow_dashboard": _require_bool(raw, "allow_dashboard", True),
        "allow_agents": _require_bool(raw, "allow_agents", True),
        "allowed_scopes": tuple(dict.fromkeys(normalize_scope(s) for s in scopes_raw)),
        "env_overrides": _validate_env_overrides(raw.get("env_overrides")),
        "disabled": _require_bool(raw, "disabled", False),
    }


def _parse_antigravity_account(account_id: str, raw: Mapping) -> ProviderAccount:
    unknown = set(raw) - _ANTIGRAVITY_KEYS
    if unknown:
        raise ProviderAccountError(f"unknown keys: {sorted(unknown)}")
    common = _common_fields(raw)
    auth_home = str(resolve_isolated_auth_home(raw.get("auth_home")))
    if not _require_bool(raw, "require_residential_proxy", True):
        raise ProviderAccountError(
            "require_residential_proxy must stay true for isolated Antigravity accounts"
        )
    if _require_bool(raw, "use_external_mux", False):
        # The shared agy-acp-mux serves only the personal home; a dedicated per-account
        # mux does not exist yet. Refuse rather than ever touch the personal mux socket.
        raise ProviderAccountError(
            "use_external_mux must be false: isolated Antigravity accounts run in-process only"
        )
    default_raw = raw.get("default_model")
    if default_raw is not None and (
        not isinstance(default_raw, str) or not ANTIGRAVITY_UNDERLYING_RE.fullmatch(default_raw)
    ):
        raise ProviderAccountError("default_model must be an Antigravity model id")
    models, default_model = _validate_account_models(
        raw.get("models"), default_raw, underlying_re=ANTIGRAVITY_UNDERLYING_RE,
        fallback=DEFAULT_ANTIGRAVITY_ACCOUNT_MODEL, derive=_derive_antigravity_suffix,
    )
    return ProviderAccount(
        account_id=account_id, provider="antigravity", auth_home=auth_home,
        require_residential_proxy=True, use_external_mux=False,
        default_model=default_model, models=models, **common,
    )


def _parse_codex_account(account_id: str, raw: Mapping) -> ProviderAccount:
    unknown = set(raw) - _CODEX_KEYS
    if unknown:
        raise ProviderAccountError(f"unknown keys: {sorted(unknown)}")
    common = _common_fields(raw)
    auth_home = str(resolve_isolated_auth_home(raw.get("auth_home")))
    for key in ("expected_workspace_id", "expected_plan_type"):
        if key in raw:
            value = _require_str(raw, key, max_len=128)
            if not value:
                raise ProviderAccountError(f"{key} must not be empty")
            common[key] = value
    if not _require_bool(raw, "require_residential_proxy", True):
        raise ProviderAccountError("require_residential_proxy must stay true for isolated Codex accounts")
    default_raw = raw.get("default_model")
    if default_raw is not None and (
        not isinstance(default_raw, str) or not CODEX_UNDERLYING_RE.fullmatch(default_raw)
    ):
        raise ProviderAccountError("default_model must be a Codex model id")
    models, default_model = _validate_account_models(
        raw.get("models"), default_raw, underlying_re=CODEX_UNDERLYING_RE,
        fallback=DEFAULT_CODEX_ACCOUNT_MODEL, derive=_derive_codex_suffix,
    )
    return ProviderAccount(
        account_id=account_id, provider="codex", auth_home=auth_home,
        require_residential_proxy=True, default_model=default_model, models=models, **common,
    )


def account_from_claude_profile(profile: ClaudeProfile, *, badge: str = "", source: str) -> ProviderAccount:
    return ProviderAccount(
        account_id=profile.profile_id,
        provider="claude",
        display_name=profile.display_name,
        auth_home=profile.config_dir,
        badge=badge,
        proxy_url=profile.proxy_url,
        proxy_env=profile.proxy_env,
        require_residential_proxy=profile.require_residential_proxy,
        expected_country=profile.expected_country,
        allow_dashboard=profile.allow_dashboard,
        allow_agents=profile.allow_agents,
        allowed_scopes=profile.allowed_scopes,
        default_model=profile.default_model,
        models=tuple(AccountModel(m.underlying, m.suffix, m.name) for m in profile.models),
        env_overrides=dict(profile.env_overrides),
        disabled=profile.disabled,
        source=source,
        claude_profile=profile,
    )


def _parse_claude_account(account_id: str, raw: Mapping) -> ProviderAccount:
    unknown = set(raw) - ((_CLAUDE_PROFILE_KEYS - {"config_dir"}) | _CLAUDE_EXTRA_KEYS)
    if unknown:
        raise ProviderAccountError(f"unknown keys: {sorted(unknown)}")
    if "auth_home" in raw and "config_dir" in raw:
        raise ProviderAccountError("declare only one of auth_home / config_dir")
    badge = _require_str(raw, "badge", max_len=16)
    if badge and not _BADGE_RE.fullmatch(badge):
        raise ProviderAccountError("badge must be 1-16 plain characters")
    mapped = {k: v for k, v in raw.items() if k not in _CLAUDE_EXTRA_KEYS}
    mapped["config_dir"] = raw.get("auth_home", raw.get("config_dir"))
    # Cross-provider personal roots (~/.codex, ~/.gemini, personal Antigravity home)
    # are refused here too, on top of the #V-1448 Claude checks.
    resolve_isolated_auth_home(mapped["config_dir"], label="auth_home")
    profile = parse_claude_profile(account_id, mapped)
    return account_from_claude_profile(profile, badge=badge, source="provider_accounts")


def parse_provider_account(account_id: object, raw: object) -> ProviderAccount:
    """Validate one ``accounts.<id>`` entry; raises ``ProviderAccountError``/``ClaudeProfileError``."""
    aid = validate_account_id(account_id)
    if not isinstance(raw, Mapping):
        raise ProviderAccountError("account must be an object")
    provider = raw.get("provider")
    if provider not in ACCOUNT_PROVIDERS:
        raise ProviderAccountError(f"provider must be one of {list(ACCOUNT_PROVIDERS)}")
    if provider == "antigravity":
        return _parse_antigravity_account(aid, raw)
    if provider == "codex":
        return _parse_codex_account(aid, raw)
    return _parse_claude_account(aid, raw)


def _lockdown_policy(scope: str) -> ScopePolicy:
    return ScopePolicy(scope=scope, deny_personal=True, deny_hub=True, locked=True)


def parse_scope_policy(scope: str, raw: object) -> ScopePolicy:
    if not isinstance(raw, Mapping):
        raise ProviderAccountError("scope policy must be an object")
    unknown = set(raw) - _POLICY_KEYS
    if unknown:
        raise ProviderAccountError(f"unknown keys: {sorted(unknown)}")
    allowed_raw = raw.get("allowed_accounts", [])
    if not isinstance(allowed_raw, list):
        raise ProviderAccountError("allowed_accounts must be a list of account ids")
    allowed = tuple(dict.fromkeys(validate_account_id(a) for a in allowed_raw))
    default_model = _require_str(raw, "default_model", max_len=128)
    if default_model:
        prefix, sep, _rest = default_model.partition("/")
        if sep:
            owner = prefix if PROFILE_ID_RE.fullmatch(prefix) else ""
        else:
            owner = next((a for a in allowed if default_model == a or default_model.startswith(a + "-")), "")
        if (sep and not owner) or (allowed and owner not in allowed):
            raise ProviderAccountError("default_model must be a model or alias of an allowed account")
    return ScopePolicy(
        scope=scope,
        allowed_accounts=allowed,
        deny_personal=_require_bool(raw, "deny_personal", False),
        deny_hub=_require_bool(raw, "deny_hub", False),
        default_model=default_model,
    )


def _normalize_policy_scope(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ProviderAccountError("scope key must be a non-empty absolute path")
    value = normalize_scope(os.path.expanduser(raw.strip()))
    if not os.path.isabs(value) or value == "/":
        raise ProviderAccountError("scope key must be an absolute project path other than /")
    return value


# ── loading (mtime-cached) ───────────────────────────────────────────────────

_cache_lock = threading.Lock()
_cache: dict[str, object] = {"key": None, "snapshot": None}
_lkg_policies: dict[str, ScopePolicy] = {}


def _file_key(path: Path) -> tuple:
    try:
        st = path.stat()
        return (str(path), st.st_ino, st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return (str(path), "missing")
    except OSError as exc:
        return (str(path), "error", type(exc).__name__)


def _cache_key(path: Path, legacy: Path) -> tuple:
    backend = sys.modules.get("app.backend_antigravity")
    return (
        _file_key(path), _file_key(legacy), str(Path.home()),
        *(os.environ.get(name, "") for name in (
            "CLAUDE_CONFIG_DIR", "CODEX_HOME", "GEMINI_HOME", "T3_VPS_ROOT", "ANTIGRAVITY_AUTH_HOME",
        )),
        str(getattr(backend, "ANTIGRAVITY_AUTH_HOME", "")),
    )


def _remember_lkg_policies(
    policies: dict[str, ScopePolicy],
    *,
    file_present: bool = True,
) -> None:
    payload = {
        scope: {
            "allowed_accounts": list(p.allowed_accounts), "deny_personal": p.deny_personal,
            "deny_hub": p.deny_hub, "default_model": p.default_model, "locked": p.locked,
        }
        for scope, p in sorted(policies.items())
    }
    with _cache_lock:
        had_lkg = bool(_lkg_policies)
        _lkg_policies.clear()
        _lkg_policies.update(policies)
    if not file_present and not payload and not had_lkg:
        return
    try:
        from app import db

        encoded = json.dumps(payload, sort_keys=True)
        stored = db.kv_get(SCOPE_LKG_KV_KEY, "")
        if stored != encoded and (payload or stored):
            db.kv_set(SCOPE_LKG_KV_KEY, encoded)
    except Exception:  # optional durability; never break model registry import
        pass


def _restore_lkg_policies() -> dict[str, ScopePolicy]:
    with _cache_lock:
        if _lkg_policies:
            return {s: replace(p, from_last_known_good=True) for s, p in _lkg_policies.items()}
    try:
        from app import db

        stored = json.loads(db.kv_get(SCOPE_LKG_KV_KEY, "") or "{}")
    except Exception:
        stored = {}
    restored: dict[str, ScopePolicy] = {}
    if isinstance(stored, Mapping):
        for scope, raw in stored.items():
            try:
                key = _normalize_policy_scope(scope)
                locked = bool(raw.get("locked")) if isinstance(raw, Mapping) else True
                policy = _lockdown_policy(key) if locked else parse_scope_policy(
                    key, {k: v for k, v in raw.items() if k in _POLICY_KEYS},
                )
            except (ProviderAccountError, ClaudeProfileError, AttributeError):
                continue
            restored[key] = replace(policy, from_last_known_good=True)
    return restored


def _read_unified(path: Path) -> tuple[dict | None, str | None]:
    """Return (data, broken_reason). Missing/empty file = ({}, None)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        return None, f"cannot read accounts file: {type(exc).__name__}"
    if not text.strip():
        return {}, None
    try:
        data = json.loads(text)
    except ValueError:
        return None, "accounts file is not valid JSON"
    if not isinstance(data, Mapping):
        return None, "accounts file must be an object"
    return dict(data), None


def _overlap(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def _parse_all(path: Path, legacy_path: Path) -> ProviderAccountsSnapshot:
    errors: list[tuple[frozenset[str], str]] = []
    accounts: dict[str, ProviderAccount] = {}

    legacy = _parse_profiles_file(legacy_path)
    for message in legacy.errors:
        errors.append((frozenset({"claude"}), message))
    for pid, profile in legacy.profiles.items():
        try:
            # Legacy profiles must also stay clear of the other providers' personal homes.
            resolve_isolated_auth_home(profile.config_dir, label="config_dir")
        except ProviderAccountError as exc:
            errors.append((frozenset({"claude"}), f"profile {pid}: {exc}"))
            continue
        accounts[pid] = account_from_claude_profile(profile, source="claude_profiles")

    data, broken = _read_unified(path)
    file_broken = broken is not None
    if broken:
        errors.append((frozenset(ACCOUNT_PROVIDERS), broken))
        data = {}
    raw_accounts = data.get("accounts", {}) if data is not None else {}
    if raw_accounts is None:
        raw_accounts = {}
    if not isinstance(raw_accounts, Mapping):
        errors.append((frozenset(ACCOUNT_PROVIDERS), "'accounts' must be an object"))
        raw_accounts = {}
        file_broken = True

    rejected: set[str] = set()
    providers_of: dict[str, str] = {aid: "claude" for aid in accounts}
    for account_id, raw in raw_accounts.items():
        label = account_id if isinstance(account_id, str) and PROFILE_ID_RE.fullmatch(account_id) else "<invalid id>"
        provider = raw.get("provider") if isinstance(raw, Mapping) else None
        tag = frozenset({provider}) if provider in ACCOUNT_PROVIDERS else frozenset(ACCOUNT_PROVIDERS)
        try:
            parsed = parse_provider_account(account_id, raw)
        except ClaudeProfileError as exc:
            errors.append((tag, f"account {label}: {exc}"))
            if label != "<invalid id>" and label in accounts:
                rejected.add(label)  # same id also declared in the legacy file
            continue
        if parsed.account_id in accounts:
            rejected.add(parsed.account_id)
            errors.append((
                frozenset({parsed.provider, providers_of.get(parsed.account_id, "claude")}),
                f"account {parsed.account_id}: id is declared in both provider_accounts.json "
                "and claude_profiles.json",
            ))
            continue
        accounts[parsed.account_id] = parsed
        providers_of[parsed.account_id] = parsed.provider

    # Auth homes must be pairwise disjoint across every provider: shared state is
    # shared credentials (legacy Claude profiles included).
    items = sorted((aid, acct) for aid, acct in accounts.items() if aid not in rejected)
    for i, (aid_a, acct_a) in enumerate(items):
        home_a = Path(acct_a.auth_home)
        for aid_b, acct_b in items[i + 1:]:
            if _overlap(home_a, Path(acct_b.auth_home)):
                if acct_a.source == acct_b.source == "claude_profiles":
                    continue  # already rejected by the legacy loader itself
                rejected.update({aid_a, aid_b})
                errors.append((
                    frozenset({acct_a.provider, acct_b.provider}),
                    f"accounts {aid_a} and {aid_b}: auth_home must not overlap",
                ))
    for aid in rejected:
        accounts.pop(aid, None)

    policies: dict[str, ScopePolicy] = {}
    raw_policies = data.get("scope_policies", {}) if data is not None else {}
    if raw_policies is None:
        raw_policies = {}
    if not isinstance(raw_policies, Mapping):
        errors.append((frozenset(ACCOUNT_PROVIDERS), "'scope_policies' must be an object"))
        file_broken = True
        raw_policies = {}
    for scope_raw, raw in raw_policies.items():
        try:
            scope = _normalize_policy_scope(scope_raw)
        except ProviderAccountError as exc:
            errors.append((frozenset(ACCOUNT_PROVIDERS), f"scope policy: {exc}"))
            continue
        try:
            policies[scope] = parse_scope_policy(scope, raw)
        except ClaudeProfileError as exc:
            errors.append((frozenset(ACCOUNT_PROVIDERS), f"scope policy {scope}: {exc} (scope locked down)"))
            policies[scope] = _lockdown_policy(scope)

    if file_broken:
        policies = _restore_lkg_policies()
        if policies:
            errors.append((frozenset(ACCOUNT_PROVIDERS),
                           f"kept {len(policies)} last-known-good scope pin(s) while the accounts file is broken"))
    else:
        _remember_lkg_policies(policies, file_present=bool(data) or path.exists())

    for _tags, message in errors:
        logger.error("Isolated provider account config rejected: %s", message)
    claude_profiles = {
        aid: acct.claude_profile for aid, acct in accounts.items()
        if acct.provider == "claude" and acct.claude_profile is not None
    }
    claude_view = ClaudeProfilesSnapshot(
        path=legacy_path,
        profiles=claude_profiles,
        errors=tuple(msg for tags, msg in errors if "claude" in tags),
    )
    return ProviderAccountsSnapshot(
        path=path,
        legacy_path=legacy_path,
        accounts=accounts,
        scope_policies=policies,
        errors=tuple(msg for _tags, msg in errors),
        claude_view=claude_view,
        file_broken=file_broken,
    )


def load_provider_accounts() -> ProviderAccountsSnapshot:
    """Validated accounts (all providers) and scope pins; invalid entries are skipped."""
    path = provider_accounts_file()
    legacy = claude_profiles_file()
    key = _cache_key(path, legacy)
    with _cache_lock:
        if _cache["key"] == key and _cache["snapshot"] is not None:
            return _cache["snapshot"]  # type: ignore[return-value]
    snapshot = _parse_all(path, legacy)
    with _cache_lock:
        _cache["key"] = key
        _cache["snapshot"] = snapshot
    return snapshot


def reset_provider_accounts_cache_for_tests() -> None:
    with _cache_lock:
        _cache["key"] = None
        _cache["snapshot"] = None
        _lkg_policies.clear()
    with _process_latches_lock:
        _process_latches.clear()


def get_provider_account(account_id: str | None) -> ProviderAccount | None:
    if not isinstance(account_id, str) or not account_id:
        return None
    return load_provider_accounts().accounts.get(account_id)


def require_provider_account(account_id: str, *, provider: str | None = None) -> ProviderAccount:
    account = get_provider_account(account_id)
    if account is None:
        raise ProviderAccountError(f"isolated provider account {account_id!r} is not configured or invalid")
    if provider is not None and account.provider != provider:
        raise ProviderAccountError(
            f"isolated provider account {account_id!r} is a {account.provider} account, not {provider}"
        )
    return account


def resolve_account_proxy_url(account: ProviderAccount, env: Mapping[str, str] | None = None) -> str:
    """Explicit ``proxy_url`` wins; otherwise the trusted operator variable ``proxy_env``."""
    if account.proxy_url:
        return validate_proxy_url(account.proxy_url)
    source = os.environ if env is None else env
    return validate_proxy_url(str(source.get(account.proxy_env) or ""), label=account.proxy_env)


def account_scope_allowed(account: ProviderAccount, scope: str | None) -> bool:
    if not account.allowed_scopes:
        return True
    normalized = normalize_scope(scope)
    return bool(normalized) and normalized in account.allowed_scopes


# ── scope pinning ────────────────────────────────────────────────────────────


def scope_policy_for(scope: str | None) -> ScopePolicy | None:
    """The most specific policy whose scope equals or contains ``scope``."""
    normalized = normalize_scope(scope)
    if not normalized:
        return None
    best: ScopePolicy | None = None
    for key, policy in load_provider_accounts().scope_policies.items():
        if normalized == key or normalized.startswith(key + "/"):
            if best is None or len(key) > len(best.scope):
                best = policy
    return best


def scope_policy_violation(*, account_id: str | None, is_hub: bool, scope: str | None) -> str | None:
    """Return a refusal reason when ``scope`` pins forbid this route, else None."""
    policy = scope_policy_for(scope)
    if policy is None:
        return None
    if policy.locked:
        return (f"scope {policy.scope!r} is pinned by an invalid provider-account policy; "
                "nothing is admitted until the operator fixes data/provider_accounts.json")
    if account_id:
        if policy.allowed_accounts and account_id not in policy.allowed_accounts:
            return f"scope {policy.scope!r} is pinned to accounts {list(policy.allowed_accounts)}"
        return None
    if is_hub:
        if policy.deny_hub:
            return f"scope {policy.scope!r} is pinned and denies Relay Hub models"
        return None
    if policy.deny_personal:
        return f"scope {policy.scope!r} is pinned and denies personal (non-account) models"
    return None


def sanitized_scope_policies() -> dict[str, dict]:
    return {
        scope: {
            "allowed_accounts": list(p.allowed_accounts),
            "deny_personal": p.deny_personal,
            "deny_hub": p.deny_hub,
            "default_model": p.default_model,
            "locked": p.locked,
        }
        for scope, p in sorted(load_provider_accounts().scope_policies.items())
    }


# ── disable / ban latch ──────────────────────────────────────────────────────

# Latches set in this process. A ban is recorded here before it is persisted, so a
# failed latch write (disk full, permissions) still keeps the account closed until
# restart instead of silently re-admitting a banned account.
_process_latches: set[str] = set()
_process_latches_lock = threading.Lock()


def is_provider_account_disabled(account_id: str | None) -> bool:
    """True when the account is unknown/invalid, disabled in config, or latched.

    Personal provider latches (``antigravity``, ``claude`` ...) are deliberately NOT
    consulted: an isolated account works while the personal one is disabled, and an
    account ban never disables the personal provider.
    """
    if not isinstance(account_id, str):
        return True
    try:
        key = account_latch_key(account_id)
    except ProviderAccountError:
        return True
    account = get_provider_account(account_id)
    if account is None or account.disabled:
        return True
    if account.provider == "claude":
        from app.claude_profiles import is_claude_profile_disabled

        return is_claude_profile_disabled(account_id)
    with _process_latches_lock:
        if key in _process_latches:
            return True
    from app.models import list_provider_account_latches

    latches, readable = list_provider_account_latches()
    if not readable:
        return True
    return key in latches


def set_provider_account_disabled(account_id: str, disabled: bool) -> list[str]:
    """Persist/clear ONLY this account's latch; never touches a personal provider latch.

    Disabling latches in-process first so the account stays closed even if the
    persistent write fails. Clearing does not enable an account its config disables.
    """
    account = get_provider_account(account_id)
    if account is not None and account.provider == "claude":
        from app.claude_profiles import set_claude_profile_disabled

        return set_claude_profile_disabled(account_id, disabled)
    from app.models import set_provider_account_latch

    key = account_latch_key(account_id)
    if disabled:
        with _process_latches_lock:
            _process_latches.add(key)
        return set_provider_account_latch(key, True)
    updated = set_provider_account_latch(key, False)
    with _process_latches_lock:
        _process_latches.discard(key)
    return updated


def sync_account_spawner_latch(account: ProviderAccount) -> Path:
    """Write the account's spawner latch file from its effective state (0600, atomic).

    The Antigravity IPC launcher refuses to start the vendor binary when this file
    lists ``antigravity``; a missing file would mean "not disabled", so it is always
    written before a spawn.
    """
    from app.models import write_account_spawner_latch

    return write_account_spawner_latch(
        account.account_id, account.provider, is_provider_account_disabled(account.account_id),
    )


# ── sanitized views ──────────────────────────────────────────────────────────


def account_summary(account: ProviderAccount) -> dict:
    """Dashboard/API view: no paths, proxy URLs, tokens or e-mail addresses."""
    return {
        "id": account.account_id,
        "provider": account.provider,
        "display_name": account.display_name,
        "badge": account.badge,
        "allow_dashboard": account.allow_dashboard,
        "allow_agents": account.allow_agents,
        "allowed_scopes": list(account.allowed_scopes),
        "default_model": f"{account.account_id}/{account.default_model}" if account.default_model else "",
        "runtime_supported": account.runtime_supported,
        "disabled": is_provider_account_disabled(account.account_id),
        "logged_in": account_logged_in(account),
    }


def sanitized_accounts() -> list[dict]:
    snapshot = load_provider_accounts()
    return [account_summary(snapshot.accounts[aid]) for aid in sorted(snapshot.accounts)]
