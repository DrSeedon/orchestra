"""Telegram and dashboard media routes."""

import asyncio
import hashlib
import logging
import math
import os
import tempfile
import uuid
from pathlib import Path

from fastapi import APIRouter, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from starlette.types import Message, Receive, Scope, Send

from app.events import MessageProvenance
from app.tg_project_channels import Label, Slug
from app.models import supports_native_audio_input
from app.native_voice import (
    convert_to_ogg_opus,
    format_native_voice_parts_tag,
    prepare_native_voice_parts,
)
from app.charts import CHART_DIR
from app.routes.errors import keyed_auth_required
from app.routes.image_preview import IMAGE_EXTENSIONS, image_response
from app.upload_limits import MAX_UPLOAD_BYTES, MAX_UPLOAD_MB

router = APIRouter()
logger = logging.getLogger("orchestra.routes.tg")

UPLOADS_DIR = Path(__file__).parent.parent.parent / "data" / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

_BLOCKED_UPLOAD_EXTS = {".exe", ".sh", ".bat", ".cmd", ".ps1", ".py", ".js", ".php", ".rb", ".pl"}
VOICE_MAX_MB = 200
VOICE_MAX_BYTES = VOICE_MAX_MB * 1024 * 1024
_VOICE_STREAM_CHUNK_BYTES = 1024 * 1024
_VOICE_TYPES = {
    "audio/webm": ".webm",
    "audio/mp4": ".m4a",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
}


async def _audio_duration_seconds(path: str) -> float:
    process = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
    except TimeoutError:
        process.kill()
        await process.communicate()
        raise ValueError("audio duration check timed out")
    if process.returncode != 0:
        detail = stderr.decode(errors="replace").strip()[:160]
        raise ValueError(f"invalid audio: {detail or 'ffprobe failed'}")
    try:
        duration = float(stdout.decode().strip())
    except ValueError:
        return await _decoded_audio_duration(path)
    if not math.isfinite(duration) or duration <= 0:
        return await _decoded_audio_duration(path)
    return duration


async def _decoded_audio_duration(path: str) -> float:
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-v", "error", "-i", path,
        "-map", "0:a:0", "-f", "null", "-", "-progress", "pipe:1", "-nostats",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=180)
    except TimeoutError:
        process.kill()
        await process.communicate()
        raise ValueError("audio duration check timed out")
    if process.returncode != 0:
        detail = stderr.decode(errors="replace").strip()[:160]
        raise ValueError(f"invalid audio: {detail or 'ffmpeg decode failed'}")
    duration_us = None
    for line in stdout.decode(errors="replace").splitlines():
        if line.startswith("out_time_us="):
            try:
                duration_us = int(line.removeprefix("out_time_us="))
            except ValueError:
                pass
    if duration_us is None or duration_us <= 0:
        raise ValueError("invalid audio duration")
    return duration_us / 1_000_000


_voice_tasks: set[asyncio.Task] = set()


async def _report_voice_failure(row: dict, detail: str) -> None:
    """Keep failed audio on disk and route an actionable report to the owner."""
    from app.deps import manager
    from app.notify import report_undelivered

    outcome = await report_undelivered(
        manager,
        scope=row["scope"],
        worker=row["session_name"],
        what=(f"голосовое сообщение {row['voice_id']} не расшифровано; "
              f"аудио сохранено: {row['path']}"),
        reason=detail,
        dedupe_key=f"voice:{row['voice_id']}",
    )
    logger.error("voice %s transcription failure: %s", row["voice_id"], outcome)


async def _process_dashboard_voice(row: dict) -> None:
    from app.db import (
        dashboard_voice_mark_failed,
        dashboard_voice_mark_running,
        dashboard_voice_mark_sent,
    )
    from app.deps import manager
    from app.transcription import transcribe_audio

    voice_id = row["voice_id"]
    logger.info("voice %s background transcription started", voice_id)
    await asyncio.to_thread(dashboard_voice_mark_running, voice_id)
    keep_audio_file = False
    try:
        path = Path(row["path"])
        session = await manager.ensure_loaded_by_id(row["session_id"])
        if not session:
            raise RuntimeError(f"target session {row['session_id']} is unavailable")
        if supports_native_audio_input(session):
            ogg_path = UPLOADS_DIR / f"dashboard-voice-{voice_id}.ogg"
            if path.suffix.lower() != ".ogg":
                UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
                await convert_to_ogg_opus(path, ogg_path)
            else:
                ogg_path = path
            parts: list[tuple[Path, float]] = []
            try:
                duration = await _audio_duration_seconds(str(ogg_path))
                if not math.isfinite(duration) or duration <= 0:
                    raise ValueError("audio duration is invalid")
                parts = await prepare_native_voice_parts(ogg_path, duration)
            except Exception:
                if ogg_path != path:
                    ogg_path.unlink(missing_ok=True)
                for part_path, _ in parts:
                    if part_path != path:
                        part_path.unlink(missing_ok=True)
                raise
            if ogg_path != path:
                path.unlink(missing_ok=True)
            text = format_native_voice_parts_tag(parts, total_duration=duration, source="dashboard")
            keep_audio_file = True
        else:
            duration = await _audio_duration_seconds(str(path))
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError("audio duration is invalid")
            text, error = await transcribe_audio(
                str(path),
                f"dashboard-{voice_id}",
                session_name=row["session_name"],
                scope=row["scope"],
                content_type=row["content_type"],
            )
            if error:
                raise RuntimeError(error)
            text = text.strip()
            if not text:
                raise ValueError("speech was not recognized")
        provenance = MessageProvenance(
            origin="user", senders=("user",),
            subtype="dashboard_voice", ref=voice_id,
        )
        await manager.send(
            session.id, text, provenance=provenance,
        )
    except Exception as error:
        detail = f"{type(error).__name__}: {error}"
        await asyncio.to_thread(dashboard_voice_mark_failed, voice_id, detail)
        await _report_voice_failure(row, detail)
        return
    await asyncio.to_thread(dashboard_voice_mark_sent, voice_id)
    if keep_audio_file:
        from app.tg_bridge import _cleanup_uploads
        await asyncio.to_thread(_cleanup_uploads)
    else:
        try:
            Path(row["path"]).unlink()
        except OSError as error:
            logger.warning("voice %s sent but audio cleanup failed: %s: %s", voice_id, type(error).__name__, error)


def _schedule_dashboard_voice(row: dict) -> None:
    task = asyncio.create_task(_process_dashboard_voice(row))
    _voice_tasks.add(task)
    task.add_done_callback(_voice_tasks.discard)


async def resume_dashboard_voice_transcriptions() -> None:
    """Requeue accepted voice uploads left by a process restart."""
    from app.db import dashboard_voice_pending

    for row in await asyncio.to_thread(dashboard_voice_pending):
        _schedule_dashboard_voice(row)


def _voice_max_limit_label() -> str:
    if VOICE_MAX_BYTES >= 1024 * 1024 and VOICE_MAX_BYTES % (1024 * 1024) == 0:
        return f"{VOICE_MAX_BYTES // (1024 * 1024)} MB"
    return f"{VOICE_MAX_MB} MB"


async def _read_voice_upload(
    audio: UploadFile, *, reject_before_read: JSONResponse | None = None,
) -> tuple[Path, str, str, str] | JSONResponse:
    """Validate content type and stream uploaded voice audio to disk in O(1) RAM."""
    content_type = (audio.content_type or "").split(";", 1)[0].lower()
    suffix = _VOICE_TYPES.get(content_type)
    if not suffix:
        await audio.close()
        return JSONResponse(
            {"error": f"unsupported audio type: {content_type or 'unknown'}"},
            status_code=415,
        )
    if reject_before_read is not None:
        await audio.close()
        return reject_before_read

    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    # Hidden files are ignored by concurrent _cleanup_uploads sweeps.
    tmp = tempfile.NamedTemporaryFile(
        dir=UPLOADS_DIR, prefix=".voice-", suffix=suffix, delete=False,
    )
    tmp_path = Path(tmp.name)
    digest = hashlib.sha256()
    total = 0
    keep = False
    try:
        with tmp:
            while True:
                remaining = VOICE_MAX_BYTES - total + 1
                chunk = await audio.read(min(_VOICE_STREAM_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                total += len(chunk)
                if total > VOICE_MAX_BYTES:
                    return JSONResponse(
                        {"error": f"audio is too large (max {_voice_max_limit_label()})"},
                        status_code=413,
                    )
                digest.update(chunk)
                await asyncio.to_thread(tmp.write, chunk)
        if total == 0:
            return JSONResponse({"error": "audio is empty"}, status_code=400)
        keep = True
        return tmp_path, content_type, suffix, digest.hexdigest()
    finally:
        await audio.close()
        if not keep:
            tmp_path.unlink(missing_ok=True)


async def _submit_voice_for_sending(
    audio: UploadFile,
    session_name: str = Form(""),
    scope: str = Form(""),
):
    from app.db import dashboard_voice_enqueue
    from app.deps import manager

    target = manager.get_by_name(session_name, scope)
    upload = await _read_voice_upload(
        audio,
        reject_before_read=(
            None if target else JSONResponse(
                {"error": f"agent '{session_name}' not found"}, status_code=404,
            )
        ),
    )
    if isinstance(upload, JSONResponse):
        return upload
    tmp_path, content_type, suffix, _digest = upload
    try:
        from app.owner_activity import note_owner_activity

        note_owner_activity("dashboard_voice")

        voice_id = uuid.uuid4().hex
        path = UPLOADS_DIR / f"dashboard-voice-{voice_id}{suffix}"
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    await asyncio.to_thread(
        dashboard_voice_enqueue,
        voice_id, target.id, target.name, target.scope, str(path), content_type,
    )
    _schedule_dashboard_voice({
        "voice_id": voice_id,
        "session_id": target.id,
        "session_name": target.name,
        "scope": target.scope,
        "path": str(path),
        "content_type": content_type,
    })
    logger.info("voice %s accepted before background transcription", voice_id)
    return {"accepted": True, "voice_id": voice_id}


@router.post("/api/transcribe")
async def transcribe_upload(
    audio: UploadFile,
    session_name: str = Form(""),
    scope: str = Form(""),
    send: bool = Form(False),
):
    if send:
        return await _submit_voice_for_sending(audio, session_name, scope)
    upload = await _read_voice_upload(audio)
    if isinstance(upload, JSONResponse):
        return upload
    tmp_path, content_type, suffix, digest = upload
    from app.owner_activity import note_owner_activity

    note_owner_activity("dashboard_voice")

    try:
        from app.deps import manager
        target = None
        if session_name and scope and getattr(manager, "get_by_name", None):
            import sqlite3
            try:
                target = manager.get_by_name(session_name, scope)
            except sqlite3.OperationalError:
                target = None
        if supports_native_audio_input(target):
            UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
            voice_id = uuid.uuid4().hex
            ogg_path = UPLOADS_DIR / f"dashboard-voice-{voice_id}.ogg"
            if suffix.lower() == ".ogg":
                os.replace(tmp_path, ogg_path)
            else:
                await convert_to_ogg_opus(tmp_path, ogg_path)
            parts: list[tuple[Path, float]] = []
            try:
                duration = await _audio_duration_seconds(str(ogg_path))
                if not math.isfinite(duration) or duration <= 0:
                    ogg_path.unlink(missing_ok=True)
                    return JSONResponse({"error": "audio duration is invalid"}, status_code=400)
                parts = await prepare_native_voice_parts(ogg_path, duration)
            except Exception:
                ogg_path.unlink(missing_ok=True)
                for part_path, _ in parts:
                    part_path.unlink(missing_ok=True)
                raise
            from app.tg_bridge import _cleanup_uploads
            await asyncio.to_thread(_cleanup_uploads)
            text = format_native_voice_parts_tag(parts, total_duration=duration, source="dashboard")
            first_path = parts[0][0]
            return {
                "text": text,
                "native_audio": True,
                "path": str(first_path),
                "url": f"/uploads/{first_path.name}",
                "duration": int(round(duration)),
                "parts": [
                    {
                        "path": str(part_path),
                        "url": f"/uploads/{part_path.name}",
                        "duration": int(round(part_dur)),
                    }
                    for part_path, part_dur in parts
                ],
            }

        duration = await _audio_duration_seconds(str(tmp_path))
        if not math.isfinite(duration) or duration <= 0:
            return JSONResponse({"error": "audio duration is invalid"}, status_code=400)

        from app.transcription import transcribe_audio
        text, error = await transcribe_audio(
            str(tmp_path),
            f"dashboard-{digest}",
            session_name=session_name,
            scope=scope,
            content_type=content_type,
        )
        if error:
            status = 503 if "DEEPGRAM_API_KEY" in error else 502
            return JSONResponse({"error": f"transcription failed: {error}"}, status_code=status)
        if not text.strip():
            return JSONResponse({"error": "speech was not recognized"}, status_code=422)
        return {"text": text}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    finally:
        tmp_path.unlink(missing_ok=True)


# Larger frames already amortize the spool write. Pass them through unchanged.
_UPLOAD_BATCH_BYTES = 256 * 1024


def _upload_receiver(receive: Receive) -> Receive:
    """Bound both bytes and frame count when batching small multipart writes."""
    pending: Message | None = None

    async def receive_batch() -> Message:
        nonlocal pending
        parts = []
        size = 0
        while True:
            message = pending if pending is not None else await receive()
            pending = None
            if message["type"] != "http.request":
                return message
            body = message.get("body", b"")
            if parts and size + len(body) > _UPLOAD_BATCH_BYTES:
                pending = message
                return {"type": "http.request", "body": b"".join(parts), "more_body": True}
            parts.append(body)
            size += len(body)
            if not message.get("more_body") or size >= _UPLOAD_BATCH_BYTES or len(parts) >= 32:
                return message if len(parts) == 1 else {**message, "body": b"".join(parts)}

    return receive_batch


class _UploadRoute(APIRoute):
    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Starlette dispatches one threadpool write per frame after spool rollover.
        await super().handle(scope, _upload_receiver(receive), send)


async def upload_file(file: UploadFile):
    ext = Path(file.filename or "image.png").suffix or ".png"
    if ext.lower() in _BLOCKED_UPLOAD_EXTS:
        return JSONResponse({"error": f"file type {ext} not allowed"}, status_code=400)
    digest = hashlib.md5()
    total = 0
    # Hidden files are excluded from concurrent _cleanup_uploads sweeps.
    tmp = tempfile.NamedTemporaryFile(dir=UPLOADS_DIR, prefix=".upload-", suffix=".tmp", delete=False)
    tmp_path = Path(tmp.name)
    try:
        with tmp:
            while chunk := await file.read(min(1024 * 1024, MAX_UPLOAD_BYTES - total + 1)):
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    return JSONResponse(
                        {"error": f"file too large (max {MAX_UPLOAD_MB} MB)"}, status_code=413,
                    )
                digest.update(chunk)
                await asyncio.to_thread(tmp.write, chunk)
        name = f"{digest.hexdigest()[:12]}{ext}"
        path = UPLOADS_DIR / name
        if not path.exists():
            os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)
    from app.tg_bridge import _cleanup_uploads
    await asyncio.to_thread(_cleanup_uploads)
    return {"path": str(path), "url": f"/uploads/{name}"}


router.add_api_route("/api/upload", upload_file, methods=["POST"], route_class_override=_UploadRoute)


@router.get("/uploads/{filename:path}")
async def serve_upload(filename: str, request: Request, preview: int = 0, download: bool = False):
    try:
        path = (UPLOADS_DIR / filename).resolve()
        path.relative_to(UPLOADS_DIR.resolve())
    except (ValueError, RuntimeError, OSError):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if not path.exists() or not path.is_file():
        return JSONResponse({"error": "not found"}, status_code=404)
    if path.suffix.lower() in IMAGE_EXTENSIONS:
        response = FileResponse(path, filename=path.name, stat_result=path.stat())
        return await image_response(request, response, 0 if download else preview)
    return FileResponse(path, filename=path.name)


@router.get("/charts/{filename:path}")
async def serve_chart(filename: str):
    """Serve rendered charts without exposing files outside the chart directory."""
    root = CHART_DIR.resolve()
    path = (root / filename).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if path.suffix.lower() != ".png" or not path.is_file():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


@router.get("/api/tg/delivery-stats")
async def tg_delivery_stats():
    from app.tg_bridge import _tg_delivery_snapshots
    return _tg_delivery_snapshots()


def _session_allowed_file_roots(source: dict | None) -> list[Path]:
    """Return resolved roots reachable by an authenticated MCP session's send_file."""
    from app.task_runtime import task_repository_path

    if not isinstance(source, dict):
        return []
    home_resolved = Path.home().resolve()
    broad_forbidden = {
        Path("/"), home_resolved, Path("/mnt"), Path("/mnt/data"), Path("/opt"), Path("/tmp"),
    }
    roots: list[Path] = []
    for key in ("scope", "worktree_path", "cwd"):
        raw = str(source.get(key) or "").strip()
        if not raw:
            continue
        try:
            resolved = Path(raw).resolve()
        except OSError:
            continue
        if resolved not in broad_forbidden and resolved not in roots:
            roots.append(resolved)
    task_id = str(source.get("task_id") or "").strip()
    if task_id and Path(task_id).name == task_id and task_id not in (".", ".."):
        try:
            task_dir = (task_repository_path().resolve() / task_id).resolve()
            if task_dir not in roots:
                roots.append(task_dir)
        except OSError:
            pass
    for export_root in (CHART_DIR, UPLOADS_DIR):
        try:
            resolved = export_root.resolve()
            if resolved not in roots:
                roots.append(resolved)
        except OSError:
            pass
    return roots


def _is_session_file_allowed(source: dict | None, raw_path: str) -> bool:
    """Reject symlinks or paths resolving outside the authenticated MCP session's project roots."""
    roots = _session_allowed_file_roots(source)
    if not roots:
        return False
    try:
        resolved = Path(raw_path).resolve()
    except (ValueError, OSError):
        return False
    resolved_str = str(resolved)
    for root in roots:
        root_str = str(root)
        try:
            if os.path.commonpath([root_str, resolved_str]) == root_str:
                return True
        except (ValueError, OSError):
            continue
    return False


@router.post("/api/tg/send_file")
async def tg_send_file(req: dict, request: Request):
    from app.auth import validate_session
    from app.db import get_session
    from app.mcp_proof import check_mcp_proof
    from app.routes.system import _is_safe_path

    paths = req.get("paths")
    is_batch = paths is not None
    path = req.get("path", "")
    caption = str(req.get("caption", ""))
    as_document = bool(req.get("as_document", False))
    event_id = str(req.get("event_id", "")).strip()
    if is_batch and (
        not isinstance(paths, list)
        or not paths
        or not all(isinstance(item, str) and item for item in paths)
    ):
        return JSONResponse({"error": "paths must be a non-empty string list"}, status_code=400)
    if not is_batch and not path:
        return JSONResponse({"error": "path required"}, status_code=400)
    if not event_id:
        return JSONResponse({"error": "event_id required"}, status_code=400)
    source_session_id = None
    source = None
    is_operator = False
    if validate_session(request.cookies.get("session", "")):
        is_operator = True
        scope = str(req.get("scope", ""))
        sender = str(req.get("sender", ""))
    else:
        source_session_id = request.headers.get("x-orchestra-session-id", "").strip()
        proof = request.headers.get("x-orchestra-mcp-proof", "")
        source = get_session(source_session_id) if source_session_id else None
        if source is None or not check_mcp_proof(source_session_id, proof):
            return keyed_auth_required()
        scope = str(source.get("scope") or "")
        sender = str(source.get("name") or "")

    candidate_paths = paths if is_batch else [path]
    if any(not _is_safe_path(item) for item in candidate_paths):
        return JSONResponse({"error": "access denied"}, status_code=403)
    if not is_operator and any(not _is_session_file_allowed(source, item) for item in candidate_paths):
        return JSONResponse({"error": "access denied"}, status_code=403)

    from app import tg_bridge
    orch_name, thread_id = tg_bridge._resolve_topic(scope, sender)
    chat_id = int(tg_bridge.config.get("group_id") or 0)
    if not chat_id or not thread_id:
        return JSONResponse(
            {"error": {"code": "TG_TARGET_UNAVAILABLE", "outcome_unknown": False}},
            status_code=400,
        )
    targets = [{
        "target_kind": "primary",
        "chat_id": chat_id,
        "thread_id": thread_id,
    }]
    mirror = tg_bridge.config.get("mirrors", {}).get(orch_name) if orch_name else None
    if mirror and mirror.get("chat_id"):
        targets.append({
            "target_kind": "mirror",
            "chat_id": int(mirror["chat_id"]),
            "thread_id": mirror.get("topic_id"),
        })
    from app.tg_file_deliveries import (
        BatchValidationError,
        accept_file_batch,
        accept_file_delivery,
    )
    try:
        if is_batch:
            result, status, headers = await accept_file_batch(
                event_id=event_id,
                source_session_id=source_session_id,
                source_name=sender,
                source_scope=scope,
                source_paths=paths,
                caption=caption,
                as_document=as_document,
                orch_name=orch_name,
                targets=targets,
            )
        else:
            result, status, headers = await accept_file_delivery(
                event_id=event_id,
                source_session_id=source_session_id,
                source_name=sender,
                source_scope=scope,
                source_path=str(path),
                caption=caption,
                as_document=as_document,
                orch_name=orch_name,
                targets=targets,
            )
    except BatchValidationError as exc:
        return JSONResponse({
            "ok": False,
            "error": {
                "code": "BATCH_FILE_INVALID",
                "message": "batch rejected; no files were accepted",
                "retryable": False,
                "outcome_unknown": False,
                "invalid": exc.invalid,
            },
        }, status_code=400)
    except (OSError, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(result, status_code=status, headers=headers)


class ProjectStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Slug
    incident: int | None = Field(default=None, strict=True, gt=0)
    address: Label | None = None


@router.post("/api/tg/project-status")
async def tg_project_status(req: ProjectStatusRequest, request: Request):
    from app import tg_bridge, tg_project_channels
    from app.auth import check_internal_token
    from app.db import get_session
    from app.mcp_proof import PROOF_HEADER, check_mcp_proof

    source = request.headers.get("x-orchestra-session-id", "")
    if (not check_internal_token(request.headers.get("authorization", ""))
            or not check_mcp_proof(source, request.headers.get(PROOF_HEADER, ""))):
        return keyed_auth_required()
    row = await asyncio.to_thread(get_session, source)
    binding = tg_project_channels.session_binding(source, row["scope"]) if row else None
    if binding is None or not row.get("is_orchestrator") or row["status"] == "archived":
        return keyed_auth_required()
    try:
        await tg_project_channels.publish_status(
            binding, tg_bridge.bot, tg_bridge.config, req.status, req.incident, req.address,
        )
    except Exception as error:
        logger.warning("Project Telegram status failed: %s", type(error).__name__)
        return JSONResponse({"error": "project Telegram status delivery not confirmed"}, status_code=409)
    return {"ok": True}


@router.get("/api/tg/file-deliveries/{event_id}")
async def tg_file_delivery_status(event_id: str, request: Request):
    """Return a file receipt only to its MCP owner or a dashboard operator."""
    from app.auth import validate_session
    from app.db import get_session
    from app.mcp_proof import check_mcp_proof
    from app import tg_file_deliveries

    if validate_session(request.cookies.get("session", "")):
        try:
            resource = tg_file_deliveries._resource(
                tg_file_deliveries._validate_event_id(event_id)
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if resource is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return resource

    source_id = request.headers.get("x-orchestra-session-id", "").strip()
    proof = request.headers.get("x-orchestra-mcp-proof", "")
    if not source_id or get_session(source_id) is None or not check_mcp_proof(source_id, proof):
        return keyed_auth_required()
    try:
        validated_id = tg_file_deliveries._validate_event_id(event_id)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    row = tg_file_deliveries._row(validated_id)
    if row is not None and row["source_session_id"] != source_id:
        return keyed_auth_required()
    resource = tg_file_deliveries.get_file_delivery(validated_id, source_id)
    if resource is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return resource
