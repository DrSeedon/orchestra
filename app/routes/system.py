"""System routes: dashboard/auth pages, files, projects, profiles, usage,
orchestrators, test-lock, restart, GitHub webhook."""

import asyncio
import contextlib
import errno
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import hmac
import html
import json
import logging
import math
import mimetypes
import os
import sqlite3
import re
import signal
import stat
import subprocess
import time
import uuid
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response, Form
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, StrictBool

from app.auth import is_auth_enabled, is_owner_mode
from app.db import (
    acquire_test_lock,
    delete_profile,
    get_all_sessions,
    get_test_lock,
    list_profiles,
    release_test_lock,
    upsert_profile,
)
from app.deps import build_id, manager, templates
from app.errtext import err_text
from app.models import (
    MODELS,
    cache_policy_for_runtime,
    get_model_flags,
    get_model_spec,
    is_proxy_connected,
    is_provider_disabled,
    list_disabled_providers,
    normalize_provider_key,
    provider_metadata_payload,
    runtime_for_record,
    set_provider_disabled,
    validate_harness_model_spec,
)
from app.pipeline import list_pipelines
from app.owner_activity import get_owner_activity_state, note_owner_activity
from app import restart_guard
from app.restart_preflight import RestartReadinessError, check_restart_readiness
from app.usage_profiles import (
    FAMILIES, ProfileTimeline, UsageProfiles, current_windows, eligible, profile_label, profile_ref,
    profile_windows, window_data, window_label as _usage_window_label,
)
from app.workspace import WORKTREE_ROOT, _slugify
from app.routes.image_preview import IMAGE_EXTENSIONS, image_response, request_not_modified
from app.runtime_registry import get_runtime

logger = logging.getLogger("orchestra.system")

router = APIRouter()
_ANALYTICS_EXECUTOR = ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix="usage-analytics",
)


class ProfileRequest(BaseModel):
    """Тело запроса для создания/обновления профиля Claude."""
    name: str
    config_dir: str = ""


class TestLockRequest(BaseModel):
    scope: str
    holder: str
    reason: str = ""
    # Поле ДОБАВЛЯЕТСЯ: старый MCP его не шлёт, и тогда держатель сравнивается по имени.
    holder_session_id: str = ""


class ChangeScopeRequest(BaseModel):
    old_scope: str
    new_scope: str
    new_cwd: Optional[str] = None


# ── Pages / auth ──

@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    from app import tg_read_registry, tg_read_sync

    return templates.TemplateResponse(request, "dashboard.html", {
        "currency_symbol": os.getenv("CURRENCY_SYMBOL", "₽"),
        "hide_thinking": not is_owner_mode(),
        "is_auth_enabled": is_auth_enabled(),
        "is_owner_mode": is_owner_mode(),
        "tg_read_poll_enabled": tg_read_registry.poll_enabled() and is_auth_enabled() and is_owner_mode(),
        "tg_read_sync_enabled": tg_read_sync.enabled() and is_auth_enabled() and is_owner_mode(),
        "client_name": os.getenv("CLIENT_NAME", "Client"),
    # Кешировать HTML нельзя: в нём лежат версии статики, устареет он — версии
    # не обновятся, и весь механизм из #9 перестанет работать
    }, headers={
        "Cache-Control": "no-cache",
        "Content-Security-Policy": "frame-src 'self'",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    })


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if not is_auth_enabled():
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(request, "login.html", {"error": ""},
                                      headers={"Cache-Control": "no-cache"})


_LOGIN_WINDOW_SECONDS = 900
_LOGIN_MAX_USER_FAILS = 10
_LOGIN_MAX_IP_FAILS = 20
_login_failures: dict[tuple[str, str], list[float]] = {}
_login_ip_failures: dict[str, list[float]] = {}


def _reset_login_rate_limits() -> None:
    _login_failures.clear()
    _login_ip_failures.clear()


def _login_client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    if peer in ("127.0.0.1", "::1", "testclient"):
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip
        forwarded = (request.headers.get("x-forwarded-for") or "").split(",", 1)[0].strip()
        if forwarded:
            return forwarded
    return peer or "unknown"


def _prune_login_attempts(bucket: list[float], now: float) -> list[float]:
    cutoff = now - _LOGIN_WINDOW_SECONDS
    return [ts for ts in bucket if ts > cutoff]


@router.post("/login")
async def login_submit(request: Request, username: str = Form(""), password: str = Form("")):
    import time
    from app.auth import DASHBOARD_SESSION_TTL_SECONDS, check_credentials, create_session

    if not is_auth_enabled():
        return RedirectResponse("/", status_code=302)

    now = time.monotonic()
    client_ip = _login_client_ip(request)
    user_key = (client_ip, username.strip().lower())
    user_fails = _prune_login_attempts(_login_failures.get(user_key, []), now)
    ip_fails = _prune_login_attempts(_login_ip_failures.get(client_ip, []), now)
    _login_failures[user_key] = user_fails
    _login_ip_failures[client_ip] = ip_fails
    if len(user_fails) >= _LOGIN_MAX_USER_FAILS or len(ip_fails) >= _LOGIN_MAX_IP_FAILS:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Too many failed login attempts. Try again later."},
            status_code=429,
            headers={"Retry-After": str(_LOGIN_WINDOW_SECONDS)},
        )

    if check_credentials(username, password):
        _login_failures.pop(user_key, None)
        _login_ip_failures.pop(client_ip, None)
        token = create_session(username)
        response = RedirectResponse("/", status_code=302)
        secure = request.url.scheme == "https" or os.environ.get("COOKIE_SECURE") == "1"
        response.set_cookie(
            "session",
            token,
            httponly=True,
            samesite="lax",
            max_age=DASHBOARD_SESSION_TTL_SECONDS,
            secure=secure,
        )
        return response

    user_fails.append(now)
    ip_fails.append(now)
    _login_failures[user_key] = user_fails
    _login_ip_failures[client_ip] = ip_fails
    return templates.TemplateResponse(request, "login.html", {"error": "Invalid credentials"}, status_code=401)


@router.post("/logout")
async def logout(request: Request):
    from app.auth import revoke_session

    revoke_session(request.cookies.get("session", ""))
    response = RedirectResponse("/login", status_code=302)
    response.delete_cookie("session")
    return response


# ── Projects / files ──

def _encode_path(path: str) -> str:
    return "".join("-" if (c == "/" or c == " " or ord(c) > 127) else c for c in path)


def _build_path_map() -> dict[str, str]:
    scan_roots = [
        "/mnt/data/Projects/Python",
        "/mnt/data/Projects/Unity",
        "/mnt/data/Projects",
        str(Path.home()),
    ]
    mapping = {}
    for root in scan_roots:
        if not Path(root).is_dir():
            continue
        mapping[_encode_path(root)] = root
        for entry in Path(root).iterdir():
            if entry.is_dir() and not entry.name.startswith("."):
                mapping[_encode_path(str(entry))] = str(entry)
    return mapping


@router.get("/api/projects")
async def list_projects():
    return await asyncio.to_thread(_list_projects)


def _list_projects():
    projects_dir = Path.home() / ".claude" / "projects"
    if not projects_dir.is_dir():
        return []
    path_map = _build_path_map()
    results = []
    for entry in sorted(projects_dir.iterdir()):
        if not entry.is_dir():
            continue
        real_path = path_map.get(entry.name)
        if not real_path or not Path(real_path).is_dir():
            continue
        if real_path == str(Path.home()):
            continue
        folder = real_path.rstrip("/").split("/")[-1]
        results.append({"path": real_path, "name": folder})
    return results


_ALLOWED_ROOTS: list[str] = []


def _get_allowed_roots() -> list[str]:
    # Lazy init: ALLOWED_ROOTS env lets operators add extra roots without code changes;
    # standard data directories are always included as a baseline
    if _ALLOWED_ROOTS:
        return _ALLOWED_ROOTS
    extra = os.environ.get("ALLOWED_ROOTS", "")
    if extra:
        for p in extra.split(":"):
            if p and Path(p).is_dir():
                _ALLOWED_ROOTS.append(p)
    for root in ["/mnt/data", "/opt", "/tmp", str(Path.home())]:
        if Path(root).is_dir():
            _ALLOWED_ROOTS.append(root)
    uploads = str(Path(__file__).parent.parent.parent / "data" / "uploads")
    _ALLOWED_ROOTS.append(uploads)
    return _ALLOWED_ROOTS


# Block access to secrets and key material even if they live inside an allowed root
_DENIED_PARTS = {".env", ".ssh", ".git", ".credentials", ".gnupg", ".aws",
                 ".npmrc", ".pypirc", ".netrc", ".docker", ".kube", "opencode.json",
                 ".credentials.json", ".claude.json",
                 "provider_accounts.json", "claude_profiles.json"}
_DENIED_HOME_PARTS = {".claude", ".config"}
_DENIED_EXTENSIONS = {".db", ".db-shm", ".db-wal", ".db-journal", ".sqlite", ".sqlite3", ".key", ".pem", ".p12", ".pfx"}


def _denied_file_path(path: Path, registries: set[Path], private_homes: set[Path]) -> bool:
    parts = tuple(part.lower() for part in path.parts)
    if any(part in _DENIED_PARTS or part.startswith((".env", "env.bak-")) or part.endswith(".token")
           for part in parts):
        return True
    if ("data", "secrets") in zip(parts, parts[1:]):
        return True
    if path.suffix.lower() in _DENIED_EXTENSIONS:
        return True
    if path.name.lower() == "auth.json" and {".codex", "codex-home"}.intersection(parts[:-1]):
        return True
    if path in registries or any(path.is_relative_to(home) for home in private_homes):
        return True
    return any(path.is_relative_to(Path.home() / part) for part in _DENIED_HOME_PARTS)


def _safe_file_target(path: str) -> Path | None:
    if "\0" in os.fspath(path):
        return None
    from app.claude_profiles import PROFILES_FILE_NAME, claude_profiles_file
    from app.db import DB_PATH
    from app.provider_accounts import ACCOUNTS_FILE_NAME, load_provider_accounts, provider_accounts_file

    try:
        # Protect both configured entries and their targets, plus the default
        # locations (which may still contain private data after an override).
        registry_paths = (
            provider_accounts_file(), claude_profiles_file(),
            DB_PATH.parent / ACCOUNTS_FILE_NAME, DB_PATH.parent / PROFILES_FILE_NAME,
        )
        registries = {
            entry for registry in registry_paths
            for entry in (registry.absolute(), Path(os.path.realpath(registry)))
        }
        private_homes = {
            home for account in load_provider_accounts().accounts.values()
            for home in (Path(account.auth_home), Path(account.auth_home).resolve())
        }
        candidate = Path(path).absolute()
        if _denied_file_path(candidate, registries, private_homes):
            return None
        # Check each symlink expansion as well as the final path. A sensitive
        # entry may itself be a symlink with an ordinary-looking destination.
        current = Path(candidate.anchor).resolve()
        remaining = deque(candidate.parts[1:])
        links = 0
        while remaining:
            part = remaining.popleft()
            if part == "..":
                current = current.parent
                continue
            child = current / part
            if _denied_file_path(child, registries, private_homes):
                return None
            if not child.is_symlink():
                current = child
                continue
            links += 1
            candidate = (current / child.readlink()).joinpath(*remaining)
            if links > 40 or _denied_file_path(candidate, registries, private_homes):
                return None
            current = Path(candidate.anchor).resolve()
            remaining = deque(candidate.parts[1:])
        if any(current.is_relative_to(Path(root).resolve()) for root in _get_allowed_roots()):
            return current
    except (ValueError, OSError, RuntimeError):
        pass
    return None


def _is_safe_path(path: str) -> bool:
    return _safe_file_target(path) is not None


def _archived_worktree_fallback(path: Path) -> Path | None:
    requested = path.resolve()
    worktree_root = WORKTREE_ROOT.resolve()
    try:
        sessions = get_all_sessions(include_archived=True)
    except sqlite3.Error as error:
        logger.warning("could not inspect archived worktrees for %s: %s", path, err_text(error))
        return None
    for session in sessions:
        if session.get("status") != "archived":
            continue
        worktree_raw = session.get("worktree_path")
        scope_raw = session.get("scope")
        if not worktree_raw or not scope_raw:
            continue
        worktree = Path(worktree_raw).resolve()
        if worktree.exists():
            continue
        try:
            relative = requested.relative_to(worktree)
        except ValueError:
            continue
        if not relative.parts or worktree.parent.parent != worktree_root:
            continue
        scope = Path(scope_raw).resolve()
        if worktree.parent.name != _slugify(str(scope)):
            continue
        if not scope.is_dir() or not (scope / ".git").exists():
            continue
        candidate = _safe_file_target(str(scope / relative))
        if candidate is not None and candidate.is_file():
            return candidate
    return None


def _missing_download_page(filename: str) -> HTMLResponse:
    safe_filename = html.escape(filename)
    return HTMLResponse(
        "<!doctype html><html><head><meta charset=\"utf-8\"><title>File unavailable</title>"
        "</head><body><h1>File unavailable</h1><p>"
        f"{safe_filename} was not found in the worktree or its project checkout."
        "</p></body></html>",
        status_code=404,
    )


BINARY_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.gif', '.ico', '.bmp', '.webp',
                     '.zip', '.tar', '.gz', '.bz2', '.xz', '.rar', '.7z',
                     '.exe', '.bin', '.so', '.whl', '.dll', '.dylib', '.pyc',
                     '.pdf', '.doc', '.docx', '.xls', '.xlsx', '.mp3', '.mp4',
                     '.wav', '.avi', '.mov', '.webm', '.ttf', '.otf', '.woff', '.woff2'}

_VIDEO_EXTENSIONS = {'.mp4', '.webm', '.mov'}
_ACTIVE_XML_EXTENSIONS = {'.svg', '.svgz', '.xml', '.xhtml', '.xht', '.xsl', '.xslt'}


@router.get("/api/files/raw")
async def get_file_raw(path: str, request: Request, download: bool = False, preview: int = 0):
    target = _safe_file_target(path)
    if target is None:
        return JSONResponse({"error": "access denied"}, status_code=403)
    name = Path(path).name
    if not target.is_file():
        fallback = _archived_worktree_fallback(target)
        if fallback is None:
            if download:
                return _missing_download_page(name)
            return JSONResponse({"error": "not found"}, status_code=404)
        target = fallback
    suffix = Path(name).suffix.lower()
    headers = {"X-Content-Type-Options": "nosniff"}
    media_type, _ = mimetypes.guess_type(name)
    if media_type == "text/html" or suffix in {".html", ".htm"}:
        headers["Content-Security-Policy"] = (
            "sandbox allow-scripts; "
            "default-src 'unsafe-inline' 'unsafe-eval' data: blob:; "
            "connect-src 'none'"
        )
    elif suffix in _ACTIVE_XML_EXTENSIONS or (media_type and (
        media_type.endswith("+xml") or media_type in {"application/xml", "text/xml"}
    )):
        headers["Content-Security-Policy"] = (
            "sandbox; default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'"
        )
    if suffix in _VIDEO_EXTENSIONS:
        headers["Cache-Control"] = "no-cache"
    # download=1 forces a save dialog (Content-Disposition: attachment); default lets
    # the browser render HTML inline under the sandbox CSP.
    filename = name if download else None
    stat_result = target.stat()
    response = FileResponse(str(target), filename=filename, media_type=media_type or "text/plain",
                            headers=headers, stat_result=stat_result)
    if suffix in IMAGE_EXTENSIONS:
        return await image_response(request, response, 0 if download else preview)
    if suffix in _VIDEO_EXTENSIONS and request_not_modified(request, response.headers["etag"], stat_result.st_mtime):
        return Response(status_code=304, headers={
            **headers,
            "ETag": response.headers["etag"],
            "Last-Modified": response.headers["last-modified"],
        })
    return response


@router.get("/api/files/content")
async def get_file_content(path: str):
    target = _safe_file_target(path)
    if target is None:
        return JSONResponse({"error": "access denied"}, status_code=403)
    if not target.exists():
        return JSONResponse({"error": "not found"}, status_code=404)
    if not target.is_file():
        return JSONResponse({"error": "not a file"}, status_code=400)
    size = target.stat().st_size
    if Path(path).suffix.lower() in BINARY_EXTENSIONS:
        return JSONResponse({"error": "binary file", "size": size})
    if size > 500 * 1024:
        return JSONResponse({"error": "too large", "size": size})
    content = target.read_text(encoding="utf-8", errors="replace")
    return {"content": content, "size": size, "name": str(Path(path))}


@router.post("/api/open-folder")
async def open_folder(req: dict):
    if not os.environ.get("ALLOW_OPEN_FOLDER"):
        return JSONResponse({"error": "disabled on this server"}, status_code=403)
    import subprocess
    path = req.get("path", "")
    if not Path(path).is_dir():
        return JSONResponse({"error": "not a directory"}, status_code=400)
    env = {**os.environ, "DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0", "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}
    subprocess.Popen(["xdg-open", path], env=env)
    return {"ok": True}


@router.get("/api/files")
async def list_files(path: str):
    target = _safe_file_target(path)
    if target is None:
        return JSONResponse({"error": "access denied"}, status_code=403)
    if not target.is_dir():
        return JSONResponse({"error": "not a directory"}, status_code=400)
    items = []
    try:
        visible = []
        for entry in target.iterdir():
            resolved = _safe_file_target(str(entry))
            if resolved is not None:
                visible.append((entry.name, resolved))
        for name, resolved in sorted(visible, key=lambda item: (not item[1].is_dir(), item[0].lower())):
            items.append({
                "name": name,
                "path": str(Path(path) / name),
                "is_dir": resolved.is_dir(),
                "size": resolved.stat().st_size if resolved.is_file() else None,
            })
    except PermissionError as e:
        logger.debug(f"file listing partial (permission denied): {e}")
    return items


# ── Catalogs ──

@router.get("/api/role-icons")
async def role_icons():
    from app.prompting import get_role_icons
    return get_role_icons()


@router.get("/api/pipelines")
async def get_pipelines():
    """Только валидные пайплайны для UI-дропдаунa: ``[{name, description, roles}]``."""
    return [
        {"name": p["name"], "description": p["description"], "roles": p["roles"]}
        for p in list_pipelines()
        if p["valid"]
    ]


@router.get("/api/worker-templates/{template_id}")
async def get_worker_template(
    template_id: str,
    request: Request,
    scope: Optional[str] = None,
    target_role: str = "",
    target_is_orchestrator: Optional[bool] = None,
):
    """Caller- and child-gated worker template lookup (overlay tiers gated via should_inject_overlay_context)."""
    from app import worker_templates

    try:
        tpl, _resolved_scope = await asyncio.to_thread(
            worker_templates.resolve_template_for_request,
            request,
            template_id,
            raw_scope=scope,
            target_role=target_role,
            target_is_orchestrator=target_is_orchestrator,
        )
    except worker_templates.WorkerTemplateError as exc:
        return JSONResponse(
            {"error": {"code": exc.code, "message": str(exc)}, "code": exc.code},
            status_code=exc.status_code,
        )
    return tpl.to_api_dict()


@router.get("/api/profiles")
async def get_profiles():
    """Все профили Claude: ``[{name, config_dir}]``."""
    if not is_owner_mode():
        raise HTTPException(403, "Not available")
    return list_profiles()


@router.post("/api/profiles")
async def create_profile(req: ProfileRequest):
    """Создать или обновить профиль."""
    if not is_owner_mode():
        raise HTTPException(403, "Not available")
    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,49}$", req.name):
        return JSONResponse(
            {"error": "name must be alphanumeric with ._- allowed, 1-50 chars"},
            status_code=400,
        )
    warning = None
    config_dir = req.config_dir
    if config_dir and not Path(os.path.expanduser(config_dir)).is_dir():
        warning = (
            f"config_dir '{config_dir}' не существует — будет создан CLI "
            "или приведёт к ошибке при запуске"
        )
    try:
        upsert_profile(req.name, config_dir)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return {"profiles": list_profiles(), "warning": warning}


@router.delete("/api/profiles/{name}")
async def remove_profile(name: str):
    """Удалить профиль."""
    if not is_owner_mode():
        raise HTTPException(403, "Not available")
    try:
        delete_profile(name)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    return list_profiles()


@router.get("/api/models")
async def list_models(response: Response):
    return await asyncio.to_thread(_list_models, response)


def _list_models(response: Response):
    # Версию фронта отдаём ЗАГОЛОВКОМ, а не полем в теле: heartbeat дёргает этот маршрут
    # раз в 3 с и читает только статус — разбирать ради одного значения несколько
    # килобайт JSON незачем. Тело маршрута при этом не меняется, старый клиент цел.
    response.headers["X-Orchestra-Build"] = build_id()
    from app.provider_accounts import get_provider_account, sanitized_accounts, sanitized_scope_policies
    from app.hub_relay import is_hub_direct_enabled
    from app.models import HUB_EFFORT_OVERRIDES, MODEL_SPECS, model_display_snapshot

    display = model_display_snapshot()
    models = []
    # A catalog refresh can replace the registry while this worker reads
    # account metadata. Defer newly registered IDs to the next snapshot.
    specs = MODEL_SPECS.copy()
    for mid, name in tuple(MODELS.items()):
        spec = specs.get(mid)
        if spec is None or mid not in display.flags or not display.flags[mid]["dashboard"]:
            continue
        if spec.runtime == "harness":
            try:
                validate_harness_model_spec(spec)
            except ValueError:
                continue
        entry = {
            "id": mid,
            "name": name,
            "runtime": spec.runtime,
            "backend": spec.runtime,
            "provider": spec.provider,
            "context_length": spec.context_length,
            "capabilities": get_runtime(spec.runtime).capabilities.to_dict(),
        }
        if mid in HUB_EFFORT_OVERRIDES and is_hub_direct_enabled(mid):
            entry["orchestrator_effort"] = HUB_EFFORT_OVERRIDES[mid]
        if spec.price_input is not None:
            entry["price_input"] = spec.price_input
        if spec.price_output is not None:
            entry["price_output"] = spec.price_output
        if spec.claude_profile is not None:
            entry["claude_profile"] = spec.claude_profile
        if spec.provider_account is not None:
            entry.update(_account_model_metadata(spec, get_provider_account(spec.provider_account)))
        models.append(entry)
    from app.pipeline import get_role
    from app.models import resolve_model
    from yaml import YAMLError

    preferred = None
    try:
        orchestrator = get_role("default", "orchestrator")
        if orchestrator is not None and orchestrator.is_orchestrator:
            preferred = resolve_model(orchestrator.model)
    except (ValueError, OSError, YAMLError):
        # A broken/missing manifest must not remove the model catalog itself.
        logger.warning("Default orchestrator model unavailable from pipeline")
    return {
        "models": models,
        "disabled_providers": list(display.providers.disabled),
        "default_orchestrator_model": (
            preferred if any(model["id"] == preferred for model in models) else None
        ),
        "provider_metadata": provider_metadata_payload(),
        "proxy_connected": is_proxy_connected(),
        # Sanitized: ids, names, badges, flags and scopes only — never homes,
        # proxy URLs, tokens or e-mail addresses.
        "accounts": sanitized_accounts(),
        "scope_policies": sanitized_scope_policies(),
    }


def _account_model_metadata(spec, account) -> dict:
    """Dashboard grouping metadata for an isolated-account model (no paths/secrets)."""
    meta = {"account_id": spec.provider_account}
    if account is not None:
        meta.update(
            account_display_name=account.display_name,
            account_badge=account.badge,
            account_provider=account.provider,
            allowed_scopes=list(account.allowed_scopes),
        )
    return meta


@router.head("/api/models")
async def head_models():
    """Heartbeat'у нужны только статус и версия сборки — тело GET'а он выбрасывает.
    Тот же заголовок, что у GET: без него баннер обновления замолчит, не сломавшись."""
    return Response(status_code=200, headers={"X-Orchestra-Build": await asyncio.to_thread(build_id)})


@router.post("/api/models/refresh")
async def refresh_models_endpoint():
    from app.models import refresh_models
    await refresh_models()
    return {"ok": True, "proxy_connected": is_proxy_connected(), "model_count": len(MODELS)}


def _catalog_provider_disabled(spec, providers=None) -> bool:
    from app.models import model_provider_disabled

    return model_provider_disabled(spec, providers)


@router.get("/api/models/catalog")
async def get_models_catalog():
    """Every registered model (all runtimes) with catalog metadata + flags (#366).

    The screen controls ALL models uniformly: manifest models carry their
    declared spec, OpenRouter cache entries carry normalized catalog fields;
    cache entries that failed registration stay invisible (dropped counter)."""
    from app.model_catalog import catalog_cache_payload
    from app.models import MODEL_SPECS, model_display_snapshot

    payload = catalog_cache_payload()
    cached = {entry.get("id"): entry for entry in payload["models"]}
    display = model_display_snapshot()
    catalog = []
    for model_id, spec in MODEL_SPECS.items():
        entry = cached.get(model_id, {})
        if spec.provider == "gemini-web":
            from app.gemini_web_auth import gemini_web_readiness
            readiness = gemini_web_readiness()
            entry = {"supports_tools": True, "harness_eligible": readiness["ready"],
                     "available": readiness["ready"], "is_free": False,
                     "input_modalities": ["text"], "output_modalities": ["text"]}
        elif model_id in getattr(models_mod := __import__("app.models", fromlist=["FREE_POOL_MODEL_IDS"]), "FREE_POOL_MODEL_IDS", ()):
            from app.harness.free_pool import CLOUD_FREE_PROVIDERS, cloud_provider_api_key, upstream_model_name
            from app.models import BLOCKED_HARNESS_ROUTES
            prefix, _ = upstream_model_name(model_id)
            ready = (
                model_id not in BLOCKED_HARNESS_ROUTES
                and prefix != "local"
                and (bool(cloud_provider_api_key(prefix)) if prefix in CLOUD_FREE_PROVIDERS else True)
            )
            entry = {"supports_tools": True, "harness_eligible": ready,
                     "available": ready, "is_free": True,
                     "input_modalities": ["text"], "output_modalities": ["text"]}
        catalog.append({
            "id": model_id,
            "name": spec.name,
            "context_length": spec.context_length,
            "price_prompt": entry.get(
                "price_prompt", spec.price_input if spec.price_input is not None else None
            ),
            "price_completion": entry.get(
                "price_completion",
                spec.price_output if spec.price_output is not None else None,
            ),
            "input_modalities": entry.get("input_modalities", []),
            "output_modalities": entry.get("output_modalities", []),
            "supports_tools": entry.get("supports_tools", True),
            "supported_parameters": entry.get(
                "supported_parameters", list(spec.supported_parameters)
            ),
            "is_free": entry.get(
                "is_free", spec.runtime == "harness" and model_id.endswith(":free")
            ),
            "harness_eligible": entry.get(
                "harness_eligible",
                spec.runtime != "harness" or (
                    model_id.endswith(":free") and "tools" in spec.supported_parameters
                ),
            ),
            "available": entry.get("available", spec.available),
            "runtime": spec.runtime,
            "provider": spec.provider,
            "flags": dict(display.flags[model_id]),
            "provider_disabled": _catalog_provider_disabled(spec, display.providers),
            **({"claude_profile": spec.claude_profile} if spec.claude_profile is not None else {}),
            **({"account_id": spec.provider_account} if spec.provider_account is not None else {}),
        })
    return {
        "catalog": catalog, "fetched_at": payload["fetched_at"],
        "disabled_providers": list(display.providers.disabled),
    }


@router.post("/api/models/catalog/refresh")
async def refresh_models_catalog():
    from app.model_catalog import refresh_catalog

    result = await refresh_catalog()
    return {"ok": True, **result}


@router.patch("/api/models/catalog/flags")
async def patch_model_flags(request: Request):
    import json as _json

    from app.models import MODEL_SPECS, set_model_flags, validate_harness_model_spec

    try:
        body = await request.json()
    except _json.JSONDecodeError:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if "provider" in body and "model_id" not in body and "id" not in body:
        provider = body.get("provider")
        disabled = body.get("disabled")
        if not isinstance(disabled, bool):
            return JSONResponse({"error": "disabled must be a boolean"}, status_code=400)
        try:
            updated = set_provider_disabled(provider, disabled)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return {
            "ok": True, "provider": normalize_provider_key(provider),
            "disabled": disabled, "disabled_providers": updated,
        }
    model_id = str(body.get("id") or "").strip()
    if not model_id:
        return JSONResponse({"error": "id required"}, status_code=400)
    if model_id not in MODEL_SPECS:
        return JSONResponse({"error": f"unknown model: {model_id}"}, status_code=400)
    dashboard = body.get("dashboard")
    agents = body.get("agents")
    spec = MODEL_SPECS[model_id]
    if (agents is True or dashboard is True) and spec.runtime == "harness":
        try:
            validate_harness_model_spec(spec)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
    flags = set_model_flags(
        model_id,
        dashboard=bool(dashboard) if dashboard is not None else None,
        agents=bool(agents) if agents is not None else None,
    )
    return JSONResponse({"ok": True, "id": model_id, "flags": flags})


@router.get("/api/stats")
async def stats(scope: Optional[str] = None):
    payload = await asyncio.to_thread(manager.stats, scope)
    if isinstance(payload, dict):
        return {**payload, "restart_pending": _pending_restart_payload()}
    return payload


# ── Usage (subscription limits) ──

_USAGE_CACHE_FILE = Path(__file__).parent.parent.parent / "data" / "usage_cache.json"
_usage_cache: dict = {"data": None, "ts": 0.0, "error": None, "failed_at": 0.0}
_isolated_claude_usage_cache: dict[str, dict] = {}
_isolated_codex_usage_cache: dict[tuple[str, str, str], dict] = {}
_isolated_antigravity_usage_cache: dict[tuple[str, str], dict] = {}
_codex_usage_cache: dict = {"data": None, "ts": 0.0, "failed_at": 0.0}
_grok_usage_cache: dict = {"data": None, "ts": 0.0, "failed_at": 0.0}
_antigravity_usage_cache: dict = {"data": None, "ts": 0.0, "failed_at": 0.0}
_last_snapshot_persisted_ts: dict[str, float] = {}

# #368: сверка вчерашнего дня OpenRouter с /activity. Успех живёт час, провал —
# 10 минут (паттерн #197: без кеша провала каждая отрисовка полосы ходила бы в
# сеть за одним и тем же отказом).
_or_reconcile_cache: dict = {"data": None, "ts": 0.0, "failed_at": 0.0}
_OR_RECONCILE_TTL = 3600.0
_OR_RECONCILE_FAILURE_TTL = 600.0
_OPENROUTER_DAILY_LIMIT = 1000
_OPENROUTER_MINUTE_LIMIT = 20
_USAGE_CACHE_TTL = 1800
# Negative failure cache prevents hammering subscription OAuth endpoints or residential proxy
# on expired tokens, 429s, or outages.
_USAGE_FAILURE_TTL = 900
_quota_refresh_locks = {
    "antigravity": asyncio.Lock(),
    "anthropic": asyncio.Lock(),
    "codex": asyncio.Lock(),
    "grok": asyncio.Lock(),
}
_CREDENTIALS_PATH = Path.home() / ".claude" / ".credentials.json"
_GROK_CREDENTIALS_PATH = Path.home() / ".grok" / "auth.json"


def _load_usage_cache():
    if _USAGE_CACHE_FILE.exists():
        try:
            cached = json.loads(_USAGE_CACHE_FILE.read_text())
            _usage_cache["data"] = cached.get("data")
            _usage_cache["ts"] = cached.get("ts", 0.0)
        except Exception as e:
            logger.warning(f"usage cache load failed: {e}")


def _save_usage_cache():
    try:
        _USAGE_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _USAGE_CACHE_FILE.write_text(json.dumps({"data": _usage_cache["data"], "ts": _usage_cache["ts"]}))
    except Exception as e:
        logger.warning(f"usage cache save failed: {e}")


_load_usage_cache()


ANTHROPIC_TOKEN_STALE_REASON = (
    "Anthropic access token expired; the Claude CLI refreshes it itself (its refresh "
    "token is single-use and Orchestra never spends it), so the last cached limits are shown"
)
CODEX_TOKEN_STALE_REASON = (
    "Codex access token expired; re-login or run a Codex CLI turn to refresh it, "
    "so the last cached limits are shown"
)
_CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
_stale_logged: set[str] = set()


def _warn_once(key: str, message: str) -> None:
    """Warn on the first occurrence of a standing condition, then stay quiet (debug)."""
    if key in _stale_logged:
        logger.debug(message)
        return
    _stale_logged.add(key)
    logger.warning(message)


def _read_oauth_credentials() -> tuple[str | None, str | None]:
    """Read accessToken and rateLimitTier from the Claude CLI credentials file.

    The refresh token is deliberately not read: it is single-use, and spending it here
    invalidates the copy the CLI holds and logs the owner out (V-958).
    """
    try:
        creds = json.loads(_CREDENTIALS_PATH.read_text())
        oauth = creds.get("claudeAiOauth", {})
        return oauth.get("accessToken"), oauth.get("rateLimitTier")
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        return None, None


def _sanitize_usage_error(
    error: Exception,
    token: str | None = None,
    *,
    redact: tuple[str | None, ...] = (),
) -> str:
    """Return a short error description with tokens, proxy auth, emails, IPs and paths stripped."""
    from app.secret_mask import mask_secrets

    text = err_text(error)
    for secret in (token, *redact):
        if secret:
            text = text.replace(secret, "[redacted]")
    text = re.sub(r"://[^/@\s]+@", "://***@", text)
    text = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "[redacted-email]", text)
    text = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b", "[redacted-ip]", text)
    text = re.sub(r"(?:^|(?<=[\s'\"(=,]))/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*", "[redacted-path]", text)
    return mask_secrets(text)[:240]


def _read_claude_profile_oauth_credentials(profile) -> tuple[str | None, str | None]:
    """Read accessToken and rateLimitTier ONLY from an isolated profile's config_dir.

    Never reads refreshToken (single-use), never falls back to personal
    ``~/.claude/.credentials.json``, and refuses symlinked credential files.
    """
    from app.claude_profiles import ClaudeProfileError, require_profile_org, resolve_isolated_config_dir

    if profile is None or not getattr(profile, "config_dir", ""):
        return None, None
    try:
        require_profile_org(profile)
        config_dir = resolve_isolated_config_dir(profile.config_dir)
    except ClaudeProfileError:
        return None, None
    creds_path = config_dir / ".credentials.json"
    try:
        if creds_path.is_symlink():
            return None, None
        creds = json.loads(creds_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None, None
    if not isinstance(creds, dict):
        return None, None
    oauth = creds.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return None, None
    token = oauth.get("accessToken")
    tier = oauth.get("rateLimitTier")
    if not isinstance(token, str) or not token.strip():
        return None, None
    return token.strip(), tier if isinstance(tier, str) else None


def _read_grok_token() -> str | None:
    """Read the freshest Grok CLI bearer without persisting its short-lived token."""
    try:
        credentials = json.loads(_GROK_CREDENTIALS_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    candidates = [
        value for value in credentials.values()
        if isinstance(value, dict) and isinstance(value.get("key"), str) and value["key"]
    ]
    if not candidates:
        return None
    latest = max(candidates, key=lambda value: str(value.get("expires_at") or ""))
    return latest["key"]


async def _fetch_anthropic_usage(token: str) -> dict:
    """Call Anthropic OAuth usage API through the verified residential proxy.

    Personal subscription only: callers pass the token from `_CREDENTIALS_PATH`
    (`~/.claude/.credentials.json`). Isolated Claude profiles keep their credentials in
    their own CLAUDE_CONFIG_DIR, which no usage poller reads, and are mapped to no
    quota bucket (`quota_gate._model_target`).
    """
    import httpx
    from app.provider_safety import (
        ProviderDisabledError,
        classify_and_trip_if_banned,
        resolve_provider_proxy,
        verify_provider_egress,
    )

    await verify_provider_egress("claude")
    proxy = resolve_provider_proxy("claude")
    client_kwargs: dict = {"timeout": 10}
    if proxy:
        client_kwargs["proxy"] = proxy
        client_kwargs["trust_env"] = False
    async with httpx.AsyncClient(**client_kwargs) as client:
        resp = await client.get(
            "https://api.anthropic.com/api/oauth/usage",
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "Accept": "application/json",
            },
        )
        if resp.status_code == 429:
            raise RuntimeError("rate_limited")
        banned = resp.status_code >= 400 and classify_and_trip_if_banned(
            "claude",
            status_code=resp.status_code,
            payload=resp.text.replace(token, "[redacted]") if token else resp.text,
        )
        if resp.status_code == 401:
            if banned:
                raise ProviderDisabledError("Claude subscription disabled by the provider")
            raise PermissionError("token_expired")
        resp.raise_for_status()
        return resp.json()


def _first_dashboard_account(provider: str):
    from app.provider_accounts import load_provider_accounts

    return next((account for account in load_provider_accounts().accounts.values()
                 if account.provider == provider and eligible(account)), None)


def _dashboard_claude_account():
    return _first_dashboard_account("claude")


def _isolated_cache(account) -> dict:
    # A config change during an HTTP request must not populate another login's cache.
    return _isolated_claude_usage_cache.setdefault(
        profile_ref(account),
        {"data": None, "ts": 0.0, "error": None, "failed_at": 0.0},
    )


def _isolated_payload(account, cache: dict) -> dict | None:
    windows = profile_windows(account.provider, cache.get("data") or {})
    if not windows:
        return None
    return {
        **{win["id"]: {"utilization": win["utilization"], "resets_at": win["resets_at"]}
           for win in windows},
        "profile_id": account.account_id, "display_name": account.display_name,
        "badge": account.badge, "fetched_at": cache["ts"],
    }


async def _refresh_isolated_usage(account, cache: dict) -> tuple[bool, bool]:
    """Return whether a request was made and whether a fresh observation was obtained."""
    profile = account.claude_profile
    token, _tier = _read_claude_profile_oauth_credentials(profile)
    if not token:
        cache.update(error="no OAuth credentials", failed_at=time.time())
        _warn_once("isolated_claude_no_creds", "Isolated Claude usage unavailable: no OAuth credentials")
        return False, False
    try:
        data = await _fetch_claude_profile_usage(profile.profile_id, token)
        if not isinstance(data, dict) or not profile_windows(account.provider, data):
            raise RuntimeError("empty usage response")
    except PermissionError:
        cache.update(error=ANTHROPIC_TOKEN_STALE_REASON, failed_at=time.time())
        _warn_once("isolated_claude_token", f"Isolated Claude: {ANTHROPIC_TOKEN_STALE_REASON}")
    except Exception as exc:
        cache.update(error=_sanitize_usage_error(exc, token, redact=(account.auth_home, account.proxy_url)),
                     failed_at=time.time())
        logger.warning("Isolated Claude usage fetch failed: %s", cache["error"])
    else:
        cache.update(data=data, ts=time.time(), error=None, failed_at=0.0)
        _stale_logged.discard("isolated_claude_token")
        _stale_logged.discard("isolated_claude_no_creds")
        return True, True
    return True, False


async def _fetch_claude_profile_usage(profile_id: str, token: str) -> dict:
    """Call Anthropic OAuth usage API for an isolated Claude profile (fail-closed egress).

    Enforces profile existence, profile-specific disable/ban latch, non-empty
    isolated residential proxy (``trust_env=False``), and ``verify_provider_egress``
    before issuing any HTTP request. Ban classification trips ONLY this profile's
    latch (``claude-profile:<profile_id>``), never the personal ``claude`` latch.
    """
    import httpx
    from app.claude_profiles import (
        ClaudeProfileError,
        get_claude_profile,
        is_claude_profile_disabled,
        require_profile_org,
        resolve_profile_proxy_url,
    )
    from app.provider_safety import (
        EgressSafetyError,
        ProviderDisabledError,
        classify_and_trip_if_banned,
        verify_provider_egress,
    )

    profile = get_claude_profile(profile_id)
    if profile is None or not profile.allow_dashboard or is_claude_profile_disabled(profile_id):
        raise ProviderDisabledError(
            f"Isolated Claude profile 'claude-profile:{profile_id}' is not configured or disabled"
        )
    try:
        require_profile_org(profile)
        proxy = resolve_profile_proxy_url(profile)
    except ClaudeProfileError as exc:
        raise EgressSafetyError(f"claude-profile:{profile_id}: {exc}") from exc
    if not proxy:
        raise EgressSafetyError(
            f"claude-profile:{profile_id}: residential proxy is required but not configured"
        )
    await verify_provider_egress("claude", profile_id=profile_id)
    # The login can change while egress verification yields.
    if get_claude_profile(profile_id) != profile:
        raise EgressSafetyError("Isolated profile changed during usage verification")
    try:
        require_profile_org(profile)
    except ClaudeProfileError as exc:
        raise EgressSafetyError(str(exc)) from exc
    async with httpx.AsyncClient(timeout=10, proxy=proxy, trust_env=False) as client:
        resp = await client.get(
            "https://api.anthropic.com/api/oauth/usage",
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "Accept": "application/json",
            },
        )
        if resp.status_code == 429:
            raise RuntimeError("rate_limited")
        banned = resp.status_code >= 400 and classify_and_trip_if_banned(
            "claude",
            status_code=resp.status_code,
            payload=resp.text.replace(token, "[redacted]") if token else resp.text,
            profile_id=profile_id,
        )
        if resp.status_code == 401:
            if banned:
                raise ProviderDisabledError("Claude subscription disabled by the provider")
            raise PermissionError("token_expired")
        resp.raise_for_status()
        return resp.json()


def _read_codex_account_oauth_credentials(account) -> tuple[str | None, str | None]:
    """Read access_token and optional workspace id ONLY from an isolated Codex auth_home.

    Never reads refresh_token, never falls back to personal ``~/.codex/auth.json``,
    refuses symlinked/hardlinked/foreign credential files, and enforces workspace/plan
    pins when configured on the account.
    """
    import stat as _stat
    from app.provider_accounts import (
        CodexAuthError,
        ProviderAccountError,
        _codex_token_claims,
        resolve_isolated_auth_home,
    )

    if account is None or getattr(account, "provider", "") != "codex" or not getattr(account, "auth_home", ""):
        return None, None
    try:
        auth_home = resolve_isolated_auth_home(account.auth_home)
    except ProviderAccountError:
        return None, None
    auth_path = auth_home / "auth.json"
    try:
        if auth_path.is_symlink():
            return None, None
        fd = os.open(auth_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (
                not _stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
            ):
                return None, None
            if auth_path.resolve(strict=True).parent != auth_home:
                return None, None
            auth = json.load(stream)
    except (FileNotFoundError, OSError, ValueError, RecursionError):
        return None, None
    if not isinstance(auth, dict):
        return None, None
    if any(value for key, value in auth.items() if isinstance(key, str) and key.endswith("_API_KEY")):
        return None, None
    if auth.get("auth_mode") not in (None, "chatgpt"):
        return None, None
    tokens = auth.get("tokens")
    if not isinstance(tokens, dict):
        return None, None
    token = tokens.get("access_token")
    if not isinstance(token, str) or not token.strip():
        return None, None
    access_token = token.strip()
    raw_ws = tokens.get("account_id")
    ws_from_tokens = raw_ws.strip() if isinstance(raw_ws, str) and raw_ws.strip() else None
    try:
        claims = [
            _codex_token_claims(tokens.get(k, ""))
            for k in ("id_token", "access_token")
        ]
    except CodexAuthError:
        return None, None
    expected_ws = getattr(account, "expected_workspace_id", "") or ""
    expected_plan = getattr(account, "expected_plan_type", "") or ""
    if expected_ws or expected_plan:
        for expected, values in (
            (expected_ws, [ws_from_tokens, *(c.get("chatgpt_account_id") for c in claims)]),
            (expected_plan, [c.get("chatgpt_plan_type") for c in claims]),
        ):
            present = [v for v in values if v is not None]
            if expected and (not present or any(v != expected for v in present)):
                return None, None
    chatgpt_account_id = ws_from_tokens or next(
        (
            c["chatgpt_account_id"].strip()
            for c in claims
            if isinstance(c.get("chatgpt_account_id"), str) and c["chatgpt_account_id"].strip()
        ),
        None,
    )
    return access_token, chatgpt_account_id


def _dashboard_codex_account():
    return _first_dashboard_account("codex")


def _isolated_codex_cache(account) -> dict:
    # A config change during an HTTP request must not populate another login's cache.
    return _isolated_codex_usage_cache.setdefault(
        (account.account_id, account.auth_home, account.expected_workspace_id),
        {"data": None, "ts": 0.0, "error": None, "failed_at": 0.0},
    )


def _isolated_codex_payload(account, cache: dict) -> dict | None:
    data = cache.get("data")
    if not data:
        return None
    label = profile_label(account.provider, account.badge, account.display_name)
    primary_win = data.get("five_hour") or data.get("seven_day") or {}
    return {
        **data,
        "profile_id": account.account_id,
        "display_name": account.display_name,
        "badge": account.badge,
        "label": label,
        "resets_at": primary_win.get("resets_at") if isinstance(primary_win, dict) else None,
        "fetched_at": cache["ts"],
    }


def _normalize_isolated_codex_window(window: object, *, default_minutes: int | None = None) -> dict | None:
    if not isinstance(window, dict):
        return None
    used = window.get("used_percent")
    if used is None:
        used = window.get("usedPercent")
    if used is None:
        used = window.get("utilization")
    if (
        isinstance(used, bool)
        or not isinstance(used, (int, float))
        or not math.isfinite(used)
        or used < 0
    ):
        return None
    duration = window.get("window_minutes")
    if duration is None:
        duration = window.get("windowDurationMins")
    if duration is None:
        secs = window.get("limit_window_seconds")
        if (
            not isinstance(secs, bool)
            and isinstance(secs, (int, float))
            and math.isfinite(secs)
            and secs >= 60
        ):
            duration = int(round(secs / 60))
    if duration is None:
        duration = default_minutes
    if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
        return None

    reset_iso = None
    for key in ("resets_at", "reset_at", "resetsAt"):
        raw_reset = window.get(key)
        if isinstance(raw_reset, str) and raw_reset.strip():
            reset_iso = raw_reset.strip()
            break
        if (
            not isinstance(raw_reset, bool)
            and isinstance(raw_reset, (int, float))
            and math.isfinite(raw_reset)
            and raw_reset > 0
        ):
            reset_iso = _provider_reset_iso(raw_reset)
            if reset_iso:
                break
    if reset_iso is None:
        reset_after = window.get("reset_after_seconds")
        if (
            not isinstance(reset_after, bool)
            and isinstance(reset_after, (int, float))
            and math.isfinite(reset_after)
            and reset_after > 0
        ):
            reset_iso = _provider_reset_iso(time.time() + float(reset_after))

    utilization = max(0, min(100, used))
    return {
        "utilization": int(utilization) if float(utilization).is_integer() else utilization,
        "window_minutes": duration,
        "resets_at": reset_iso,
    }


def _normalize_isolated_codex_usage(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    five_hour = _normalize_isolated_codex_window(raw.get("five_hour"), default_minutes=300)
    seven_day = _normalize_isolated_codex_window(raw.get("seven_day"), default_minutes=10080)

    if five_hour is None and seven_day is None:
        rate_limit = raw.get("rate_limit")
        if isinstance(rate_limit, dict):
            candidates = (
                _normalize_isolated_codex_window(rate_limit.get("primary_window"), default_minutes=300),
                _normalize_isolated_codex_window(rate_limit.get("secondary_window"), default_minutes=10080),
            )
        else:
            by_limit = raw.get("rateLimitsByLimitId") or raw.get("rate_limits_by_limit_id") or {}
            limits = (
                by_limit.get("codex")
                if isinstance(by_limit, dict) else None
            ) or raw.get("rateLimits") or raw.get("rate_limits") or raw
            if not isinstance(limits, dict):
                limits = {}
            candidates = (
                _normalize_isolated_codex_window(
                    limits.get("primary_window") or limits.get("primary"), default_minutes=300,
                ),
                _normalize_isolated_codex_window(
                    limits.get("secondary_window") or limits.get("secondary"), default_minutes=10080,
                ),
            )
        for win in candidates:
            if win is None:
                continue
            mins = win["window_minutes"]
            if mins == 300 and five_hour is None:
                five_hour = win
            elif mins == 10080 and seven_day is None:
                seven_day = win
            elif mins < 1440 and five_hour is None:
                five_hour = win
            elif seven_day is None:
                seven_day = win
            elif five_hour is None:
                five_hour = win

    if five_hour is None and seven_day is None:
        return None
    out: dict = {}
    if five_hour is not None:
        out["five_hour"] = five_hour
    if seven_day is not None:
        out["seven_day"] = seven_day
    plan_type = raw.get("plan_type") or raw.get("planType")
    if isinstance(plan_type, str) and plan_type.strip():
        out["plan_type"] = plan_type.strip()
    return out


async def _refresh_isolated_codex_usage(account, cache: dict) -> tuple[bool, bool]:
    """Return whether a request was made and whether a fresh observation was obtained."""
    token, chatgpt_account_id = _read_codex_account_oauth_credentials(account)
    if not token:
        cache.update(error="no OAuth credentials", failed_at=time.time())
        _warn_once("isolated_codex_no_creds", "Isolated Codex usage unavailable: no OAuth credentials")
        return False, False
    try:
        raw = await _fetch_codex_account_usage(account.account_id, token, chatgpt_account_id)
        data = _normalize_isolated_codex_usage(raw)
        if not isinstance(data, dict) or not profile_windows(account.provider, data):
            raise RuntimeError("empty usage response")
    except PermissionError:
        cache.update(error=CODEX_TOKEN_STALE_REASON, failed_at=time.time())
        _warn_once("isolated_codex_token", f"Isolated Codex: {CODEX_TOKEN_STALE_REASON}")
    except Exception as exc:
        cache.update(
            error=_sanitize_usage_error(exc, token, redact=(chatgpt_account_id, account.auth_home)),
            failed_at=time.time(),
        )
        logger.warning("Isolated Codex usage fetch failed: %s", cache["error"])
    else:
        cache.update(data=data, ts=time.time(), error=None, failed_at=0.0)
        _stale_logged.discard("isolated_codex_token")
        _stale_logged.discard("isolated_codex_no_creds")
        return True, True
    return True, False


async def _fetch_codex_account_usage(
    account_id: str,
    token: str,
    chatgpt_account_id: str | None = None,
) -> dict:
    """Call ChatGPT Codex usage API for an isolated Codex account (fail-closed egress).

    Enforces account existence, dashboard eligibility, account-specific disable/ban
    latch, non-empty isolated residential proxy (``trust_env=False``), and
    ``verify_provider_egress`` before issuing any HTTP request. Ban classification
    trips ONLY this account's latch (``account:<account_id>``), never personal ``codex``.
    """
    import httpx
    from app.provider_accounts import (
        ProviderAccountError,
        get_provider_account,
        is_provider_account_disabled,
        resolve_account_proxy_url,
    )
    from app.provider_safety import (
        EgressSafetyError,
        ProviderDisabledError,
        classify_and_trip_if_banned,
        verify_provider_egress,
    )

    account = get_provider_account(account_id)
    if (
        account is None
        or account.provider != "codex"
        or not account.allow_dashboard
        or account.disabled
        or is_provider_account_disabled(account_id)
    ):
        raise ProviderDisabledError(
            f"Isolated Codex account 'account:{account_id}' is not configured or disabled"
        )
    try:
        proxy = resolve_account_proxy_url(account)
    except ProviderAccountError as exc:
        raise EgressSafetyError(f"account:{account_id}: {exc}") from exc
    if not proxy:
        raise EgressSafetyError(
            f"account:{account_id}: residential proxy is required but not configured"
        )
    await verify_provider_egress("codex", account_id=account_id, proxy_url=proxy)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if chatgpt_account_id:
        headers["ChatGPT-Account-Id"] = chatgpt_account_id
    async with httpx.AsyncClient(timeout=10, proxy=proxy, trust_env=False) as client:
        resp = await client.get(
            _CODEX_USAGE_URL,
            headers=headers,
        )
        if resp.status_code == 401:
            raise PermissionError("token_expired")
        if resp.status_code == 429:
            raise RuntimeError("rate_limited")
        if resp.status_code >= 400:
            classify_and_trip_if_banned(
                "codex",
                status_code=resp.status_code,
                payload=resp.text,
                account_id=account_id,
            )
        resp.raise_for_status()
        normalized = _normalize_isolated_codex_usage(resp.json())
        if not normalized:
            raise RuntimeError("empty usage response")
        return normalized


def _dashboard_antigravity_account():
    return _first_dashboard_account("antigravity")


def _isolated_antigravity_cache(account) -> dict:
    # A config change during an HTTP request must not populate another login's cache.
    return _isolated_antigravity_usage_cache.setdefault(
        (account.account_id, account.auth_home),
        {"data": None, "ts": 0.0, "error": None, "failed_at": 0.0},
    )


def _isolated_antigravity_payload(account, cache: dict) -> dict | None:
    data = cache.get("data")
    if not data:
        return None
    label = profile_label(account.provider, account.badge, account.display_name)
    primary_win = (
        data.get("five_hour")
        or data.get("seven_day")
        or data.get("third_party_five_hour")
        or data.get("third_party_seven_day")
        or {}
    )
    return {
        **data,
        "profile_id": account.account_id,
        "display_name": account.display_name,
        "badge": account.badge,
        "label": label,
        "resets_at": primary_win.get("resets_at") if isinstance(primary_win, dict) else None,
        "fetched_at": cache["ts"],
    }


async def _fetch_antigravity_account_usage(account) -> dict | None:
    from app.backend_antigravity import probe_isolated_antigravity_quota

    return await probe_isolated_antigravity_quota(account)


async def _refresh_isolated_antigravity_usage(account, cache: dict) -> tuple[bool, bool]:
    """Return whether a probe was attempted and whether a fresh observation was obtained."""
    try:
        data = await _fetch_antigravity_account_usage(account)
        if data is None:
            cache.update(error="no OAuth credentials", failed_at=time.time())
            _warn_once(
                "isolated_antigravity_no_creds",
                "Isolated Antigravity usage unavailable: no OAuth credentials",
            )
            return False, False
        if not isinstance(data, dict) or not profile_windows(account.provider, data):
            raise RuntimeError("empty usage response")
    except Exception as exc:
        cache.update(
            error=_sanitize_usage_error(exc, "", redact=(account.auth_home, account.proxy_url)),
            failed_at=time.time(),
        )
        logger.warning("Isolated Antigravity usage fetch failed: %s", cache["error"])
        return True, False
    cache.update(data=data, ts=time.time(), error=None, failed_at=0.0)
    _stale_logged.discard("isolated_antigravity_no_creds")
    return True, True


def _normalize_codex_window(window: dict | None) -> dict | None:
    if not isinstance(window, dict):
        return None
    used = window.get("usedPercent")
    if used is None:
        used = window.get("used_percent")
    duration = window.get("windowDurationMins")
    if duration is None:
        duration = window.get("window_minutes")
    if (isinstance(used, bool) or not isinstance(used, (int, float))
            or not math.isfinite(used) or used < 0 or isinstance(duration, bool)
            or not isinstance(duration, int) or duration <= 0):
        return None
    resets_at = window.get("resetsAt")
    if resets_at is None:
        resets_at = window.get("resets_at")
    reset_iso = None
    if isinstance(resets_at, str) and resets_at.strip():
        reset_iso = resets_at.strip()
    elif (not isinstance(resets_at, bool) and isinstance(resets_at, (int, float))
            and math.isfinite(resets_at) and resets_at > 0):
        try:
            reset_iso = datetime.fromtimestamp(resets_at, timezone.utc).isoformat().replace("+00:00", "Z")
        except (ValueError, OSError, OverflowError):
            pass  # Optional malformed reset does not discard otherwise known usage.
    utilization = max(0, min(100, used))
    return {
        "utilization": int(utilization) if float(utilization).is_integer() else utilization,
        "window_minutes": duration,
        "resets_at": reset_iso,
    }


def _normalize_codex_usage(result: dict) -> dict:
    by_limit = result.get("rateLimitsByLimitId") or result.get("rate_limits_by_limit_id") or {}
    limits = by_limit.get("codex") or result.get("rateLimits") or result.get("rate_limits")
    if not isinstance(limits, dict):
        limits = result if ("primary" in result or "secondary" in result) else {}
    credits = limits.get("credits") or {}
    reset_credits = result.get("rateLimitResetCredits") or result.get("rate_limit_reset_credits") or {}
    has_credits = credits.get("hasCredits")
    if has_credits is None:
        has_credits = credits.get("has_credits")
    usage = {
        "plan_type": limits.get("planType") or limits.get("plan_type"),
        "primary": _normalize_codex_window(limits.get("primary")),
        "secondary": _normalize_codex_window(limits.get("secondary")),
        "credits": {
            "has_credits": bool(has_credits),
            "unlimited": bool(credits.get("unlimited")),
            "balance": credits.get("balance"),
        },
        "reset_credits": reset_credits.get("availableCount", reset_credits.get("available_count", 0)),
        "raw_payload": result,
    }
    spark_limits = by_limit.get("codex_bengalfox")
    if isinstance(spark_limits, dict):
        usage["spark"] = {
            "limit_id": "codex_bengalfox",
            "plan_type": spark_limits.get("planType") or spark_limits.get("plan_type"),
            "primary": _normalize_codex_window(spark_limits.get("primary")),
            "secondary": _normalize_codex_window(spark_limits.get("secondary")),
        }
    return usage


def record_codex_rate_limits(rate_limits: dict) -> None:
    """Piggyback Codex subscription quota windows from local rollout JSONL (0 spawns, 0 HTTP)."""
    if not isinstance(rate_limits, dict):
        return
    normalized = _normalize_codex_usage(rate_limits)
    if normalized.get("primary") is None and normalized.get("secondary") is None:
        return
    _codex_usage_cache["data"] = normalized
    _codex_usage_cache["ts"] = time.time()
    _codex_usage_cache["failed_at"] = 0.0


def _normalize_grok_usage(result: dict) -> dict | None:
    config = result.get("config")
    if not isinstance(config, dict):
        return None
    period = config.get("currentPeriod")
    used = config.get("creditUsagePercent")
    if (
        not isinstance(period, dict)
        or period.get("type") != "USAGE_PERIOD_TYPE_WEEKLY"
        or not isinstance(used, (int, float))
        or isinstance(used, bool)
    ):
        return None
    try:
        start = datetime.fromisoformat(str(period["start"]).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(period["end"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        return None
    if start.tzinfo is None or end.tzinfo is None:
        return None
    duration_seconds = (end - start).total_seconds()
    if duration_seconds <= 0 or duration_seconds % 60:
        return None
    utilization = max(0, min(100, used))
    reset_iso = end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "plan_type": result.get("subscription_tier"),
        "primary": {
            "utilization": int(utilization) if float(utilization).is_integer() else utilization,
            "window_minutes": int(duration_seconds // 60),
            "resets_at": reset_iso,
        },
        "secondary": None,
    }


async def _fetch_grok_usage(token: str) -> dict | None:
    """Read the weekly credits view exposed by the Grok CLI billing backend."""
    import httpx
    from app.provider_safety import (
        classify_and_trip_if_banned,
        resolve_provider_proxy,
        verify_provider_egress,
    )

    await verify_provider_egress("grok")
    proxy = resolve_provider_proxy("grok")
    client_kwargs: dict = {"timeout": 10}
    if proxy:
        client_kwargs["proxy"] = proxy
        client_kwargs["trust_env"] = False
    async with httpx.AsyncClient(**client_kwargs) as client:
        resp = await client.get(
            "https://cli-chat-proxy.grok.com/v1/billing",
            params={"format": "credits"},
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
        )
        if resp.status_code == 401:
            raise PermissionError("token_expired")
        if resp.status_code >= 400:
            classify_and_trip_if_banned("grok", status_code=resp.status_code, payload=resp.text)
        resp.raise_for_status()
        return _normalize_grok_usage(resp.json())


def _claude_window_minutes(window_id: str) -> int | None:
    if not isinstance(window_id, str):
        return None
    if window_id == "five_hour" or window_id.startswith("five_hour_"):
        return 300
    if window_id == "seven_day" or window_id.startswith("seven_day_"):
        return 10080
    return None


def _provider_reset_iso(value: object) -> str | None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        return None
    try:
        return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
    except (OSError, OverflowError, ValueError):
        return None


def _provider_usage_snapshot(
    anthropic: dict | None,
    codex: dict | None,
    grok: dict | None = None,
    antigravity: dict | None = None,
    antigravity_5h: dict | None = None,
    isolated_claude: dict | None = None,
    isolated_codex: dict | None = None,
    isolated_antigravity: dict | None = None,
) -> dict:
    """Normalize provider-specific limits into one history/chart contract."""
    providers = {}
    anthropic_windows = []
    for window_id, label, minutes in (
        ("five_hour", "5h", 300),
        ("seven_day", "7d", 10080),
    ):
        window = (anthropic or {}).get(window_id)
        if not isinstance(window, dict) or not isinstance(window.get("utilization"), (int, float)):
            continue
        anthropic_windows.append({
            "id": window_id,
            "label": label,
            "utilization": window["utilization"],
            "window_minutes": minutes,
            "resets_at": window.get("resets_at"),
        })
    raw_event = (anthropic or {}).get("rate_limit_event")
    event_windows = raw_event.get("unifiedWindows") if isinstance(raw_event, dict) else None
    if isinstance(event_windows, dict):
        known = {window["id"] for window in anthropic_windows}
        for window_id, value in event_windows.items():
            minutes = _claude_window_minutes(window_id)
            if window_id in known or minutes is None or not isinstance(value, dict):
                continue
            utilization = value.get("utilization")
            if (
                isinstance(utilization, bool)
                or not isinstance(utilization, (int, float))
                or not math.isfinite(utilization)
                or not 0 <= utilization <= 1
            ):
                continue
            reset_iso = _provider_reset_iso(value.get("resetsAt"))
            anthropic_windows.append({
                "id": window_id,
                "label": _usage_window_label(minutes),
                "utilization": utilization * 100,
                "window_minutes": minutes,
                "resets_at": reset_iso,
                "raw_payload": value,
            })
    if anthropic_windows:
        providers["anthropic"] = {
            "label": "Claude", "windows": anthropic_windows,
            "raw_payload": (anthropic or {}).get("raw_payload", anthropic),
        }
        if (anthropic or {}).get("rate_limit_event") is not None:
            providers["anthropic"]["rate_limit_event"] = (anthropic or {})["rate_limit_event"]

    fable = next(
        (
            limit for limit in (anthropic or {}).get("limits", [])
            if (
                isinstance(limit, dict)
                and limit.get("kind") == "weekly_scoped"
                and str(limit.get("scope_model_display_name", "")).casefold() == "fable"
                and isinstance(limit.get("percent"), (int, float))
                and not isinstance(limit.get("percent"), bool)
            )
        ),
        None,
    )
    if fable is not None:
        providers["anthropic_fable"] = {
            "label": "Claude Fable",
            "windows": [{
                "id": "weekly_scoped",
                "label": "7d",
                "utilization": fable["percent"],
                "window_minutes": 10080,
                "resets_at": fable.get("resets_at"),
            }],
        }

    for provider, data in (
        ("claude", isolated_claude),
        ("codex", isolated_codex),
        ("antigravity", isolated_antigravity),
    ):
        if data and (windows := profile_windows(provider, data)):
            providers[f"isolated_{provider}"] = {
                "label": profile_label(provider, data.get("badge"), data.get("display_name")),
                "profile_id": data.get("profile_id"),
                "windows": windows,
            }

    for provider_id, label, usage in (
        ("codex", "Codex", codex),
        ("codex_spark", "Codex Spark", (codex or {}).get("spark")),
        ("grok", "Grok", grok),
    ):
        windows = []
        for window_id in ("primary", "secondary"):
            window = (usage or {}).get(window_id)
            if not isinstance(window, dict) or not isinstance(window.get("utilization"), (int, float)):
                continue
            minutes = window.get("window_minutes")
            if not isinstance(minutes, int) or minutes <= 0:
                continue
            windows.append({
                "id": window_id,
                "label": _usage_window_label(minutes),
                "utilization": window["utilization"],
                "window_minutes": minutes,
                "resets_at": window.get("resets_at"),
            })
        if windows:
            providers[provider_id] = {
                "label": label,
                "plan_type": (usage or {}).get("plan_type"),
                "windows": windows,
            }
            if provider_id == "codex" and (usage or {}).get("raw_payload") is not None:
                providers[provider_id]["raw_payload"] = (usage or {}).get("raw_payload")
    from app.backend_antigravity import quota_providers

    providers.update(quota_providers(antigravity, antigravity_5h))
    return providers


def _apply_claude_rate_limit_event(data: dict | None, event: dict) -> dict | None:
    """Merge current CLI windows without rounding away its fractional utilization."""
    if not isinstance(data, dict):
        return data
    raw = event.get("raw")
    if not isinstance(raw, dict):
        return data
    windows = raw.get("unifiedWindows")
    if not isinstance(windows, dict):
        windows = {}
    else:
        windows = dict(windows)
    rate_type = raw.get("rateLimitType") or event.get("rate_limit_type")
    if rate_type and rate_type not in windows and raw.get("utilization") is not None:
        windows[rate_type] = {
            "utilization": raw.get("utilization"),
            "resetsAt": raw.get("resetsAt", event.get("resets_at")),
        }
    result = dict(data)
    for window_id, value in windows.items():
        if _claude_window_minutes(window_id) is None or not isinstance(value, dict):
            continue
        utilization = value.get("utilization")
        if (
            isinstance(utilization, bool)
            or not isinstance(utilization, (int, float))
            or not math.isfinite(utilization)
            or not 0 <= utilization <= 1
        ):
            continue
        window = dict(result.get(window_id) or {})
        window["utilization"] = utilization * 100
        reset_iso = _provider_reset_iso(value.get("resetsAt"))
        if reset_iso:
            window["resets_at"] = reset_iso
        window["raw_payload"] = value
        result[window_id] = window
    result["rate_limit_event"] = raw
    result["rate_limit_event_id"] = event.get("event_id")
    return result


def record_claude_rate_limit_event(event: dict) -> None:
    """Keep the latest SDK event available to `/api/usage`, quota gates and snapshots."""
    observed_at = time.time()
    _usage_cache["rate_limit_event"] = {"event": event, "ts": observed_at}
    _usage_cache["data"] = _apply_claude_rate_limit_event(
        _usage_cache.get("data"), event,
    )
    _usage_cache["ts"] = observed_at


def _latest_claude_data(data: dict | None, now: float | None = None) -> dict | None:
    record = _usage_cache.get("rate_limit_event")
    if not isinstance(record, dict):
        return data
    timestamp = record.get("ts")
    checked_at = time.time() if now is None else now
    if (
        isinstance(timestamp, bool)
        or not isinstance(timestamp, (int, float))
        or not 0 <= checked_at - timestamp < _USAGE_CACHE_TTL
    ):
        return data
    return _apply_claude_rate_limit_event(data, record.get("event") or {})


async def _fetch_codex_usage() -> dict:
    """Read ChatGPT subscription limits through Codex's local app-server protocol."""
    import signal
    from app.backend_codex import CODEX_BIN
    from app.provider_safety import (
        build_provider_env,
        classify_and_trip_if_banned,
        verify_provider_egress,
    )

    await verify_provider_egress("codex")
    env = build_provider_env("codex")
    proc = await asyncio.create_subprocess_exec(
        CODEX_BIN, "app-server",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )

    async def send(message: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write((json.dumps(message) + "\n").encode())
        await proc.stdin.drain()

    try:
        await send({
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "orchestra", "title": "Orchestra", "version": "1"},
                "capabilities": None,
            },
        })
        assert proc.stdout is not None
        init = json.loads((await asyncio.wait_for(proc.stdout.readline(), timeout=5)).decode())
        if init.get("id") != 1 or init.get("error"):
            classify_and_trip_if_banned("codex", payload=init.get("error"))
            raise RuntimeError(f"Codex app-server initialization failed: {init.get('error', 'invalid response')}")

        await send({"method": "initialized"})
        await send({"id": 2, "method": "account/rateLimits/read", "params": None})
        async with asyncio.timeout(10):
            while line := await proc.stdout.readline():
                response = json.loads(line)
                if response.get("id") != 2:
                    continue
                if response.get("error"):
                    classify_and_trip_if_banned("codex", payload=response.get("error"))
                    raise RuntimeError(f"Codex rate limit fetch failed: {response['error']}")
                return _normalize_codex_usage(response.get("result") or {})
        raise RuntimeError("Codex app-server closed without a rate limit response")
    finally:
        if proc.stdin:
            proc.stdin.close()
        pid = getattr(proc, "pid", None)
        if proc.returncode is None:
            if isinstance(pid, int) and pid > 0:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pid, signal.SIGTERM)
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=1)
        except asyncio.TimeoutError:
            if isinstance(pid, int) and pid > 0:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pid, signal.SIGKILL)
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()


def _cost_cached_for(r) -> float:
    """Cached cost recomputed from RAW tokens + current TOKEN_PRICES, so a price
    change reprices history. Fallback to stored cost_usd_cached when we can't
    recompute because prices are absent or turn history is incomplete."""
    from app.models import TOKEN_PRICES, calculate_cached_cost_usd

    stored = r["cost_usd_cached"] or 0
    prices = TOKEN_PRICES.get(r["model"])
    if not prices or "cache_read_multiplier" not in prices:
        return stored

    # Session token totals and turn_usage rows aggregate multiple API requests,
    # so neither can safely reconstruct Haiku's per-request prompt tier.
    if prices["prompt_price_threshold"]:
        return stored
    cache_read = r["total_cache_read_tokens"] or 0
    cache_create = r["total_cache_create_tokens"] or 0
    if cache_read == 0 and cache_create == 0:
        return stored
    return calculate_cached_cost_usd(
        r["model"],
        input_tokens=r["total_input_tokens"] or 0,
        output_tokens=r["total_output_tokens"] or 0,
        cache_read_tokens=cache_read,
        cache_write_5m_tokens=0,
        cache_write_1h_tokens=cache_create,
    ) or 0.0


def _get_agents_cost(*, include_agents: bool = True) -> dict:
    """Stream signed totals and count positive sessions before rounding."""
    from array import array

    from app.db import _conn

    # Preserve both ordered Python sums at rounding boundaries. A packed
    # column of SQLite REALs avoids retaining rows or sorting sessions twice.
    costs = array("d")
    agents = []
    count = 0
    with _conn() as c:
        columns = "name, " if include_agents else ""
        rows = c.execute(
            f"SELECT {columns}model, cost_usd, cost_usd_cached, "
            "total_input_tokens, total_output_tokens, "
            "total_cache_read_tokens, total_cache_create_tokens "
            "FROM sessions ORDER BY cost_usd DESC"
        )

        def cached_costs():
            nonlocal count
            for row in rows:
                cached = _cost_cached_for(row)
                cost = row["cost_usd"]
                if cost is not None:
                    costs.append(cost)
                if cost is not None and cost > 0:
                    count += 1
                    if include_agents:
                        agents.append({
                            "name": row["name"], "cost_usd": round(cost, 4),
                            "cost_usd_cached": round(cached, 4), "model": row["model"],
                        })
                yield cached

        total_cached = sum(cached_costs())
    return {
        "total_cost_usd": round(sum(costs), 4),
        "total_cost_usd_cached": round(total_cached, 4),
        "agents_count": count,
        **({"agents": agents} if include_agents else {}),
    }


def _get_voice_cost_usd() -> float:
    from app.db import voice_cost_total_usd
    return voice_cost_total_usd()


def _yesterday_utc() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")


async def _maybe_refresh_openrouter_reconciliation() -> None:
    """Обновить сверку «вчера: провайдер vs локальный счёт» с учётом TTL.

    Сеть — только здесь, в to_thread: sync-читалка `_get_openrouter_usage`
    вызывается и вне event loop, поэтому сама сети не касается.
    """
    from app import openrouter_activity, openrouter_counter

    now = time.time()
    cache = _or_reconcile_cache
    if cache["data"] is not None and (now - cache["ts"]) < _OR_RECONCILE_TTL:
        return
    if cache["data"] is None and (now - cache.get("failed_at", 0.0)) < _OR_RECONCILE_FAILURE_TTL:
        return
    day = _yesterday_utc()
    try:
        result = await asyncio.to_thread(openrouter_activity.fetch_day_sync, day)
    except Exception as e:
        result = {"available": False, "reason": f"fetch error: {e}"}
    if not result.get("available"):
        cache["data"] = None
        cache["ts"] = 0.0
        cache["failed_at"] = now
        return
    local_count = max(openrouter_counter.local_day_count(day), 0)
    cache["data"] = openrouter_activity.reconcile(
        day,
        int(result["requests"]),
        local_count,
        openrouter_counter.status_breakdown(day),
    )
    cache["ts"] = now
    cache["failed_at"] = 0.0


def _get_openrouter_usage() -> dict:
    """Ветка OpenRouter для /api/usage (#368). Сломанный счётчик →
    available False, НИКОГДА ноль: ноль читается как «квота свободна»."""
    from app import openrouter_counter

    try:
        daily = openrouter_counter.today_count()
        minute = openrouter_counter.minute_count()
        healthy = openrouter_counter.healthy()
    except Exception as e:
        return {"available": False, "reason": f"counter error: {e}"}
    if not healthy or daily < 0 or minute < 0:
        return {"available": False, "reason": "openrouter counter unhealthy"}
    return {
        "available": True,
        "source": "local",
        "daily": {"count": daily, "limit": _OPENROUTER_DAILY_LIMIT},
        "minute": {"count": minute, "limit": _OPENROUTER_MINUTE_LIMIT, "window_sec": 60},
        "reconciliation": _or_reconcile_cache["data"],
    }


def _antigravity_quota_decisions(providers, timestamps, *, now, policy, activity_by_provider=None):
    from app.backend_antigravity import QUOTA_BUCKETS
    from app.quota_gate import evaluate_worker_admission

    representatives = ("agy-helium", "agy-argon", "agy-opus")
    for (bucket, label, weekly_key, short_key), model in zip(QUOTA_BUCKETS, representatives):
        for key, window in ((weekly_key, "7d"), (short_key, "5h")):
            if bucket == "antigravity_argon" and window == "5h" and not any(
                item.get("id") == key for item in providers.get(bucket, {}).get("windows", [])
            ):
                continue
            decision = evaluate_worker_admission(
                model, providers, timestamps, now=now, policy=policy,
                activity_by_provider=activity_by_provider,
                _include_alternatives=False, _window=window,
            )
            yield bucket, label, key, window, decision


def _antigravity_headroom(decision):
    if decision.utilization is None or decision.state == "unknown":
        return None
    ceiling = decision.hard_limit_pct
    if decision.limit_pct is not None:
        ceiling = min(ceiling, decision.limit_pct)
    return round(ceiling - decision.utilization, 2)


def publish_antigravity_quota(weekly, short, observed, *, generation=None) -> None:
    from app.db import usage_save_snapshot
    from app.provider_safety import record_provider_quota_observation

    cache = _antigravity_usage_cache
    if not _finite_number(observed) or float(observed) <= 0:
        return
    observed_ts = float(observed)
    # 10us tolerance absorbs SQLite ISO microsecond roundtrip after restart hydration
    # without suppressing distinct observations.
    if observed_ts <= float(cache.get("ts") or 0.0) + 1e-5:
        return
    providers = _provider_usage_snapshot(None, None, None, weekly, short)
    if not providers:
        return
    usage_save_snapshot(
        None, None, "", "", sum(s.cost_usd for s in manager.sessions.values()),
        sum(s.status.value == "running" for s in manager.sessions.values()),
        providers=providers, observed_at=observed_ts,
    )
    cache.update(
        data=weekly, five_hour=short, ts=observed_ts, failed_at=0.0, generation=generation,
    )
    record_provider_quota_observation("antigravity", observed_ts)


def _publish_external_mux_quota_snapshot(snap: object, *, now: float | None = None) -> bool:
    """Persist a fresh quota observation from standalone agy-acp-mux into usage_snapshots.

    Under PR-2B lock-free isolation, standalone agy-acp-mux keeps quota in memory only
    and never writes orchestra.db. orchestra.service owns persisting new observations
    using mux's original observation timestamp (never re-stamping stale/cached data).
    """
    from app.quota_gate import ANTIGRAVITY_IDLE_MAX_AGE

    if not isinstance(snap, dict):
        return False
    raw_ts = snap.get("ts")
    if not _finite_number(raw_ts) or float(raw_ts) <= 0:
        return False
    observed = float(raw_ts)
    now_ts = time.time() if now is None else float(now)
    if observed > now_ts + 60.0 or (now_ts - observed) >= ANTIGRAVITY_IDLE_MAX_AGE:
        return False
    hydrate_antigravity_quota()
    cache = _antigravity_usage_cache
    if observed <= float(cache.get("ts") or 0.0) + 1e-5:
        return False
    weekly = snap.get("data") if isinstance(snap.get("data"), dict) else None
    short = snap.get("five_hour") if isinstance(snap.get("five_hour"), dict) else None
    if not _provider_usage_snapshot(None, None, None, weekly, short):
        return False
    generation = snap.get("generation")
    try:
        publish_antigravity_quota(weekly, short, observed, generation=generation)
        return True
    except (OSError, sqlite3.Error) as error:
        logger.warning(
            "Could not persist external mux Antigravity quota (%s)", type(error).__name__,
        )
        cache.update(
            data=weekly or cache.get("data"),
            five_hour=short or cache.get("five_hour"),
            ts=observed,
            failed_at=0.0,
            generation=generation,
        )
        return False


async def _sync_external_mux_antigravity_quota(*, timeout: float = 5.0) -> bool:
    """Passively pull cached quota from standalone agy-acp-mux (refresh=False, zero probes)."""
    from app.acp_mux_client import AcpMuxClient, external_acp_mux_enabled
    from app.backend_antigravity import canonical_profile

    if is_provider_disabled("antigravity") or not external_acp_mux_enabled():
        return False
    async with _quota_refresh_locks["antigravity"]:
        if is_provider_disabled("antigravity") or not external_acp_mux_enabled():
            return False
        client = AcpMuxClient(canonical_profile())
        try:
            async with asyncio.timeout(timeout):
                await client.connect()
                snap = await client.quota_snapshot(refresh=False)
            return _publish_external_mux_quota_snapshot(snap)
        except Exception as error:
            logger.debug(
                "Passive external mux Antigravity quota sync skipped (%s)", type(error).__name__,
            )
            return False
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass


def hydrate_antigravity_quota() -> None:
    from app.backend_antigravity import hydrate_antigravity_quota as hydrate

    hydrate(_antigravity_usage_cache)


async def _fetch_antigravity_usage():
    from app.backend_antigravity import probe_antigravity_quota

    return await probe_antigravity_quota()


async def _refresh_antigravity_usage(*, force_refresh=False) -> None:
    from app.acp_mux_client import external_acp_mux_enabled
    from app.backend_antigravity import QUOTA_CACHE_TTL, QUOTA_FORCE_COOLDOWN

    cache = _antigravity_usage_cache
    if is_provider_disabled("antigravity"):
        return
    async with _quota_refresh_locks["antigravity"]:
        if is_provider_disabled("antigravity"):
            return
        if external_acp_mux_enabled():
            hydrate_antigravity_quota()
            now = time.time()
            ttl = QUOTA_FORCE_COOLDOWN if force_refresh else QUOTA_CACHE_TTL
            if (now - cache.get("ts", 0.0) < ttl
                    or now - cache.get("failed_at", 0.0) < _USAGE_FAILURE_TTL
                    or now - cache.get("attempted_at", 0.0) < QUOTA_FORCE_COOLDOWN):
                return
            cache["attempted_at"] = now
            from app.acp_mux_client import AcpMuxClient
            from app.backend_antigravity import canonical_profile

            client = AcpMuxClient(canonical_profile())
            try:
                await client.connect()
                snap = await client.quota_snapshot(refresh=True, force=force_refresh)
                _publish_external_mux_quota_snapshot(snap)
            except Exception as error:
                cache["failed_at"] = time.time()
                logger.warning("Antigravity external mux quota refresh unavailable (%s)", type(error).__name__)
            finally:
                await client.disconnect()
            return
        now = time.time()
        ttl = QUOTA_FORCE_COOLDOWN if force_refresh else QUOTA_CACHE_TTL
        if (now - cache.get("ts", 0.0) < ttl
                or now - cache.get("failed_at", 0.0) < _USAGE_FAILURE_TTL
                or now - cache.get("attempted_at", 0.0) < QUOTA_FORCE_COOLDOWN):
            return
        cache["attempted_at"] = now
        try:
            result = await _fetch_antigravity_usage()
            if result is not None:
                publish_antigravity_quota(*result, time.time())
        except Exception as error:
            cache["failed_at"] = time.time()
            logger.warning("Antigravity quota observation unavailable (%s)", type(error).__name__)


def _profile_cache(account) -> dict:
    return {
        "claude": _isolated_cache,
        "codex": _isolated_codex_cache,
        "antigravity": _isolated_antigravity_cache,
    }[account.provider](account)


async def _refresh_dashboard_profiles(*, force: bool, required: str = "", snapshot: bool = False) -> None:
    """Sequential probes, shared across simultaneous dashboard and collector requests."""
    from app.provider_accounts import get_provider_account

    started = time.time()
    profiles = UsageProfiles()
    for pid, account in profiles.accounts.items():
        if required and required != profiles.keys[pid]:
            continue
        cache = _profile_cache(account)
        lock = cache.setdefault("lock", asyncio.Lock())
        async with lock:
            now = time.time()
            if force and max(cache["ts"], cache["failed_at"]) > started:
                # Another request covered this login while we waited. Never
                # authorize a forced refresh with the old value on failure.
                if required and cache["error"]:
                    raise RuntimeError(f"fresh {required} usage is unavailable")
                continue
            if not force:
                pending = snapshot and cache["ts"] > cache.get("persisted_ts", 0)
                if pending or (cache["data"] and now - cache["ts"] < _USAGE_CACHE_TTL):
                    continue
                if now - cache["failed_at"] < _USAGE_FAILURE_TTL:
                    if required:
                        raise RuntimeError(f"fresh {required} usage is unavailable")
                    continue
            # Another probe may have yielded while the registry or latch changed.
            if get_provider_account(pid) != account or not eligible(account):
                continue
            refresh = {
                "claude": _refresh_isolated_usage,
                "codex": _refresh_isolated_codex_usage,
                "antigravity": _refresh_isolated_antigravity_usage,
            }[account.provider]
            asked, fresh = await refresh(account, cache)
            cache["asked"] = asked
            if required and not fresh:
                raise RuntimeError(f"fresh isolated {FAMILIES[account.provider]} usage is unavailable: {cache['error']}")


def _append_profile_snapshots(providers: dict) -> list:
    profiles = UsageProfiles()
    pending = []
    for pid, account in profiles.accounts.items():
        cache = _profile_cache(account)
        persisted = cache.get("persisted_ts", 0)
        if cache["data"] and cache["ts"] > persisted:
            observed = cache["ts"]
            windows = profile_windows(account.provider, cache["data"])
            if not windows:
                continue
            record = {"windows": windows}
        elif cache.get("asked") and cache["failed_at"] > persisted:
            observed = cache["failed_at"]
            record = {"windows": [], "status": "unavailable", "error": cache["error"] or "no data"}
        else:
            continue
        providers[profiles.keys[pid]] = {
            "profile_id": pid, "label": profiles.labels[pid], "profile_ref": profile_ref(account),
            "observed_at": observed, **record,
        }
        pending.append((cache, observed))
    return pending


async def _load_profile_history(profiles: UsageProfiles) -> None:
    """Cache dashboard-only fallback separately from live quota and persistence state."""
    from app.db import latest_profile_observations

    now = time.time()
    missing = {}
    for pid, account in profiles.accounts.items():
        cache = _profile_cache(account)
        if not cache["data"] and now - cache.get("history_checked", 0) >= _USAGE_FAILURE_TTL:
            missing[pid] = cache
    if not missing:
        return
    try:
        found = await asyncio.to_thread(latest_profile_observations, profiles, set(missing), now)
    except sqlite3.Error as error:
        logger.warning("Profile history unavailable (%s)", type(error).__name__)
        return
    for pid, cache in missing.items():
        cache.update(history=found.get(pid), history_checked=now)


def _profile_dashboard_data(
    account,
    cache: dict,
    now: float,
    *,
    include_expired: bool = False,
) -> dict | None:
    observed = cache["ts"]
    windows = profile_windows(account.provider, cache["data"] or {})
    historical = not windows and cache.get("history")
    if historical:
        observed = historical["observed_at"]
        windows = historical["windows"]
    if not windows or not _finite_number(observed) or observed <= 0:
        return None
    active = current_windows(windows, observed, now)
    if not include_expired:
        if not active:
            return None
        payload_windows = window_data(active)
        resets_at = active[0]["resets_at"]
    else:
        if observed > now:
            return None
        active_ids = {win["id"] for win in active}
        payload_windows = {}
        for win in windows:
            if win["id"] in active_ids:
                payload_windows[win["id"]] = {
                    key: win[key] for key in ("utilization", "window_minutes", "resets_at")
                }
            else:
                payload_windows[win["id"]] = {
                    "expired": True,
                    "window_minutes": win["window_minutes"],
                    "resets_at": win["resets_at"],
                }
        resets_at = active[0]["resets_at"] if active else None
    stale = bool(historical or cache["error"] or now - observed >= _USAGE_CACHE_TTL)
    return {
        **payload_windows, "profile_id": account.account_id, "badge": account.badge,
        "label": profile_label(account.provider, account.badge, account.display_name),
        "resets_at": resets_at,
        "display_name": account.display_name, "fetched_at": observed, "stale": stale,
        "stale_reason": (cache["error"] or "last known observation") if stale else None,
    }


async def _dashboard_profile_usage(
    required: str,
    force: bool,
    include_expired: bool = False,
    *,
    cache_only: bool = False,
) -> tuple[dict, UsageProfiles]:
    if not cache_only:
        await _refresh_dashboard_profiles(force=force, required=required)
    if not required and is_owner_mode():
        await _load_profile_history(await asyncio.to_thread(UsageProfiles))
    # Check eligibility and auth homes again after all I/O, including history.
    profiles = await asyncio.to_thread(UsageProfiles)
    result = {"quota_profiles": [], "isolated_antigravity_observed_at": None}
    for family in FAMILIES:
        key = f"isolated_{family}"
        result.update({key: None, key + "_configured": False, key + "_error": None, key + "_label": None})
    now = time.time()
    for pid, account in profiles.accounts.items():
        cache = _profile_cache(account)
        key = profiles.keys[pid]
        result["quota_profiles"].append({
            "profile_id": pid, "provider": account.provider, "label": profiles.labels[pid],
            "history_provider": key,
            "data": _profile_dashboard_data(account, cache, now, include_expired=include_expired),
            "error": cache["error"],
        })
        if key == f"isolated_{account.provider}":
            payload = {
                "claude": _isolated_payload,
                "codex": _isolated_codex_payload,
                "antigravity": _isolated_antigravity_payload,
            }[account.provider]
            result.update({key: payload(account, cache), key + "_configured": True,
                           key + "_error": cache["error"], key + "_label": profiles.labels[pid]})
            if account.provider == "antigravity":
                result["isolated_antigravity_observed_at"] = cache["ts"] or None
    return result, profiles


async def _get_usage_data(
    *,
    projection: Literal["full", "header", "card"] = "full",
    force_refresh: bool = False,
    required_provider: str = "",
    cache_only: bool = False,
) -> dict:
    now = time.time()

    # Read one consistent set of flags for a cache-only response. Live probes
    # recheck admission individually since earlier probes can take seconds.
    disabled = await asyncio.to_thread(list_disabled_providers) if cache_only else None

    async def blocked(provider: str) -> bool:
        if disabled is not None:
            return provider in disabled
        return await asyncio.to_thread(is_provider_disabled, provider)

    if not cache_only and not required_provider and not await blocked("harness"):
        await _maybe_refresh_openrouter_reconciliation()

    claude_disabled = await blocked("claude")
    anthropic_data = None
    anthropic_fetched = False
    skip_anthropic_refresh = bool(required_provider) and required_provider != "anthropic"
    if claude_disabled:
        anthropic_data = None
    elif cache_only or skip_anthropic_refresh:
        anthropic_data = _usage_cache["data"]
    elif (
        not force_refresh
        and _usage_cache["data"]
        and (now - _usage_cache["ts"]) < _USAGE_CACHE_TTL
    ):
        anthropic_data = _usage_cache["data"]
    elif (
        not force_refresh
        and (now - _usage_cache.get("failed_at", 0.0)) < _USAGE_FAILURE_TTL
    ):
        anthropic_data = _usage_cache["data"]
    else:
        token, _tier = _read_oauth_credentials()
        if token:
            try:
                anthropic_data = await _fetch_anthropic_usage(token)
                anthropic_fetched = True
                _usage_cache["error"] = None
                _usage_cache["failed_at"] = 0.0
                _stale_logged.discard("anthropic_token")
            except PermissionError:
                _usage_cache["error"] = ANTHROPIC_TOKEN_STALE_REASON
                _usage_cache["failed_at"] = now
                _warn_once("anthropic_token", ANTHROPIC_TOKEN_STALE_REASON)
            except Exception as error:
                _usage_cache["failed_at"] = now
                logger.warning(f"Anthropic usage fetch failed: {error}")
        else:
            _usage_cache["failed_at"] = now
            logger.warning("Anthropic usage unavailable: no OAuth credentials")

        if anthropic_data is None:
            anthropic_data = _usage_cache["data"]
        if required_provider == "anthropic" and not anthropic_fetched:
            raise RuntimeError(
                "fresh Anthropic usage is unavailable"
                + (f": {_usage_cache['error']}" if _usage_cache.get("error") else "")
            )
        if anthropic_fetched:
            _usage_cache["data"] = anthropic_data
            _usage_cache["ts"] = now
            _save_usage_cache()

    codex_disabled = await blocked("codex")
    codex_fetched = False
    skip_codex_refresh = bool(required_provider) and required_provider not in {
        "codex", "codex_spark",
    }
    if codex_disabled:
        codex_data = None
    elif cache_only or skip_codex_refresh:
        codex_data = _codex_usage_cache["data"]
    elif (
        not force_refresh
        and _codex_usage_cache["data"]
        and (now - _codex_usage_cache["ts"]) < _USAGE_CACHE_TTL
    ):
        codex_data = _codex_usage_cache["data"]
    elif (
        not force_refresh
        and (now - _codex_usage_cache.get("failed_at", 0.0)) < _USAGE_FAILURE_TTL
    ):
        codex_data = _codex_usage_cache["data"]
    else:
        try:
            codex_data = await _fetch_codex_usage()
            codex_fetched = codex_data is not None
            if codex_fetched:
                _codex_usage_cache["data"] = codex_data
                _codex_usage_cache["ts"] = now
                _codex_usage_cache["failed_at"] = 0.0
            else:
                _codex_usage_cache["failed_at"] = now
                codex_data = _codex_usage_cache["data"]
        except Exception as e:
            _codex_usage_cache["failed_at"] = now
            logger.warning("Codex usage fetch failed: %r", e)
            codex_data = _codex_usage_cache["data"]
    if not codex_disabled and required_provider in {"codex", "codex_spark"} and not codex_fetched:
        raise RuntimeError("fresh Codex usage is unavailable")

    grok_disabled = await blocked("grok")
    grok_data = None
    grok_fetched = False
    skip_grok_refresh = bool(required_provider) and required_provider != "grok"
    if grok_disabled:
        grok_data = None
    elif cache_only or skip_grok_refresh:
        grok_data = _grok_usage_cache["data"]
    elif (
        not force_refresh
        and _grok_usage_cache["data"]
        and (now - _grok_usage_cache["ts"]) < _USAGE_CACHE_TTL
    ):
        grok_data = _grok_usage_cache["data"]
    elif (
        # Провал провайдера тоже кешируется (#197). Без этого протухший токен Grok стоил
        # 0.88 с ЖИВОГО сетевого вызова на КАЖДЫЙ `/api/usage`: ветка провала обнуляет
        # `ts`, а обнулённый `ts` не проходит проверку TTL никогда — то есть TTL для
        # сбойного провайдера не действовал вовсе. Замер: /api/usage 0.88-1.21 с при
        # /api/models 0.002 с. Окно короче успеха: токен могут починить в любой момент,
        # и ждать полные 5 минут после починки незачем.
        not force_refresh
        # `.get`, а не `[...]`: словарь целиком подменяется извне (session_turns и тесты),
        # и жёсткий ключ уронил бы `/api/usage` на чужой подмене без этого поля.
        and (now - _grok_usage_cache.get("failed_at", 0.0)) < _USAGE_FAILURE_TTL
    ):
        grok_data = _grok_usage_cache["data"]
    else:
        token = _read_grok_token()
        if token:
            try:
                grok_data = await _fetch_grok_usage(token)
                grok_fetched = grok_data is not None
            except PermissionError:
                logger.warning("Grok usage unavailable: OAuth token expired")
            except Exception as error:
                logger.warning(f"Grok usage fetch failed: {error}")
        else:
            logger.warning("Grok usage unavailable: no OAuth credentials")
        if grok_fetched:
            _grok_usage_cache["data"] = grok_data
            _grok_usage_cache["ts"] = now
            _grok_usage_cache["failed_at"] = 0.0
        elif required_provider == "grok" or not required_provider:
            # `data=None, ts=0` сохраняем: «данных по Grok нет» должно оставаться видимым,
            # подставлять вместо этого вчерашние проценты нельзя. Кешируется только САМ
            # ФАКТ провала — чтобы не ходить в сеть за тем же отказом каждую секунду.
            _grok_usage_cache["data"] = None
            _grok_usage_cache["ts"] = 0.0
            _grok_usage_cache["failed_at"] = now
    if not grok_disabled and required_provider == "grok" and not grok_fetched:
        raise RuntimeError("fresh Grok usage is unavailable")

    if cache_only:
        profile_fields, profiles = await _dashboard_profile_usage("", False, cache_only=True)
    elif projection == "card":
        profile_fields, profiles = await _dashboard_profile_usage(required_provider, force_refresh, True)
    else:
        profile_fields, profiles = await _dashboard_profile_usage(required_provider, force_refresh)

    if not claude_disabled:
        anthropic_data = _latest_claude_data(anthropic_data)
    if anthropic_data is not None and not cache_only:
        _usage_cache["data"] = anthropic_data
    agy_disabled = await blocked("antigravity")
    agy = None if agy_disabled else _antigravity_usage_cache.get("data")
    agy_5h = None if agy_disabled else _antigravity_usage_cache.get("five_hour")
    from app.backend_antigravity import QUOTA_KEYS
    from app.provider_safety import get_antigravity_cooldown

    def _enrich_agy_window(win, default_minutes: int):
        if not isinstance(win, dict):
            return None
        out = dict(win)
        rem = out.get("remaining_fraction")
        if out.get("utilization") is None and _finite_number(rem):
            used = max(0.0, min(100.0, (1.0 - float(rem)) * 100.0))
            out["utilization"] = round(used, 2)
        if not out.get("resets_at") and out.get("reset_time"):
            out["resets_at"] = out["reset_time"]
        if not isinstance(out.get("window_minutes"), int) or out["window_minutes"] <= 0:
            out["window_minutes"] = default_minutes
        return out

    enriched_5h = (
        {key: _enrich_agy_window(val, 300) for key, val in agy_5h.items()}
        if isinstance(agy_5h, dict)
        else None
    )

    def read_local_usage():
        cooldown = None if agy_disabled else get_antigravity_cooldown()
        skip_harness = required_provider or (
            "harness" in disabled if disabled is not None else is_provider_disabled("harness")
        )
        fields = {
            "openrouter": None if skip_harness else _get_openrouter_usage(),
            "disabled_providers": disabled if disabled is not None else list_disabled_providers(),
            "quota_headroom": None if claude_disabled else _quota_headroom(anthropic_data),
            "orchestra": None,
            "voice_cost_usd": None,
        }
        # Provider observations and limit cards need no session billing history.
        if not required_provider and projection != "card":
            fields["orchestra"] = (
                _get_agents_cost(include_agents=False) if projection == "header" else _get_agents_cost()
            )
            fields["voice_cost_usd"] = round(_get_voice_cost_usd(), 4)
        return cooldown, fields

    agy_observed_at = None if agy_disabled else _antigravity_usage_cache.get("ts")
    cooldown, local = await asyncio.to_thread(read_local_usage)
    if projection == "card" and profiles.account_view_complete:
        # Keep the cache identity with the exact account view used for the payload.
        local["_card_profile_refs"] = tuple(sorted(profile_ref(account) for account in profiles.accounts.values()))
    return {
        "antigravity": {key: _enrich_agy_window((agy or {}).get(key), 10080) for key in QUOTA_KEYS},
        **({"antigravity_5h": enriched_5h} if isinstance(enriched_5h, dict) else {}),
        "antigravity_observed_at": agy_observed_at,
        "antigravity_cooldown": cooldown,
        "anthropic": anthropic_data,
        "anthropic_error": None if claude_disabled else _usage_cache.get("error"),
        **profile_fields,
        "codex": codex_data,
        "codex_error": None,
        "grok": grok_data,
        **local,
        # Единственное РЕАЛЬНОЕ число в этой панели (остальные — API-эквивалент).
        # Свободная строка, потому что тариф не выражается одним числом: "$200+$20/мес".
        # Не задано → фронт строку не рисует, чтобы не показывать устаревшую цену.
        "subscription_cost": os.getenv("SUBSCRIPTION_COST", ""),
    }


_HEADROOM_CACHE_TTL = 60.0
_headroom_cache_key = None
_headroom_cache_ts = 0.0
_headroom_cache_value = None


def _finite_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _quota_headroom(anthropic: dict | None) -> dict | None:
    """Реальный потолок 5h с учётом остатка недельного окна (#162)."""
    global _headroom_cache_key, _headroom_cache_ts, _headroom_cache_value
    from app.db import usage_exchange_rate

    five = (anthropic or {}).get("five_hour") or {}
    seven = (anthropic or {}).get("seven_day") or {}
    p5, p7 = five.get("utilization"), seven.get("utilization")
    cache_key = (p5, p7, five.get("resets_at"), seven.get("resets_at"))
    now = time.monotonic()
    if not _finite_number(p5) or not _finite_number(p7):
        _headroom_cache_key, _headroom_cache_ts, _headroom_cache_value = cache_key, now, None
        return None
    # 60s keeps the 22ms SQLite history scan off the frequently polled event loop.
    if cache_key == _headroom_cache_key and now - _headroom_cache_ts < _HEADROOM_CACHE_TTL:
        return _headroom_cache_value
    try:
        measured = usage_exchange_rate()
    except Exception as error:
        logger.warning("quota headroom: история недоступна — %s: %s",
                       type(error).__name__, error)
        measured = None
    if not measured or not _finite_number(measured.get("rate")) or measured["rate"] <= 0:
        _headroom_cache_key, _headroom_cache_ts, _headroom_cache_value = cache_key, now, None
        return None
    weekly_room = max(0.0, 100.0 - p7) / measured["rate"]
    visible = max(0.0, 100.0 - p5)
    available = min(visible, weekly_room)
    result = {
        "rate": round(measured["rate"], 4),
        "available_pct": round(available, 1),
        "locked_pct": round(visible - available, 1),
        "windows_left": round(weekly_room / 100.0, 2),
        "window_hours": measured["window_hours"],
        "sample_five_hour_pct": round(measured["five_hour_pct_sum"], 1),
    }
    _headroom_cache_key, _headroom_cache_ts, _headroom_cache_value = cache_key, now, result
    return result


_dashboard_refresh: asyncio.Task | None = None
_dashboard_refresh_started = 0.0
_dashboard_refresh_enabled: frozenset[str] = frozenset()


async def _refresh_dashboard_usage() -> None:
    try:
        await _refresh_antigravity_usage()
        # Populate provider caches with their existing TTLs and failure cooldowns.
        # The card projection skips billing, which each HTTP response reads fresh.
        await _get_usage_data(projection="card")
    except Exception:
        logger.exception("Dashboard provider refresh failed")


async def _schedule_dashboard_usage() -> None:
    global _dashboard_refresh, _dashboard_refresh_started, _dashboard_refresh_enabled
    caches = {"claude": _usage_cache, "codex": _codex_usage_cache, "grok": _grok_usage_cache}
    disabled = await asyncio.to_thread(list_disabled_providers)
    enabled = frozenset(caches).difference(disabled)
    loop = asyncio.get_running_loop()
    newly_enabled = enabled
    if _dashboard_refresh is not None and _dashboard_refresh.get_loop() is loop:
        newly_enabled = enabled - _dashboard_refresh_enabled
        # Remember a disable even during a flight that may skip that provider.
        _dashboard_refresh_enabled &= enabled
        if not _dashboard_refresh.done():
            return
        if not newly_enabled and loop.time() - _dashboard_refresh_started < 10:
            return
    _dashboard_refresh_enabled = enabled
    _dashboard_refresh_started = loop.time()
    _dashboard_refresh = loop.create_task(_refresh_dashboard_usage())
    # A timestamped observation, even an expired one, is immediately usable.
    # Give a cold start or re-enabled provider a bounded chance to populate
    # its first snapshot. A timeout must not cancel the shared refresh.
    if newly_enabled and all(not caches[name].get("ts") for name in newly_enabled):
        await asyncio.wait({_dashboard_refresh}, timeout=0.25)


@router.get("/api/usage")
async def get_usage(force_refresh: bool = False, request: Request = None, response: Response = None):
    """The dashboard header opts out of per-session rows. Details are the default."""
    if response is not None:
        response.headers.add_vary_header("X-Usage-Projection")
    if not is_owner_mode():
        return None
    header = request is not None and request.headers.get("X-Usage-Projection") == "header"
    if request is not None and not force_refresh:
        await _schedule_dashboard_usage()
        data = await _get_usage_data(projection="header" if header else "full", cache_only=True)
    else:
        await _refresh_antigravity_usage(force_refresh=force_refresh)
        data = await _get_usage_data(projection="header") if header else await _get_usage_data()
    return await asyncio.to_thread(_usage_response, data, tuple(manager.sessions.values()))


def _usage_response(data, sessions):
    from app.harness.gemini_web import pool_usage
    from app.quota_gate import quota_policy

    pool = pool_usage(sessions)
    if is_provider_disabled("antigravity"):
        return {**data, "gemini_web": pool, "antigravity_gate": {}}
    observation = _quota_observation_from_cache()
    agy_status = {
        key: {"state": decision.state, "headroom_pp": _antigravity_headroom(decision)}
        for _, _, key, _, decision in _antigravity_quota_decisions(
            observation["providers"], observation["observed_at_by_provider"],
            now=time.time(), policy=quota_policy(),
            activity_by_provider=observation.get("activity_by_provider"),
        )
    }
    return {**data, "gemini_web": pool, "antigravity_gate": agy_status}


@router.post("/api/usage/antigravity/refresh")
async def refresh_antigravity_quota():
    if not is_owner_mode():
        raise HTTPException(status_code=404, detail="not found")
    await _refresh_antigravity_usage(force_refresh=True)
    observation = _quota_observation_from_cache()
    return {
        "observed_at": observation["observed_at_by_provider"].get("antigravity_gemini"),
        "providers": {key: data for key, data in observation["providers"].items()
                      if key.startswith("antigravity_")},
    }


@router.get("/api/usage/hub")
async def get_usage_hub():
    if not is_owner_mode():
        raise HTTPException(status_code=404, detail="not found")
    from app.hub_usage import get_hub_usage

    return await get_hub_usage()


@router.get("/api/usage/hub-pool")
async def get_usage_hub_pool():
    """Remaining capacity of the relay hub pool (redacted; see app/hub_pool.py)."""
    if not is_owner_mode():
        raise HTTPException(status_code=404, detail="not found")
    from app.hub_pool import get_hub_pool

    return await get_hub_pool()


async def _read_card_usage() -> tuple[dict, tuple[str, ...] | None]:
    from app.hub_pool import cached_pool_capacity

    data = dict(await _get_usage_data(projection="card"))
    refs = data.pop("_card_profile_refs", None)
    if "quota_headroom" not in data:
        data["quota_headroom"] = await asyncio.to_thread(_quota_headroom, data.get("anthropic"))
    if capacity := cached_pool_capacity():
        data["relay_capacity"] = capacity
    return data, refs


async def _get_card_usage() -> dict:
    data, _ = await _read_card_usage()
    return data


@router.get("/api/usage/card")
async def get_usage_card():
    """Render the canonical `/limits` PNG for trusted local clients.

    The Telegram bridge and Kesha must not grow separate copies of the quota
    arithmetic or the HTML card: a visual that looks identical but was built
    from different numbers is worse than an explicit failure.
    """
    if not is_owner_mode():
        raise HTTPException(status_code=404, detail="not found")
    usage, refs = await _read_card_usage()
    from app.limits_card import limits_card_cache_scope, render_limits_card

    scope = limits_card_cache_scope.set(None if refs is None else ("http-usage-card", "owner", *refs))
    try:
        path = await render_limits_card(usage)
    finally:
        limits_card_cache_scope.reset(scope)
    return FileResponse(path, media_type="image/png", filename="limits.png")


async def current_provider_usage(
    *,
    provider: str = "",
    force_refresh: bool = False,
) -> dict:
    """Return the normalized provider windows used by scheduling and wake guards."""
    usage = await _get_usage_data(
        force_refresh=force_refresh,
        required_provider=provider if force_refresh else "",
    )
    return _provider_usage_snapshot(
        usage.get("anthropic"),
        usage.get("codex"),
        usage.get("grok"),
        usage.get("antigravity"),
        usage.get("antigravity_5h"),
        isolated_claude=usage.get("isolated_claude"),
        isolated_codex=usage.get("isolated_codex"),
        isolated_antigravity=usage.get("isolated_antigravity"),
    )


def _quota_observation_from_cache() -> dict:
    account = _dashboard_claude_account()
    isolated_data = _isolated_payload(account, _isolated_cache(account)) if account else None
    codex_account = _dashboard_codex_account()
    isolated_codex_data = (
        _isolated_codex_payload(codex_account, _isolated_codex_cache(codex_account))
        if codex_account else None
    )
    agy_account = _dashboard_antigravity_account()
    isolated_agy_data = (
        _isolated_antigravity_payload(agy_account, _isolated_antigravity_cache(agy_account))
        if agy_account else None
    )
    observed_at_by_provider = {
        "anthropic": _usage_cache.get("ts"),
        "anthropic_fable": _usage_cache.get("ts"),
        "codex": _codex_usage_cache.get("ts"),
        "codex_spark": _codex_usage_cache.get("ts"),
        "antigravity_gemini": _antigravity_usage_cache.get("ts"),
        "antigravity_3p": _antigravity_usage_cache.get("ts"),
        "antigravity_argon": _antigravity_usage_cache.get("ts"),
    }
    if isolated_data and isolated_data["fetched_at"] > 0:
        observed_at_by_provider["isolated_claude"] = isolated_data["fetched_at"]
    if isolated_codex_data and isolated_codex_data["fetched_at"] > 0:
        observed_at_by_provider["isolated_codex"] = isolated_codex_data["fetched_at"]
    if isolated_agy_data and isolated_agy_data["fetched_at"] > 0:
        observed_at_by_provider["isolated_antigravity"] = isolated_agy_data["fetched_at"]
    grok_ts = _grok_usage_cache.get("ts")
    if (
        _grok_usage_cache.get("data") is not None
        and isinstance(grok_ts, (int, float))
        and grok_ts > 0
    ):
        observed_at_by_provider["grok"] = grok_ts
    from app.provider_safety import provider_activity_state

    agy_activity = provider_activity_state("antigravity")
    return {
        "providers": _provider_usage_snapshot(
            _usage_cache.get("data"),
            _codex_usage_cache.get("data"),
            _grok_usage_cache.get("data"),
            None if is_provider_disabled("antigravity") else _antigravity_usage_cache.get("data"),
            None if is_provider_disabled("antigravity") else _antigravity_usage_cache.get("five_hour"),
            isolated_claude=isolated_data,
            isolated_codex=isolated_codex_data,
            isolated_antigravity=isolated_agy_data,
        ),
        "observed_at_by_provider": observed_at_by_provider,
        "activity_by_provider": {
            "antigravity_gemini": agy_activity,
            "antigravity_argon": agy_activity,
            "antigravity_3p": agy_activity,
        },
    }


async def current_quota_observation(
    *,
    required_provider: str,
    max_age: float = 300.0,
    timeout: float = 12.0,
    now: float | None = None,
) -> dict:
    """Return quota telemetry, refreshing only the requested provider family."""
    # Своего источника у `codex_spark` и `anthropic_fable` нет: оба живут в снимке семьи,
    # и по собственному имени `_get_usage_data` пропустил бы обновление вовсе.
    family = {"codex_spark": "codex", "anthropic_fable": "anthropic",
              "antigravity_gemini": "antigravity", "antigravity_argon": "antigravity", "antigravity_3p": "antigravity"}.get(
        required_provider, required_provider,
    )
    if family not in _quota_refresh_locks:
        return _quota_observation_from_cache()

    if family == "antigravity":
        from app.acp_mux_client import external_acp_mux_enabled

        if external_acp_mux_enabled():
            await _refresh_antigravity_usage()
        return _quota_observation_from_cache()

    cache = {
        "anthropic": _usage_cache,
        "codex": _codex_usage_cache,
        "grok": _grok_usage_cache,
    }[family]

    def fresh() -> bool:
        timestamp = cache.get("ts")
        checked_at = time.time() if now is None else float(now)
        return (
            isinstance(timestamp, (int, float))
            and not isinstance(timestamp, bool)
            and 0 <= checked_at - float(timestamp) < max_age
            and cache.get("data") is not None
        )

    if fresh():
        return _quota_observation_from_cache()

    lock = _quota_refresh_locks[family]
    async with lock:
        if fresh():
            return _quota_observation_from_cache()
        try:
            async with asyncio.timeout(timeout):
                await _get_usage_data(
                    force_refresh=True,
                    required_provider=family,
                )
        except Exception as error:
            logger.warning(
                "quota observation refresh failed for %s: %s: %s",
                required_provider, type(error).__name__, err_text(error),
            )
    return _quota_observation_from_cache()


SNAPSHOT_INTERVAL = 300


async def _collect_usage_snapshot(*, respect_idle: bool = False) -> None:
    import shutil

    from app.backend_codex import CODEX_BIN
    from app.db import usage_save_snapshot
    from app.provider_safety import has_recent_provider_activity

    now = time.time()
    claude_disabled = is_provider_disabled("claude")
    codex_disabled = is_provider_disabled("codex")
    grok_disabled = is_provider_disabled("grok")

    anthropic_data = None
    anthropic_error = ""
    claude_asked = False
    if not claude_disabled:
        if respect_idle:
            # Zero idle OAuth HTTP polling: persist fresh piggybacked RateLimitEvent if new,
            # and only poll if active AND cache expired AND not in failure cooldown.
            cache_ts = float(_usage_cache.get("ts") or 0.0)
            if (
                _usage_cache.get("data")
                and cache_ts > _last_snapshot_persisted_ts.get("anthropic", 0.0)
            ):
                anthropic_data = _latest_claude_data(_usage_cache.get("data"), now=now)
                _last_snapshot_persisted_ts["anthropic"] = cache_ts
            elif (
                has_recent_provider_activity("claude", now=now)
                and (now - cache_ts) >= _USAGE_CACHE_TTL
                and (now - float(_usage_cache.get("failed_at") or 0.0)) >= _USAGE_FAILURE_TTL
            ):
                token, _tier = _read_oauth_credentials()
                if token:
                    claude_asked = True
                    try:
                        anthropic_data = await _fetch_anthropic_usage(token)
                        _usage_cache["error"] = None
                        _usage_cache["failed_at"] = 0.0
                        _stale_logged.discard("anthropic_token")
                    except PermissionError as e:
                        _usage_cache["failed_at"] = now
                        anthropic_error = f"{type(e).__name__}: {ANTHROPIC_TOKEN_STALE_REASON}"
                        _usage_cache["error"] = ANTHROPIC_TOKEN_STALE_REASON
                    except Exception as e:
                        _usage_cache["failed_at"] = now
                        anthropic_data = None
                        anthropic_error = f"{type(e).__name__}: {e}"
                if anthropic_data:
                    ts_now = time.time()
                    _usage_cache["data"] = anthropic_data
                    _usage_cache["ts"] = ts_now
                    _last_snapshot_persisted_ts["anthropic"] = ts_now
                    _save_usage_cache()
                    _stale_logged.discard("anthropic_token_snapshot")
                    anthropic_data = _latest_claude_data(anthropic_data, now=ts_now)
        else:
            token, _tier = _read_oauth_credentials()
            if token:
                claude_asked = True
                try:
                    anthropic_data = await _fetch_anthropic_usage(token)
                    _usage_cache["error"] = None
                    _usage_cache["failed_at"] = 0.0
                    _stale_logged.discard("anthropic_token")
                except PermissionError as e:
                    _usage_cache["failed_at"] = now
                    anthropic_error = f"{type(e).__name__}: {ANTHROPIC_TOKEN_STALE_REASON}"
                    _usage_cache["error"] = ANTHROPIC_TOKEN_STALE_REASON
                except Exception as e:
                    _usage_cache["failed_at"] = now
                    anthropic_data = None
                    anthropic_error = f"{type(e).__name__}: {e}"
            if anthropic_data:
                ts_now = time.time()
                _usage_cache["data"] = anthropic_data
                _usage_cache["ts"] = ts_now
                _last_snapshot_persisted_ts["anthropic"] = ts_now
                _save_usage_cache()
                _stale_logged.discard("anthropic_token_snapshot")
            anthropic_data = _latest_claude_data(anthropic_data)

    codex_data = None
    codex_error = ""
    codex_asked = False
    if not codex_disabled:
        if respect_idle:
            cache_ts = float(_codex_usage_cache.get("ts") or 0.0)
            if (
                _codex_usage_cache.get("data")
                and cache_ts > _last_snapshot_persisted_ts.get("codex", 0.0)
            ):
                codex_data = _codex_usage_cache.get("data")
                _last_snapshot_persisted_ts["codex"] = cache_ts
            elif (
                has_recent_provider_activity("codex", now=now)
                and (now - cache_ts) >= _USAGE_CACHE_TTL
                and (now - float(_codex_usage_cache.get("failed_at") or 0.0)) >= _USAGE_FAILURE_TTL
                and bool(shutil.which(CODEX_BIN))
            ):
                codex_asked = True
                try:
                    codex_data = await _fetch_codex_usage()
                except Exception as e:
                    _codex_usage_cache["failed_at"] = now
                    codex_data = None
                    codex_error = f"{type(e).__name__}: {e}"
                if codex_data:
                    ts_now = time.time()
                    _codex_usage_cache["data"] = codex_data
                    _codex_usage_cache["ts"] = ts_now
                    _codex_usage_cache["failed_at"] = 0.0
                    _last_snapshot_persisted_ts["codex"] = ts_now
        else:
            codex_asked = bool(shutil.which(CODEX_BIN))
            try:
                codex_data = await _fetch_codex_usage()
            except Exception as e:
                _codex_usage_cache["failed_at"] = now
                codex_data = None
                codex_error = f"{type(e).__name__}: {e}"
            if codex_data:
                ts_now = time.time()
                _codex_usage_cache["data"] = codex_data
                _codex_usage_cache["ts"] = ts_now
                _codex_usage_cache["failed_at"] = 0.0
                _last_snapshot_persisted_ts["codex"] = ts_now

    grok_data = None
    grok_error = ""
    grok_asked = False
    if not grok_disabled:
        if respect_idle:
            cache_ts = float(_grok_usage_cache.get("ts") or 0.0)
            if (
                _grok_usage_cache.get("data")
                and cache_ts > _last_snapshot_persisted_ts.get("grok", 0.0)
            ):
                grok_data = _grok_usage_cache.get("data")
                _last_snapshot_persisted_ts["grok"] = cache_ts
            elif (
                has_recent_provider_activity("grok", now=now)
                and (now - cache_ts) >= _USAGE_CACHE_TTL
                and (now - float(_grok_usage_cache.get("failed_at") or 0.0)) >= _USAGE_FAILURE_TTL
            ):
                grok_token = _read_grok_token()
                if grok_token:
                    grok_asked = True
                    try:
                        grok_data = await _fetch_grok_usage(grok_token)
                    except Exception as e:
                        _grok_usage_cache["failed_at"] = now
                        grok_data = None
                        grok_error = f"{type(e).__name__}: {e}"
                if grok_data:
                    ts_now = time.time()
                    _grok_usage_cache["data"] = grok_data
                    _grok_usage_cache["ts"] = ts_now
                    _grok_usage_cache["failed_at"] = 0.0
                    _last_snapshot_persisted_ts["grok"] = ts_now
        else:
            grok_token = _read_grok_token()
            if grok_token:
                grok_asked = True
                try:
                    grok_data = await _fetch_grok_usage(grok_token)
                except Exception as e:
                    _grok_usage_cache["failed_at"] = now
                    grok_data = None
                    grok_error = f"{type(e).__name__}: {e}"
            if grok_data:
                ts_now = time.time()
                _grok_usage_cache["data"] = grok_data
                _grok_usage_cache["ts"] = ts_now
                _grok_usage_cache["failed_at"] = 0.0
                _last_snapshot_persisted_ts["grok"] = ts_now

    await _refresh_dashboard_profiles(force=not respect_idle, snapshot=True)

    # В историю идут ТОЛЬКО свежие ответы. Подстановка кеша (как было раньше)
    # штампует последнее известное значение новым временем — рисует ровную
    # линию там, где провайдер на самом деле молчал.
    # Antigravity snapshots are persisted at observation time. Under standalone
    # agy-acp-mux (PR-2B), mux never writes orchestra.db, so passively sync any newer
    # cached mux observation here (refresh=False, zero OAuth/CLI probes).
    await _sync_external_mux_antigravity_quota()
    providers = _provider_usage_snapshot(anthropic_data, codex_data, grok_data)
    pending = _append_profile_snapshots(providers)
    # Спросили, но не ответил → явная метка. Без неё «молчит» неотличимо от
    # «не настроен»: в обоих случаях ключа провайдера просто нет.
    for provider_id, label, asked, answered, error in (
        ("anthropic", "Claude", claude_asked, anthropic_data, anthropic_error),
        ("codex", "Codex", codex_asked, codex_data, codex_error),
        ("grok", "Grok", grok_asked, grok_data, grok_error),
    ):
        if asked and not answered:
            providers[provider_id] = {
                "label": label,
                "windows": [],
                "status": "unavailable",
                "error": error or "no data",
            }
            message = (
                f"usage snapshot: {provider_id} asked and did not answer — "
                f"{error or 'empty response'}"
            )
            if (
                ANTHROPIC_TOKEN_STALE_REASON in (error or "")
                or CODEX_TOKEN_STALE_REASON in (error or "")
            ):
                _warn_once(f"{provider_id}_token_snapshot", message)
            else:
                logger.warning(message)
    if not providers:
        return

    fh = (anthropic_data or {}).get("five_hour") or {}
    sd = (anthropic_data or {}).get("seven_day") or {}
    cost = sum(s.cost_usd for s in manager.sessions.values())
    active = sum(1 for s in manager.sessions.values() if s.status.value == "running")
    # Ноль здесь означал бы «квота не израсходована» — ровно то, чего не знаем, когда
    # источник молчал. Пишем NULL: агрегаты SQLite такие строки пропускают, а график
    # рисует разрыв вместо падения в пол. Саму строку оставляем — в ней ещё живут
    # codex/grok и локальные cost/active, которые от молчания anthropic не пострадали.
    usage_save_snapshot(
        fh.get("utilization"), sd.get("utilization"),
        fh.get("resets_at", ""), sd.get("resets_at", ""),
        round(cost, 4), active, providers=providers,
    )
    # Mark only the observation actually written, and only after commit.
    for cache, observed_at in pending:
        cache["persisted_ts"] = observed_at


async def _usage_snapshot_loop():
    await asyncio.sleep(10)
    while True:
        try:
            await _collect_usage_snapshot(respect_idle=True)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error(f"usage snapshot error: {e}")
        await asyncio.sleep(SNAPSHOT_INTERVAL)


# График рисует не весь запрошенный диапазон, а одно окно лимита (≤7 сут)
# в 252 px — это 40 минут на пиксель. Шаг 30 мин даёт 1.3 точки на пиксель,
# больше отдавать нечего рисовать: год в 5-минутной сетке — 4.32 МБ (замер 03.08).
HISTORY_FINE_STEP = 5
HISTORY_COARSE_STEP = 30
# Сразу после недельного сброса текущий период — это часы, и на прореженной
# сетке в нём остаётся 2-3 точки. Плюс решение «пора остановиться» принимают
# по текущему 5h-окну, где нужна минутная детализация. Поэтому свежий хвост
# всегда отдаём в полном разрешении.
HISTORY_FINE_HOURS = 48


@router.get("/api/usage/history")
async def usage_history(hours: int = 24, step_minutes: int = 0, until: str = ""):
    """History snapshots with grid resolution, rows and the oldest stored timestamp."""
    return await asyncio.to_thread(usage_history_data, hours, step_minutes, until)


def usage_history_data(hours: int = 24, step_minutes: int = 0, until: str = ""):
    """История снимков: {step_minutes, rows, oldest_ts}.

    step_minutes — шаг сетки в прореженной части ответа. Фронт по нему решает,
    где разрыв данных: расстояние между соседними точками больше шага = дырка,
    её нельзя соединять линией.
    until — правая граница окна (исключительно). Фронт грузит период по клику ◀,
    передавая время самой старой уже загруженной точки. oldest_ts — время первого
    снимка вообще, по нему видно, осталось ли что грузить.
    """
    if step_minutes < 0:
        # шаг сетки идёт в `t += step`: отрицательный зациклит выборку намертво
        raise HTTPException(400, "step_minutes must be >= 0")
    from app.db import usage_get_history, usage_history_oldest_ts, usage_history_ts_before
    step = step_minutes or (HISTORY_FINE_STEP if hours <= HISTORY_FINE_HOURS
                            else HISTORY_COARSE_STEP)
    if not is_owner_mode():
        return {"step_minutes": step, "rows": [], "oldest_ts": ""}
    if until:
        # Окно навигации привязываем к данным: после простоя длиннее запрошенного
        # куска календарное окно пришло бы пустым, и ◀ упёрлась бы в него навсегда.
        previous = usage_history_ts_before(until)
        if previous:
            until = (datetime.fromisoformat(previous) + timedelta(microseconds=1)).isoformat()
    profiles = UsageProfiles()
    end = datetime.fromisoformat(until) if until else datetime.now(timezone.utc)
    timeline = ProfileTimeline(profiles, end, hours, step)
    rows = usage_get_history(hours, step, until, profile_timeline=timeline)
    # Хвост в полном разрешении нужен только живому виду: в куске из прошлого
    # «последние 48 часов» — это такое же прошлое, детализация там не нужна.
    if not until and not step_minutes and hours > HISTORY_FINE_HOURS:
        fine = usage_get_history(HISTORY_FINE_HOURS, HISTORY_FINE_STEP, profile_timeline=timeline)
        cut = fine[0]["ts"] if fine else None
        rows = [row for row in rows if cut is None or row["ts"] < cut] + fine
    return {"step_minutes": step, "rows": rows, "oldest_ts": usage_history_oldest_ts(),
            "profile_rows": timeline.rows()}


@router.get("/api/usage/analytics")
async def usage_analytics_endpoint(days: int = 7):
    """Return one coherent capacity, cost, efficiency and reliability snapshot."""
    from app.usage_analytics import build_usage_analytics

    current = await get_usage()
    capacity = current if isinstance(current, dict) and any(
        key in current for key in ("anthropic", "codex", "orchestra")
    ) else {}
    payload = await asyncio.get_running_loop().run_in_executor(
        _ANALYTICS_EXECUTOR,
        partial(build_usage_analytics, days=days, capacity=capacity),
    )
    if is_owner_mode():
        from app.claude_api_credits import credit_status

        payload["claude_api_credits"] = credit_status()
    else:
        payload["claude_api_credits"] = {
            "available": False, "remaining_usd": None,
            "expires_at": None, "reason": "owner_mode_only",
        }
    # Карта едет в том же снимке: модалка держит контракт «один запрос на
    # открытие», а телеметрия уже прогрета вызовом get_usage() выше.
    try:
        payload["quota_map"] = await build_quota_map()
    except Exception as error:
        payload["quota_map"] = {
            "data_available": False,
            "error": f"{type(error).__name__}: {err_text(error)}",
        }
    from app.limit_wake import wake_status

    payload["wake_after_reset"] = wake_status()
    return payload


@router.get("/api/usage/turns")
async def usage_turns_endpoint(
    request: Request,
    scope: str | None = None,
    limit: int = 500,
    session_id: str | None = None,
):
    """Return project-scoped terminal usage and the provider source records."""
    scope = (scope or "").strip()
    if not scope:
        return JSONResponse({"error": "scope is required"}, status_code=400)

    from app.auth import check_internal_token, is_auth_enabled, validate_session
    if validate_session(request.cookies.get("session", "")):
        if not is_owner_mode():
            raise HTTPException(status_code=404, detail="not found")
    elif check_internal_token(request.headers.get("authorization", "")):
        caller_session_id = request.headers.get("x-orchestra-session-id", "").strip()
        proof = request.headers.get("x-orchestra-mcp-proof", "")
        from app.db import get_session
        from app.mcp_proof import check_mcp_proof

        caller = get_session(caller_session_id) if check_mcp_proof(caller_session_id, proof) else None
        caller_scope = str((caller or {}).get("scope") or "").strip()
        caller_scope_key = caller_scope.rstrip("/") or "/"
        requested_scope_key = scope.rstrip("/") or "/"
        if not caller_scope or caller_scope_key != requested_scope_key:
            raise HTTPException(status_code=404, detail="not found")
        scope = caller_scope
    elif not is_auth_enabled() and not request.headers.get("authorization"):
        if not is_owner_mode():
            raise HTTPException(status_code=404, detail="not found")
    else:
        raise HTTPException(status_code=401, detail="unauthorized")

    from app.db import _conn

    limit = max(1, min(int(limit), 5000))
    query = (
        "SELECT event_id, ts, session_id, scope, task_id, runtime, model, ok, stop_reason, "
        "billing_mode, codex_speed, cost_usd, cost_unaccounted, input_tokens, output_tokens, "
        "cache_read_tokens, cache_create_tokens, turn_duration_ms, api_duration_ms, "
        "reasoning_tokens, duration_basis, source_records_json FROM turn_usage"
    )
    params: tuple = ()
    query += " WHERE scope=?"
    params = (scope,)
    session_id = (session_id or "").strip()
    if session_id:
        query += " AND session_id=? AND runtime='harness' AND ok=1 AND billing_mode IN ('openrouter_credit', 'free')"
        params += (session_id,)
    query += " ORDER BY ts DESC, id DESC LIMIT ?"
    params += (limit,)
    with _conn() as connection:
        rows = connection.execute(query, params).fetchall()
    records = []
    for row in rows:
        item = dict(row)
        try:
            item["provider_source_records"] = json.loads(item.pop("source_records_json") or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            item["provider_source_records"] = []
        item["cost_unaccounted"] = bool(item["cost_unaccounted"])
        records.append(item)
    result = {"scope": scope, "turns": records}
    if session_id:
        from app.harness.llm import _provider_order

        result["provider_pin_configured"] = bool(_provider_order())
    return result


@router.post("/api/usage/wake-after-reset")
async def wake_after_reset_endpoint():
    from app.limit_wake import schedule_wake_after_reset

    return await schedule_wake_after_reset()


@router.get("/api/usage/readiness")
async def usage_readiness(model: str):
    """Return the same worker admission decision used at execution time."""
    from app.quota_gate import get_worker_admission

    decision = await get_worker_admission(
        model,
        observation_loader=current_quota_observation,
    )
    return decision.to_dict()


@router.get("/api/usage/quota-map")
async def quota_map():
    return await build_quota_map()


@router.post("/api/usage/quota-override")
async def quota_override(req: dict):
    """Снять гейт до `expires_at`, на `minutes` минут, или вернуть его сразу.

    Действие ВЛАДЕЛЬЦА с панели: агентам оно не выдаётся ни тулом, ни параметром
    спавна — иначе решение о расходе пула уезжает к тем, кто его тратит.
    """
    from app.quota_gate import (
        MAX_GATE_OVERRIDE_SECONDS,
        clear_gate_override,
        gate_override_expiry,
        gate_override_remaining,
        set_gate_override,
        set_gate_override_until,
    )

    if "expires_at" in req:
        if "minutes" in req:
            return JSONResponse(
                {"error": "provide either expires_at or minutes, not both"},
                status_code=400,
            )
        raw = req.get("expires_at")
        try:
            if not isinstance(raw, str):
                raise ValueError
            expires_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if expires_at.tzinfo is None:
                raise ValueError
            set_gate_override_until(expires_at.astimezone(timezone.utc).timestamp())
        except (TypeError, ValueError, OverflowError):
            return JSONResponse(
                {
                    "error": "expires_at must be a future ISO 8601 timestamp with timezone, within 14 days",
                    "max_seconds": MAX_GATE_OVERRIDE_SECONDS,
                },
                status_code=400,
            )
    else:
        raw = req.get("minutes", 0)
        try:
            minutes = float(raw)
        except (TypeError, ValueError):
            return JSONResponse({"error": f"minutes must be a number, got {raw!r}"}, status_code=400)
        if minutes <= 0:
            clear_gate_override()
            return {"override_seconds_left": 0.0, "override_until": None}
        try:
            set_gate_override(minutes * 60.0)
        except ValueError as error:
            return JSONResponse(
                {"error": str(error), "max_minutes": MAX_GATE_OVERRIDE_SECONDS / 60.0},
                status_code=400,
            )
    # Доставки, ждавшие гейт, уходят сразу, а не на следующем минутном проходе.
    from app.quota_queue import release_waiting

    released = await release_waiting()
    return {
        "override_seconds_left": gate_override_remaining(),
        "override_until": gate_override_expiry(),
        "released_deliveries": released,
    }


def _fetch_usage_snapshot_window_rows(
    conn: sqlite3.Connection,
    start_iso: str,
    end_iso: str,
    start_ts: float,
    end_ts: float,
):
    """Fetch usage_snapshots inside a time window using idx_usage_ts (no full-table SCAN).

    Splitting ISO timestamps and legacy numeric epoch strings into a UNION ALL lets
    SQLite use SEARCH idx_usage_ts on both branches instead of scanning all ~39k rows.
    """
    return conn.execute(
        """SELECT ts, five_hour_pct, seven_day_pct, five_hour_resets_at,
                  seven_day_resets_at, provider_usage
           FROM (
               SELECT ts, five_hour_pct, seven_day_pct, five_hour_resets_at,
                      seven_day_resets_at, provider_usage
               FROM usage_snapshots
               WHERE ts >= ? AND ts <= ?
               UNION ALL
               SELECT ts, five_hour_pct, seven_day_pct, five_hour_resets_at,
                      seven_day_resets_at, provider_usage
               FROM usage_snapshots
               WHERE ts < '2000'
                 AND ts NOT LIKE '%-%' AND ts NOT LIKE '%T%'
                 AND CAST(ts AS REAL) BETWEEN ? AND ?
           )
           ORDER BY ts ASC""",
        (start_iso, end_iso, start_ts, end_ts),
    ).fetchall()


async def build_quota_map() -> dict:
    """Одна живая картина: кто допущен прямо сейчас и по какой линии.

    Вердикты приходят из `evaluate_worker_admission`, то есть панель не может
    разойтись с гейтом: арифметика правила в JS не повторяется.
    """
    return await asyncio.to_thread(_build_quota_map_sync)


def _build_quota_map_sync() -> dict:
    # Те же ворота, что у /api/usage: подписочные проценты — owner-only.
    if not is_owner_mode():
        return {"data_available": False, "error": "owner_mode_only"}
    from app.models import MODELS
    from app.quota_gate import (
        ANTIGRAVITY_LANES,
        QUOTA_OBSERVATION_MAX_AGE,
        antigravity_activity_for_bucket,
        antigravity_effective_freshness_and_provider,
        quota_observation_max_age,
        LANE_LABELS,
        deciding_window,
        evaluate_worker_admission,
        gate_override_remaining,
        gate_override_expiry,
        line_limit,
        parse_quota_timestamp,
        quota_policy,
        quota_policy_snapshot,
        observe_quota_policy_history,
        tolerance_pp,
        window_progress,
    )
    import app.db as db
    from app.claude_api_credits import credit_status

    observation = _quota_observation_from_cache()
    providers = observation.get("providers") or {}
    timestamps = observation.get("observed_at_by_provider") or {}
    activity_by_provider = observation.get("activity_by_provider")
    observe_quota_policy_history()
    now = time.time()
    policy = quota_policy()
    credits = credit_status(now=datetime.fromtimestamp(now, timezone.utc))

    bucket_labels = {
        "anthropic": "Claude", "codex": "Codex", "codex_spark": "Codex Spark",
        "grok": "Grok", "anthropic_fable": "Claude Fable",
    }
    models_by_bucket: dict[str, list[dict]] = {}
    lanes_by_bucket: dict[str, dict[str, dict]] = {}
    outside_policy = []
    for model_id, model_label in MODELS.items():
        spec = get_model_spec(model_id)
        if spec.runtime == "antigravity" and not spec.default_agents:
            continue
        if is_provider_disabled(spec.runtime) or is_provider_disabled(spec.provider):
            continue
        decision = evaluate_worker_admission(
            model_id, providers, timestamps, now=now, policy=policy,
            activity_by_provider=activity_by_provider,
            _window="7d" if spec.runtime == "antigravity" else None,
        )
        item = {
            **decision.to_dict(),
            "label": model_label,
            "bucket": decision.provider,
        }
        if decision.lane is None:
            outside_policy.append(item)
            continue
        models_by_bucket.setdefault(decision.provider, []).append(item)
        entry = lanes_by_bucket.setdefault(decision.provider, {}).setdefault(
            decision.lane,
            {
                "lane": decision.lane,
                "label": LANE_LABELS.get(decision.lane, decision.lane),
                # Вердикт гейта, а не состав полос из политики: при временном снятии
                # (#V-578) полоса остаётся в `gated_lanes`, но прямо сейчас не держит.
                "gated": decision.gated,
                # Порог теперь свойство ПОЛОСЫ, а не бакета: Sol идёт по кривой, Claude
                # по прямой, и обе живут в одном пуле Codex/Anthropic соответственно.
                "curved": decision.lane == "claude" and decision.lane in policy.curved_lanes,
                "limit_pct": decision.limit_pct,
                "headroom_pp": _antigravity_headroom(decision) if decision.provider in ANTIGRAVITY_LANES else (
                    None
                    if not decision.gated
                    or decision.limit_pct is None
                    or decision.utilization is None
                    else decision.limit_pct - decision.utilization
                ),
                "blocked": False,
                "release_status": decision.release_status,
                "release_in_seconds": decision.release_in_seconds,
                "reason": decision.reason,
                "reason_key": decision.reason_key,
                "reason_params": dict(decision.reason_params or {}),
                "models": [],
            },
        )
        # Полоса блокируется целиком: у всех её моделей один бакет и одно правило.
        if decision.state == "blocked":
            entry["blocked"] = True
            entry["reason"] = decision.reason
            entry["reason_key"] = decision.reason_key
            entry["reason_params"] = dict(decision.reason_params or {})
        entry["release_status"] = decision.release_status
        entry["release_in_seconds"] = decision.release_in_seconds
        entry["models"].append(decision.model)

    def _window_item(window: dict) -> dict:
        parsed = parse_quota_timestamp(window.get("resets_at"))
        progress, started_at = window_progress(window, now)
        return {
            "id": window.get("id"),
            "label": window.get("label"),
            "window_minutes": window.get("window_minutes"),
            "utilization": window.get("utilization"),
            "resets_at": window.get("resets_at"),
            "reset_in_seconds": None if parsed is None else max(0.0, parsed - now),
            "starts_at": started_at,
            "progress": progress,
        }

    dashboard_profiles = UsageProfiles()

    def _extract_provider_usage(row: dict) -> dict:
        raw = row.get("provider_usage")
        providers = {}
        if isinstance(raw, dict):
            providers = raw
        elif isinstance(raw, str):
            try:
                providers = json.loads(raw)
            except json.JSONDecodeError:
                providers = {}
        if not isinstance(providers, dict):
            providers = {}
        if providers:
            dashboard_profiles.normalize(providers, parse_quota_timestamp(row.get("ts")) or now)
            return providers
        # Fallback для строк до внедрения provider_usage: для Claude-окна есть
        # отдельные legacy-столбцы (5h и 7d), Codex/Spark в них не восстанавливаются.
        windows = []
        fh_pct = row.get("five_hour_pct")
        sd_pct = row.get("seven_day_pct")
        if isinstance(fh_pct, (int, float)) and not isinstance(fh_pct, bool):
            windows.append({
                "id": "five_hour", "label": "5h", "utilization": fh_pct,
                "window_minutes": 300, "resets_at": row.get("five_hour_resets_at"),
            })
        if isinstance(sd_pct, (int, float)) and not isinstance(sd_pct, bool):
            windows.append({
                "id": "seven_day", "label": "7d", "utilization": sd_pct,
                "window_minutes": 10080, "resets_at": row.get("seven_day_resets_at"),
            })
        return {"anthropic": {"label": "Claude", "windows": windows}} if windows else {}

    def _history_window(snapshot_providers, bucket):
        parent = bucket.removesuffix("_5h")
        provider = snapshot_providers.get(parent)
        if parent in ANTIGRAVITY_LANES and parent != bucket:
            return next((window for window in (provider or {}).get("windows", [])
                         if isinstance(window, dict) and window.get("window_minutes") == 300), None)
        return deciding_window(provider, bucket)

    def _load_bucket_trace_points(current_by_bucket: dict) -> dict[str, list[dict]]:
        if not current_by_bucket:
            return {}
        min_window_start = min(meta["start"] for meta in current_by_bucket.values())
        traces: dict[str, list[dict]] = {
            key: [] for key in current_by_bucket
        }
        with db._conn() as c:
            if not c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_snapshots'"
            ).fetchone():
                return traces
            try:
                window_start_iso = datetime.fromtimestamp(min_window_start, tz=timezone.utc).isoformat()
                window_end_iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
                rows = _fetch_usage_snapshot_window_rows(
                    c, window_start_iso, window_end_iso, min_window_start, now,
                )
            except sqlite3.OperationalError:
                return traces
        if not rows:
            return traces

        parsed_rows = []
        for row in rows:
            ts = parse_quota_timestamp(row["ts"])
            if ts is not None and ts > 0:
                parsed_rows.append((ts, row["ts"], row))
        if not parsed_rows:
            return traces

        parsed_rows.sort(key=lambda item: item[0])
        window_rows = [
            (ts, raw_ts, row)
            for ts, raw_ts, row in parsed_rows
            if min_window_start <= ts <= now
        ]
        if not window_rows:
            return traces

        logger.info(
            "quota-map trace: %s rows in %s..%s window (raw ts %s..%s) for %s",
            len(window_rows),
            window_start_iso,
            window_end_iso,
            window_rows[0][1], window_rows[-1][1],
            ",".join(sorted(current_by_bucket)),
        )

        for ts, _, row in window_rows:
            snapshot_providers = _extract_provider_usage(dict(row))
            for bucket, current in current_by_bucket.items():
                window = _history_window(snapshot_providers, bucket)
                if not isinstance(window, dict):
                    continue
                reset_at = parse_quota_timestamp(window.get("resets_at"))
                if reset_at is None or abs(reset_at - current["reset"]) > 1.0:
                    continue
                minutes = window.get("window_minutes")
                if not isinstance(minutes, (int, float)) or minutes <= 0 or isinstance(minutes, bool):
                    continue
                utilization = window.get("utilization")
                if not isinstance(utilization, (int, float)) or isinstance(utilization, bool):
                    continue
                span = float(minutes) * 60.0
                start = reset_at - span
                progress = (ts - start) / span
                if progress < 0.0:
                    continue
                if progress > 1.0:
                    progress = 1.0
                traces[bucket].append({
                    "ts": row["ts"],
                    "progress": progress,
                    "utilization": utilization,
                })
        return traces

    def _load_bucket_timeline_points() -> dict[str, list[dict]]:
        # The timeline is independent of a quota window reset: retain samples
        # across resets so the chart shows the actual drop in utilization.
        start = now - 84 * 60 * 60
        timelines: dict[str, list[dict]] = {}
        with db._conn() as c:
            if not c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_snapshots'"
            ).fetchone():
                return timelines
            start_iso = datetime.fromtimestamp(start, tz=timezone.utc).isoformat()
            now_iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
            try:
                rows = _fetch_usage_snapshot_window_rows(c, start_iso, now_iso, start, now)
            except sqlite3.OperationalError:
                return timelines
        for row in rows:
            ts = parse_quota_timestamp(row["ts"])
            if ts is None or not start <= ts <= now:
                continue
            snapshot_providers = _extract_provider_usage(dict(row))
            historical_buckets = list(snapshot_providers)
            historical_buckets.extend(f"{key}_5h" for key in snapshot_providers if key in ANTIGRAVITY_LANES)
            for bucket in historical_buckets:
                window = _history_window(snapshot_providers, bucket)
                if not isinstance(window, dict):
                    continue
                utilization = window.get("utilization")
                minutes = window.get("window_minutes")
                reset = parse_quota_timestamp(window.get("resets_at"))
                if (not isinstance(utilization, (int, float)) or isinstance(utilization, bool)
                        or not isinstance(minutes, (int, float)) or isinstance(minutes, bool)
                        or minutes <= 0):
                    continue
                timelines.setdefault(bucket, []).append({
                    "ts": ts, "utilization": utilization,
                    "resets_at": reset, "window_minutes": minutes,
                })
        return {bucket: _downsample_timeline(points) for bucket, points in timelines.items()}

    def _downsample_trace(points: list[dict], max_points: int = 200) -> list[dict]:
        if len(points) <= max_points:
            return points
        step = (len(points) + max_points - 1) // max_points
        sampled = points[::step]
        if sampled[-1] is not points[-1]:
            sampled.append(points[-1])
        return sampled

    def _downsample_timeline(points: list[dict], max_points: int = 200) -> list[dict]:
        if len(points) <= max_points:
            return points
        # Preserve both sides of utilization drops, which mark window resets.
        required = {0, len(points) - 1}
        for index in range(1, len(points)):
            prev_pt, curr_pt = points[index - 1], points[index]
            prev_r, curr_r = prev_pt.get("resets_at"), curr_pt.get("resets_at")
            reset_changed = (
                prev_r is not None
                and curr_r is not None
                and abs(float(curr_r) - float(prev_r)) > 60.0
            )
            if curr_pt["utilization"] < prev_pt["utilization"] or reset_changed:
                required.update((index - 1, index))
        stride = max(1, (len(points) + max_points - 1) // max_points)
        chosen = required | set(range(0, len(points), stride))
        return [points[index] for index in sorted(chosen)]

    # Всякий раз, пока у провайдера текущий `deciding window` живёт, нужна трасса
    # от его начала этого окна до «сейчас» в тех же координатах, что и точка.
    # Пустая трасса — честный «есть только текущая точка / нет данных» без лома.
    bucket_meta: dict[str, dict] = {}

    buckets = []
    for bucket in sorted(set(models_by_bucket) | set(lanes_by_bucket)):
        if is_provider_disabled(bucket):
            continue
        data = providers.get(bucket)
        data = data if isinstance(data, dict) else {}
        observed_at = timestamps.get(bucket)
        observed_at = float(observed_at) if isinstance(observed_at, (int, float)) else None
        if bucket in ANTIGRAVITY_LANES:
            bucket_fresh, _, _, projected_data = antigravity_effective_freshness_and_provider(
                bucket, data, observed_at, now=now,
                activity_info=antigravity_activity_for_bucket(activity_by_provider, bucket),
            )
            data = projected_data if isinstance(projected_data, dict) else {}
            providers = {**providers, bucket: data}
        else:
            bucket_fresh = (
                observed_at is not None
                and 0 <= now - observed_at < quota_observation_max_age(bucket)
            )
        gating_raw = deciding_window(data, bucket)
        gating = _window_item(dict(gating_raw)) if gating_raw is not None else None
        reference = [
            _window_item(window)
            for window in data.get("windows") or []
            if isinstance(window, dict) and window is not gating_raw
        ]
        # Точка правила у бакета одна и берётся из решающего окна. Отдаём её и там,
        # где гейтящихся полос нет (Spark): применяется линия или нет — свойство
        # ПОЛОСЫ (`lanes[].gated`), а не пула, и панель рисует их раздельно.
        progress = None if gating is None else gating["progress"]
        if gating is not None and gating.get("resets_at"):
            resets_at = parse_quota_timestamp(gating["resets_at"])
            minutes = gating.get("window_minutes")
            if resets_at is not None and isinstance(minutes, (int, float)) and minutes > 0:
                bucket_meta[bucket] = {
                    "reset": resets_at,
                    "start": resets_at - float(minutes) * 60.0,
                }
        buckets.append({
            "bucket": bucket,
            "label": data.get("label") or bucket_labels.get(bucket, bucket),
            "observed_at": observed_at,
            "fresh": bucket_fresh,
            "data_available": gating is not None
            and isinstance(gating.get("utilization"), (int, float)),
            "window": gating,
            "reference_windows": reference,
            "tolerance_pp": None if progress is None else tolerance_pp(progress, policy),
            "trace": {},
            "lanes": sorted(
                lanes_by_bucket.get(bucket, {}).values(),
                key=lambda item: item["lane"],
            ),
            "models": models_by_bucket.get(bucket, []),
        })

    # Short Antigravity windows share their pool's hard stop. Model admission
    # considers both windows, while each chart series has its own time axis.
    if not is_provider_disabled("antigravity"):
        for parent, label, key, window, decision in _antigravity_quota_decisions(
            providers, timestamps, now=now, policy=policy,
            activity_by_provider=activity_by_provider,
        ):
            if window != "5h":
                continue
            bucket = f"{parent}_5h"
            raw = _history_window(providers, bucket)
            gating = _window_item(raw) if raw else None
            reset = parse_quota_timestamp((raw or {}).get("resets_at"))
            if reset is not None:
                bucket_meta[bucket] = {"reset": reset, "start": reset - 5 * 3600}
            buckets.append({
                "bucket": bucket,
                "history_provider": parent,
                "label": f"{label} · 5h",
                "observed_at": decision.observed_at,
                "fresh": decision.state != "unknown",
                "data_available": gating is not None,
                "window": gating,
                "reference_windows": [],
                "trace": {},
                "lanes": [{
                    **decision.to_dict(),
                    "lane": f"{decision.lane}_5h",
                    "label": f"{label} · 5h",
                    "blocked": decision.state == "blocked",
                    "headroom_pp": _antigravity_headroom(decision),
                    "models": [],
                }],
                "models": [],
            })

    traces = _load_bucket_trace_points(bucket_meta)
    timelines = _load_bucket_timeline_points()
    for bucket_item in buckets:
        points = traces.get(bucket_item["bucket"], [])
        bucket_item["trace"]["points"] = _downsample_trace(points)
        bucket_item["timeline"] = {"points": timelines.get(bucket_item["bucket"], [])}

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "observation_max_age_seconds": QUOTA_OBSERVATION_MAX_AGE,
        "rule": {
            **quota_policy_snapshot(policy),
            # Остаток и абсолютное время окончания ручного снятия гейта.
            "override_seconds_left": gate_override_remaining(),
            "override_until": gate_override_expiry(),
        },
        "rule_history": db.quota_policy_history_for_window(
            min([now - 84 * 60 * 60, *(meta["start"] for meta in bucket_meta.values())]),
            now + 84 * 60 * 60,
        ),
        "buckets": buckets,
        "outside_policy": outside_policy,
        "claude_api_credits": credits,
    }




# ── Misc ──

@router.post("/api/sessions/{name}/hibernate")
async def hibernate_session_endpoint(name: str, req: dict):
    scope = str(req.get("scope", ""))
    found = manager.get_by_name(name, scope)
    if not found:
        return JSONResponse({"error": "not found"}, status_code=404)
    if not found.loaded:
        return {"ok": True, "state": "already_process_free"}
    try:
        result = await found.hibernate_now()
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        logger.error(f"hibernate failed for {name}: {error}")
        return JSONResponse({"error": error}, status_code=500)
    if not result["ok"]:
        return JSONResponse(result, status_code=409)
    return result


_BUG_STATE_ROOT_CACHE: Path | None = None
_BUG_VALIDATED_DIRS: dict[str, tuple[int, int]] = {}
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
_FILE_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _nearest_existing(path: Path) -> Path:
    current = path
    while not os.path.lexists(current):
        parent = current.parent
        if parent == current:
            break
        current = parent
    return current


def _assert_bug_path_outside_git(path: Path) -> None:
    probe_path = _nearest_existing(path.absolute()).resolve(strict=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "LC_ALL": "C",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    })
    result = subprocess.run(
        ["git", "-C", str(probe_path), "rev-parse", "--absolute-git-dir"],
        capture_output=True,
        text=True,
        env=env,
    )
    if result.returncode == 0:
        raise RuntimeError(
            f"bug inbox path resolves inside Git metadata: {result.stdout.strip()}"
        )
    if result.returncode != 128 or "not a git repository" not in result.stderr:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise RuntimeError(f"bug inbox Git isolation probe failed: {detail}")


def _bug_state_root() -> Path:
    global _BUG_STATE_ROOT_CACHE
    if _BUG_STATE_ROOT_CACHE is not None:
        return _BUG_STATE_ROOT_CACHE

    systemd_state = os.environ.get("STATE_DIRECTORY", "").strip()
    if systemd_state:
        parts = [part for part in systemd_state.split(":") if part]
        if len(parts) != 1:
            raise RuntimeError("STATE_DIRECTORY must contain exactly one path")
        candidate = Path(parts[0])
    else:
        xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
        candidate = (
            Path(xdg_state) / "orchestra"
            if xdg_state
            else Path.home() / ".local" / "state" / "orchestra"
        )
    if not candidate.is_absolute():
        raise RuntimeError(f"bug inbox state path is not absolute: {candidate}")
    _assert_bug_path_outside_git(candidate)
    _BUG_STATE_ROOT_CACHE = candidate
    return candidate


def _sync_fd(fd: int) -> None:
    os.fsync(fd)


def _open_private_path(path: Path) -> int:
    if not path.is_absolute():
        raise RuntimeError(f"private state path is not absolute: {path}")
    fd = os.open(os.sep, _DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            try:
                child_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                _sync_fd(fd)
                child_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            previous, fd = fd, child_fd
            os.close(previous)
        os.fchmod(fd, 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_private_child(parent_fd: int, name: str) -> int:
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        _sync_fd(parent_fd)
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise RuntimeError(f"bug inbox component is not a directory: {name}")
        os.fchmod(fd, 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _verify_open_directory(fd: int, path: Path) -> None:
    opened = os.fstat(fd)
    current = os.lstat(path)
    if (
        stat.S_ISLNK(current.st_mode)
        or not stat.S_ISDIR(current.st_mode)
        or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
    ):
        raise RuntimeError(f"bug inbox directory identity changed: {path}")
    identity = (opened.st_dev, opened.st_ino)
    cache_key = str(path)
    if _BUG_VALIDATED_DIRS.get(cache_key) != identity:
        _assert_bug_path_outside_git(path)
        _BUG_VALIDATED_DIRS[cache_key] = identity


def _open_regular_at(dir_fd: int, name: str) -> tuple[int, os.stat_result]:
    fd = os.open(name, os.O_RDONLY | _FILE_NOFOLLOW, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"bug inbox entry is not a regular file: {name}")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
            info = os.fstat(fd)
        return fd, info
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _open_bug_store():
    root = _bug_state_root()
    root_fd = _open_private_path(root)
    inbox_fd = tmp_fd = records_fd = None
    try:
        _verify_open_directory(root_fd, root)
        inbox_fd = _open_private_child(root_fd, "bug-inbox")
        inbox = root / "bug-inbox"
        _verify_open_directory(inbox_fd, inbox)
        tmp_fd = _open_private_child(inbox_fd, "tmp")
        _verify_open_directory(tmp_fd, inbox / "tmp")
        records_fd = _open_private_child(inbox_fd, "records")
        _verify_open_directory(records_fd, inbox / "records")
        try:
            legacy_fd, _legacy_info = _open_regular_at(inbox_fd, "legacy.md")
        except FileNotFoundError:
            pass
        else:
            os.close(legacy_fd)
        yield inbox, inbox_fd, tmp_fd, records_fd
    finally:
        for fd in (records_fd, tmp_fd, inbox_fd, root_fd):
            if fd is not None:
                os.close(fd)


def _write_all(fd: int, payload: bytes) -> None:
    remaining = memoryview(payload)
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0:
            raise OSError("bug record write made no progress")
        remaining = remaining[written:]


def _publish_bug_record(entry: str) -> tuple[str, str]:
    payload = entry.encode("utf-8")
    token = uuid.uuid4().hex
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    temp_name = f".{token}.tmp"
    record_name = f"{stamp}-{token}.md"
    published = False

    with _open_bug_store() as (inbox, _inbox_fd, tmp_fd, records_fd):
        fd = os.open(
            temp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FILE_NOFOLLOW,
            0o600,
            dir_fd=tmp_fd,
        )
        try:
            os.fchmod(fd, 0o600)
            _write_all(fd, payload)
            _sync_fd(fd)
        finally:
            os.close(fd)
        try:
            os.replace(
                temp_name,
                record_name,
                src_dir_fd=tmp_fd,
                dst_dir_fd=records_fd,
            )
            published = True
            _sync_fd(records_fd)
            _sync_fd(tmp_fd)
        finally:
            if not published:
                try:
                    os.unlink(temp_name, dir_fd=tmp_fd)
                    _sync_fd(tmp_fd)
                except FileNotFoundError:
                    pass
        return str(inbox / "records" / record_name), record_name


def _bug_idem_record_name(scope: str, reporter: str, request_key: str) -> str:
    digest = hashlib.sha256(
        f"{scope}:{reporter}:{request_key}".encode("utf-8")
    ).hexdigest()[:24]
    return f"idem-{digest}.md"


def _publish_bug_record_keyed(
    entry: str,
    *,
    scope: str,
    reporter: str,
    request_key: str,
) -> tuple[str, str, bool]:
    """Atomically publish a keyed bug record once; replay returns existing (path, record_id, True)."""
    payload = entry.encode("utf-8")
    record_name = _bug_idem_record_name(scope, reporter, request_key)
    token = uuid.uuid4().hex
    temp_name = f".{token}.tmp"

    with _open_bug_store() as (inbox, _inbox_fd, tmp_fd, records_fd):
        record_path = str(inbox / "records" / record_name)
        try:
            existing_fd, _info = _open_regular_at(records_fd, record_name)
        except FileNotFoundError:
            pass
        else:
            os.close(existing_fd)
            return record_path, record_name, True

        fd = os.open(
            temp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FILE_NOFOLLOW,
            0o600,
            dir_fd=tmp_fd,
        )
        try:
            os.fchmod(fd, 0o600)
            _write_all(fd, payload)
            _sync_fd(fd)
        finally:
            os.close(fd)

        try:
            os.link(
                temp_name,
                record_name,
                src_dir_fd=tmp_fd,
                dst_dir_fd=records_fd,
            )
            _sync_fd(records_fd)
            return record_path, record_name, False
        except FileExistsError:
            return record_path, record_name, True
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EXDEV, errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            # Fallback if filesystem forbids hardlinks: atomic O_CREAT|O_EXCL in records/.
            try:
                rec_fd = os.open(
                    record_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FILE_NOFOLLOW,
                    0o600,
                    dir_fd=records_fd,
                )
            except FileExistsError:
                return record_path, record_name, True
            try:
                os.fchmod(rec_fd, 0o600)
                _write_all(rec_fd, payload)
                _sync_fd(rec_fd)
            finally:
                os.close(rec_fd)
            _sync_fd(records_fd)
            return record_path, record_name, False
        finally:
            try:
                os.unlink(temp_name, dir_fd=tmp_fd)
                _sync_fd(tmp_fd)
            except FileNotFoundError:
                pass


def _regular_metadata(dir_fd: int, name: str) -> dict:
    fd, info = _open_regular_at(dir_fd, name)
    try:
        return {
            "name": name,
            "dev": info.st_dev,
            "ino": info.st_ino,
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
            "ctime_ns": info.st_ctime_ns,
        }
    finally:
        os.close(fd)


def _bug_snapshot() -> dict:
    with _open_bug_store() as (inbox, inbox_fd, _tmp_fd, records_fd):
        legacy = None
        try:
            legacy = _regular_metadata(inbox_fd, "legacy.md")
        except FileNotFoundError:
            pass
        records = sorted(
            (
                _regular_metadata(records_fd, name)
                for name in os.listdir(records_fd)
                if name.endswith(".md")
            ),
            key=lambda item: item["name"],
        )
        return {
            "inbox": str(inbox),
            "legacy": legacy,
            "records": records,
        }


def _stream_snapshot_file(dir_fd: int, metadata: dict) -> Iterator[bytes]:
    fd, current = _open_regular_at(dir_fd, metadata["name"])
    try:
        if (
            (current.st_dev, current.st_ino, current.st_size)
            != (metadata["dev"], metadata["ino"], metadata["size"])
        ):
            raise RuntimeError(f"bug inbox snapshot changed: {metadata['name']}")
        remaining = metadata["size"]
        while remaining:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                raise OSError(f"unexpected EOF reading bug record: {metadata['name']}")
            remaining -= len(chunk)
            yield chunk
    finally:
        os.close(fd)


def _stream_bug_snapshot(snapshot: dict) -> Iterator[bytes]:
    with _open_bug_store() as (_inbox, inbox_fd, _tmp_fd, records_fd):
        if snapshot["legacy"]:
            yield from _stream_snapshot_file(inbox_fd, snapshot["legacy"])
        for metadata in snapshot["records"]:
            yield from _stream_snapshot_file(records_fd, metadata)


BUG_NOTIFY_INLINE_TIMEOUT_S = 1.0


@router.post("/api/report_bug")
async def report_bug_endpoint(req: Request):
    from app.tasks import spawn_supervised

    data = await req.json()
    title = data.get("title", "Untitled")
    description = data.get("description", "")
    reporter = data.get("reporter", "unknown")
    scope = data.get("scope", "")
    headers = getattr(req, "headers", None)
    header_idem = headers.get("idempotency-key", "").strip() if headers else ""
    body_idem = str(data.get("request_key") or "").strip()
    if header_idem and body_idem and header_idem != body_idem:
        return JSONResponse(
            {"error": "Idempotency-Key header and request_key mismatch"},
            status_code=400,
        )
    request_key = header_idem or body_idem
    if len(request_key) > 128:
        return JSONResponse(
            {"error": "request_key exceeds 128 characters"},
            status_code=400,
        )
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    entry = f"\n## [{ts}] {title}\n- **Reporter:** {reporter}\n- **Scope:** {scope}\n{description}\n"
    try:
        if request_key:
            record_path, record_id, deduplicated = await asyncio.to_thread(
                _publish_bug_record_keyed,
                entry,
                scope=scope,
                reporter=reporter,
                request_key=request_key,
            )
        else:
            record_path, record_id = await asyncio.to_thread(_publish_bug_record, entry)
            deduplicated = False
    except Exception as exc:
        error = err_text(exc)
        logger.exception(f"report_bug failed: {error}")
        return JSONResponse({"error": error}, status_code=500)

    if deduplicated:
        return {
            "result": f"Bug reported: {title}. Read: /api/report_bug",
            "record_id": record_id,
            "path": record_path,
            "view_url": "/api/report_bug",
            "notified": "skipped (deduplicated)",
            "deduplicated": True,
        }

    # Запись в стор уже состоялась и не должна зависеть от судьбы уведомления (#56):
    # репорт зарегистрирован, даже если сообщать о нём некому или не вышло.
    # Медленная доставка продолжается фоном через spawn_supervised, не вешая HTTP 200.
    async def _deliver_bug_notice() -> str:
        try:
            from app.notify import notify_bug_report

            return await notify_bug_report(
                manager, scope=scope, reporter=reporter, title=title, record_id=record_id,
            )
        except Exception as notify_error:
            outcome = f"уведомление упало: {type(notify_error).__name__}: {notify_error}"
            logger.warning("bug report %s notification failed: %s", record_id, outcome)
            return outcome

    notify_task = spawn_supervised(
        _deliver_bug_notice(),
        f"bug report notification {record_id}",
    )
    try:
        notified = await asyncio.wait_for(
            asyncio.shield(notify_task),
            timeout=BUG_NOTIFY_INLINE_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        notified = "queued"
    return {
        "result": f"Bug reported: {title}. Read: /api/report_bug",
        "record_id": record_id,
        "path": record_path,
        "view_url": "/api/report_bug",
        "notified": notified,
    }


@router.get("/api/report_bug")
async def read_bug_reports():
    try:
        snapshot = await asyncio.to_thread(_bug_snapshot)
    except Exception as exc:
        error = err_text(exc)
        logger.exception(f"report_bug read failed: {error}")
        return JSONResponse({"error": error}, status_code=500)
    return StreamingResponse(
        _stream_bug_snapshot(snapshot),
        media_type="text/markdown",
        headers={"Content-Disposition": 'inline; filename="BUGS.md"'},
    )


_MCP_GUARD_EPOCH = uuid.uuid4().hex


@router.get("/api/mcp/guard-turn")
async def mcp_guard_turn(request: Request):
    from app.harness_guards import LOOP_DETECT_ENABLED, LOOP_WARN_STREAK
    from app.mcp_proof import PROOF_HEADER, check_mcp_proof

    session_id = request.headers.get("x-orchestra-session-id", "").strip()
    if not check_mcp_proof(session_id, request.headers.get(PROOF_HEADER, "")):
        return JSONResponse({"error": {"code": "mcp_proof_required"}}, status_code=403)
    session = manager.sessions.get(session_id)
    if (LOOP_DETECT_ENABLED and session and session.status.value == "running"
            and session.backend_type != "harness"):
        return {
            "turn": f"{_MCP_GUARD_EPOCH}:{session._turn_gen}:{session._turn_start}",
            "warn_streak": LOOP_WARN_STREAK,
        }
    return {"turn": ""}


async def acp_mcp_turn_active(session_id: str, token: str, *, proof_verified: bool = False) -> bool:
    from app.acp_mux_client import AcpMuxClient, CONTROL_TIMEOUT, external_acp_mux_enabled
    from app.acp_mux_policy import hub_acp_mux_enabled, mux_home_for_session, use_external_mux_for_model
    from app.antigravity_acp import AcpError, orchestra_mcp_turn_active

    if orchestra_mcp_turn_active(session_id, token):
        return True
    if not external_acp_mux_enabled() and not hub_acp_mux_enabled():
        return False
    if not session_id or (not token and not proof_verified):
        return False

    from app.db import get_session

    client = None
    try:
        async with asyncio.timeout(CONTROL_TIMEOUT):
            session = await asyncio.to_thread(get_session, session_id)
            if session is None:
                return False
            if not use_external_mux_for_model(session.get("model") or ""):
                return False
            client = AcpMuxClient(mux_home_for_session(session))
            await client.connect()
            return await client.check_mcp_grant(session_id, token, proof_verified=proof_verified)
    except (AcpError, OSError, TimeoutError, ValueError, sqlite3.Error):
        return False
    finally:
        if client is not None:
            await client.disconnect()


@router.get("/api/antigravity/mcp-turn")
async def antigravity_mcp_turn(request: Request):
    from app.mcp_proof import ACP_MCP_TOKEN_HEADER, PROOF_HEADER, check_mcp_proof

    session_id = request.headers.get("x-orchestra-session-id", "").strip()
    if not check_mcp_proof(session_id, request.headers.get(PROOF_HEADER, "")):
        return JSONResponse({"error": {"code": "mcp_proof_required"}}, status_code=403)
    if not await acp_mcp_turn_active(
        session_id, request.headers.get(ACP_MCP_TOKEN_HEADER, ""), proof_verified=True,
    ):
        return JSONResponse({"error": {"code": "acp_mcp_turn_refused"}}, status_code=403)
    return {"ok": True}


@router.get("/api/orchestrators")
async def list_orchestrators(request: Request = None, response: Response = None):
    from app import tg_read_poll
    from app.prompting import is_orchestrator_role
    from app.db import get_last_assistant_log_map, get_last_turn_map
    from app.limit_wake import safe_limit_wake_marks

    active = [s.to_dict() for s in manager.sessions.values() if s.is_orchestrator]
    active_ids = {s["id"] for s in active}
    running_scopes = {s.scope for s in manager.sessions.values() if s.status.value == "running"}
    waiting_scopes = {s.scope for s in manager.sessions.values() if s.status.value == "waiting"}

    def _load_orchestrator_db_state():
        db_orchs = [
            s for s in get_all_sessions()
            if is_orchestrator_role(s.get("role", "worker")) and s["id"] not in active_ids
        ]
        all_ids = [o["id"] for o in active if o.get("id")] + [
            o["id"] for o in db_orchs if o.get("id")
        ]
        turn_map = get_last_turn_map(all_ids)
        reply_map = get_last_assistant_log_map(all_ids)
        marks = safe_limit_wake_marks()
        inbox, pending = tg_read_poll.dashboard_state(request, active + db_orchs, reply_map)
        return db_orchs, turn_map, reply_map, marks, inbox, pending

    db_orchs, turn_map, reply_map, marks, inbox, pending = await asyncio.to_thread(_load_orchestrator_db_state)
    if response is not None:
        response.headers["Cache-Control"] = "private, no-store"
    if pending:
        tg_read_poll.request_poll(pending)
    result = active + db_orchs
    for o in result:
        if o.get("id") in marks:
            o["limit_wake"] = marks[o["id"]]
        # Системный промпт — 92.8% веса этого ответа по проводу (19.8 КБ из 21.3 КБ на
        # пяти записях, замер в .orchestra/tasks/71/research.md), и в списке его не читает никто:
        # ни дашборд, ни MCP. За полным промптом ходят в GET /api/sessions/{name}/prompt.
        # Срезается ЗДЕСЬ, а не в to_dict(): его же отдаёт /api/sessions/{name}, где промпт
        # нужен. И в обоих путях сразу — активные сессии и строки БД лежат в одном списке,
        # иначе поле осталось бы у половины записей.
        o.pop("system_prompt", None)
        o["any_running"] = o.get("scope", "") in running_scopes
        o["any_waiting"] = o.get("scope", "") in waiting_scopes
        if not o.get("last_turn_ts"):
            o["last_turn_ts"] = turn_map.get(o["id"])
        o["last_assistant_log_id"] = reply_map.get(o["id"])
        o["tg_read_log_id"] = inbox.get(o["id"], 0)
        o.update(cache_policy_for_runtime(runtime_for_record(o)))
    return result


@router.delete("/api/orchestrators/{name}")
async def delete_orchestrator(name: str, scope: str, delete_tg_topics: bool = False):
    try:
        result = await manager.remove_scope(scope, delete_tg_topics=delete_tg_topics)
    except Exception as e:
        logger.error(f"orchestrator remove failed for {name}: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)
    return {"ok": True, **result}


@router.post("/api/orchestrators/{name}/change-scope")
async def change_orchestrator_scope_endpoint(name: str, req: ChangeScopeRequest):
    new_scope = req.new_scope.rstrip("/")
    new_cwd = (req.new_cwd or req.new_scope).rstrip("/")
    if not _is_safe_path(new_scope) or not _is_safe_path(new_cwd):
        return JSONResponse({"error": "path not in allowed roots"}, status_code=403)
    result = await manager.change_orchestrator_scope(
        name, req.old_scope.rstrip("/"), new_scope, new_cwd)
    if result.get("error"):
        return JSONResponse(result, status_code=409)
    return result


@router.get("/api/test-lock")
async def test_lock_status_endpoint(scope: str):
    lock = get_test_lock(scope) or {}
    return {"held": bool(lock), **{key: lock.get(key) for key in ("holder", "reason", "acquired_at")}}


@router.post("/api/test-lock/acquire")
async def acquire_lock_endpoint(req: TestLockRequest):
    acquired, holder = acquire_test_lock(req.scope, req.holder, req.reason,
                                         holder_session_id=req.holder_session_id)
    return {"acquired": acquired, "holder": holder}


@router.post("/api/test-lock/release")
async def release_lock_endpoint(req: TestLockRequest):
    released = release_test_lock(req.scope, req.holder, holder_session_id=req.holder_session_id)
    return {"released": released}


_restart_tasks: set[asyncio.Task] = set()

RESTART_DURABLE_STATE_BUDGET_S = 30.0
RESTART_OUTCOME_RECORD_BUDGET_S = 5.0
# Durable flush and outcome journal are bounded; worker turns add no wait at all.
RESTART_PREPARATION_BUDGET_S = 50.0
# restart_guard reap <= 6 с; resume <= 2 с, а его INTERRUPTED fallback stop <= 5 с.
RESTART_ABORT_CLEANUP_BUDGET_S = 15.0
RESTART_PREPARATION_CEILING_S = (
    RESTART_PREPARATION_BUDGET_S + RESTART_ABORT_CLEANUP_BUDGET_S
)


def _drain_sessions() -> list:
    """Живые сессии одним местом — тест подменяет именно её."""
    return list(manager.sessions.values())


def _record_restart_outcome(outcome: dict) -> None:
    """Записать итог дренажа ДО сигнала: после него отчитываться уже некому.

    Процесс умирает внутри workflow, поэтому ни HTTP-ответ, ни живой TG-канал итог
    не донесут — переживает рестарт только запись на диск. Потребитель — существующий
    журнал сессии в дашборде; нового эндпоинта и таблицы не заводим (#220 T3).
    """
    from app.db import add_log

    ts = datetime.now(timezone.utc)
    summary = (
        f"[system] рестарт: дренаж {outcome['waited_s']:.1f} с, "
        f"разорвано ходов: {outcome['cut_turns']}"
    )
    logger.warning(summary)
    for session_id in outcome["cut_ids"]:
        add_log(session_id, ts, "system",
                f"{summary}. Твой ход прерван; сессия восстановится после запуска, "
                "получит уведомление и продолжит задачу с проверкой результатов действий.")


async def _record_restart_outcome_bounded(outcome: dict) -> dict | None:
    """Keep a locked audit write from stretching the front-end preparation ceiling."""
    try:
        await asyncio.wait_for(
            asyncio.to_thread(_record_restart_outcome, outcome),
            timeout=RESTART_OUTCOME_RECORD_BUDGET_S,
        )
        return None
    except Exception as error:
        logger.warning("could not record restart outcome: %s: %s",
                       type(error).__name__, error)
        return {
            "ok": False,
            "phase": "restart_outcome",
            "task_class": "_record_restart_outcome",
            "reason": f"{type(error).__name__}: {error}",
        }


async def _drain_restart_durable_state() -> dict:
    """Bound the final session DB/log flush before the restart becomes irreversible."""
    try:
        result = await asyncio.wait_for(
            manager.drain_restart_persistence(),
            timeout=RESTART_DURABLE_STATE_BUDGET_S,
        )
        if isinstance(result, dict) and result.get("ok") is False:
            losses = result.get("losses") or []
            reasons = [str(loss.get("reason", "")) for loss in losses if loss.get("reason")]
            return {
                **result,
                "phase": "session_db",
                "task_class": "AgentSession._drain_handoff_log_writes",
                "reason": "; ".join(reasons) or "session journal persistence failed",
            }
        return result
    except TimeoutError:
        return {
            "ok": False,
            "phase": "session_db",
            "task_class": "AgentSession._drain_handoff_log_writes",
            "reason": (
                "TimeoutError: deadline exceeded after "
                f"{RESTART_DURABLE_STATE_BUDGET_S}s"
            ),
        }
    except Exception as error:
        return {
            "ok": False,
            "phase": "session_db",
            "task_class": "AgentSession._drain_handoff_log_writes",
            "reason": f"{type(error).__name__}: {error}",
        }


def _arm_supervisor_exit_guard(
    *,
    target_pid: int | None = None,
    start_ticks: int | None = None,
    post_cleanup_budget: float = restart_guard.RESTART_POST_CLEANUP_EXIT_BUDGET_S,
    event_log: str | Path | None = None,
) -> restart_guard.GuardHandle:
    """Arm the independent helper after all pre-signal durability barriers pass."""
    from app.backend_jsonrpc import process_start_time

    target_pid = os.getpid() if target_pid is None else target_pid
    start_ticks = process_start_time(target_pid) if start_ticks is None else start_ticks
    return restart_guard.arm_guard(
        target_pid=target_pid,
        start_ticks=start_ticks,
        post_cleanup_budget=post_cleanup_budget,
        event_log=event_log,
    )


async def restart_preflight() -> dict:
    """Close both admission gates BEFORE systemd is invoked (#230 T6).

    A gate inside the lifespan is too late: by then `systemctl restart` is already committed
    and nobody can be told "no". Order matters — close admission FIRST, so nothing new starts
    a side effect while we wait, THEN drain what was already accepted.

    Живая мутация рестарт больше НЕ отменяет (решение юзера 28.08.2026). Отсюда возвращался
    `ok: False`, и `restart_server` отвечал 409 «still in flight after 0s» — то самое «нажатие
    не делало ничего», ради отмены которого бюджет дренажа и обнулили. Дренаж оставлен
    вызовом, но ждёт он ровно `app.main.MUTATING_DRAIN_BUDGET_S`, а тот 0.0 — сегодня здесь
    не ждут ничего, и ненулевой бюджет вернул бы сюда ожидание, которого никто не просил.
    Незавершённые мутации считает `_do_restart_service` для отчёта.
    """
    from app import main as app_main

    # BOTH gates, both before the first await. Closing only the HTTP half left a window where
    # a new agent turn could start after the drain had taken its snapshot — so the very turn
    # the drain protects was the one the signal cut (#237 T3).
    manager.begin_drain()
    app_main.close_mutating_admission()
    await app_main.drain_mutating_requests()
    return {"ok": True}


# HTTP uses Starlette BackgroundTasks, so the response lifecycle itself is the flush barrier.
_RESPONSE_FLUSH_PAUSE_S = 0.0
_WATCHDOG_MARGIN_S = 120.0  # durable flush + outcome write, generously


def _watchdog_budget_s() -> float:
    """How long the safety net waits before deciding the restart is not coming.

    `MUTATING_DRAIN_BUDGET_S` is read at call time on purpose: `app.main` imports this module,
    so a module-level import would be circular, and copying the number would give one budget
    two owners — the same mistake in a new place.
    """
    from app import main as app_main

    return (_RESPONSE_FLUSH_PAUSE_S          # let the HTTP response leave first
            + app_main.MUTATING_DRAIN_BUDGET_S  # the restart path drains HTTP a second time
            + _WATCHDOG_MARGIN_S)            # durable flush + the outcome write

#: Which restart attempt is current. A watchdog belongs to the attempt that armed it: firing
#: into a LATER attempt would strip descriptors out of systemd's store and reopen both gates
#: mid-transaction, from a coroutine that has no idea any of it is happening.
_restart_attempt = 0
_pending_restart_wake_id: str | None = None
# Последняя ОТМЕНА рестарта: причина и время. Отдаётся следующим ответом /api/restart,
# иначе «ok, scheduled» неотличимо от рестарта, который потом молча не состоялся.
_last_restart_abort: dict | None = None


async def _reopen_admission_if_still_alive(attempt: int = 0) -> None:
    """Undo the preflight's admission gate if the restart never arrived (#230 T6).

    A real restart kills this process, so in the happy path this coroutine simply dies with it
    and the sleep is never observed. Reaching the end means the signal did not do its job.

    It outlasts the remaining bounded preparation and stands down if its own attempt is no
    longer current. Worker turns are not part of this budget because restart never waits for
    them.
    """
    budget = _watchdog_budget_s()
    await asyncio.sleep(budget)
    if attempt != _restart_attempt:
        logger.info("restart watchdog for attempt %d stood down: attempt %d is current",
                    attempt, _restart_attempt)
        return
    # Reopening the gates is not enough. A fleet that was already prepared is quiesced and
    # stored: those agents would stay deaf and their descriptors would sit in systemd's store
    # until it fills up. Give them their readers back too (found by the pre-mortem).
    await _abort_restart(
        f"no restart within {budget}s of a successful preflight")
    logger.error(
        "restart did not happen within %ss after a successful preflight; "
        "both admissions reopened", budget,
    )


async def _prepare_restart_service() -> dict:
    """Finish every fallible restart step while the HTTP caller can still see its result."""
    try:
        return await asyncio.wait_for(
            _do_restart_service(), timeout=RESTART_PREPARATION_BUDGET_S,
        )
    except TimeoutError:
        reason = (
            "restart preparation deadline exceeded after "
            f"{RESTART_PREPARATION_BUDGET_S:g}s"
        )
        cleanup_timed_out = False
        try:
            await asyncio.wait_for(
                _abort_restart(reason), timeout=RESTART_ABORT_CLEANUP_BUDGET_S,
            )
        except TimeoutError:
            cleanup_timed_out = True
            from app import main as app_main
            manager.end_drain()
            app_main.open_mutating_admission()
            logger.critical(
                "restart abort cleanup exceeded %.0fs; admissions reopened after guard's "
                "bounded disarm window",
                RESTART_ABORT_CLEANUP_BUDGET_S,
            )
        if cleanup_timed_out:
            reason += (
                "; abort cleanup deadline exceeded after "
                f"{RESTART_ABORT_CLEANUP_BUDGET_S:g}s"
            )
        return {
            "ok": False,
            "phase": "preparation",
            "reason": reason,
            "waited_s": (
                RESTART_PREPARATION_CEILING_S
                if cleanup_timed_out else RESTART_PREPARATION_BUDGET_S
            ),
            "preparation_ceiling_s": RESTART_PREPARATION_CEILING_S,
            "cut_turns": 0,
            "cut_names": [],
            "cut_ids": [],
        }
    except BaseException:
        from app import main as app_main
        # A failed preparation must not leave admission closed indefinitely.
        await _abort_restart("the restart path failed")
        app_main.open_mutating_admission()
        logger.exception("restart path failed; admission reopened")
        raise


PLANNED_RESTART_SYSTEMCTL_ENV = "ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL"
PLANNED_RESTART_UNIT_ENV = "ORCHESTRA_SYSTEMD_UNIT"
PLANNED_RESTART_DEFAULT_UNIT = "orchestra.service"
PLANNED_RESTART_SYSTEMCTL_TIMEOUT_S = 5.0
_SYSTEMCTL_TERMINATE_GRACE_S = 0.5
_SYSTEMCTL_STDERR_SNIPPET_LIMIT = 240
_SYSTEMD_UNIT_RE = re.compile(r"^[A-Za-z0-9_.@-]+\.service$")


def _planned_restart_systemctl_skip_reason() -> str | None:
    """Return None when planned restart should try systemctl, else a fallback reason."""
    raw_toggle = os.environ.get(PLANNED_RESTART_SYSTEMCTL_ENV)
    normalized_toggle = (raw_toggle or "").strip().lower()
    if normalized_toggle in {"0", "false", "no", "off"}:
        return f"{PLANNED_RESTART_SYSTEMCTL_ENV}={raw_toggle!r}"

    invocation_id = (os.environ.get("INVOCATION_ID") or "").strip()
    if not invocation_id:
        return "INVOCATION_ID unset (not running under systemd)"

    pid_str = str(os.getpid())
    exec_pid = (os.environ.get("SYSTEMD_EXEC_PID") or "").strip()
    if exec_pid and exec_pid != pid_str:
        return f"SYSTEMD_EXEC_PID={exec_pid} does not match pid {pid_str}"
    listen_pid = (os.environ.get("LISTEN_PID") or "").strip()
    if listen_pid and listen_pid != pid_str:
        return f"LISTEN_PID={listen_pid} does not match pid {pid_str}"

    # Prevent pytest subprocesses (e.g. merge_test_gate) inheriting INVOCATION_ID from
    # a live systemd-managed Orchestra from accidentally restarting the live service.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        explicit_on = normalized_toggle in {"1", "true", "yes", "on"}
        if not explicit_on and exec_pid != pid_str:
            return "PYTEST_CURRENT_TEST active without explicit opt-in"

    return None


def _validated_planned_restart_unit() -> tuple[str | None, str | None]:
    raw = os.environ.get(PLANNED_RESTART_UNIT_ENV)
    unit = PLANNED_RESTART_DEFAULT_UNIT if raw is None or not raw.strip() else raw.strip()
    if unit.startswith((".", "-")) or not _SYSTEMD_UNIT_RE.fullmatch(unit):
        return None, f"invalid {PLANNED_RESTART_UNIT_ENV}={raw!r}"
    return unit, None


async def _try_systemctl_restart(unit: str) -> tuple[bool, str]:
    argv = [
        "systemctl",
        "--no-ask-password",
        "restart",
        "--no-block",
        unit,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        return False, f"systemctl not found: {exc}"
    except OSError as exc:
        return False, f"systemctl spawn failed ({type(exc).__name__}): {exc}"

    try:
        _stdout, stderr = await asyncio.wait_for(
            proc.communicate(),
            timeout=PLANNED_RESTART_SYSTEMCTL_TIMEOUT_S,
        )
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=_SYSTEMCTL_TERMINATE_GRACE_S)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)
        except Exception:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
        return False, f"systemctl timed out after {PLANNED_RESTART_SYSTEMCTL_TIMEOUT_S:g}s"
    except BaseException:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        raise

    if proc.returncode == 0:
        return True, ""

    stderr_text = (stderr or b"").decode("utf-8", errors="replace").strip()
    stderr_snippet = " ".join(stderr_text.split())[:_SYSTEMCTL_STDERR_SNIPPET_LIMIT]
    detail = f"systemctl exited with rc={proc.returncode}"
    if stderr_snippet:
        detail += f" stderr={stderr_snippet!r}"
    return False, detail


async def _dispatch_planned_restart() -> str:
    """Trigger planned restart via systemctl --no-block, falling back to self-SIGINT."""
    skip_reason = _planned_restart_systemctl_skip_reason()
    if skip_reason is not None:
        logger.warning(
            "planned restart skipping systemctl (%s); falling back to SIGINT",
            skip_reason,
        )
        os.kill(os.getpid(), signal.SIGINT)
        return "sigint"

    unit, unit_error = _validated_planned_restart_unit()
    if unit_error is not None or unit is None:
        logger.warning(
            "planned restart rejected unit (%s); falling back to SIGINT",
            unit_error,
        )
        os.kill(os.getpid(), signal.SIGINT)
        return "sigint"

    ok, detail = await _try_systemctl_restart(unit)
    if ok:
        logger.info(
            "planned restart dispatched via systemctl restart --no-block (unit=%s)",
            unit,
        )
        return "systemctl"

    logger.warning(
        "planned restart via systemctl failed (%s); falling back to SIGINT",
        detail,
    )
    os.kill(os.getpid(), signal.SIGINT)
    return "sigint"


async def _signal_restart_after_response() -> dict:
    """Signal only after the prepared outcome had time to leave over HTTP."""
    await asyncio.sleep(_RESPONSE_FLUSH_PAUSE_S)
    try:
        from app.live_broker import broker
        broker.close_subscribers()
        method = await _dispatch_planned_restart()
        return {"ok": True, "method": method}
    except BaseException as error:
        reason = f"{type(error).__name__}: {error}"
        await _abort_restart(f"restart signal failed: {reason}")
        logger.exception("restart signal failed; admission reopened")
        raise


async def _signal_restart_and_disarm_on_failure(watchdog: asyncio.Task) -> dict:
    try:
        return await _signal_restart_after_response()
    except BaseException:
        watchdog.cancel()
        raise


async def _restart_service_after_response(*, signal: bool = True) -> dict:
    """Compatibility seam for TG/tests: prepare, then optionally signal this supervisor."""
    outcome = await _prepare_restart_service()
    if signal and outcome.get("ok") and outcome.get("prepared"):
        await _signal_restart_after_response()
    return outcome


async def _abort_restart(reason: str) -> None:
    """Reopen admission after disarming this restart attempt."""
    from app import main as app_main

    # Publish before cleanup: read-only heartbeat remains available even when rollback must
    # stay fail-closed, so the dashboard still names the current attempt's failure.
    app_main.note_restart_failure(reason)
    # One owner for every abort, including the watchdog's normal-return path. Leaving a helper
    # armed while resuming the old generation lets a later teardown marker kill a recovered
    # supervisor from an attempt that no longer owns it.
    try:
        await restart_guard.abort_guard(reason)
    except BaseException as error:
        logger.critical(
            "restart guard disarm unproven; refusing rollback/gate reopen: %s: %s",
            type(error).__name__,
            error,
        )
        raise
    manager.end_drain()
    app_main.open_mutating_admission()
    from app.live_broker import broker
    broker.reopen()
    global _pending_restart_wake_id
    if _pending_restart_wake_id:
        from app.db import clear_restart_orchestra_wake

        wake_id, _pending_restart_wake_id = _pending_restart_wake_id, None
        clear_restart_orchestra_wake(expected_wake_id=wake_id)
    # Отмена уходила ТОЛЬКО в лог: вызвавший получил ok/scheduled и ждал события, которого
    # не будет. 25.08 так сгорело пять рестартов подряд и полчаса на «рестарт был?».
    global _last_restart_abort
    _last_restart_abort = {"reason": str(reason), "at": datetime.now(timezone.utc).isoformat()}
    logger.warning("restart aborted (%s): no signal sent", reason)


async def _do_restart_service() -> dict:
    from app import main as app_main

    # Нажатая кнопка рестарта ничем не отменяется (решение юзера 28.08.2026). Раньше живой
    # мутирующий вызов отменял рестарт целиком, и нажатие не делало ничего — это ровно то,
    # чего быть не должно. Незавершённые мутации по-прежнему пересчитываются, но только для
    # ОТЧЁТА: агент увидит неизвестный исход и переспросит, а рестарт состоится.
    await app_main.drain_mutating_requests()
    abandoned_mutations = app_main.inflight_mutating_count()

    started = time.monotonic()
    sessions = _drain_sessions()
    cut_sessions = [session for session in sessions if session.is_busy]
    # Restart never hands a loaded backend over. shutdown_all() will call the ordinary
    # session.stop() path for every session; a RUNNING one persists INTERRUPTED and startup's
    # auto_resume_all() wakes it again.
    # Работа, начавшаяся во время подготовки, рестарт больше НЕ отменяет: гонка «успел ли
    # кто-то влезть» решалась в пользу того, кто влез, и кнопка проигрывала её тем чаще, чем
    # больше в контуре агентов.
    abandoned_mutations = max(abandoned_mutations, app_main.inflight_mutating_count())

    cut_ids = [session.id for session in cut_sessions]
    outcome = {
        "ok": True,
        "prepared": True,
        "handed_over": [],
        "waited_s": time.monotonic() - started,
        "turn_grace_s": 0.0,
        "cut_turns": len(cut_sessions),
        "cut_names": [session.name for session in cut_sessions],
        "cut_ids": cut_ids,
        "restore_after_restart": cut_ids,
        "abandoned_mutations": abandoned_mutations,
    }
    durable_state = await _drain_restart_durable_state()
    if isinstance(durable_state, dict) and durable_state.get("ok") is False:
        logger.error(
            "restart durable-state barrier failed: pid=%d phase=%s task_class=%s reason=%s",
            os.getpid(),
            durable_state["phase"],
            durable_state["task_class"],
            durable_state["reason"],
        )
        outcome["journal_loss"] = durable_state
    elif isinstance(durable_state, dict) and durable_state.get("retried_log_writes"):
        outcome["retried_log_writes"] = durable_state["retried_log_writes"]
    record_loss = await _record_restart_outcome_bounded(outcome)
    if record_loss is not None:
        # Побочный учёт не имеет права отменить основное действие: дедлайн назван
        # безусловным, и сбой записи не делает рестарт менее обязательным (класс #215).
        outcome.setdefault("journal_loss", record_loss)
    _arm_supervisor_exit_guard()
    return outcome


def _disarm_watchdog_if_aborted(done: asyncio.Task, watchdog: asyncio.Task) -> None:
    """Stand the watchdog down when the attempt ended WITHOUT signalling (#237).

    Deliberately not "whenever the attempt finishes": the one case the watchdog exists for is
    a signal that failed to kill us, and there the attempt has completed normally. An abort,
    by contrast, has already reopened both gates itself, so a live watchdog there can only
    fire into whatever comes next.
    """
    if done.cancelled():
        watchdog.cancel()
        return
    if done.exception() is not None:
        watchdog.cancel()  # the failure path reopened the gates already
        return
    outcome = done.result()
    if isinstance(outcome, dict) and outcome.get("ok") is False:
        watchdog.cancel()


async def restart_server(
    background_tasks: BackgroundTasks | None = None,
    *,
    wake_request: dict | None = None,
    readiness: bytes | None = None,
    expected_wake_id: str | None = None,
):
    global _restart_attempt, _pending_restart_wake_id
    readiness = await _require_restart_readiness(readiness)
    if expected_wake_id is not None and _pending_restart_wake_id != expected_wake_id:
        return {"ok": False, "scheduled": False, "reason": "Restart wake is no longer pending"}
    _cancel_deferred_owner_restart()
    watchdog = None
    preflight_succeeded = False
    saved_wake_id: str | None = None
    try:
        from app import main as app_main
        app_main.clear_restart_failure()
        verdict = await restart_preflight()
        # В проде ветка недостижима: preflight отказов больше не возвращает. Держит её мок в
        # tests/test_fd_adopt.py — снимать вместе с ним и контрактом `ok` (follow-up).
        if not verdict["ok"]:
            raise HTTPException(409, verdict["reason"])
        preflight_succeeded = True
        # The preflight left BOTH gates closed so nothing new starts. If the restart does not
        # actually happen, they must not stay shut: a stuck-closed gate answers every mutating
        # tool call with "retry later" and refuses every agent turn, forever.
        _restart_attempt += 1
        attempt = _restart_attempt
        watchdog = asyncio.create_task(_reopen_admission_if_still_alive(attempt))
        _restart_tasks.add(watchdog)
        watchdog.add_done_callback(_restart_tasks.discard)
        # Await every fallible preparation step so THIS response names THIS attempt's
        # failure/journal loss. Only the self-signal stays deferred, giving JSON time to flush.
        outcome = await _restart_service_after_response(signal=False)
        if not outcome.get("ok"):
            watchdog.cancel()
            raise HTTPException(409, detail=outcome)
        if outcome.get("prepared"):
            if wake_request is not None:
                from app.db import save_restart_orchestra_wake

                saved_wake_id = uuid.uuid4().hex
                _pending_restart_wake_id = saved_wake_id
                try:
                    await asyncio.to_thread(
                        save_restart_orchestra_wake,
                        {
                            **wake_request,
                            "wake_id": saved_wake_id,
                            "cut_names": list(outcome.get("cut_names") or []),
                            "cut_ids": list(outcome.get("cut_ids") or []),
                            "old_pid": os.getpid(),
                        },
                    )
                except BaseException:
                    # Preparation already armed the exit guard. A failed wake
                    # write must not leave the live service unable to admit turns.
                    await _abort_restart("restart wake marker write failed")
                    saved_wake_id = None  # rollback already cleared this marker
                    raise
            try:
                await _require_restart_readiness(readiness)
            except BaseException as error:
                reason = (
                    str(error.detail) if isinstance(error, _RestartReadinessRejected)
                    else "restart readiness check cancelled during preparation"
                )
                await _abort_restart(reason)
                saved_wake_id = None
                raise
            if background_tasks is not None:
                # Starlette runs BackgroundTasks only after the response body is sent. This is
                # the ordering guarantee the old fixed 0.5-second guess could not provide.
                background_tasks.add_task(
                    _signal_restart_and_disarm_on_failure, watchdog,
                )
            else:
                # In-process callers have no ASGI response lifecycle.
                task = asyncio.create_task(
                    _signal_restart_and_disarm_on_failure(watchdog)
                )
                _restart_tasks.add(task)
                task.add_done_callback(_restart_tasks.discard)
                task.add_done_callback(
                    lambda done: _disarm_watchdog_if_aborted(done, watchdog)
                )
    except BaseException:
        if saved_wake_id:
            from app.db import clear_restart_orchestra_wake

            if _pending_restart_wake_id == saved_wake_id:
                _pending_restart_wake_id = None
            clear_restart_orchestra_wake(expected_wake_id=saved_wake_id)
        # Nothing was scheduled, so nobody downstream will ever reopen the gates for us.
        if watchdog is not None:
            watchdog.cancel()
        # Once preflight succeeded, downstream owns rollback. If guard disarm was unproven,
        # reopening here would let new work start under a helper that may still kill us.
        if not preflight_succeeded:
            app_main.open_mutating_admission()
            manager.end_drain()
        raise
    global _last_restart_abort
    previous_abort, _last_restart_abort = _last_restart_abort, None
    response = {**outcome, "ok": True, "scheduled": bool(outcome.get("prepared"))}
    if saved_wake_id:
        response["wake_scheduled"] = True
        response["wake_id"] = saved_wake_id
    if previous_abort:
        response["previous_attempt_aborted"] = previous_abort
    return response


class _RestartReadinessRejected(HTTPException):
    pass


async def _require_restart_readiness(previous: bytes | None = None) -> bytes:
    try:
        return await check_restart_readiness(previous)
    except RestartReadinessError as error:
        from app import main as app_main

        reason = f"Restart preflight failed. {error}"
        app_main.note_restart_failure(reason)
        logger.warning("%s", reason)
        raise _RestartReadinessRejected(409, reason) from error


def _restart_wake_actor(request: Request) -> dict | None:
    from app.routes.temp_rules import _actor
    from app.temp_rules import _is_orchestra_orchestrator

    actor = _actor(request)
    if (
        actor
        and actor.get("role") == "orchestrator"
        and actor.get("is_orchestrator")
        and not (actor.get("parent_name") or actor.get("parent_id"))
        and _is_orchestra_orchestrator(actor)
    ):
        return actor
    return None


def _restart_not_authorized() -> JSONResponse:
    return JSONResponse(
        {"error": "restart_orchestra is restricted to Orchestra-orchestrator"},
        status_code=403,
    )


def _restart_wake_request(actor: dict, reason: str) -> dict:
    return {
        "session_id": actor["id"],
        "session_name": actor["name"],
        "scope": actor["scope"],
        "reason": reason.strip(),
    }


@router.post("/api/restart")
async def restart_server_route(request: Request, background_tasks: BackgroundTasks):
    from app.restart_drain import (
        DEFAULT_DRAIN_TIMEOUT_S,
        DEFAULT_RESTART_MODE,
        VALID_DRAIN_MODES,
        get_drain_controller,
    )

    raw_body = await request.body()
    payload: dict = {}
    if raw_body:
        try:
            parsed = json.loads(raw_body)
        except (ValueError, TypeError):
            raise HTTPException(400, "invalid JSON body")
        if not isinstance(parsed, dict):
            raise HTTPException(400, "request body must be a JSON object")
        payload = parsed

    if "mode" in payload and payload["mode"] is not None:
        if not isinstance(payload["mode"], str) or payload["mode"] not in VALID_DRAIN_MODES:
            raise HTTPException(
                400, f"invalid mode: must be one of {sorted(VALID_DRAIN_MODES)}"
            )
    if "drain_timeout_s" in payload and payload["drain_timeout_s"] is not None:
        raw_timeout = payload["drain_timeout_s"]
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            raise HTTPException(400, "drain_timeout_s must be a number")

    mode = str(payload.get("mode") or DEFAULT_RESTART_MODE)
    drain_timeout_s = (
        payload["drain_timeout_s"]
        if payload.get("drain_timeout_s") is not None
        else DEFAULT_DRAIN_TIMEOUT_S
    )
    cancel = bool(payload.get("cancel", False))
    force = bool(payload.get("force", False))
    force_while_owner_active = bool(
        payload.get("force_while_owner_active") or payload.get("owner_override")
    )
    target = str(payload.get("target") or "web")
    reason = str(payload.get("reason") or "")

    wake_caller = bool(payload.get("wake_caller") or payload.get("notify_after_restart"))
    caller_sid = request.headers.get("x-orchestra-session-id", "").strip()
    if caller_sid or wake_caller:
        actor = _restart_wake_actor(request)
        if actor is None:
            return _restart_not_authorized()
        # Older MCP processes use this route. Authenticated agent restarts default to
        # immediate (`mode="force"`, owner decision 2026-12-09) and opt into soft-drain
        # only when `mode="graceful"` or `"drain_then_force"` is explicitly requested.
        return await _request_wake_restart(
            _restart_wake_request(actor, reason),
            mode=mode,
            drain_timeout_s=drain_timeout_s,
            force=force,
            cancel=cancel,
            target=target,
            force_while_owner_active=force_while_owner_active,
        )

    if cancel:
        return _cancel_pending_or_deferred_restart()
    if (
        force
        or ("mode" not in payload and "drain_timeout_s" not in payload)
        or mode == "force"
    ):
        return await restart_server(background_tasks)

    drain = get_drain_controller(manager)
    readiness = await _require_restart_readiness() if not drain.is_draining else None
    _cancel_deferred_owner_restart()

    async def _operator_commit(_drain_id: str, _remaining_busy: list[dict], _wake_req: dict | None) -> dict:
        return await restart_server(None, readiness=readiness)

    return drain.arm_soft_drain(
        reason=reason,
        mode=mode,
        drain_timeout_s=drain_timeout_s,
        target=target,
        requested_by="operator",
        wake_request=None,
        on_commit=_operator_commit,
        on_timeout_open=None,
        task_registry=_restart_tasks,
    )


class OwnerActivityPingRequest(BaseModel):
    source: Literal["dashboard_typing", "dashboard_nav", "dashboard_send", "dashboard_voice"]
    scope: str = ""


@router.post("/api/owner/activity")
async def owner_activity_ping_route(payload: OwnerActivityPingRequest):
    return note_owner_activity(payload.source)


class RestartOrchestraRequest(BaseModel):
    reason: str = ""
    mode: Literal["graceful", "drain_then_force", "force"] = "force"
    drain_timeout_s: int = 90
    force: StrictBool = False
    cancel: StrictBool = False
    target: str = "web"
    force_while_owner_active: StrictBool = False


@dataclass
class _DeferredOwnerRestart:
    defer_id: str
    wake_request: dict
    mode: str
    drain_timeout_s: float | int
    force: bool
    target: str
    created_at: str
    task: asyncio.Task | None = None


_deferred_owner_restart: _DeferredOwnerRestart | None = None


def _has_active_deferred_owner_restart() -> bool:
    deferred = _deferred_owner_restart
    return deferred is not None and (deferred.task is None or not deferred.task.done())


def _cancel_deferred_owner_restart() -> dict | None:
    global _deferred_owner_restart
    deferred = _deferred_owner_restart
    if deferred is None:
        return None
    _deferred_owner_restart = None
    task = deferred.task
    if task is not None and not task.done():
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is not current:
            task.cancel()
    return {
        "defer_id": deferred.defer_id,
        "reason": str(deferred.wake_request.get("reason") or ""),
        "created_at": deferred.created_at,
    }


def _cancel_pending_or_deferred_restart() -> dict:
    from app.restart_drain import get_drain_controller

    cancelled_deferred = _cancel_deferred_owner_restart()
    drain_res = get_drain_controller(manager).cancel()
    if cancelled_deferred is not None:
        if drain_res.get("cancelled"):
            return {
                **drain_res,
                "was_deferred_owner_active": True,
                "deferred_id": cancelled_deferred["defer_id"],
            }
        return {
            "ok": True,
            "cancelled": True,
            "status": "cancelled",
            "state": drain_res.get("state", "open"),
            "was_deferred_owner_active": True,
            "deferred_id": cancelled_deferred["defer_id"],
            "reason": cancelled_deferred["reason"],
        }
    return drain_res


def _pending_restart_payload() -> dict:
    from app.restart_drain import get_drain_controller

    payload = get_drain_controller(manager).status_payload()
    if _has_active_deferred_owner_restart():
        deferred = _deferred_owner_restart
        assert deferred is not None
        owner_state = get_owner_activity_state()
        # Keep pending=False / state="open" while only deferred_owner_active is waiting
        # so the dashboard does not display a scary "~0s" countdown banner.
        return {
            **payload,
            "deferred_owner_active": True,
            "deferred_id": deferred.defer_id,
            "deferred_reason": str(deferred.wake_request.get("reason") or ""),
            "deferred_owner_idle_s": owner_state["owner_idle_s"],
            "deferred_remaining_quiet_s": owner_state["remaining_quiet_s"],
        }
    return {**payload, "deferred_owner_active": False}


@router.get("/api/restart/pending")
async def restart_pending_route():
    return _pending_restart_payload()


@router.post("/api/restart/cancel")
async def restart_cancel_route(request: Request = None):
    if request is not None:
        caller_sid = request.headers.get("x-orchestra-session-id", "").strip()
        if caller_sid and _restart_wake_actor(request) is None:
            return _restart_not_authorized()
    return _cancel_pending_or_deferred_restart()


@router.post("/api/system/restart-orchestra")
async def restart_orchestra_route(request: Request, payload: RestartOrchestraRequest | None = None):
    actor = _restart_wake_actor(request)
    if actor is None:
        return _restart_not_authorized()
    payload = payload or RestartOrchestraRequest()
    return await _request_wake_restart(
        _restart_wake_request(actor, payload.reason),
        mode=payload.mode,
        drain_timeout_s=payload.drain_timeout_s,
        force=payload.force,
        cancel=payload.cancel,
        target=payload.target,
        force_while_owner_active=payload.force_while_owner_active,
    )


def _running_agent_names(mgr, exclude_caller: bool = False) -> list[str]:
    """Cover the cut_names predicate plus start/finish and compaction windows."""
    from app.restart_drain import get_drain_controller

    return get_drain_controller(mgr).busy_names(exclude_caller=exclude_caller)


_force_wake_dispatching = False


async def _notify_drain_timeout(info: dict) -> None:
    """Inform the requesting orchestrator when a graceful drain timed out and failed open."""
    wake_req = info.get("wake_request") or {}
    session_id = str(wake_req.get("session_id") or "")
    if not session_id:
        return
    holders = info.get("holders") or []
    waited_s = info.get("waited_s", 0.0)
    drain_id = str(info.get("drain_id") or "")
    if holders:
        holder_lines = "\n".join(
            f"- {h.get('session', '?')} ({h.get('kind', 'worker')}, "
            f"backend={h.get('backend') or 'unknown'}, age={h.get('turn_age_s', 0)}s)"
            for h in holders
        )
    else:
        holder_lines = "- (none recorded)"
    body = (
        f"[Orchestra soft-drain timed out after {waited_s}s (mode=graceful, drain_id={drain_id})]\n"
        f"Admission has reopened (OPEN) and all parked queues were resumed.\n"
        f"Blocking holders at deadline:\n{holder_lines}\n"
        f"Retry `restart_orchestra` once clear, or pass `mode='drain_then_force'` if appropriate."
    )
    await _notify_restart_requester(session_id, body, "restart_drain_timeout", drain_id)


async def _notify_restart_requester(session_id: str, body: str, subtype: str, ref: str) -> None:
    from app.events import MessageProvenance

    provenance = MessageProvenance(
        origin="platform",
        senders=("Orchestra",),
        subtype=subtype,
        ref=ref,
    )
    session = manager.sessions.get(session_id)
    if session is None:
        ensure_loaded = getattr(manager, "ensure_loaded_by_id", None)
        if callable(ensure_loaded):
            session = await ensure_loaded(session_id)
    if session is None:
        return
    send_fn = getattr(manager, "send", None)
    if callable(send_fn):
        await send_fn(
            session.id,
            body,
            provenance=provenance,
            origin_key=f"{subtype.removeprefix('restart_')}:{ref}:{session.id}",
        )


def _report_restart_preflight_failure(wake_request: dict, reason: str, ref: str) -> None:
    session_id = str(wake_request.get("session_id") or "")
    if not session_id:
        return

    async def notify() -> None:
        try:
            await _notify_restart_requester(session_id, reason, "restart_preflight_failed", ref)
        except Exception as error:
            logger.warning("could not notify restart requester: %s", err_text(error))

    # Let the drain callback reopen admissions before delivery starts.
    task = asyncio.create_task(notify())
    _restart_tasks.add(task)
    task.add_done_callback(_restart_tasks.discard)


async def _run_deferred_owner_restart(defer_id: str) -> None:
    """Wait until continuous owner quiet >= quiet_required_s, then execute the restart."""
    global _deferred_owner_restart
    state: dict = {}
    current: _DeferredOwnerRestart | None = None
    readiness: bytes | None = None
    try:
        while True:
            current = _deferred_owner_restart
            if current is None or current.defer_id != defer_id:
                return
            state = get_owner_activity_state()
            if not state["active"]:
                try:
                    readiness = await _require_restart_readiness(readiness)
                except _RestartReadinessRejected as error:
                    if _deferred_owner_restart is current:
                        _deferred_owner_restart = None
                        _report_restart_preflight_failure(current.wake_request, str(error.detail), defer_id)
                    return
                if _deferred_owner_restart is not current:
                    return
                # The check yields to owner activity and cancellation. Revalidate
                # the quiet window before using its result to start a restart.
                state = get_owner_activity_state()
                if not state["active"]:
                    _deferred_owner_restart = None
                    break
            wait_s = max(0.02, min(float(state["remaining_quiet_s"]), 30.0))
            await asyncio.sleep(wait_s)
    except asyncio.CancelledError:
        return

    if current is None:
        return
    logger.info(
        "owner quiet window reached (idle=%ss >= %ss); executing deferred restart defer_id=%s",
        state.get("owner_idle_s"),
        state.get("quiet_required_s"),
        defer_id,
    )
    try:
        await _request_wake_restart(
            current.wake_request,
            mode=current.mode,
            drain_timeout_s=current.drain_timeout_s,
            force=current.force,
            cancel=False,
            target=current.target,
            force_while_owner_active=True,
            readiness=readiness,
        )
    except BaseException:
        logger.exception("deferred owner-quiet restart failed defer_id=%s", defer_id)


async def _request_wake_restart(
    wake_request: dict,
    *,
    mode: str = "force",
    drain_timeout_s: float | int = 90,
    force: bool = False,
    cancel: bool = False,
    target: str = "web",
    force_while_owner_active: bool = False,
    readiness: bytes | None = None,
) -> dict:
    global _force_wake_dispatching, _deferred_owner_restart
    from app.restart_drain import DEFAULT_RESTART_MODE, DrainState, get_drain_controller

    drain = get_drain_controller(manager)
    if cancel:
        return _cancel_pending_or_deferred_restart()

    effective_mode = "force" if force else (mode or DEFAULT_RESTART_MODE)

    def in_progress_response() -> dict | None:
        if drain.state is not DrainState.COMMITTING and not _force_wake_dispatching and not _pending_restart_wake_id:
            return None
        return {
            "ok": True,
            "status": "restarting",
            "state": DrainState.COMMITTING.value,
            "drain_id": drain.drain_id,
            "message": "Restart already in progress.",
        }

    if response := in_progress_response():
        return response

    # Owner decision 2026-12-10 19:46: never interrupt an actively typing/interacting
    # owner (< quiet_required_s idle). `mode="force"` / `force=True` only controls worker
    # drain and must NOT bypass this gate; only `force_while_owner_active=True` does.
    owner_state = None if force_while_owner_active else get_owner_activity_state()
    if (
        readiness is None
        and (owner_state is None or not owner_state["active"])
        and (effective_mode == "force" or drain.state is DrainState.OPEN)
    ):
        readiness = await _require_restart_readiness()
        if response := in_progress_response():
            return response
        if not force_while_owner_active:
            owner_state = get_owner_activity_state()
    if not force_while_owner_active:
        assert owner_state is not None
        if owner_state["active"]:
            if _has_active_deferred_owner_restart():
                existing = _deferred_owner_restart
                assert existing is not None
                existing.wake_request = dict(wake_request)
                existing.mode = effective_mode
                existing.drain_timeout_s = drain_timeout_s
                existing.force = force
                existing.target = target
                defer_id = existing.defer_id
            else:
                defer_id = uuid.uuid4().hex[:12]
                deferred = _DeferredOwnerRestart(
                    defer_id=defer_id,
                    wake_request=dict(wake_request),
                    mode=effective_mode,
                    drain_timeout_s=drain_timeout_s,
                    force=force,
                    target=target,
                    created_at=datetime.now(timezone.utc).isoformat(),
                )
                _deferred_owner_restart = deferred
                task = asyncio.create_task(
                    _run_deferred_owner_restart(defer_id),
                    name=f"deferred-owner-restart-{defer_id}",
                )
                deferred.task = task
                _restart_tasks.add(task)
                task.add_done_callback(_restart_tasks.discard)
                logger.info(
                    "restart deferred while owner active: defer_id=%s idle=%ss remaining=%ss source=%s reason=%s",
                    defer_id,
                    owner_state["owner_idle_s"],
                    owner_state["remaining_quiet_s"],
                    owner_state["last_activity_source"],
                    str(wake_request.get("reason") or ""),
                )
            return {
                "ok": True,
                "status": "deferred_owner_active",
                "scheduled": True,
                "deferred": True,
                "deferred_id": defer_id,
                "owner_idle_s": owner_state["owner_idle_s"],
                "quiet_required_s": owner_state["quiet_required_s"],
                "remaining_quiet_s": owner_state["remaining_quiet_s"],
                "last_activity_source": owner_state["last_activity_source"],
                "reason": str(wake_request.get("reason") or ""),
            }

    # Immediate execution (owner is quiet or force_while_owner_active=True):
    # cancel any prior deferred watcher so it cannot fire a second time.
    _cancel_deferred_owner_restart()

    if effective_mode == "force":
        overrides_soft_drain = drain.state is DrainState.SOFT_DRAIN
        if overrides_soft_drain:
            # Transition directly to COMMITTING without waking parked queues.
            drain.begin_committing(reason=wake_request.get("reason", ""))
        _force_wake_dispatching = True
        try:
            return {
                "status": "scheduled", "mode": "force",
                **await _schedule_wake_restart(wake_request, readiness=readiness),
            }
        except BaseException:
            if overrides_soft_drain:
                manager.end_drain()
            raise
        finally:
            _force_wake_dispatching = False

    async def _commit_wake(
        drain_id: str,
        _remaining_busy: list[dict],
        active_wake_req: dict | None,
    ) -> dict:
        active_wake_req = active_wake_req or wake_request
        try:
            return await restart_server(wake_request=active_wake_req, readiness=readiness)
        except _RestartReadinessRejected as error:
            _report_restart_preflight_failure(active_wake_req, str(error.detail), drain_id)
            return {"ok": False, "reason": str(error.detail)}

    return drain.arm_soft_drain(
        reason=str(wake_request.get("reason") or ""),
        mode=effective_mode,
        drain_timeout_s=drain_timeout_s,
        target=target,
        requested_by=wake_request.get("session_name"),
        wake_request=wake_request,
        on_commit=_commit_wake,
        on_timeout_open=_notify_drain_timeout,
        task_registry=_restart_tasks,
    )


#: V-1324 emergency path: the caller may still be blocked on this HTTP call.
#: Persist the wake marker, return without waiting for drain/flush, then restart detached.
RESTART_WAKE_DELAY_S = 2.5


async def _schedule_wake_restart(wake_request: dict, *, readiness: bytes | None = None) -> dict:
    global _pending_restart_wake_id
    from app.db import clear_restart_orchestra_wake, save_restart_orchestra_wake
    from app.restart_drain import DrainState, get_drain_controller

    drain = get_drain_controller(manager)
    superseded_drain_id = drain.drain_id if drain.state is DrainState.COMMITTING else None
    cut = [s for s in _drain_sessions() if s.is_busy]
    wake_payload = await asyncio.to_thread(
        save_restart_orchestra_wake,
        {
            **wake_request,
            "wake_id": uuid.uuid4().hex,
            "cut_names": [s.name for s in cut],
            "cut_ids": [s.id for s in cut],
            "old_pid": os.getpid(),
        },
    )
    wake_id = wake_payload["wake_id"]
    _pending_restart_wake_id = wake_id

    async def _run() -> None:
        global _pending_restart_wake_id
        attempt = _restart_attempt
        try:
            await asyncio.sleep(RESTART_WAKE_DELAY_S)
            if _pending_restart_wake_id != wake_id:
                return
            await restart_server(None, readiness=readiness, expected_wake_id=wake_id)
        except BaseException as error:
            if _pending_restart_wake_id == wake_id:
                _pending_restart_wake_id = None
                if _restart_attempt == attempt and superseded_drain_id and drain.drain_id == superseded_drain_id:
                    manager.end_drain()
                clear_restart_orchestra_wake(expected_wake_id=wake_id)
            if isinstance(error, _RestartReadinessRejected):
                _report_restart_preflight_failure(wake_request, str(error.detail), wake_id)
            else:
                logger.exception("detached restart_orchestra failed")

    task = asyncio.create_task(_run())
    _restart_tasks.add(task)
    task.add_done_callback(_restart_tasks.discard)
    return {
        "ok": True,
        "scheduled": True,
        "wake_scheduled": True,
        "wake_id": wake_id,
        "delay_s": RESTART_WAKE_DELAY_S,
        "cut_turns": len(wake_payload["cut_names"]),
        "cut_names": list(wake_payload["cut_names"]),
        "cut_ids": list(wake_payload["cut_ids"]),
    }


# ── GitHub Webhook (CI failure routing) ──

_FAILURE_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}


def _parse_repo_to_scope() -> dict[str, str]:
    raw = os.environ.get("GITHUB_REPO_SCOPE_MAP", "")
    if not raw:
        return {}
    result = {}
    for item in raw.split(","):
        item = item.strip()
        if "=" in item:
            repo, scope = item.split("=", 1)
            result[repo.strip()] = scope.strip()
    return result


REPO_TO_SCOPE = _parse_repo_to_scope()


def _verify_github_signature(payload: bytes, signature: str, secret: str) -> bool:
    # compare_digest prevents timing attacks on the signature check
    expected = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


async def _fetch_failed_log(owner: str, repo: str, run_id: int, token: str) -> str:
    import httpx
    headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github+json"}
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"https://api.github.com/repos/{owner}/{repo}/actions/runs/{run_id}/jobs",
            headers=headers,
        )
        if resp.status_code != 200:
            return f"(failed to fetch jobs: HTTP {resp.status_code})"
        jobs = resp.json().get("jobs", [])
        failed_job = next((j for j in jobs if j.get("conclusion") in _FAILURE_CONCLUSIONS), None)
        if not failed_job:
            return "(no failed job found)"
        job_id = failed_job["id"]
        log_resp = await client.get(
            f"https://api.github.com/repos/{owner}/{repo}/actions/jobs/{job_id}/logs",
            headers=headers,
            follow_redirects=True,
        )
        if log_resp.status_code != 200:
            return f"(failed to fetch log: HTTP {log_resp.status_code})"
        lines = log_resp.text.splitlines()
        return "\n".join(lines[-50:])


@router.post("/api/webhook/github")
async def github_webhook(request: Request):
    secret = os.getenv("GITHUB_WEBHOOK_SECRET", "")
    if not secret:
        return JSONResponse({"error": "webhook not configured"}, status_code=500)

    body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256", "")
    if not signature or not _verify_github_signature(body, signature, secret):
        return JSONResponse({"error": "invalid signature"}, status_code=403)

    event = request.headers.get("X-GitHub-Event", "")
    if event != "workflow_run":
        return {"ok": True, "skipped": event}

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)

    action = payload.get("action")
    workflow_run = payload.get("workflow_run") or {}
    conclusion = workflow_run.get("conclusion")

    if action != "completed" or conclusion not in _FAILURE_CONCLUSIONS:
        return {"ok": True, "skipped": f"{action}/{conclusion}"}

    repository = payload.get("repository") or {}
    repo_full = repository.get("full_name", "")
    scope = REPO_TO_SCOPE.get(repo_full)
    if not scope:
        logger.warning(f"No scope mapping for repo: {repo_full}")
        return {"ok": True, "skipped": f"unmapped repo {repo_full}"}

    workflow_name = workflow_run.get("name", "unknown")
    run_id = workflow_run.get("id")
    run_url = workflow_run.get("html_url", "")
    head_commit = workflow_run.get("head_commit") or {}
    commit_sha = str(head_commit.get("id", ""))[:7]
    commit_msg = str(head_commit.get("message", "")).split("\n")[0]

    token = os.getenv("GITHUB_TOKEN", "")
    error_log = ""
    if token and run_id:
        owner, repo = repo_full.split("/", 1)
        try:
            error_log = await _fetch_failed_log(owner, repo, run_id, token)
        except Exception as e:
            error_log = f"(log fetch error: {e})"

    message = (
        f"🔴 CI FAIL: {repo_full}\n"
        f"Workflow: {workflow_name}, Run #{run_id}\n"
        f"Commit: {commit_sha} \"{commit_msg}\"\n"
    )
    if error_log:
        message += f"Error:\n{error_log}\n"
    message += f"URL: {run_url}"

    orch_name = manager._find_orchestrator_name(scope)
    if not orch_name:
        logger.warning(f"No orchestrator for scope: {scope}")
        return JSONResponse({"error": f"no orchestrator for scope {scope}"}, status_code=404)

    session = await manager.ensure_loaded(orch_name, scope)
    if not session:
        return JSONResponse({"error": f"orchestrator {orch_name} not loadable"}, status_code=404)

    try:
        from app.events import MessageProvenance

        provenance = MessageProvenance(
            origin="system", senders=("ci",),
            subtype="ci_failure", ref=str(run_id or ""),
        )
        await manager.send(
            session.id, message, provenance=provenance,
        )
        logger.info(f"CI failure routed to {orch_name}: {repo_full} run #{run_id}")
        return {"ok": True, "routed_to": orch_name}
    except Exception as e:
        logger.error(f"Failed to send CI failure to {orch_name}: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)
