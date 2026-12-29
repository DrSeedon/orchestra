"""Telegram bridge — mirrors Orchestra orchestrators to TG group topics.

Integrated into FastAPI lifespan — no separate process needed.
"""

import asyncio
import itertools
import json
import logging
import math
import os
import re
import shlex
import time
from collections import Counter, OrderedDict, deque
from datetime import datetime, timezone, timedelta
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import aiohttp
from aiogram import Bot, Dispatcher, types, F
from aiogram.enums import ContentType
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.client.default import DefaultBotProperties
from aiogram.types import LinkPreviewOptions
from telegramify_markdown import convert as md_convert

from app.async_fds import uses_libuv
from app.errtext import err_text
from app.http_connector import UvloopConnector, client_session
from app.events import MessageProvenance
from app.status_policy import is_internal_telemetry_status
from app.tasks import spawn_supervised
from app import tg_project_channels, tg_read_registry as reads
from app.tg_rich_markdown import (
    collapse_visuals,
    split_utf16_entities,
    telegram_rich_fallback,
    truncate_utf16_entities,
)
from app.user_message_display import (
    add_user_message_time_prefix,
    user_message_display_content,
)
from app.models import supports_native_audio_input
from app.native_voice import format_native_voice_tag
from app.transcription import transcribe_audio as _transcribe_audio
from app.upload_limits import (
    MAX_PHOTO_BYTES, MAX_UPLOAD_BYTES, MAX_UPLOAD_MB, photo_geometry_valid, send_as_photo,
    send_as_video,
)
from app.tg_video import (
    send_group_with_video_fallback, send_video_or_document, video_input_file, video_kwargs,
)

logger = logging.getLogger("tg-bridge")
logger.setLevel(logging.DEBUG)
if not logger.handlers:
    logger.addHandler(logging.StreamHandler())

CONFIG_PATH = Path(__file__).parent.parent / "data" / "tg_bridge.json"
UPLOADS_DIR = Path(__file__).parent.parent / "data" / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
MEDIA_CACHE_PATH = UPLOADS_DIR / ".media_cache.json"

config = {"group_id": 0, "topics": {}, "token": ""}
bot = None
dp = Dispatcher()


def _format_user_message_log(log: dict, target_name: str) -> str:
    header, content = _incoming_message_parts(log, target_name)
    if header is None:
        return f"👤\n{content}"
    return f"{header}\n{content}"


def _incoming_sender_header(senders: list[str], target_name: str) -> str:
    header = f"📨 {', '.join(senders)}"
    target_name = (target_name or "").strip()
    if target_name:
        header += f" → {target_name}"
    return _shorten(header, _ACTION_LINE_MAX)


def _strip_incoming_sender_prefix(body: str, senders: list[str]) -> str:
    if len(senders) == 1:
        remainder = body.removeprefix(f"[from:{senders[0]}] ")
        if remainder.strip():
            return remainder
    return body


def _incoming_message_parts(log: dict, target_name: str) -> tuple[str | None, str]:
    origin = str(log.get("origin") or "unknown")
    detail = log.get("origin_detail")
    if not isinstance(detail, dict):
        origin, detail = "unknown", {"senders": ["unknown"]}
    senders = detail.get("senders")
    if not isinstance(senders, list) or not senders:
        origin, detail, senders = "unknown", {"senders": ["unknown"]}, ["unknown"]
    subtype = str(detail.get("subtype") or "").strip()
    content = user_message_display_content(log)
    if subtype in {"kesha_handoff", "kesha_worker"}:
        return f"🦜 kesha → {target_name}", content
    if subtype == "bridge":
        return f"🔌 bridge → {target_name}", content
    if origin == "user":
        return None, content
    senders = [str(sender) for sender in senders]
    if origin == "agent":
        return _incoming_sender_header(senders, target_name), _strip_incoming_sender_prefix(content, senders)
    label = ", ".join(senders)
    kinds = {
        "compact": "сводка сжатия контекста",
        "compact_summary": "сводка сжатия контекста",
        "cron": "результат фонового задания",
        "cron_command": "результат фонового задания",
        "undelivered": "недоставка",
        "fan_manifest": "результат веера",
    }
    kind = kinds.get(subtype)
    if kind is None and origin == "background_task":
        kind = "результат фонового задания"
    header = f"⚙ {origin}"
    if kind:
        header += f" · {kind}"
    return f"{header}: {label}", content


_manager = None
_tasks = []
_stream_tasks: dict[tuple[str, int], asyncio.Task] = {}
_active_read_streams: set[asyncio.Task] = set()
_draining_streams: set[asyncio.Task] = set()
_topic_status_tasks: dict[str, asyncio.Task] = {}
_topic_status_desired: dict[str, tuple[bool, bool, bool]] = {}
_topic_status_last_attempt: dict[str, float] = {}
_topic_create_tasks: dict[str, asyncio.Task] = {}
_bridge_tasks: dict[str, asyncio.Task] = {}
_mirror_outboxes: dict[str, asyncio.Queue] = {}
_mirror_tasks: dict[str, asyncio.Task] = {}
_mirror_dropped: dict[str, int] = {}
_mirror_stopping: set[str] = set()
_LIVE_LIMITS_KV_KEY = "tg_live_limits_message"
_LIVE_LIMITS_INTERVAL_SECONDS = 30 * 60
_LIVE_LIMITS_RETRY_SECONDS = 60
_live_limits_wake: asyncio.Event | None = None


def save_config():
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Strip token before persisting — it's in .env, not on disk
    safe = {k: v for k, v in config.items() if k != "token"}
    CONFIG_PATH.write_text(json.dumps(safe, indent=2))


def load_config():
    global config
    if CONFIG_PATH.exists():
        config = json.loads(CONFIG_PATH.read_text())
    if config.get("token"):
        config.pop("token", None)
        save_config()


def _load_media_cache() -> dict[str, str]:
    if MEDIA_CACHE_PATH.exists():
        try:
            data = json.loads(MEDIA_CACHE_PATH.read_text())
            # Drop entries whose files were deleted (cleanup rotation) — avoids dead references
            return {k: v for k, v in data.items() if Path(v).exists()}
        except Exception as e:
            logger.warning(f"media cache load failed: {e}")
    return {}


def _save_media_cache(cache: dict[str, str]):
    MEDIA_CACHE_PATH.write_text(json.dumps(cache))


_media_cache: dict[str, str] = _load_media_cache()


def _media_name(prefix: str, ext: str, msg: types.Message) -> str:
    ts = msg.date.strftime("%Y%m%d_%H%M%S") if msg.date else str(msg.message_id)
    return f"{prefix}_{ts}_{msg.message_id}{ext}"


# Квота каталога загрузок. 1 ГБ был заполнен на 99% и вытеснял присланное владельцем
# (492 файла, самый старый от 18.08 — всё, что раньше, уже стёрто). Поднято 06.09.
# Не безлимит намеренно: под корнем свободно ~36 ГБ при заполнении 88%, а забитый
# диск роняет сервис целиком, а не одну загрузку.
UPLOADS_MAX_BYTES = int(os.getenv("UPLOADS_MAX_MB", "10240")) * 1024 * 1024

# Повод дёрнуть юзера (#241/#418): явный вызов `notify_user` остаётся fail-loud
# fallback, а durable result marker подтверждает сохранённое событие. Marker достаточен,
# но не обязателен: сбой записи не должен молча проглотить явную просьбу. Wait/watchdog
# используют другие tool names и markers, поэтому физически не входят в этот путь.
TG_NOTIFY_TOOL = "mcp__orchestra__notify_user"
TG_NOTIFY_REASON_MAX = 200
_ATTENTION_RESULT_RE = re.compile(
    r"(?<![A-Z_])ATTENTION_DURABLE:([a-z0-9][a-z0-9._-]{0,127})(?![a-z0-9._-])",
    re.IGNORECASE,
)

# @mention of the owner, delivered on the ORCHESTRATOR turn boundary (#158) so a TG push
# arrives exactly when an orchestrator stopped — but only when that turn explicitly asked
# for it (#241). Accepts "@username" or a numeric user_id; the id renders as a tg://
# text_mention and notifies even when the username does not resolve for the bot.
TG_USER_MENTION = os.getenv("TG_USER_MENTION", "").strip()


def _mention_markup(mention: str, reason: str = "") -> str:
    """Markdown for the owner mention. Numeric → tg:// link (reliable), else @username.

    `reason` из `notify_user` объясняет, ЗАЧЕМ дёрнули, и обрезается: тег — это сигнал,
    а полный текст причины и так лежит в журнале строкой вызова тула.
    """
    head = (f"[⬆️ ответь](tg://user?id={mention})" if mention.lstrip("-").isdigit()
            else f"⬆️ {mention}")
    reason = " ".join(reason.split())
    if len(reason) > TG_NOTIFY_REASON_MAX:
        reason = reason[:TG_NOTIFY_REASON_MAX].rstrip() + "…"
    return f"{head} — {reason}" if reason else head


def _attention_from_tool_result(content: str) -> dict | None:
    """Extract only notify's durable marker; wait/watchdog markers never match."""
    match = _ATTENTION_RESULT_RE.search(str(content or ""))
    return {"event_id": match.group(1).lower()} if match else None


def _unwrap_orchestra_tool_call(tool_name: str, body: str) -> tuple[str, str]:
    """Resolve deferred orchestra_tool_call wrapper to its inner canonical Orchestra tool."""
    from app.acp_tools import canonical_orchestra_tool_name

    clean = str(tool_name or "").strip().removeprefix("default_api:")
    if canonical_orchestra_tool_name(clean) != "mcp__orchestra__orchestra_tool_call":
        return tool_name, body
    try:
        payload = json.loads(str(body or "").strip())
    except Exception:
        return tool_name, body
    if not isinstance(payload, dict):
        return tool_name, body
    inner_raw = payload.get("tool")
    if not isinstance(inner_raw, str) or not inner_raw.strip():
        return tool_name, body
    inner_name = canonical_orchestra_tool_name(inner_raw.strip().removeprefix("default_api:"))
    if not inner_name or inner_name == "mcp__orchestra__orchestra_tool_call":
        return tool_name, body
    inner_args = payload.get("arguments")
    if isinstance(inner_args, str):
        try:
            parsed_args = json.loads(inner_args)
            if isinstance(parsed_args, dict):
                inner_args = parsed_args
        except Exception:
            return tool_name, body
    if inner_args is not None and not isinstance(inner_args, dict):
        return tool_name, body
    return inner_name, json.dumps(inner_args or {}, ensure_ascii=False)


def _notify_reason_from_args(content: str) -> str:
    """Best-effort reason for the fail-loud explicit-call fallback (#241)."""
    text = str(content or "").strip()
    candidates = [text] if text.startswith("{") else []
    _, sep, raw = text.partition(":")
    if sep:
        candidates.append(raw.strip())
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return str(parsed.get("reason") or "").strip()
        except Exception:
            continue
    return ""


def _durable_attention_from_tool_result(
    content: str, source_session_id: str
) -> dict | None:
    receipt = _attention_from_tool_result(content)
    if receipt is None:
        return None
    try:
        from app.attention import get_attention_event

        event = get_attention_event(receipt["event_id"])
    except Exception as error:
        logger.warning("durable attention lookup failed: %s", err_text(error))
        return None
    if event is None or event.get("source_session_id") != source_session_id:
        return None
    return event


def _notify_attention_from_tool_result(
    content: str,
    source_session_id: str,
    tool_name: str = "",
    resolved_tool_name: str = "",
) -> dict | None:
    if TG_NOTIFY_TOOL not in {tool_name, resolved_tool_name}:
        return None
    return _durable_attention_from_tool_result(content, source_session_id)


def _cleanup_uploads():
    files = [f for f in UPLOADS_DIR.iterdir() if f.is_file() and not f.name.startswith(".")]
    total = sum(f.stat().st_size for f in files)
    if total <= UPLOADS_MAX_BYTES:
        return
    files.sort(key=lambda f: f.stat().st_mtime)
    while total > UPLOADS_MAX_BYTES and files:
        old = files.pop(0)
        total -= old.stat().st_size
        old.unlink()
        logger.info(f"Uploads cleanup: deleted {old.name}")


async def _download_file(file_id: str, filename: str, unique_id: str = "") -> str | None:
    global _media_cache
    # file_unique_id is stable across bots — cache hit avoids re-downloading the same TG file
    if unique_id and unique_id in _media_cache:
        cached = _media_cache[unique_id]
        if Path(cached).exists():
            return cached
        del _media_cache[unique_id]
    await asyncio.to_thread(_cleanup_uploads)
    t0 = time.monotonic()
    try:
        f = await bot.get_file(file_id)
        name = Path(filename).name
        path = UPLOADS_DIR / name
        if path.exists():
            stem, suffix = path.stem, path.suffix
            i = 1
            while path.exists():
                path = UPLOADS_DIR / f"{stem}_{i}{suffix}"
                i += 1
        local_api = os.getenv("TG_LOCAL_API_URL", "")
        # Local Bot API server provides absolute paths — copy directly instead of downloading
        # over the network (~40ms vs ~2s for large files)
        if local_api and f.file_path and Path(f.file_path).is_absolute() and Path(f.file_path).exists():
            import shutil
            await asyncio.to_thread(shutil.copy2, f.file_path, str(path))
            logger.info(f"download {filename}: local copy in {(time.monotonic()-t0)*1000:.0f}ms ({f.file_path})")
        else:
            await bot.download_file(f.file_path, str(path))
            logger.info(f"download {filename}: remote download in {(time.monotonic()-t0)*1000:.0f}ms")
        if unique_id:
            _media_cache[unique_id] = str(path)
            _save_media_cache(_media_cache)
        return str(path)
    except Exception as e:
        logger.warning(f"download_file failed for {filename}: {e}")
        return None


def _telegram_post_url(chat, message_id: int | None) -> str | None:
    if not chat or not message_id:
        return None
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username.lstrip('@')}/{message_id}"
    chat_id = str(getattr(chat, "id", ""))
    if chat_id.startswith("-100"):
        return f"https://t.me/c/{chat_id[4:]}/{message_id}"
    return None


def _forward_meta(msg: types.Message) -> str:
    fwd = "Forwarded"
    origin = getattr(msg, "forward_origin", None)
    source = None
    post_url = None
    if origin:
        origin_type = getattr(origin, "type", None)
        if origin_type == "user":
            user = origin.sender_user
            source = " ".join(
                part for part in (user.first_name, user.last_name) if part
            )
        elif origin_type == "hidden_user":
            source = origin.sender_user_name
        elif origin_type == "chat":
            chat = origin.sender_chat
            source = chat.title or chat.username
        elif origin_type == "channel":
            source = origin.chat.title or origin.chat.username
            post_url = _telegram_post_url(origin.chat, origin.message_id)
    elif getattr(msg, "forward_date", None):
        if msg.forward_from:
            source = " ".join(
                part
                for part in (msg.forward_from.first_name, msg.forward_from.last_name)
                if part
            )
        elif msg.forward_sender_name:
            source = msg.forward_sender_name
        elif msg.forward_from_chat:
            source = msg.forward_from_chat.title or msg.forward_from_chat.username
            post_url = _telegram_post_url(
                msg.forward_from_chat, msg.forward_from_message_id
            )
    else:
        return ""
    if source:
        fwd += f" from {source}"
    if post_url:
        fwd += f" | {post_url}"
    return f"[{fwd}] "


async def _resolve_orch(msg: types.Message) -> tuple[str | None, object | None]:
    sender_id = getattr(msg.from_user, "id", None)
    if sender_id is not None and sender_id == getattr(bot, "id", None):
        return None, None
    sender = msg.from_user.first_name if msg.from_user else "?"
    logger.debug(f"TG incoming: chat={msg.chat.id} thread={msg.message_thread_id} from={sender} text={str(msg.text or '')[:50]}")
    if not msg.message_thread_id or not _manager:
        return None, None
    thread_id = msg.message_thread_id
    orch_name = None
    for name, tid in config["topics"].items():
        if tid == thread_id and msg.chat.id == config.get("group_id"):
            orch_name = name
            break
    if not orch_name:
        for name in config.get("mirrors", {}):
            if _mirror_target(name) == (msg.chat.id, thread_id):
                orch_name = name
                break
    if not orch_name:
        if msg.chat.id == config.get("group_id"):
            logger.warning(
                "TG incoming message not delivered: unmapped topic chat=%s thread=%s",
                msg.chat.id,
                thread_id,
            )
        return None, None
    session = await _manager.ensure_loaded_any(orch_name)
    if not session:
        await msg.reply(f"❌ {orch_name} not found")
        return orch_name, None
    if not getattr(msg.from_user, "is_bot", False):
        from app.owner_activity import note_owner_activity

        note_owner_activity("telegram_message")
    return orch_name, session


# Messages arriving within DEBOUNCE_SEC of each other are batched into one agent send.
# MEDIA_WAIT_MAX caps how long we stall for slow downloads before flushing without them.
# MEDIA_GROUP_COALESCE_SEC buffers Telegram album items sharing (chat_id, thread_id, media_group_id)
# into one combined turn without adding any delay to non-album messages.
DEBOUNCE_SEC = 5
MEDIA_WAIT_MAX = 30
MEDIA_GROUP_COALESCE_SEC = float(os.getenv("TG_MEDIA_GROUP_COALESCE_SEC", "0.7"))

from enum import Enum
from dataclasses import dataclass, field


class _Phase(Enum):
    IDLE = "idle"
    COLLECTING = "collecting"
    WAITING_MEDIA = "waiting_media"


@dataclass
class _BufState:
    entries: list = field(default_factory=list)
    pending_media: int = 0
    downloads: dict = field(default_factory=dict)
    phase: _Phase = _Phase.IDLE
    debounce_task: asyncio.Task | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    epoch: object = field(default_factory=object)


@dataclass
class _MediaToken:
    sid: str
    epoch: object
    reservation: object
    msg: object
    consumed: bool = False


@dataclass
class _MediaGroupState:
    session: object
    items: list = field(default_factory=list)
    downloading: dict = field(default_factory=dict)
    pending: int = 0
    seq: int = 0
    timer_task: asyncio.Task | None = None
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)


_buffers: dict[str, _BufState] = {}
_media_groups: dict[tuple[int, int | None, str], _MediaGroupState] = {}
_single_downloads: dict[object, tuple[str, object]] = {}


def _get_buf(sid: str) -> _BufState:
    if sid not in _buffers:
        _buffers[sid] = _BufState()
    return _buffers[sid]


# Cancel and restart the debounce timer each time a new message arrives —
# only the final fire actually flushes the batch to the agent
async def _arm_debounce(sid: str, buf: "_BufState"):
    if buf.debounce_task and not buf.debounce_task.done():
        buf.debounce_task.cancel()
    buf.phase = _Phase.COLLECTING
    buf.debounce_task = spawn_supervised(_debounce_elapsed(sid), f"дебаунс доставки {sid}")


async def _debounce_elapsed(sid: str):
    try:
        await asyncio.sleep(DEBOUNCE_SEC)
    except asyncio.CancelledError:
        return

    waited = 0.0
    buf = _get_buf(sid)
    while True:
        async with buf.lock:
            if buf.pending_media <= 0:
                break
            if waited >= MEDIA_WAIT_MAX:
                logger.warning(f"[{sid}] media wait timeout {waited:.1f}s, proceeding")
                buf.pending_media = 0
                break
            buf.phase = _Phase.WAITING_MEDIA
        await asyncio.sleep(0.3)
        waited += 0.3

    async with buf.lock:
        buf.debounce_task = None
        if buf.phase not in (_Phase.COLLECTING, _Phase.WAITING_MEDIA):
            return
        batch = list(buf.entries)
        buf.entries.clear()
        buf.phase = _Phase.IDLE
        buf.epoch = object()

    await _flush_batch(sid, batch)


def _telegram_source(msg) -> tuple[int | None, int | None]:
    chat_id = getattr(getattr(msg, "chat", None), "id", None)
    return chat_id, getattr(msg, "message_thread_id", None)


def _telegram_provenance(chat_id, thread_id) -> MessageProvenance:
    return MessageProvenance(
        origin="user", senders=("user",), subtype="telegram",
        ref=f"{chat_id}:{thread_id}" if chat_id and thread_id else "",
    )


async def _flush_batch(sid: str, batch: list):
    # Debounce is per session. A single log row must have exactly one source topic.
    valid = ((m, c) for m, c, _reservation in batch if c is not None)
    for source, entries in itertools.groupby(valid, key=lambda entry: _telegram_source(entry[0])):
        await _flush_topic_batch(sid, list(entries), *source)


def _batch_body(valid: list) -> str:
    if len(valid) == 1:
        combined = valid[0][1]
    else:
        combined = "\n".join(
            f"--- message {i+1}/{len(valid)} ---\n{content}"
            for i, (_, content) in enumerate(valid)
        )
    return add_user_message_time_prefix(combined, channel="telegram")


async def _flush_topic_batch(sid: str, valid: list, chat_id, thread_id):
    combined = _batch_body(valid)
    from app.owner_activity import note_owner_activity

    note_owner_activity("telegram_message")
    from app.main import mutating_admission_open

    if not mutating_admission_open():
        await _queue_until_restarted(sid, valid, combined)
        return
    await _tell_compacting(sid, valid)
    try:
        from app.restart_drain import Parked

        provenance = _telegram_provenance(chat_id, thread_id)
        first = next((m for m, _c in valid if m is not None), None)
        msg_ids = [
            str(getattr(m, "message_id"))
            for m, _c in valid
            if m is not None and getattr(m, "message_id", None) is not None
        ]
        origin_key = f"tg:{chat_id}:{','.join(msg_ids)}" if (chat_id is not None and msg_ids) else None
        send_kwargs = {"provenance": provenance}
        if origin_key is not None:
            send_kwargs["origin_key"] = origin_key
        result = await _manager.send(sid, combined, **send_kwargs)
        if isinstance(result, Parked) and first is not None and bot is not None:
            try:
                await _tg_send_safe(
                    first.chat.id,
                    "⏳ принято, доставлю после рестарта",
                    thread_id=getattr(first, "message_thread_id", None),
                    important=True,
                )
            except Exception as notify_err:
                logger.warning(
                    "could not tell the user the message is parked for %s: %s",
                    sid, err_text(notify_err),
                )
    except Exception as error:
        # Недоставку обязан увидеть ЮЗЕР, а не журнал сервера: этот путь вызывается из
        # фоновой задачи дебаунса, и раньше исключение умирало в ней молча (#30, замер:
        # 0 сообщений в чат). Для человека на том конце это неотличимо от «агент прочитал
        # и не ответил».
        await _report_undelivered_to_user(sid, valid, error)


async def _tell_compacting(sid: str, valid: list) -> None:
    """Codex compacting for minutes looks like an agent ignoring the message (02.11)."""
    getter = getattr(_manager, "get", None)
    session = getter(sid) if callable(getter) else None
    state = getattr(session, "compaction_state", None)
    first = next((m for m, _c in valid if m is not None), None)
    if not callable(state) or first is None or bot is None:
        return
    if not isinstance(state(), dict):
        return
    try:
        await _tg_send_safe(
            first.chat.id,
            "🗜 Codex сейчас сжимает контекст (обычно 1–4 минуты) — сообщение принято "
            "и дойдёт до агента, когда сжатие закончится.",
            thread_id=getattr(first, "message_thread_id", None),
            important=True,
            wait_result=False,  # Forward the input once the notice is queued.
        )
    except Exception as error:
        logger.warning("could not tell the user %s is compacting: %s", sid, err_text(error))


async def _queue_until_restarted(sid: str, valid: list, combined: str) -> None:
    """Restart in progress: park the message instead of pushing it into a dying session (#269).

    Pushing it through would look accepted and then die with the process — for the person on
    the other end that is indistinguishable from being ignored. Queued now, delivered by
    `restart_inbox.deliver_pending` after startup.
    """
    from app import restart_inbox

    first = next((m for m, _c in valid if m is not None), None)
    chat_id, thread_id = _telegram_source(first)
    try:
        restart_inbox.enqueue(sid, combined, chat_id or 0, thread_id or 0)
    except Exception as error:
        # The queue is the only thing standing between this message and silence: if it fails,
        # deliver the old way rather than drop it, and let the existing path report failure.
        logger.warning("restart inbox unavailable for %s, delivering live: %s", sid, err_text(error))
        try:
            await _manager.send(
                sid, combined, provenance=_telegram_provenance(chat_id, thread_id),
            )
        except Exception as send_error:
            await _report_undelivered_to_user(sid, valid, send_error)
        return

    if first is None or bot is None:
        return
    try:
        await _tg_send_safe(
            first.chat.id,
            "⏳ Orchestra перезапускается — сообщение принято, но пока не доставлено. "
            "Ничего делать не нужно: отдам его агенту сам, как только вернусь.",
            thread_id=getattr(first, "message_thread_id", None),
            important=True,
        )
    except Exception as send_error:
        logger.warning("could not tell the user the message is queued for %s: %s",
                       sid, err_text(send_error))


async def report_inbox_undeliverable(chat_id: int, thread_id: int, body: str, detail: str) -> None:
    """Мы обещали доставить это сообщение и не смогли — сказать честно и вернуть текст.

    Адресат мог не подняться вовсе (архивирован, убит, обнулён `session_id`), и тогда молчание
    длилось бы вечно: строка воскресала бы при каждом открытии приёма и никому об этом не
    говорила (#269, H2).
    """
    if bot is None:
        logger.warning("no bot to report an undeliverable queued message: %s", detail)
        return
    await _tg_send_safe(
        chat_id,
        "⚠️ Не смог доставить сообщение, которое принял во время перезапуска: агента, "
        "которому оно адресовано, больше нет. Вот его текст, отправь другому:\n\n"
        f"{body}",
        thread_id=thread_id or None,
        important=True,
    )


async def _report_undelivered_to_user(sid: str, valid: list, error: Exception) -> None:
    """Один ответ на батч: коротко юзеру в чат, подробности — в журнал и в историю сессии."""
    name = sid
    try:
        session = _manager.get(sid) if _manager else None
        name = getattr(session, "name", None) or sid
    except Exception:
        pass
    detail = err_text(error)
    logger.warning("TG delivery to %s failed, user notified: %s", name, detail)

    # Факт недоставки переживает недоступность TG: строка в истории сессии видна в дашборде,
    # в отличие от строки журнала, которую никто не читает.
    try:
        from app.db import add_log

        add_log(sid, datetime.now(timezone.utc), "system",
                f"[доставка] сообщение из Telegram НЕ доставлено: {detail}")
    except Exception as log_error:
        logger.warning("could not record undelivered message for %s: %s: %s",
                       name, type(log_error).__name__, log_error)

    first = next((m for m, _c in valid if m is not None), None)
    if first is None or bot is None:
        logger.warning("no chat to answer about undelivered message for %s", name)
        return
    text = (
        f"⚠️ Сообщение агенту «{name}» не доставлено — он его не получил.\n"
        f"Повтори через минуту. Техническая причина записана в журнал."
    )
    try:
        await _tg_send_safe(first.chat.id, text,
                            thread_id=getattr(first, "message_thread_id", None),
                            important=True)
    except Exception as send_error:
        logger.warning("could not tell the user about undelivered message for %s: %s: %s",
                       name, type(send_error).__name__, send_error)


def _sender_tag(msg: types.Message) -> str:
    if not getattr(msg, "from_user", None):
        return ""
    name = msg.from_user.first_name or ""
    if msg.from_user.last_name:
        name += " " + msg.from_user.last_name
    return f"[from TG: {name}] " if name else ""


async def _send_to_agent(msg: types.Message, session, content: str, *, album=()):
    content = f"{_sender_tag(msg)}{content}"
    sid = session.id
    buf = _get_buf(sid)
    async with buf.lock:
        buf.entries.append((msg, content, album or None))
        await _arm_debounce(sid, buf)


def _arm_media_group_timer(
    key: tuple[int, int | None, str],
    group: _MediaGroupState,
) -> None:
    if group.timer_task and not group.timer_task.done():
        group.timer_task.cancel()
    group.timer_task = spawn_supervised(
        _flush_media_group(key, group),
        f"коалесценция альбома {key[2]}",
    )


async def _flush_media_group(
    key: tuple[int, int | None, str],
    group: _MediaGroupState,
) -> None:
    current = asyncio.current_task()
    try:
        if MEDIA_GROUP_COALESCE_SEC > 0:
            await asyncio.sleep(MEDIA_GROUP_COALESCE_SEC)
        waited = 0.0
        while group.pending > 0 and waited < MEDIA_WAIT_MAX:
            group.ready_event.clear()
            if group.pending <= 0:
                break
            remaining = max(0.05, MEDIA_WAIT_MAX - waited)
            t0 = time.monotonic()
            try:
                await asyncio.wait_for(group.ready_event.wait(), timeout=min(0.5, remaining))
            except asyncio.TimeoutError:
                pass
            waited += time.monotonic() - t0
    except asyncio.CancelledError:
        return

    if group.timer_task is not current:
        return
    if _media_groups.get(key) is group:
        del _media_groups[key]
    if not group.items:
        return

    messages, content = _album_content(group.items)
    await _send_to_agent(messages[0], group.session, content, album=messages)


def _album_content(items):
    ordered = sorted(items, key=lambda item: (item[0], item[1]))
    forward_prefixes = list(dict.fromkeys(item[5] for item in ordered if item[5]))
    tags = [item[3] for item in ordered]
    captions = [item[4] for item in ordered if item[4]]
    prefix = "".join(forward_prefixes)
    header = f"[album: {len(ordered)} items]\n" if len(ordered) > 1 else ""
    body = header + "\n".join(tags)
    if captions:
        body += "\n" + "\n".join(captions)
    return tuple(item[2] for item in ordered), f"{prefix}{body}"


async def _handle_coalesced_media(
    msg: types.Message,
    session,
    download_coro,
    format_tag,
) -> None:
    """Deliver single media immediately (0 added delay) or coalesce album items by media_group_id."""
    media_group_id = getattr(msg, "media_group_id", None)
    if not media_group_id:
        key = object()
        _single_downloads[key] = (str(getattr(session, "id", "") or ""), msg)
        try:
            path = await download_coro()
        finally:
            live = _single_downloads.pop(key, None)
        if live is None:  # Shutdown already parked this download.
            return
        tag = format_tag(path)
        caption = f"\n{msg.caption}" if getattr(msg, "caption", None) else ""
        await _send_to_agent(msg, session, f"{_forward_meta(msg)}{tag}{caption}")
        return

    key = (
        msg.chat.id,
        getattr(msg, "message_thread_id", None),
        str(media_group_id),
    )
    group = _media_groups.get(key)
    if group is None:
        group = _MediaGroupState(session=session)
        _media_groups[key] = group
    seq = group.seq
    group.seq += 1
    group.downloading[seq] = msg
    group.pending += 1
    group.ready_event.clear()
    _arm_media_group_timer(key, group)
    try:
        path = await download_coro()
        tag = format_tag(path)
        caption = (getattr(msg, "caption", None) or "").strip()
        fwd = _forward_meta(msg)
        msg_id = int(getattr(msg, "message_id", 0) or 0)
        group.items.append((msg_id, seq, msg, tag, caption, fwd))
    finally:
        group.downloading.pop(seq, None)
        group.pending = max(0, group.pending - 1)
        if group.pending == 0:
            group.ready_event.set()


# Reserve an identity in the current buffer generation before the download completes.
async def _register_media(msg: types.Message, session) -> _MediaToken:
    sid = session.id
    buf = _get_buf(sid)
    async with buf.lock:
        token = _MediaToken(sid, buf.epoch, object(), msg)
        buf.downloads[token.reservation] = token
        buf.entries.append((msg, None, token.reservation))
        buf.pending_media += 1
        await _arm_debounce(sid, buf)
    return token


async def _resolve_media(token: _MediaToken, content: str):
    buf = _buffers.get(token.sid)
    if buf is None:
        return
    flush_batch = None
    async with buf.lock:
        # Отсутствие записи в батче означает РАЗНОЕ: «батч уехал без нас» и «мы этот
        # токен уже отрезолвили» (тогда reservation затёрт в None и найтись не может).
        # Без этого флага второй резолв уходил бы в позднюю ветку и доставлял бы
        # содержимое ВТОРЫМ сообщением.
        if token.consumed:
            return
        token.consumed = True
        buf.downloads.pop(token.reservation, None)
        idx = None
        if buf.epoch is token.epoch:
            idx = next(
                (
                    i for i, (_msg, _content, reservation)
                    in enumerate(buf.entries)
                    if reservation is token.reservation
                ),
                None,
            )
        if idx is None:
            # Батч уехал без нас: дебаунс сдался на MEDIA_WAIT_MAX и провернул epoch,
            # а транскрипция доехала позже. Отдаём её отдельным батчем — молчание тут
            # неотличимо от «агент прочитал и не ответил» (#30, тот же довод, что у
            # _flush_batch), а голосовое для юзера — основной способ поставить задачу.
            flush_batch = [(token.msg, content, None)]
        else:
            m, _, _reservation = buf.entries[idx]
            buf.entries[idx] = (m, content, None)
            buf.pending_media = max(0, buf.pending_media - 1)
            if buf.pending_media == 0 and buf.phase == _Phase.WAITING_MEDIA:
                batch = list(buf.entries)
                buf.entries.clear()
                buf.phase = _Phase.IDLE
                buf.epoch = object()
                if buf.debounce_task and not buf.debounce_task.done():
                    buf.debounce_task.cancel()
                buf.debounce_task = None
                flush_batch = batch
    if flush_batch is not None:
        await _flush_batch(token.sid, flush_batch)




# TG Bot API entity offsets are in UTF-16 code units, not Python's character count or byte count
def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _visual_log_url(log_id: int | None) -> str | None:
    """Only operator-configured public HTTPS origins can supply dashboard links."""
    if type(log_id) is not int or not 0 < log_id <= 2**63 - 1:
        return None
    raw = os.environ.get("PUBLIC_BASE_URL", "")
    if not raw:
        return None
    from app.artifacts import _origin

    origin = _origin(raw)
    if not origin or raw.lower().removesuffix("/") != origin:
        return None
    host = urlsplit(origin).hostname
    try:
        if not ip_address(host).is_global:
            return None
    except ValueError:
        if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*", host):
            return None
        if host.endswith((".localhost", ".local")):
            return None
    return f"{origin}/#log={log_id}"


def _md_entities(text: str, base_offset: int = 0, *, log_id: int | None = None):
    from aiogram.types import MessageEntity as AioEntity
    text = telegram_rich_fallback(text, log_url=_visual_log_url(log_id))
    try:
        converted, raw_ents = md_convert(text)
        ents = [AioEntity(**{**entity.to_dict(), "offset": entity.offset + base_offset}) for entity in raw_ents] if raw_ents else []
        return converted, ents
    except Exception as e:
        # Молчаливый фолбэк деградирует КАЖДОЕ форматированное TG-сообщение до
        # плоского текста — без лога это выглядит как «Telegram сам так решил».
        logger.warning(f"markdown→entities failed, sending plain: {type(e).__name__}: {e}")
        return text, []




_PROGRESS_MIN_INTERVAL = 5.0     # не чаще одной правки ⚙️ в 5 с: правки едят тот же
                                 # бюджет, что и отправки, ≈20 правок в минуту на группу
_PROGRESS_MAX_LINES = 40         # сколько последних действий видно в свёртке
_PROGRESS_MAX_CHARS = 3500
_ANCHOR_MAX_CHARS = 300
_ACTION_LINE_MAX = 70
# Ширина полосы якоря — в ЗНАКАХ ЭКРАНА телефона, а не в свободном выборе: на 20 знаках
# `━` пузырь переносил её на вторую строку (замерено юзером на живом боте 11.08.2026).
# Единственный владелец числа: правится здесь, нигде больше не дублируется.
_ANCHOR_BAR_WIDTH = 19
_ANCHOR_BAR = "━" * _ANCHOR_BAR_WIDTH
_BASH_WRAPPER = re.compile(r"""^/bin/bash\s+-lc\s+""")


def _shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


_WORKTREE_PREFIX = re.compile(r"^.*/worktrees/[^/]+/[^/]+/")


def _tail_path(path: str, limit: int) -> str:
    """Хвост пути важнее начала: видно файл, а не общий префикс worktree.
    Сам префикс срезается целиком — он одинаков у всех путей агента и съедает строку."""
    path = _WORKTREE_PREFIX.sub("", path.strip())
    return path if len(path) <= limit else "…" + path[-(limit - 1):]


def _human_size(n: int) -> str:
    if n < 1024:
        return f"{n} б"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} КБ"
    return f"{n / (1024 * 1024):.1f} МБ"


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _line_delta(old: str, new: str) -> tuple[int, int]:
    old_lines = str(old).splitlines()
    new_lines = str(new).splitlines()
    common = 0
    for a, b in zip(old_lines, new_lines):
        if a != b:
            break
        common += 1
    return len(new_lines) - common, len(old_lines) - common


def _file_change_target(params: dict) -> str:
    """Codex пишет правку файла как `FileChange` с unified-diff внутри — Claude пишет
    `Edit`/`Write`. Строка в ленте у них обязана быть одинаковой: замер показал 767
    вызовов `FileChange` против 82 `Edit`/`Write`, и все 767 уезжали сырым патчем."""
    changes = params.get("changes") or []
    if not isinstance(changes, list) or not changes:
        return ""
    first = changes[0] if isinstance(changes[0], dict) else {}
    plus = minus = 0
    for change in changes:
        if not isinstance(change, dict):
            continue
        for line in str(change.get("diff", "")).splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                plus += 1
            elif line.startswith("-") and not line.startswith("---"):
                minus += 1
    path = _tail_path(str(first.get("path", "")), _ACTION_LINE_MAX - 16)
    more = f" +{len(changes) - 1} файл." if len(changes) > 1 else ""
    return f"{path} +{plus} −{minus}{more}"


def _tool_target(tool_name: str, body: str) -> str:
    """Что именно сделал тул — то, ради чего юзер и смотрит строку."""
    try:
        params = json.loads(body.strip())
        if not isinstance(params, dict):
            params = {}
    except Exception:
        params = {}
    short = _tg_tool_short(tool_name)
    if tool_name in ("Bash", "run_command"):
        cmd = str(params.get("command") or params.get("CommandLine") or "").strip()
        m = _BASH_WRAPPER.match(cmd)
        if m:
            cmd = cmd[m.end():].strip()
            quote = cmd[:1]
            if quote in ("'", '"'):
                # Кавычки обёртки снимаем по краям, а не полным совпадением: у живых
                # команд внутри своя мешанина кавычек (`curl -H "..." '"'url'`), и
                # строгий разбор оставлял `/bin/bash -lc '` прямо в ленте.
                cmd = cmd[1:]
                if cmd.endswith(quote):
                    cmd = cmd[:-1]
                if quote == '"':
                    # экранирование ДЛЯ ОБОЛОЧКИ json.loads не снимает
                    cmd = cmd.replace('\\"', '"').replace("\\\\", "\\")
        # Абсолютные пути внутри команды съедают строку целиком, а рабочий каталог
        # агент и так сообщает отдельным полем — режем его префикс.
        cwd = str(params.get("cwd", "")).rstrip("/")
        if cwd:
            cmd = cmd.replace(cwd + "/", "")
        return _WORKTREE_PREFIX.sub("", cmd) or short
    if tool_name == "FileChange":
        return _file_change_target(params) or short
    if tool_name in (
        "Read", "Write", "Edit", "NotebookEdit",
        "read_file", "view_file", "write_file", "edit_file",
        "replace_file_content", "multi_replace_file_content",
    ):
        raw_path = str(params.get("file_path") or params.get("Path") or params.get("TargetFile") or "")
        path = _tail_path(raw_path, _ACTION_LINE_MAX - 14)
        if tool_name in ("Edit", "edit_file"):
            plus, minus = _line_delta(params.get("old_string") or params.get("Target") or "",
                                      params.get("new_string") or params.get("Replacement") or "")
            return f"{path} +{plus} −{minus}"
        if tool_name in ("Write", "write_file"):
            return f"{path} +{len(str(params.get('content') or params.get('Content') or '').splitlines())}"
        return path or short
    if tool_name in ("Grep", "Glob", "grep_search", "find_by_name", "list_dir"):
        val = (
            params.get("pattern")
            or params.get("Pattern")
            or params.get("Query")
            or _tail_path(str(params.get("SearchPath") or params.get("DirectoryPath") or ""), _ACTION_LINE_MAX - 14)
        )
        return str(val or "") or short
    if tool_name in ("WebSearch", "WebFetch"):
        return str(params.get("query") or params.get("url", "")) or short
    if tool_name in ("send_message", _SEND_MESSAGE):
        return f"→ {params.get('to', '?')}"
    if tool_name in ("spawn_worker", _SPAWN_WORKER):
        model = params.get("model", "")
        return f"{params.get('name', '?')} ({_MODEL_SHORT.get(model, model)})"
    if tool_name == "Skill":
        # Имя скилла — единственное, ради чего эту строку читают: голое «Skill»
        # не отличает разбор видео от закрытия сессии.
        skill = str(params.get("skill", "")).strip()
        args = str(params.get("args", "")).strip()
        return f"/{skill}{' ' + args if args else ''}" if skill else short
    named = params.get("name") or params.get("par") or params.get("query") or ""
    return f"{short} {named}".strip()


_SEND_MESSAGE = "mcp__orchestra__send_message"
_SPAWN_WORKER = "mcp__orchestra__spawn_worker"
_WRAPPER = "mcp__orchestra__orchestra_tool_call"
_OUTGOING_FIELDS = {_SEND_MESSAGE: ("to", "message"), _SPAWN_WORKER: ("name", "task")}


def _tool_line(tool_name: str, body: str) -> str:
    icon = "✉️" if tool_name == _SEND_MESSAGE else _tg_tool_icon(tool_name)
    return _shorten(f"{icon} {_tool_target(tool_name, body)}", _ACTION_LINE_MAX)


def _json_object(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


@dataclass
class _ToolAction:
    log_id: int
    name: str = ""
    body: str = ""
    wrapped: bool = False
    primary_sent: bool = False
    mirror_sent: bool = False

    def update(self, log: dict) -> tuple[str, str] | None:
        """Return only the two display fields of a complete, named delegation."""
        from app.acp_tg_delivery import parts
        from app.acp_tools import canonical_orchestra_tool_name

        name, body = parts(log)
        if log.get("tool_is_error") or log.get("origin") in {"system", "platform"}:
            if not self.name:
                self.name = name
            return None
        if name == "tool" and self.name:
            name = _WRAPPER if self.wrapped else self.name
        canonical = canonical_orchestra_tool_name(name.strip().removeprefix("default_api:"))
        if canonical in _OUTGOING_FIELDS or canonical == _WRAPPER:
            name = canonical
            # Hub shortens the display summary. ACP also journals JSON strings.
            args = _json_object(body)
            raw = _json_object(log.get("raw_input"))
            if raw and "[secret " not in body:
                args.update(raw)
            if name == _WRAPPER and self.wrapped and self.name in _OUTGOING_FIELDS:
                if "tool" not in args and "arguments" in args:
                    args["tool"] = self.name
            body = json.dumps(args, ensure_ascii=False)
        wrapped = name == _WRAPPER
        name, body = _unwrap_orchestra_tool_call(name, body)
        if name == _WRAPPER and self.name.startswith("mcp__orchestra__") and self.name != _WRAPPER:
            # A subsequent wrapper placeholder carries no new tool identity.
            if "tool" in args and args["tool"] != self.name:
                self.name, self.body = name, body
            return None
        self.wrapped = wrapped
        if name not in _OUTGOING_FIELDS:
            self.name, self.body = name, body
            return None

        # A patch can supply just the missing field. Never borrow arguments
        # from another executable or expose the wrapper's full argument map.
        args = _json_object(body)
        target_key, body_key = _OUTGOING_FIELDS[name]
        previous = _json_object(self.body) if self.name in (name, "tool") else {}
        values = {}
        for key in (target_key, body_key, "model"):
            if key not in args and key in previous:
                values[key] = previous[key]
            elif isinstance(args.get(key), str):
                values[key] = args[key]
        recipient = values.get(target_key, "").strip()
        message = values.get(body_key, "")
        self.name = name
        self.body = json.dumps(values, ensure_ascii=False)
        if (not recipient or not message.strip()
                or recipient.lower() in {"system", "[system]"}
                or message.lstrip().lower().startswith("[system]")):
            return None
        return recipient, message


def _prior_tool(conn, session_id: str, log: dict) -> _ToolAction | None:
    """Recover one still-open call after tail attachment, without replaying history."""
    from app import db

    tool_id = log.get("tool_use_id")
    if not tool_id:
        return None
    start = conn.execute("""
        SELECT id,type FROM logs WHERE session_id=? AND id<?
          AND ((tool_use_id=? AND type IN ('tool','tool_result'))
               OR (type='status' AND instr(content,'turn ended')))
        ORDER BY id DESC LIMIT 1""", (session_id, log["id"], tool_id)).fetchone()
    if not start or start["type"] != "tool":
        return None
    action = _ToolAction(start["id"])
    for row in conn.execute("""
            SELECT * FROM logs WHERE session_id=? AND id>=? AND id<?
            AND tool_use_id=? AND type IN ('tool','tool_update') ORDER BY id""",
            (session_id, start["id"], log["id"], tool_id)):
        if action.update(db._decode_log_provenance(dict(row))):
            # First complete snapshot owns the notice, including when reads
            # are disabled. Attaching at the tail never resubmits old sends.
            action.primary_sent = action.mirror_sent = True
    return action


def _result_mark(result: str, is_error: bool | None) -> str:
    """Хвост строки действия: чем кончилось. Размер — по сырому ответу тула."""
    state = re.search(
        r"[\"']operation_state[\"']\s*:\s*[\"'](FAILED|PARTIAL|UNKNOWN)[\"']",
        result,
        re.IGNORECASE,
    )
    if is_error or state:
        first = next((ln for ln in result.splitlines() if ln.strip()), "ошибка")
        return f"✗ {_shorten(first, 18)}"
    return f"{_human_size(len(result))} ✓"


def _progress_text(lines: list[str], total: int, seconds: float) -> str:
    """Тело ⚙️: заголовок со счётчиком и свёрнутый список действий."""
    head = f"⚙️ {total} {_plural(total, 'действие', 'действия', 'действий')}"
    if seconds >= 60:
        head += f" · {int(seconds // 60)} мин"
    shown = lines[-_PROGRESS_MAX_LINES:]
    if len(lines) > len(shown):
        shown = [f"…ещё {len(lines) - len(shown)} выше"] + shown
    body = "\n".join(shown)
    # Лимит Telegram считается в UTF-16, а не в символах: строка из эмодзи вдвое
    # тяжелее на вид одинаковой. Правка сообщения не режется общим кодом, поэтому
    # перебор потолка вернул бы `message is too long` вместо текста.
    while _utf16_len(body) > _PROGRESS_MAX_CHARS:
        cut = body.find("\n", 1)
        body = body[cut + 1:] if cut > 0 else body[:_PROGRESS_MAX_CHARS // 2]
    return f"{head}\n{body}"


def _turn_anchor(actions: list[str], seconds: float, status: str) -> str:
    """Якорь конца хода. КОРОТКИЙ намеренно: он идёт по надёжной полосе, и длинный
    текст `_formatted_chunks` порежет на пачку надёжных отправок — ровно то, чем
    однажды встала вся исходящая очередь."""
    n = len(actions)
    parts = [f"ход окончен · {int(seconds // 60)} мин"
             if seconds >= 60 else "ход окончен",
             f"{n} {_plural(n, 'действие', 'действия', 'действий')}"]
    tally = Counter(line.split(" ", 1)[0] for line in actions)
    if tally:
        parts.append(" · ".join(f"{icon}×{cnt}" for icon, cnt in tally.most_common(3)))
    free = re.match(
        r"turn ended \([^,]+, \d+ turns, (?:Codex Fast · )?free"
        r"(?: · (~\$\d+(?:\.\d+)?(?:e[+-]\d+)?) API eq)?(?=[ )])",
        status,
    )
    if free:
        parts.append(free.group(1) or "free")
    elif cost := re.search(r"\$[\d.]+ turn", status):
        parts.append(cost.group(0).replace(" turn", ""))
    return _shorten(_ANCHOR_BAR + "\n" + " · ".join(parts),
                    _ANCHOR_MAX_CHARS).replace("━ ", "━\n", 1)


# Статусы движка. По умолчанию НИ ОДИН не уходит отдельным сообщением: за сутки их 190
# из 275, и это внутренняя телеметрия. Понадобилось сделать статус надёжным — впиши его
# строку в _STATUS_RELIABLE, больше менять нечего.
_STATUS_RELIABLE: frozenset[str] = frozenset()
_STATUS_AS_ACTION = {
    "message steered into active Codex turn": "↪ сообщение вошло в текущий ход",
    "waiting for bg jobs": "⏸ жду фоновые задачи",
}


@dataclass
class _TurnState:
    """Ход целиком. ИДЕМПОТЕНТНО ПО log.id — это не украшение: при перегрузке очереди
    `stream_logs` ловит `_TgDeliveryOverloaded`, откатывает курсор и переигрывает уже
    обработанные строки. Список, в который дописывают, дал бы дубли действий и второй
    якорь; словари по id при повторе просто перезаписываются."""
    actions: dict[int, str] = field(default_factory=dict)      # log.id вызова → строка
    tools: dict[int, _ToolAction] = field(default_factory=dict)
    marks: dict[int, str] = field(default_factory=dict)        # log.id вызова → хвост
    result_of: dict[int, int] = field(default_factory=dict)    # log.id результата → вызова
    by_tool_id: dict[str, int] = field(default_factory=dict)   # tool_use_id → log.id
    open_ids: list[int] = field(default_factory=list)          # вызовы без результата
    block: list[int] = field(default_factory=list)             # что показывает текущее ⚙️
    started: float = 0.0
    block_seq: int = 0
    msg_id: int | None = None
    pending_progress: asyncio.Future | None = None
    notice_id: int = 0
    last_edit: float = 0.0
    last_text: str = ""
    anchor_sent_for: int | None = None
    read_dest: tuple | None = None
    through_id: int = 0

    def add(self, log_id: int, line: str, tool_use_id: str = "") -> None:
        if not self.actions:
            self.started = time.time()
        if log_id not in self.actions:
            self.block.append(log_id)
            self.open_ids.append(log_id)
        self.actions[log_id] = line
        self.through_id = max(self.through_id, log_id)
        if tool_use_id:
            self.by_tool_id[tool_use_id] = log_id

    def resolve(self, result_id: int, tool_use_id: str) -> int | None:
        """Какому вызову принадлежит этот результат."""
        action_id = self.result_of.get(result_id)
        if action_id is not None:
            return action_id
        if tool_use_id and tool_use_id in self.by_tool_id:
            return self.by_tool_id[tool_use_id]
        return self.open_ids[0] if self.open_ids else None

    def close(self, result_id: int, tool_use_id: str, mark: str) -> None:
        """Дописать итог к СВОЕЙ строке действия.

        Пара берётся по `tool_use_id` (пишется с #174 для обеих строк). Пусто — старая
        строка журнала: тогда к самому старому незакрытому вызову, FIFO. Это честная
        деградация, а не догадка: при параллельных тулах порядок неизвестен, и лучше
        детерминированная привязка, чем правдоподобная.
        """
        action_id = self.resolve(result_id, tool_use_id)
        if action_id is None:
            return
        if result_id not in self.result_of:
            self.result_of[result_id] = action_id
            self.by_tool_id.pop(tool_use_id, None)
            if action_id in self.open_ids:
                self.open_ids.remove(action_id)
        self.marks[action_id] = mark
        self.through_id = max(self.through_id, result_id)

    def line(self, log_id: int) -> str:
        mark = self.marks.get(log_id)
        return f"{self.actions[log_id]}  {mark}" if mark else self.actions[log_id]

    def lines(self) -> list[str]:
        return [self.line(i) for i in self.block if i in self.actions]

    def all_lines(self) -> list[str]:
        return [self.line(i) for i in sorted(self.actions)]

    def new_block(self) -> None:
        """Текст юзеру закрывает ⚙️: следующая пачка действий заводит своё сообщение,
        иначе счётчик застывает выше по ленте, вдалеке от свежего текста."""
        self.block = []
        self.block_seq += 1
        self.msg_id = None
        self.pending_progress = None
        self.last_text = ""
        self.last_edit = 0.0

    def reset(self) -> None:
        self.__init__()


async def _update_progress(
    state: _TurnState, thread_id: int, orch_name: str, *, force: bool = False,
) -> None:
    """Одно сообщение ⚙️ на пачку действий, дальше — правки на месте.

    Правки тратят тот же бюджет Bot API, что и отправки (≈20 правок в минуту на группу),
    поэтому: не чаще одной в _PROGRESS_MIN_INTERVAL, никогда с прежним текстом (иначе
    `message is not modified`) и с собственным ключом коалесцирования — очередь схлопнет
    пачку правок в одну, отдав самый свежий текст.
    """
    if not state.block:
        return
    text = _progress_text(state.lines(), len(state.block),
                          time.time() - state.started)
    if text == state.last_text:
        return
    now = time.time()
    # Show the resolved action before its separate reliable notice, including
    # when the first ACP snapshot was just a placeholder.
    before_notice = 0 < state.notice_id == state.through_id
    if not (force or before_notice) and now - state.last_edit < _PROGRESS_MIN_INTERVAL:
        return
    head, _, body = text.partition("\n")
    target = _mirror_target(orch_name)
    if target == (config["group_id"], thread_id):
        target = None
    # In paired topics, reliable replies would otherwise overtake and consume
    # the rate slot of their own progress update in the same log batch.
    if state.msg_id is None:
        sent = await _send_expandable(
            config["group_id"], thread_id, head, body,
            important=target is not None or before_notice,
            telemetry_key=("progress", thread_id, orch_name, state.block_seq),
        )
        reads.progress(state.read_dest, state.block[0], state.through_id, sent)
        # message_id разрешаем БЕЗ ожидания в потоке: ждать доставки здесь — задержать
        # весь журнал агента. Не разрешился (косметику выбросили) → правок не будет.
        if isinstance(sent, asyncio.Future):
            state.pending_progress = sent

            def _remember(f, s=state, seq=state.block_seq):
                # Пачка могла смениться, пока сообщение ехало: чужой message_id заставил
                # бы следующую пачку править предыдущее ⚙️ вместо своего.
                if f.cancelled() or f.exception() is not None or s.block_seq != seq:
                    return
                s.msg_id = getattr(f.result(), "message_id", None)
            sent.add_done_callback(_remember)
        else:
            state.msg_id = getattr(sent, "message_id", None)
    else:
        exp_text, exp_entities = _expandable_message(head, body)
        edited = await _tg_edit_message_safe(
            config["group_id"], state.msg_id, exp_text,
            entities=exp_entities, important=target is not None or before_notice,
            telemetry_key=("progress-edit", thread_id, orch_name, state.block_seq),
        )
        reads.progress(state.read_dest, state.block[0], state.through_id, edited)
    state.last_edit = now
    state.last_text = text
    if target:
        # block_seq restarts at zero on every turn. The first log id disambiguates it.
        _mirror_submit(orch_name, _MirrorItem(
            *target, text=text, progress_key=(state.block_seq, state.block[0]),
        ))


# Expandable blockquote wraps the body so long tool outputs are collapsed by default in TG.
# Falls back to plain text if the Bot API version doesn't support EXPANDABLE_BLOCKQUOTE.
async def _send_expandable(
    chat_id: int,
    thread_id: int,
    header: str,
    body: str,
    *,
    important: bool = False,
    telemetry_key=None,
    batch_bucket=None,
):
    text, entities = _expandable_message(header, body)
    return await _tg_send_safe(
        chat_id,
        text,
        thread_id,
        entities=entities,
        important=important,
        telemetry_key=telemetry_key,
        batch_bucket=batch_bucket,
    )


def _truncate_utf16(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if _utf16_len(text) <= limit:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _utf16_len(text[:mid]) <= limit:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo]


def _expandable_message(
    header: str, body: str, *, markdown: bool = True, log_id: int | None = None,
) -> tuple[str, list]:
    """Build one Telegram-sized message with a collapsed body quote."""
    from aiogram.types import MessageEntity
    from aiogram.enums import MessageEntityType

    body = body.rstrip()
    body_offset = _utf16_len(header) + 1
    if markdown:
        conv_body, body_ents = _md_entities(body, body_offset, log_id=log_id)
    else:
        conv_body, body_ents = collapse_visuals(body, log_url=_visual_log_url(log_id)), []
    body_limit = TG_MSG_LIMIT - body_offset
    if _utf16_len(conv_body) > body_limit:
        notice = "\n\n[… полный текст в дашборде …]"
        prefix = _truncate_utf16(
            conv_body,
            max(0, body_limit - _utf16_len(notice)),
        ).rstrip()
        conv_body = prefix + notice
        prefix_end = body_offset + _utf16_len(prefix)
        body_ents = [
            entity for entity in body_ents
            if entity.offset + entity.length <= prefix_end
        ]
    text = f"{header}\n{conv_body}"
    entities = [MessageEntity(
        type=MessageEntityType.EXPANDABLE_BLOCKQUOTE,
        offset=body_offset,
        length=_utf16_len(conv_body),
    )] + body_ents
    return text, entities


_INCOMING_BADGES = {
    ("agent", "auto_report"): "автоотчёт",
    ("background_task", "cron"): "крон",
    ("background_task", "cron_command"): "крон",
    ("background_task", "cron_command_timeout"): "таймаут крона",
    ("platform", "bug_report"): "баг-репорт",
}
_INCOMING_STATUS_RE = re.compile(
    r"^(RESEARCH DONE|DONE|WIP|STOPPED|BLOCKED|FAILED)\b", re.IGNORECASE,
)


def _incoming_notice_parts(log: dict, target_name: str = "") -> tuple[str, str] | None:
    """Classify a recipient's input by journal provenance, never by body markup."""
    origin = log.get("origin")
    detail = log.get("origin_detail") or {}
    subtype = detail.get("subtype", "")
    badge = _INCOMING_BADGES.get((origin, subtype))
    if origin != "agent" and badge is None:
        return None
    senders = detail.get("senders")
    body = user_message_display_content(log)
    if not senders or not body.strip():
        return None
    preview = body.removeprefix(f"[from:{senders[0]}] ").lstrip()
    status = _INCOMING_STATUS_RE.match(preview)
    if status:
        badge = status[1].upper()
    header = _incoming_sender_header(senders, target_name)
    return (f"{header} · {badge}" if badge else header), _strip_incoming_sender_prefix(body, senders)


_TELEGRAM_OWNER_SUBTYPES = frozenset({
    "telegram",
    "telegram_fallback",
    "tg_restart_inbox",
    "telegram_project_owner",
})
_TELEGRAM_TIME_PREFIX_RE = re.compile(r"^\[\d{2}:\d{2} TG\] ")
_DASHBOARD_VOICE_HEADER_RE = re.compile(r"^\s*🎙\s*Расшифровка голосового:\s*\n?")
_OWNER_MEDIA_RE = re.compile(
    r"\[(?:voice|audio|video_note):[^\]\n]*?(?P<voice>/[^\]\n\s|]+\.(?:ogg|mp3|m4a|wav|opus))\b"
    r"(?:\s*\((?P<duration>\d+s)\))?[^\]\n]*?\]"
    r"|\[photo: (?P<photo>/[^\]\n]+\.(?:png|jpg|jpeg|gif|webp))\]"
    r"|(?P<image>/\S+\.(?:png|jpg|jpeg|gif|webp))",
    re.IGNORECASE,
)


def _is_owner_input(log: dict) -> bool:
    origin = log.get("origin")
    subtype = (log.get("origin_detail") or {}).get("subtype")
    # Kesha and bridge handoffs already have their own presentation.
    return (
        (origin == "user" and subtype not in {"kesha_handoff", "kesha_worker", "bridge"})
        or (origin == "unknown" and subtype == "dashboard")
    )


def _is_telegram_owner_input(log: dict) -> bool:
    """True when the owner's message came from Telegram itself (must not echo back)."""
    detail = log.get("origin_detail") or {}
    subtype = str(detail.get("subtype") or "")
    if subtype in _TELEGRAM_OWNER_SUBTYPES:
        return True
    if not subtype and log.get("origin") in ("user", "unknown"):
        raw = str(log.get("content") or "")
        if raw.startswith("[from TG:") or _TELEGRAM_TIME_PREFIX_RE.match(raw):
            return True
    return False


def _owner_input_targets(
    log: dict, orch_name: str, thread_id: int,
) -> tuple[int | None, str | None]:
    """Return the primary chat and/or mirror owner, excluding the source topic."""
    chat_id = config["group_id"]
    if not _is_telegram_owner_input(log):
        return chat_id, orch_name
    mirror = _mirror_target(orch_name)
    if mirror and mirror != (chat_id, thread_id):
        # Compare canonical refs exactly. Legacy, malformed and foreign refs fail closed.
        ref = (log.get("origin_detail") or {}).get("ref")
        if ref == f"{chat_id}:{thread_id}":
            return None, orch_name
        if ref == f"{mirror[0]}:{mirror[1]}":
            return chat_id, None
    return None, None


async def _owner_input_text(
    log: dict, primary_chat: int | None, thread_id: int, mirror_name: str | None, delivery=None,
) -> str:
    """Deliver owner attachments in order and return any remaining formatted text."""
    body = collapse_visuals(user_message_display_content(log), log_url=_visual_log_url(log.get("id")))
    telegram = _is_telegram_owner_input(log)
    media: list[tuple[str, bool]] = []
    missing_voice = False

    def collect(match):
        nonlocal missing_voice
        voice = match["voice"] is not None
        path = Path(match["voice"] or match["photo"] or match["image"])
        try:
            # Telegram text must never select an arbitrary file on the host.
            allowed = True
            if voice or telegram:
                path = path.resolve()
                allowed = path.is_relative_to(UPLOADS_DIR.resolve())
            if allowed and path.is_file():
                media.append((str(path), voice))
                return ""
        except (OSError, RuntimeError, ValueError):
            pass
        if voice:
            missing_voice = True
            duration = f" ({match['duration']})" if match["duration"] else ""
            return f"🎙 Голосовое{duration}"
        return "📷" if match["photo"] else match[0]

    clean = _OWNER_MEDIA_RE.sub(collect, body).strip()
    voice_header = _DASHBOARD_VOICE_HEADER_RE.match(clean)
    if voice_header:
        clean = clean[voice_header.end():].strip()
    if media:
        for path, voice in media:
            label = "👤 🎙" if voice else "👤"
            caption = label + (("\n" if voice else " ") + clean if clean else "")
            if _utf16_len(caption) > 1024:
                caption = label  # Send the complete caption as text below.
            try:
                if primary_chat is not None:
                    await _primary_send(delivery, "media", _tg_send_file_safe,
                        primary_chat, path, caption, thread_id,
                        is_photo=not voice, is_voice=voice, important=True,
                    )
                if mirror_name:
                    await _mirror_send_file(mirror_name, path, caption, not voice, is_voice=voice)
            except _TgDeliveryOverloaded:
                raise
            except Exception as error:
                logger.warning(f"TG owner media delivery failed: {error}")
                if voice:
                    clean = f"🎙 Голосовое\n{clean}".strip()
                continue
            if caption != label:
                clean = ""
        return f"👤\n{clean}" if clean else ""

    subtype = (log.get("origin_detail") or {}).get("subtype")
    if missing_voice:
        return f"👤 {clean}"
    if subtype == "dashboard_voice" or voice_header:
        return f"👤 🎙\n{clean}" if clean else ""
    return f"👤\n{clean}" if clean else ""


def _is_internal_chatter(log: dict, header: str | None) -> bool:
    """Агентская/платформенная переписка (отчёты воркеров, [auto-report], broker,
    [system]) — не речь оркестратора юзеру. Живой ответ юзеру (header None) и
    передачи Кеши остаются отдельными сообщениями; остальное сворачивается в ⚙️."""
    if header is None:
        return False
    return not header.startswith("🦜")


def _chatter_line(header: str) -> str:
    return _shorten(header, _ACTION_LINE_MAX)


def _is_platform_text_message(log: dict) -> bool:
    detail = log.get("origin_detail")
    return (
        log.get("origin") not in (None, "", "unknown", "user")
        and isinstance(detail, dict)
        and bool(detail.get("subtype"))
    )


TG_MSG_LIMIT = 4096
TG_MAX_INLINE_CHUNKS = int(os.getenv("TG_MAX_INLINE_CHUNKS", "8"))
TG_MD_TEASER_MAX_CHARS = 700


def _split_message(text: str, limit: int = TG_MSG_LIMIT) -> list[str]:
    if _utf16_len(text) <= limit:
        return [text]
    return [chunk for chunk, _ in split_utf16_entities(text, None, limit=limit)]


def _formatted_chunks(text: str, *, log_id: int | None = None) -> list[tuple[str, list | None]]:
    """Convert first, then enforce Telegram's UTF-16 limit while preserving entities."""
    converted, entities = _md_entities(text, log_id=log_id)
    return split_utf16_entities(converted, entities, limit=TG_MSG_LIMIT)


def _safe_md_filename(prefix: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", (prefix or "response").strip()).strip("._") or "response"
    if not clean.endswith(".md"):
        clean = f"{clean}.md"
    return clean[:96]


def _build_md_teaser(
    first_chunk: tuple[str, list | None],
    *,
    chunk_count: int,
    raw_markdown: str,
    filename: str,
    max_chars: int = TG_MD_TEASER_MAX_CHARS,
) -> tuple[str, list | None]:
    """Build a concise formatted teaser + summary note for long >8-chunk responses."""
    first_text, first_ents = first_chunk
    teaser_body, teaser_ents = truncate_utf16_entities(first_text, first_ents, max_chars)
    note = (
        f"\n\n…\n📄 Полный ответ ({chunk_count} ч., {len(raw_markdown)} симв.) "
        f"приложен файлом {filename}"
    )
    return f"{teaser_body}{note}", teaser_ents


async def _tg_send_md_document(
    chat_id: int,
    raw_markdown: str,
    *,
    filename: str,
    caption: str | None = None,
    thread_id: int | None = None,
    important: bool = True,
    retry_ambiguous: bool | None = None,
):
    from aiogram.types import BufferedInputFile

    payload = raw_markdown.encode("utf-8")

    async def _send():
        doc = BufferedInputFile(payload, filename=filename)
        return await bot.send_document(
            chat_id,
            doc,
            caption=caption,
            message_thread_id=thread_id,
        )

    return await _tg_call_safe(
        chat_id,
        _send,
        important=important,
        label="send_document",
        retry_ambiguous=retry_ambiguous,
        best_effort=not important,
        optional_kind="file" if not important else None,
    )


_TG_UNKNOWN = object()


@dataclass
class _StreamDelivery(reads.Delivery):
    """Remember confirmed and unknown primary parts across admission backpressure."""
    part_numbers: Counter = field(default_factory=Counter)
    outcomes: dict = field(default_factory=dict)


async def _primary_send(delivery, kind, send, *args, **kwargs):
    mandatory = isinstance(delivery, _StreamDelivery) and kwargs.get("important")
    if not mandatory and (not delivery or not delivery.dest):
        return await send(*args, **kwargs)
    await delivery.begin()
    if mandatory:
        part_key = (kind, delivery.part_numbers[kind])
        delivery.part_numbers[kind] += 1
        if part_key in delivery.outcomes:
            return delivery.outcomes[part_key]
        kwargs["retry_ambiguous"] = False
    splits = []
    if send is _tg_send_safe:
        # Capture actual split successes, including earlier attempts. SQLite
        # and callbacks must stay outside the dispatcher's transport timeout.
        kwargs["on_split"] = splits.append
    elif send is _tg_send_file_safe and kwargs.get("isolated_preview"):
        kwargs["preview_delivery"] = delivery
    try:
        sent = await send(*args, **kwargs)
    except asyncio.CancelledError:
        # Preserve already returned split IDs. The missing result belongs to
        # an interrupted attempt, distinct from an invalid transport receipt.
        delivery.cancel(splits)
        raise
    except _TgDeliveryOverloaded:
        # Admission failed before transport. The stream retains this row.
        if not mandatory:
            delivery.failed = True
            await delivery.part(None, kind, splits)
        raise
    except Exception as error:
        if not mandatory:
            delivery.failed = True
            await delivery.part(None, kind, splits)
            raise
        logger.warning("TG primary send failed for row %s: %s", delivery.log_id, err_text(error))
        sent = (_TG_UNKNOWN if isinstance(error, (TimeoutError, TelegramNetworkError, TelegramServerError))
                else None)
    if mandatory and (sent is _TG_UNKNOWN or sent is None):
        ambiguous = sent is _TG_UNKNOWN or bool(splits) or bool(kwargs.get("isolated_preview"))
        logger.warning("TG primary row %s %s", delivery.log_id,
                       "has uncertain delivery" if ambiguous else "was rejected")
        await delivery.rejected(ambiguous=ambiguous)
        if ambiguous:
            delivery.outcomes[part_key] = None
        for part in splits:
            await delivery.part(part, "split")
        return None
    if mandatory:
        delivery.outcomes[part_key] = sent
    await delivery.part(sent, kind, splits)
    return sent


async def _send_formatted_response(
    chat_id: int | None,
    raw_text: str,
    thread_id: int | None = None,
    *,
    orch_name: str | None = None,
    important: bool = True,
    raw_markdown: str | None = None,
    log_id: int | None = None,
    filename_prefix: str = "response",
    telemetry_key_prefix: tuple | None = None,
    delivery=None,
) -> dict:
    """Send formatted chunks inline when <= TG_MAX_INLINE_CHUNKS, else teaser + .md document."""
    if "```" in raw_text or "~~~" in raw_text:
        chunks = list(_formatted_chunks(raw_text, log_id=log_id))
    else:
        chunks = list(_formatted_chunks(raw_text))
    inline = len(chunks) <= TG_MAX_INLINE_CHUNKS
    if inline:
        messages = chunks
    else:
        md_body = raw_markdown if raw_markdown is not None else raw_text.removeprefix("💬\n")
        md_body = collapse_visuals(md_body, log_url=_visual_log_url(log_id))
        filename = _safe_md_filename(filename_prefix)
        caption = f"📄 Полный ответ ({len(chunks)} ч.)"
        messages = [_build_md_teaser(
            chunks[0], chunk_count=len(chunks), raw_markdown=md_body, filename=filename,
        )]

    for chunk_no, (converted, aio_ents) in enumerate(messages):
        if chat_id is not None:
            extra = (
                {"telemetry_key": (*telemetry_key_prefix, chunk_no)}
                if telemetry_key_prefix is not None
                else {}
            )
            await _primary_send(delivery, "text" if inline else "teaser", _tg_send_safe,
                chat_id, converted, thread_id, entities=aio_ents, important=important, **extra,
            )
        if orch_name:
            await _mirror_send(orch_name, converted, entities=aio_ents, important=important)
    if inline:
        return {"mode": "inline", "chunks": len(chunks)}

    target = _mirror_target(orch_name) if orch_name else None
    if target:
        _mirror_submit(orch_name, _MirrorItem(
            *target, md_body=md_body, filename=filename, caption=caption, important=important,
        ))
    if chat_id is not None:
        await _primary_send(delivery, "document", _tg_send_md_document,
            chat_id, md_body, filename=filename, caption=caption,
            thread_id=thread_id, important=important,
        )
    return {"mode": "document", "chunks": len(chunks), "filename": filename}


_TG_GROUP_INTERVAL = 1.05
_TG_PRIVATE_INTERVAL = 1.05
_TG_GROUP_WINDOW_SECONDS = 60.0
_TG_GROUP_WINDOW_MAX = 20
_TG_IMPORTANT_ATTEMPTS = 3
_TG_NETWORK_RETRY_DELAY = 1.0
_TG_RETRY_AFTER_MARGIN = 0.25
_TG_RELIABLE_QUEUE_MAX = 256
_TG_RELIABLE_ADMISSION_MAX = 64
_TG_RELIABLE_ADMISSION_TIMEOUT = 5.0
_TG_RELIABLE_CALL_TIMEOUT = 30.0
_TG_UPLOAD_FLOOR_BYTES_PER_SECOND = 2 * 1024 * 1024
_TG_TELEMETRY_MAX_KEYS = 128
_TG_TELEMETRY_MAX_AGE = 15.0
_TG_TELEMETRY_CALL_TIMEOUT = 2.0
_TG_OPTIONAL_QUEUE_MAX = 64
_TG_IMAGE_QUEUE_MAX = 16
_TG_IMAGE_CALL_TIMEOUT = 30.0
_TG_MIRROR_OUTBOX_MAX = 64
_TG_ENTITY_REJECTED = object()


@dataclass(frozen=True)
class _TgSendEntityRejected:
    text: str
    thread_id: int | None


class _TgDeliveryOverloaded(RuntimeError):
    pass


@dataclass
class _TgCallItem:
    call_factory: object
    important: bool
    label: str
    future: asyncio.Future
    enqueued_at: float
    key: object = None
    version: int = 1
    count: int = 1
    in_flight: bool = False
    optional_kind: str | None = None
    traffic_class: str | None = None
    call_timeout: float | None = None
    count_lost: bool = True
    retry_ambiguous: bool | None = None
    reservation: object = None
    sequence: int = 0
    ordered: bool = False


@dataclass
class _TgDeliveryState:
    loop: asyncio.AbstractEventLoop
    reliable: deque = field(default_factory=deque)
    telemetry: OrderedDict = field(default_factory=OrderedDict)
    optional: deque = field(default_factory=deque)
    images: deque = field(default_factory=deque)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    image_wake: asyncio.Event = field(default_factory=asyncio.Event)
    space: asyncio.Event = field(default_factory=asyncio.Event)
    rate_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    rate_history: deque = field(default_factory=deque)
    dispatcher: asyncio.Task | None = None
    image_dispatcher: asyncio.Task | None = None
    in_flight: _TgCallItem | None = None
    image_in_flight: _TgCallItem | None = None
    image_reservations: set = field(default_factory=set)
    ordered_admissions: set[int] = field(default_factory=set)
    admission_waiters: int = 0
    admission_tasks: set = field(default_factory=set)
    image_admission_tasks: set = field(default_factory=set)
    telemetry_coalesced: int = 0
    telemetry_dropped: int = 0
    optional_images: int = 0
    optional_dropped: int = 0
    reliable_overflow: int = 0
    reliable_retries: int = 0
    reliable_timeouts: int = 0
    reliable_total_timeouts: int = 0
    reliable_lost: int = 0
    telemetry_timeouts: int = 0
    telemetry_lost: int = 0
    optional_timeouts: int = 0
    optional_lost: int = 0
    image_dropped: int = 0
    image_timeouts: int = 0
    image_lost: int = 0
    reliable_last_latency: float = 0.0
    reliable_max_latency: float = 0.0
    telemetry_last_latency: float = 0.0
    telemetry_max_latency: float = 0.0
    optional_last_latency: float = 0.0
    optional_max_latency: float = 0.0
    image_last_latency: float = 0.0
    image_max_latency: float = 0.0
    stopped: bool = False


_tg_delivery_states: dict[int, _TgDeliveryState] = {}
_tg_dispatch_tasks: dict[int, asyncio.Task] = {}
_tg_queue_loops: dict[int, asyncio.AbstractEventLoop] = {}
_tg_result_tasks: set[asyncio.Task] = set()
_tg_result_wrappers: dict[asyncio.Future, asyncio.Task] = {}
_tg_flood_until: dict[int, float] = {}
_tg_last_send: dict[int, float] = {}
_tg_call_sequence = 0


def _settle_tg_item(item: _TgCallItem | None, result=None) -> None:
    if item is not None and not item.future.done():
        item.future.set_result(result)


async def _clear_tg_chat(
    chat_id: int,
    expected_state: _TgDeliveryState | None = None,
) -> None:
    state = _tg_delivery_states.get(chat_id)
    if expected_state is not None and state is not expected_state:
        return
    registered_task = _tg_dispatch_tasks.get(chat_id)
    if state is None or registered_task is state.dispatcher:
        _tg_dispatch_tasks.pop(chat_id, None)
    owned_tasks = []
    if state:
        state.stopped = True
        state.wake.set()
        state.image_wake.set()
        state.space.set()
        for item in state.reliable:
            _settle_tg_item(item)
        for item in state.telemetry.values():
            _settle_tg_item(item)
        for item in state.optional:
            _settle_tg_item(item)
        for item in state.images:
            _settle_tg_item(item)
        _settle_tg_item(state.in_flight)
        _settle_tg_item(state.image_in_flight)
        state.reliable.clear()
        state.telemetry.clear()
        state.optional.clear()
        state.images.clear()
        state.image_reservations.clear()
        state.ordered_admissions.clear()
        for task in (state.dispatcher, state.image_dispatcher, registered_task):
            if task is not None and task not in owned_tasks:
                owned_tasks.append(task)
        admission_tasks = [
            waiter for waiter in state.admission_tasks
            if waiter is not asyncio.current_task()
        ]
        if admission_tasks:
            await asyncio.gather(*admission_tasks, return_exceptions=True)
        image_admission_tasks = [
            task for task in state.image_admission_tasks
            if task is not asyncio.current_task()
        ]
        if image_admission_tasks:
            await asyncio.gather(*image_admission_tasks, return_exceptions=True)
    elif registered_task is not None:
        owned_tasks.append(registered_task)
    current = asyncio.current_task()
    for task in owned_tasks:
        if task is current or task.done():
            continue
        try:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        except RuntimeError:
            pass
    if _tg_delivery_states.get(chat_id) is state:
        _tg_delivery_states.pop(chat_id, None)
        _tg_queue_loops.pop(chat_id, None)
        _tg_flood_until.pop(chat_id, None)
        _tg_last_send.pop(chat_id, None)


async def _reset_tg_delivery_state() -> None:
    global _tg_call_sequence
    for chat_id in list(_tg_delivery_states):
        await _clear_tg_chat(chat_id)
    if _tg_result_tasks:
        await asyncio.gather(*list(_tg_result_tasks), return_exceptions=True)
    _tg_result_tasks.clear()
    _tg_result_wrappers.clear()
    _tg_tool_batches.clear()
    _tg_call_sequence = 0


def _tg_delivery_snapshot(chat_id: int) -> dict[str, int | float]:
    state = _tg_delivery_states.get(chat_id)
    if not state:
        return {
            "reliable_queued": 0,
            "reliable_admission_waiters": 0,
            "reliable_overflow": 0,
            "reliable_retries": 0,
            "reliable_timeouts": 0,
            "reliable_total_timeouts": 0,
            "reliable_lost": 0,
            "reliable_oldest_age": 0.0,
            "reliable_last_latency": 0.0,
            "reliable_max_latency": 0.0,
            "telemetry_pending": 0,
            "telemetry_coalesced": 0,
            "telemetry_dropped": 0,
            "telemetry_timeouts": 0,
            "telemetry_lost": 0,
            "telemetry_oldest_age": 0.0,
            "telemetry_last_latency": 0.0,
            "telemetry_max_latency": 0.0,
            "optional_queued": 0,
            "optional_images": 0,
            "optional_dropped": 0,
            "optional_timeouts": 0,
            "optional_lost": 0,
            "optional_oldest_age": 0.0,
            "optional_last_latency": 0.0,
            "optional_max_latency": 0.0,
            "image_reserved": 0,
            "image_queued": 0,
            "image_in_flight": 0,
            "image_dropped": 0,
            "image_timeouts": 0,
            "image_lost": 0,
            "image_oldest_age": 0.0,
            "image_last_latency": 0.0,
            "image_max_latency": 0.0,
        }
    now = state.loop.time()

    def oldest_age(items) -> float:
        enqueued = [item.enqueued_at for item in items]
        return max(0.0, now - min(enqueued)) if enqueued else 0.0

    return {
        "reliable_queued": len(state.reliable),
        "reliable_admission_waiters": state.admission_waiters,
        "reliable_overflow": state.reliable_overflow,
        "reliable_retries": state.reliable_retries,
        "reliable_timeouts": state.reliable_timeouts,
        "reliable_total_timeouts": state.reliable_total_timeouts,
        "reliable_lost": state.reliable_lost,
        "reliable_oldest_age": oldest_age(state.reliable),
        "reliable_last_latency": state.reliable_last_latency,
        "reliable_max_latency": state.reliable_max_latency,
        "telemetry_pending": len(state.telemetry),
        "telemetry_coalesced": state.telemetry_coalesced,
        "telemetry_dropped": state.telemetry_dropped,
        "telemetry_timeouts": state.telemetry_timeouts,
        "telemetry_lost": state.telemetry_lost,
        "telemetry_oldest_age": oldest_age(state.telemetry.values()),
        "telemetry_last_latency": state.telemetry_last_latency,
        "telemetry_max_latency": state.telemetry_max_latency,
        "optional_queued": len(state.optional),
        "optional_images": state.optional_images,
        "optional_dropped": state.optional_dropped,
        "optional_timeouts": state.optional_timeouts,
        "optional_lost": state.optional_lost,
        "optional_oldest_age": oldest_age(state.optional),
        "optional_last_latency": state.optional_last_latency,
        "optional_max_latency": state.optional_max_latency,
        "image_reserved": len(state.image_reservations),
        "image_queued": len(state.images),
        "image_in_flight": int(state.image_in_flight is not None),
        "image_dropped": state.image_dropped,
        "image_timeouts": state.image_timeouts,
        "image_lost": state.image_lost,
        "image_oldest_age": oldest_age(state.images),
        "image_last_latency": state.image_last_latency,
        "image_max_latency": state.image_max_latency,
    }


def _tg_delivery_snapshots() -> dict[str, list[dict[str, int | float]]]:
    return {
        "chats": [
            {"chat_id": chat_id, **_tg_delivery_snapshot(chat_id)}
            for chat_id in sorted(_tg_delivery_states)
        ],
    }


def _tg_interval(chat_id: int) -> float:
    return _TG_GROUP_INTERVAL if chat_id < 0 else _TG_PRIVATE_INTERVAL


async def _tg_delivery_state_for(chat_id: int) -> _TgDeliveryState:
    loop = asyncio.get_running_loop()
    while True:
        state = _tg_delivery_states.get(chat_id)
        if state is None:
            state = _TgDeliveryState(loop=loop)
            _tg_delivery_states[chat_id] = state
            _tg_queue_loops[chat_id] = loop
            return state
        if state.loop is loop and not state.stopped:
            _tg_queue_loops[chat_id] = loop
            return state
        await _clear_tg_chat(chat_id, state)


def _track_tg_result(coro) -> asyncio.Task:
    task = spawn_supervised(coro, "отправка результата в TG")
    _tg_result_tasks.add(task)
    task.add_done_callback(_tg_result_tasks.discard)
    return task


def _tg_rate_wait(
    chat_id: int,
    state: _TgDeliveryState,
    now: float,
) -> float:
    if chat_id < 0:
        while (
            state.rate_history
            and now - state.rate_history[0] >= _TG_GROUP_WINDOW_SECONDS
        ):
            state.rate_history.popleft()
    waits = [
        0,
        _tg_flood_until.get(chat_id, 0) - now,
        _tg_interval(chat_id) - (now - _tg_last_send.get(chat_id, 0)),
    ]
    if chat_id < 0 and len(state.rate_history) >= _TG_GROUP_WINDOW_MAX:
        waits.append(
            state.rate_history[0] + _TG_GROUP_WINDOW_SECONDS - now,
        )
    wait = max(waits)
    return wait if wait > 1e-9 else 0


async def _tg_reserve_rate_slot(
    chat_id: int,
    state: _TgDeliveryState,
    *,
    wait_for_slot: bool = True,
) -> bool | None:
    async with state.rate_lock:
        while not state.stopped:
            wait = _tg_rate_wait(chat_id, state, state.loop.time())
            if not wait:
                reserved_at = state.loop.time()
                _tg_last_send[chat_id] = reserved_at
                if chat_id < 0:
                    state.rate_history.append(reserved_at)
                return True
            if not wait_for_slot:
                return None
            try:
                await asyncio.sleep(wait)
            finally:
                # Another sender (e.g. topic status) owns this slot even if
                # the dispatcher timer fires first. Recheck on cancellation too.
                if state.telemetry:
                    state.wake.set()
        return False


def _tg_record_latency(
    state: _TgDeliveryState,
    traffic_class: str,
    item: _TgCallItem,
) -> None:
    latency = max(0.0, state.loop.time() - item.enqueued_at)
    setattr(state, f"{traffic_class}_last_latency", latency)
    maximum = getattr(state, f"{traffic_class}_max_latency")
    setattr(state, f"{traffic_class}_max_latency", max(maximum, latency))


async def _tg_run_attempts(
    chat_id: int,
    state: _TgDeliveryState,
    call,
    important: bool,
    label: str,
    traffic_class: str,
    *,
    call_timeout: float | None = None,
    count_lost: bool = True,
    retry_ambiguous: bool | None = None,
    drop_count: int = 1,
):
    loop = state.loop
    attempts = _TG_IMPORTANT_ATTEMPTS if important else 1
    # Only the reliable stream opts into explicit unknown results. Marker
    # sends use their own image lane and retain their existing None contract.
    unknown = _TG_UNKNOWN if important and retry_ambiguous is False and traffic_class == "reliable" else None
    retry_ambiguous = important if retry_ambiguous is None else retry_ambiguous
    for attempt in range(1, attempts + 1):
        reserved = await _tg_reserve_rate_slot(
            chat_id,
            state,
            wait_for_slot=important,
        )
        if reserved is None:
            counter = f"{traffic_class}_dropped"
            if not hasattr(state, counter):
                counter = "optional_dropped"
            setattr(state, counter, getattr(state, counter) + drop_count)
            logger.warning(f"TG {label} dropped: rate slot unavailable")
            return None
        if not reserved:
            return None
        try:
            timeout = call_timeout or (
                _TG_RELIABLE_CALL_TIMEOUT
                if important else _TG_TELEMETRY_CALL_TIMEOUT
            )
            async with asyncio.timeout(timeout):
                return await call()
        except TimeoutError:
            setattr(
                state,
                f"{traffic_class}_timeouts",
                getattr(state, f"{traffic_class}_timeouts") + 1,
            )
            if important and retry_ambiguous and attempt < attempts:
                state.reliable_retries += 1
                logger.warning(
                    f"TG {label} attempt timeout, retry {attempt + 1}/{attempts}"
                )
                if _TG_NETWORK_RETRY_DELAY:
                    await asyncio.sleep(_TG_NETWORK_RETRY_DELAY * attempt)
                continue
            if important:
                if count_lost:
                    setattr(
                        state,
                        f"{traffic_class}_lost",
                        getattr(state, f"{traffic_class}_lost") + 1,
                    )
                logger.warning(f"TG {label} LOST after {attempt} timed out attempts")
            else:
                if count_lost:
                    setattr(
                        state,
                        f"{traffic_class}_lost",
                        getattr(state, f"{traffic_class}_lost") + 1,
                    )
                logger.warning(f"TG {label} {traffic_class} timeout")
            return unknown
        except TelegramRetryAfter as e:
            # max(): concurrent 429s must never shorten an already longer barrier —
            # a smaller retry_after arriving second would let us knock early and re-ban
            _tg_flood_until[chat_id] = max(
                _tg_flood_until.get(chat_id, 0),
                loop.time() + e.retry_after + _TG_RETRY_AFTER_MARGIN,
            )
            logger.warning(f"TG {label} flood: retry in {e.retry_after}s")
            if not important:
                if count_lost:
                    setattr(
                        state,
                        f"{traffic_class}_lost",
                        getattr(state, f"{traffic_class}_lost") + 1,
                    )
                return None
            if attempt == attempts:
                break
            state.reliable_retries += 1
        except (TelegramNetworkError, TelegramServerError) as e:
            if important and retry_ambiguous and attempt < attempts:
                state.reliable_retries += 1
                logger.warning(
                    f"TG {label} ambiguous delivery, retry {attempt + 1}/{attempts}: "
                    f"{type(e).__name__}: {e}"
                )
                await asyncio.sleep(_TG_NETWORK_RETRY_DELAY * attempt)
                continue
            if important:
                if count_lost:
                    setattr(
                        state,
                        f"{traffic_class}_lost",
                        getattr(state, f"{traffic_class}_lost") + 1,
                    )
                logger.warning(
                    f"TG {label} LOST after {attempt} attempts: "
                    f"{type(e).__name__}: {e}"
                )
            else:
                if count_lost:
                    setattr(
                        state,
                        f"{traffic_class}_lost",
                        getattr(state, f"{traffic_class}_lost") + 1,
                    )
                logger.warning(f"TG {label} failed: {type(e).__name__}: {e}")
            return unknown
        except Exception as e:
            if important:
                if count_lost:
                    setattr(
                        state,
                        f"{traffic_class}_lost",
                        getattr(state, f"{traffic_class}_lost") + 1,
                    )
                logger.warning(f"TG {label} LOST: {type(e).__name__}: {e}")
            else:
                if count_lost:
                    setattr(
                        state,
                        f"{traffic_class}_lost",
                        getattr(state, f"{traffic_class}_lost") + 1,
                    )
                logger.warning(f"TG {label} failed: {type(e).__name__}: {e}")
            return None

    if important:
        if count_lost:
            setattr(
                state,
                f"{traffic_class}_lost",
                getattr(state, f"{traffic_class}_lost") + 1,
            )
        logger.warning(f"TG {label} LOST after {attempts} flood attempts")
    return None


async def _tg_run_call(
    chat_id: int,
    state: _TgDeliveryState,
    call,
    important: bool,
    label: str,
    traffic_class: str,
    *,
    call_timeout: float | None = None,
    count_lost: bool = True,
    retry_ambiguous: bool | None = None,
    drop_count: int = 1,
):
    if not important:
        return await _tg_run_attempts(
            chat_id,
            state,
            call,
            False,
            label,
            traffic_class,
            call_timeout=call_timeout,
            count_lost=count_lost,
            retry_ambiguous=retry_ambiguous,
            drop_count=drop_count,
        )
    return await _tg_run_attempts(
        chat_id,
        state,
        call,
        True,
        label,
        traffic_class,
        call_timeout=call_timeout,
        count_lost=count_lost,
        retry_ambiguous=retry_ambiguous,
        drop_count=drop_count,
    )


def _tg_ordered_sequences(state: _TgDeliveryState) -> list[int]:
    sequences = [
        item.sequence
        for item in state.reliable
        if item.ordered and not item.future.cancelled()
    ]
    if state.in_flight is not None and state.in_flight.ordered:
        sequences.append(state.in_flight.sequence)
    sequences.extend(state.ordered_admissions)
    return sequences


def _tg_first_ordered_sequence(state: _TgDeliveryState) -> int | None:
    sequences = _tg_ordered_sequences(state)
    return min(sequences) if sequences else None


def _is_background_subagent(content: str) -> bool:
    """True for background Bash tasks riding the `subagent_end` event.

    One event type, two entities: real delegated subagents (local_agent/codex)
    and background Bash. Prefer the explicit type; older rows leave it empty,
    so fall back to the id shape (`b…` = bash, `a…` = agent).
    """
    if "type=local_bash" in content:
        return True
    if "type=local_agent" in content or "type=codex" in content:
        return False
    for part in content.split("|"):
        part = part.strip()
        if part.startswith("id="):
            return part[3:].startswith("b")
    return False


_tg_tool_batches: dict = {}


def _tg_tool_batch(thread_id, orch_name) -> list:
    """Накопитель тел тул-сообщений для одного (топик, агент).

    Живёт между вызовами, потому что схлопывание в очереди происходит уже
    ПОСЛЕ возврата из _tg_send_safe: пока предыдущее сообщение не ушло,
    следующие дописываются в тот же bucket и уезжают вместе с ним.
    """
    return _tg_tool_batches.setdefault(("tool", thread_id, orch_name), [])


def _tg_oldest_telemetry(state: _TgDeliveryState, now: float):
    barrier = _tg_first_ordered_sequence(state)
    eligible = [
        item for item in state.telemetry.values()
        if not item.in_flight
        and (barrier is None or item.sequence < barrier)
    ]
    return min(eligible, key=lambda item: item.enqueued_at) if eligible else None


def _tg_drop_stale_cosmetics(
    state: _TgDeliveryState, now: float, telemetry_wait: float = 0,
) -> None:
    if _TG_TELEMETRY_MAX_AGE <= 0:
        return
    expired_telemetry = [
        (key, item)
        for key, item in state.telemetry.items()
        if not item.in_flight
        and now + telemetry_wait - item.enqueued_at >= _TG_TELEMETRY_MAX_AGE
    ]
    for key, item in expired_telemetry:
        if state.telemetry.get(key) is item:
            state.telemetry.pop(key)
            state.telemetry_dropped += item.count
            _settle_tg_item(item)
    fresh_optional = deque()
    while state.optional:
        item = state.optional.popleft()
        if now - item.enqueued_at < _TG_TELEMETRY_MAX_AGE:
            fresh_optional.append(item)
            continue
        if item.optional_kind == "image":
            state.optional_images -= 1
        state.optional_dropped += 1
        _settle_tg_item(item)
    state.optional = fresh_optional


def _tg_next_telemetry_wait(state: _TgDeliveryState, now: float) -> float | None:
    if _TG_TELEMETRY_MAX_AGE <= 0:
        return None
    barrier = _tg_first_ordered_sequence(state)
    waits = [
        max(0, _TG_TELEMETRY_MAX_AGE - (now - item.enqueued_at))
        for item in state.telemetry.values()
        if not item.in_flight
        and barrier is not None
        and item.sequence >= barrier
    ]
    return min(waits) if waits else None


def _tg_pick_next(state: _TgDeliveryState, *, telemetry_wait: float = 0):
    now = state.loop.time()
    _tg_drop_stale_cosmetics(state, now, telemetry_wait)
    if state.reliable:
        head = state.reliable[0]
        telemetry = None
        if head.ordered and head.sequence == _tg_first_ordered_sequence(state):
            telemetry = min(
                (item for item in state.telemetry.values()
                 if not item.in_flight and item.sequence < head.sequence),
                key=lambda item: item.sequence, default=None,
            )
        if telemetry is None:
            item = state.reliable.popleft()
            state.space.set()
            return ("reliable", item)
    else:
        telemetry = _tg_oldest_telemetry(state, now)
    if telemetry and not telemetry_wait and not state.rate_lock.locked():
        telemetry.in_flight = True
        return (
            "telemetry",
            telemetry,
            telemetry.version,
            telemetry.count,
            telemetry.call_factory,
            telemetry.future,
        )
    if state.optional and not state.reliable:
        item = state.optional.popleft()
        if item.optional_kind == "image":
            state.optional_images -= 1
        return ("optional", item)
    return None


async def _tg_dispatch_chat(chat_id: int, state: _TgDeliveryState) -> None:
    try:
        while not state.stopped:
            # Keep telemetry coalescible until the slot opens. A reliable
            # admission wakes us to reselect, including at ordered barriers.
            wait = 0
            if state.telemetry and _TG_TELEMETRY_MAX_AGE > 0:
                wait = _tg_rate_wait(chat_id, state, state.loop.time())
            selected = _tg_pick_next(state, telemetry_wait=wait)
            if selected is None:
                state.wake.clear()
                timeout = wait if wait and state.telemetry else _tg_next_telemetry_wait(
                    state, state.loop.time(),
                )
                try:
                    if timeout is None:
                        await state.wake.wait()
                    else:
                        await asyncio.wait_for(state.wake.wait(), timeout=timeout)
                except TimeoutError:
                    pass
                continue
            kind, item, *snapshot = selected
            if item.future.cancelled():
                if kind == "telemetry" and state.telemetry.get(item.key) is item:
                    state.telemetry.pop(item.key, None)
                continue
            state.in_flight = item
            try:
                if kind == "reliable":
                    traffic_class = item.traffic_class or kind
                    result = await _tg_run_call(
                        chat_id,
                        state,
                        lambda: item.call_factory(1),
                        item.important,
                        item.label,
                        traffic_class,
                        call_timeout=item.call_timeout,
                        count_lost=item.count_lost,
                        retry_ambiguous=item.retry_ambiguous,
                    )
                    _tg_record_latency(state, traffic_class, item)
                    _settle_tg_item(item, result)
                elif kind == "telemetry":
                    version, count, call_factory, future = snapshot
                    result = await _tg_run_call(
                        chat_id,
                        state,
                        lambda: call_factory(count),
                        False,
                        item.label,
                        kind,
                        drop_count=count,
                    )
                    _tg_record_latency(state, kind, item)
                    if not future.done():
                        future.set_result(result)
                    current = state.telemetry.get(item.key)
                    if current is item and current.version == version:
                        state.telemetry.pop(item.key, None)
                    elif current is item:
                        current.in_flight = False
                    state.wake.set()
                else:
                    result = await _tg_run_call(
                        chat_id,
                        state,
                        lambda: item.call_factory(1),
                        False,
                        item.label,
                        kind,
                    )
                    _tg_record_latency(state, kind, item)
                    _settle_tg_item(item, result)
            except asyncio.CancelledError:
                _settle_tg_item(item)
                raise
            except Exception as e:
                logger.exception(f"TG {item.label} dispatcher failed: {e}")
                _settle_tg_item(item)
            finally:
                state.in_flight = None
    finally:
        current = asyncio.current_task()
        if _tg_dispatch_tasks.get(chat_id) is current:
            _tg_dispatch_tasks.pop(chat_id, None)
        if state.dispatcher is current:
            state.dispatcher = None


async def _tg_dispatch_images(chat_id: int, state: _TgDeliveryState) -> None:
    try:
        while not state.stopped:
            if not state.images:
                state.image_wake.clear()
                await state.image_wake.wait()
                continue
            item = state.images.popleft()
            if item.future.cancelled():
                state.image_reservations.discard(item.reservation)
                continue
            state.image_in_flight = item
            try:
                result = await _tg_run_call(
                    chat_id,
                    state,
                    lambda: item.call_factory(1),
                    item.important,
                    item.label,
                    "image",
                    call_timeout=item.call_timeout,
                    count_lost=item.count_lost,
                    retry_ambiguous=item.retry_ambiguous,
                )
                _tg_record_latency(state, "image", item)
                _settle_tg_item(item, result)
            except asyncio.CancelledError:
                _settle_tg_item(item)
                raise
            except Exception as e:
                logger.exception(f"TG {item.label} image dispatcher failed: {e}")
                _settle_tg_item(item)
            finally:
                state.image_reservations.discard(item.reservation)
                if state.image_in_flight is item:
                    state.image_in_flight = None
    finally:
        current = asyncio.current_task()
        if state.image_dispatcher is current:
            state.image_dispatcher = None


def _tg_start_dispatcher(chat_id: int, state: _TgDeliveryState) -> None:
    if state.dispatcher is None or state.dispatcher.done():
        state.dispatcher = asyncio.create_task(_tg_dispatch_chat(chat_id, state))
        _tg_dispatch_tasks[chat_id] = state.dispatcher


def _tg_start_image_dispatcher(
    chat_id: int,
    state: _TgDeliveryState,
) -> None:
    if state.image_dispatcher is None or state.image_dispatcher.done():
        state.image_dispatcher = asyncio.create_task(
            _tg_dispatch_images(chat_id, state),
        )


async def _tg_call_safe(
    chat_id: int,
    call,
    *,
    important: bool = False,
    label: str = "call",
    telemetry_key=None,
    call_factory=None,
    best_effort: bool = False,
    optional_kind: str | None = None,
    ordered: bool = False,
    traffic_class: str | None = None,
    call_timeout: float | None = None,
    count_lost: bool = True,
    retry_ambiguous: bool | None = None,
    wait_result: bool = True,
):
    """Submit a bounded ordered, optional, or coalesced call for one chat."""
    global _tg_call_sequence
    loop = asyncio.get_running_loop()
    state = await _tg_delivery_state_for(chat_id)
    if state.stopped:
        return None
    future = loop.create_future()
    _tg_call_sequence += 1
    sequence = _tg_call_sequence
    factory = call_factory or (lambda _count: call())

    if best_effort:
        image_full = (
            optional_kind == "image"
            and state.optional_images >= _TG_IMAGE_QUEUE_MAX
        )
        if len(state.optional) >= _TG_OPTIONAL_QUEUE_MAX or image_full:
            state.optional_dropped += 1
            logger.warning(f"TG {label} dropped: optional lane full")
            return None
        state.optional.append(_TgCallItem(
            call_factory=factory,
            important=False,
            label=label,
            future=future,
            enqueued_at=loop.time(),
            optional_kind=optional_kind,
        ))
        if optional_kind == "image":
            state.optional_images += 1
        state.wake.set()
        _tg_start_dispatcher(chat_id, state)
        return future

    if important or ordered:
        if ordered:
            state.ordered_admissions.add(sequence)
        try:
            if len(state.reliable) >= _TG_RELIABLE_QUEUE_MAX:
                if state.admission_waiters >= _TG_RELIABLE_ADMISSION_MAX:
                    state.reliable_overflow += 1
                    logger.error(f"TG {label} LOST: reliable admission full")
                    raise _TgDeliveryOverloaded(
                        f"TG {label} reliable admission full",
                    )
                state.admission_waiters += 1
                waiter = asyncio.current_task()
                if waiter:
                    state.admission_tasks.add(waiter)
                try:
                    async with asyncio.timeout(_TG_RELIABLE_ADMISSION_TIMEOUT):
                        while (
                            not state.stopped
                            and len(state.reliable) >= _TG_RELIABLE_QUEUE_MAX
                        ):
                            state.space.clear()
                            await state.space.wait()
                except TimeoutError:
                    state.reliable_overflow += 1
                    logger.error(f"TG {label} LOST: reliable admission timeout")
                    raise _TgDeliveryOverloaded(
                        f"TG {label} reliable admission timeout",
                    )
                finally:
                    state.admission_waiters -= 1
                    if waiter:
                        state.admission_tasks.discard(waiter)
            if state.stopped:
                future.set_result(None)
                return await future if wait_result else future
            state.reliable.append(_TgCallItem(
                call_factory=factory,
                important=important,
                label=label,
                future=future,
                enqueued_at=loop.time(),
                traffic_class=traffic_class,
                call_timeout=call_timeout,
                count_lost=count_lost,
                retry_ambiguous=retry_ambiguous,
                sequence=sequence,
                ordered=ordered,
            ))
            if ordered:
                state.ordered_admissions.discard(sequence)
            state.wake.set()
            _tg_start_dispatcher(chat_id, state)
            return await future if wait_result else future
        finally:
            if ordered:
                state.ordered_admissions.discard(sequence)
                state.wake.set()

    key = telemetry_key
    if key is None:
        key = ("unique", _tg_call_sequence)
    current = state.telemetry.get(key)
    if (
        current is not None
        and not current.in_flight
        and any(
            current.sequence < barrier < sequence
            for barrier in _tg_ordered_sequences(state)
        )
    ):
        state.telemetry.pop(key)
        current.key = ("before_ordered", key, current.sequence)
        state.telemetry[current.key] = current
        current = None
    if current is not None:
        if current.in_flight:
            current = _TgCallItem(
                call_factory=factory,
                important=False,
                label=label,
                future=future,
                enqueued_at=loop.time(),
                key=key,
                version=current.version + 1,
                sequence=sequence,
            )
            state.telemetry[key] = current
        else:
            current.call_factory = factory
            current.label = label
            current.version += 1
            current.count += 1
            future = current.future
        state.telemetry_coalesced += 1
    else:
        if len(state.telemetry) >= _TG_TELEMETRY_MAX_KEYS:
            state.telemetry_dropped += 1
            logger.warning(f"TG {label} dropped: telemetry map full")
            future.set_result(None)
            return future
        current = _TgCallItem(
            call_factory=factory,
            important=False,
            label=label,
            future=future,
            enqueued_at=loop.time(),
            key=key,
            sequence=sequence,
        )
        state.telemetry[key] = current
    state.wake.set()
    _tg_start_dispatcher(chat_id, state)
    return future


async def _tg_send_safe(chat_id: int, text: str, thread_id: int = None,
                         entities=None, important: bool = False,
                         telemetry_key=None, best_effort: bool = False,
                         batch_bucket=None, disable_link_preview: bool = False,
                         on_split=None, *, wait_result: bool = True, retry_ambiguous=None):
    # Тулы копятся в bucket и уезжают ОДНИМ сообщением: TG даёт 20 сообщений
    # на 60 с в группу, поэтому «каждый тул = своё сообщение» физически
    # недостижимо — без батча пачка вызовов теряется на rate-лимите, а при
    # схлопывании по ключу выживал только последний текст.
    if batch_bucket is not None and text:
        batch_bucket.append(text)

    # A flood rejection may retry the same call after a successful split.
    confirmed_chunks = 0

    async def _send(coalesced_count: int = 1):
        nonlocal confirmed_chunks
        payload = text
        taken_batch = []
        if batch_bucket is not None:
            # Склейка не должна перерасти лимит TG: сообщение целиком уйдёт
            # в отказ, и потеряется ВСЯ пачка вместо одного тула. Что не влезло —
            # остаётся в bucket и уедет следующим сообщением.
            size = 0
            while batch_bucket:
                nxt = batch_bucket[0]
                nxt_size = _utf16_len(nxt) + 2
                if taken_batch and size + nxt_size > TG_MSG_LIMIT:
                    break
                taken_batch.append(batch_bucket.pop(0))
                size += nxt_size
            if batch_bucket:
                # Хвост не влез — ставим ещё один заход, иначе он застрянет
                # в bucket навсегда: очередь этот вызов уже отработала.
                _track_tg_result(_tg_send_safe(
                    chat_id, "", thread_id,
                    telemetry_key=telemetry_key,
                    batch_bucket=batch_bucket,
                ))
            if taken_batch:
                payload = "\n\n".join(taken_batch)
        elif not important and coalesced_count > 1:
            payload = f"{text}\n\n⏱ {coalesced_count} events coalesced"
        # offsets entities посчитаны под ОДИН body — в склейке они указывают не туда
        send_entities = None if payload is not text else entities
        # Одно тело тула само по себе может быть длиннее лимита — режем,
        # иначе TG отобьёт сообщение целиком
        chunks = _split_message(payload) if _utf16_len(payload) > TG_MSG_LIMIT else [payload]
        if len(chunks) > 1:
            send_entities = None
        try:
            sent = None
            for chunk in chunks[confirmed_chunks:]:
                sent = await bot.send_message(
                    chat_id, chunk, message_thread_id=thread_id,
                    parse_mode=None, entities=send_entities,
                    link_preview_options=(LinkPreviewOptions(is_disabled=True)
                                          if disable_link_preview else None),
                )
                if on_split and len(chunks) > 1:
                    on_split(sent)
                    if retry_ambiguous is False and getattr(sent, "message_id", None):
                        confirmed_chunks += 1
            return sent
        except TelegramBadRequest:
            if not send_entities:
                raise
            return _TgSendEntityRejected(payload, thread_id)
        except Exception:
            # Пачка уже вынута из bucket — вернём её назад, иначе тела
            # исчезнут молча вместе с упавшей отправкой
            if taken_batch and batch_bucket is not None:
                batch_bucket[:0] = taken_batch
            raise

    result = await _tg_call_safe(
        chat_id,
        _send,
        important=important,
        label="send_message",
        retry_ambiguous=retry_ambiguous,
        telemetry_key=(
            telemetry_key
            if telemetry_key is not None
            else (("send_message", thread_id) if not important else None)
        ),
        call_factory=_send,
        best_effort=best_effort,
        optional_kind="mirror" if best_effort else None,
        wait_result=wait_result,
    )
    if isinstance(result, asyncio.Future):
        if (
            result.done()
            and not isinstance(result.result(), _TgSendEntityRejected)
        ):
            return result.result()
        wrapper = _tg_result_wrappers.get(result)
        if wrapper is not None:
            return wrapper

        async def _finish_send():
            queued_result = await result
            if not isinstance(queued_result, _TgSendEntityRejected):
                return queued_result
            logger.warning("TG formatted send rejected; trying without entities")

            async def _send_plain_queued():
                return await bot.send_message(
                    chat_id,
                    queued_result.text,
                    message_thread_id=queued_result.thread_id,
                    parse_mode=None, entities=None,
                    link_preview_options=(LinkPreviewOptions(is_disabled=True)
                                          if disable_link_preview else None),
                )

            plain = await _tg_call_safe(
                chat_id,
                _send_plain_queued,
                label="send_message_plain",
                important=important,
                best_effort=best_effort,
                optional_kind="mirror" if best_effort else None,
                telemetry_key=(
                    ("plain", telemetry_key)
                    if telemetry_key is not None else None
                ),
            )
            return await plain if isinstance(plain, asyncio.Future) else plain

        wrapper = _track_tg_result(_finish_send())
        _tg_result_wrappers[result] = wrapper
        wrapper.add_done_callback(lambda _task: _tg_result_wrappers.pop(result, None))
        return wrapper
    if not isinstance(result, _TgSendEntityRejected):
        return result

    logger.warning("TG formatted send rejected; trying without entities")

    async def _send_plain():
        return await bot.send_message(
            chat_id,
            result.text,
            message_thread_id=result.thread_id,
            parse_mode=None, entities=None,
            link_preview_options=(LinkPreviewOptions(is_disabled=True)
                                  if disable_link_preview else None),
        )

    return await _tg_call_safe(
        chat_id,
        _send_plain,
        important=important,
        label="send_message_plain",
        retry_ambiguous=retry_ambiguous,
        best_effort=best_effort,
        optional_kind="mirror" if best_effort else None,
    )


async def _tg_edit_message_safe(chat_id: int, message, text: str, entities=None,
                                telemetry_key=None, *, important: bool = False):
    """telemetry_key схлопывает пачку правок ОДНОГО сообщения в одну отправку.

    Ключ обязан отличаться от ключа исходной отправки: очередь при совпадении ключа
    подменяет `call_factory` уже стоящего элемента, и правка стала бы ждать `Future`
    подменённого вызова.
    """
    async def _message_id():
        resolved = await message if isinstance(message, asyncio.Future) else message
        if resolved is None:
            return None
        return resolved if isinstance(resolved, int) else resolved.message_id

    async def _edit():
        message_id = await _message_id()
        if message_id is None:
            return None
        try:
            return await bot.edit_message_text(
                text, chat_id=chat_id, message_id=message_id,
                entities=entities,
            )
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return True
            if not entities:
                raise
            return _TG_ENTITY_REJECTED

    result = await _tg_call_safe(chat_id, _edit, label="edit_message", important=important,
                                 telemetry_key=telemetry_key)
    if isinstance(result, asyncio.Future):
        async def _finish_edit():
            queued_result = await result
            if queued_result is not _TG_ENTITY_REJECTED:
                return queued_result

            async def _edit_plain_queued():
                message_id = await _message_id()
                if message_id is None:
                    return None
                try:
                    return await bot.edit_message_text(
                        text, chat_id=chat_id, message_id=message_id,
                    )
                except TelegramBadRequest as e:
                    if "message is not modified" in str(e).lower():
                        return True
                    raise

            plain = await _tg_call_safe(
                chat_id, _edit_plain_queued, label="edit_message_plain",
            )
            return await plain

        return _track_tg_result(_finish_edit())
    if result is not _TG_ENTITY_REJECTED:
        return result

    async def _edit_plain():
        message_id = await _message_id()
        if message_id is None:
            return None
        try:
            return await bot.edit_message_text(
                text, chat_id=chat_id, message_id=message_id,
            )
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return True
            raise

    return await _tg_call_safe(chat_id, _edit_plain, label="edit_message_plain", important=important)


async def _tg_send_isolated_photo(
    chat_id: int,
    path: str,
    caption: str | None,
    thread_id: int | None,
    placeholder_text: str | None,
    *,
    important: bool,
    preview_delivery=None,
):
    import shutil
    import tempfile
    import uuid
    from aiogram.types import FSInputFile, InputMediaPhoto

    state = await _tg_delivery_state_for(chat_id)
    if state.stopped:
        return None
    if (
        not important
        and len(state.image_reservations) >= _TG_IMAGE_QUEUE_MAX
    ):
        state.image_dropped += 1
        logger.warning("TG send_photo dropped: image lane full")
        return None

    reservation = object()
    state.image_reservations.add(reservation)
    suffix = Path(path).suffix or ".png"
    owned_path = Path(tempfile.gettempdir()) / (
        f"tg-image-{uuid.uuid4().hex}{suffix}"
    )

    def _cleanup(_future=None):
        try:
            owned_path.unlink()
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning(f"TG image snapshot cleanup failed ({owned_path}): {e}")

    try:
        shutil.copyfile(path, owned_path)
    except Exception as e:
        state.image_reservations.discard(reservation)
        state.image_lost += 1
        _cleanup()
        logger.warning(f"TG send_photo snapshot failed: {e}")
        return None

    async def _send_marker():
        return await bot.send_message(
            chat_id,
            placeholder_text or caption or "🖼 Image",
            message_thread_id=thread_id,
            parse_mode=None,
        )

    completion = state.loop.create_future()
    completion.add_done_callback(_cleanup)
    try:
        marker_result = await _tg_call_safe(
            chat_id,
            _send_marker,
            important=important,
            label="send_photo_marker",
            ordered=True,
            traffic_class="image",
            call_timeout=_TG_TELEMETRY_CALL_TIMEOUT,
            count_lost=False,
            retry_ambiguous=False,
            wait_result=not important,
        )
    except _TgDeliveryOverloaded as e:
        state.image_reservations.discard(reservation)
        state.image_lost += 1
        if not completion.done():
            completion.set_result(None)
        _cleanup()
        logger.error(
            f"TG send_photo marker rejected: {type(e).__name__}: {e}"
        )
        if important:
            raise
        return None
    except asyncio.CancelledError:
        state.image_reservations.discard(reservation)
        if not completion.done():
            completion.set_result(None)
        _cleanup()
        raise
    except Exception as e:
        state.image_reservations.discard(reservation)
        state.image_lost += 1
        if not completion.done():
            completion.set_result(None)
        _cleanup()
        logger.exception(
            f"TG send_photo marker failed: {type(e).__name__}: {e}"
        )
        return None

    if preview_delivery:
        # The marker is already a real message even if the media edit fails.
        # The edit completion is independently required by _primary_send.
        await preview_delivery.part(marker_result, "preview")

    def _queue_edit(marker) -> bool:
        message_id = getattr(marker, "message_id", None)
        active_state = (
            not state.stopped
            and _tg_delivery_states.get(chat_id) is state
        )
        if message_id is None or not active_state:
            if active_state:
                state.image_lost += 1
                logger.warning("TG send_photo marker result unavailable")
            return False

        async def _edit(_count=1):
            media = InputMediaPhoto(
                media=FSInputFile(
                    owned_path,
                    filename=Path(path).name,
                ),
                caption=caption,
                parse_mode=None,
            )
            try:
                return await bot.edit_message_media(
                    chat_id=chat_id,
                    message_id=message_id,
                    media=media,
                    request_timeout=_TG_IMAGE_CALL_TIMEOUT,
                )
            except TelegramBadRequest as e:
                if "message is not modified" in str(e).lower():
                    return True
                raise

        state.images.append(_TgCallItem(
            call_factory=_edit,
            important=important,
            label="edit_message_media",
            future=completion,
            enqueued_at=state.loop.time(),
            traffic_class="image",
            call_timeout=_TG_IMAGE_CALL_TIMEOUT,
            retry_ambiguous=important,
            reservation=reservation,
        ))
        state.image_wake.set()
        _tg_start_image_dispatcher(chat_id, state)
        return True

    if not important:
        if not _queue_edit(marker_result):
            state.image_reservations.discard(reservation)
            if not completion.done():
                completion.set_result(None)
            _cleanup()
            return None
        return asyncio.shield(completion)

    if not isinstance(marker_result, asyncio.Future):
        state.image_reservations.discard(reservation)
        if not completion.done():
            completion.set_result(None)
        _cleanup()
        return None

    async def _finish_marker():
        queued = False
        try:
            queued = _queue_edit(await marker_result)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if not state.stopped and _tg_delivery_states.get(chat_id) is state:
                state.image_lost += 1
            logger.exception(
                f"TG send_photo marker continuation failed: "
                f"{type(e).__name__}: {e}"
            )
        finally:
            if not queued:
                state.image_reservations.discard(reservation)
                if not completion.done():
                    completion.set_result(None)
                _cleanup()

    continuation = spawn_supervised(_finish_marker(), "завершение приёма медиа")
    state.image_admission_tasks.add(continuation)
    continuation.add_done_callback(state.image_admission_tasks.discard)
    return asyncio.shield(completion)


def _fits_photo_limits(path: str) -> bool:
    return photo_geometry_valid(path) and Path(path).stat().st_size <= MAX_PHOTO_BYTES


async def _tg_send_file_safe(
    chat_id: int, path: str, caption: str | None, thread_id: int | None,
    *, is_photo: bool, important: bool, placeholder_text: str | None = None,
    isolated_preview: bool = False, is_video: bool = False, is_voice: bool = False,
    preview_delivery=None, retry_ambiguous=None,
):
    if is_photo and not _fits_photo_limits(path):
        logger.info("TG image sent as document because it exceeds photo limits: %s", path)
        is_photo = False
    if is_photo and (not important or isolated_preview):
        return await _tg_send_isolated_photo(
            chat_id,
            path,
            caption,
            thread_id,
            placeholder_text,
            important=important,
            **({"preview_delivery": preview_delivery} if preview_delivery else {}),
        )

    from aiogram.types import FSInputFile

    async def _send():
        tg_file = FSInputFile(path, filename=Path(path).name)
        if is_photo:
            return await bot.send_photo(
                chat_id, tg_file, caption=caption, message_thread_id=thread_id,
            )
        if is_voice:
            return await bot.send_voice(
                chat_id, tg_file, caption=caption, message_thread_id=thread_id,
            )
        if is_video:
            return await send_video_or_document(
                bot, chat_id, path, filename=Path(path).name,
                caption=caption, thread_id=thread_id,
            )
        return await bot.send_document(
            chat_id, tg_file, caption=caption, message_thread_id=thread_id,
        )

    label = (
        "send_photo" if is_photo
        else "send_voice" if is_voice
        else "send_video" if is_video
        else "send_document"
    )
    return await _tg_call_safe(
        chat_id,
        _send,
        important=important,
        label=label,
        retry_ambiguous=retry_ambiguous,
        best_effort=not important,
        optional_kind=("image" if is_photo else "file") if not important else None,
    )


def file_submit_timeout(total_bytes: int) -> float:
    """Сколько ждать загрузку такого объёма, прежде чем считать её зависшей.

    Фиксированные 30 с — потолок не сети, а наш собственный: замер 11.09.2026
    (#V-544) дал 200 МБ за 18.8 с (~11 МБ/с), то есть на постоянном таймауте
    канал упирался бы около 330 МБ при заявленных 2000 МБ. Пол в 2 МБ/с взят
    с пятикратным запасом к замеру, чтобы медленная загрузка дожила до конца,
    а настоящее зависание всё-таки было ограничено.
    """
    return _TG_RELIABLE_CALL_TIMEOUT + total_bytes / _TG_UPLOAD_FLOOR_BYTES_PER_SECOND


def _snapshot_bytes(paths: list[str]) -> int:
    return sum(os.path.getsize(path) for path in paths)


async def _submit_file_snapshot_once(
    chat_id: int,
    snapshot_path: str,
    caption: str,
    thread_id: int | None,
    *,
    is_photo: bool,
    is_video: bool = False,
):
    """Cross the Bot API boundary once for a durable file-delivery receipt."""
    if bot is None:
        raise RuntimeError("TG bridge not active")
    if is_photo and not photo_geometry_valid(snapshot_path):
        is_photo = False
    from aiogram.types import FSInputFile

    tg_file = FSInputFile(snapshot_path, filename=Path(snapshot_path).name)
    async with asyncio.timeout(file_submit_timeout(_snapshot_bytes([snapshot_path]))):
        if is_photo:
            return await bot.send_photo(
                chat_id,
                tg_file,
                caption=caption,
                message_thread_id=thread_id,
            )
        if is_video:
            return await send_video_or_document(
                bot, chat_id, snapshot_path, filename=Path(snapshot_path).name,
                caption=caption, thread_id=thread_id,
            )
        return await bot.send_document(
            chat_id,
            tg_file,
            caption=caption,
            message_thread_id=thread_id,
        )


async def _submit_file_group_once(
    chat_id: int,
    items: list[dict],
    thread_id: int | None,
):
    """Cross one Bot API album boundary for already snapshotted durable files."""
    if bot is None:
        raise RuntimeError("TG bridge not active")
    if not 2 <= len(items) <= 10:
        raise ValueError("Telegram media group must contain 2-10 files")
    from aiogram.types import (
        FSInputFile, InputMediaDocument, InputMediaPhoto, InputMediaVideo,
    )

    safe_items = [
        {
            **item,
            "kind": (
                "document"
                if item["kind"] == "photo"
                and not photo_geometry_valid(item["snapshot_path"])
                else item["kind"]
            ),
        }
        for item in items
    ]
    if any(item["kind"] == "document" for item in safe_items):
        safe_items = [{**item, "kind": "document"} for item in safe_items]

    def _media(item: dict, video_meta):
        tg_file = (
            video_input_file(item["snapshot_path"], item["original_name"])
            if item["kind"] == "video"
            else FSInputFile(item["snapshot_path"], filename=item["original_name"])
        )
        common = {"media": tg_file, "caption": item.get("caption") or None, "parse_mode": None}
        if item["kind"] == "photo":
            return InputMediaPhoto(**common)
        if item["kind"] == "video" and video_meta is not None:
            return InputMediaVideo(**common, **video_kwargs(video_meta))
        return InputMediaDocument(**common)

    async def _send_group(media: list):
        return await bot.send_media_group(
            chat_id=chat_id,
            media=media,
            message_thread_id=thread_id,
        )

    timeout = file_submit_timeout(
        _snapshot_bytes([item["snapshot_path"] for item in safe_items])
    )
    async with asyncio.timeout(timeout):
        return await send_group_with_video_fallback(_send_group, safe_items, _media)


def is_provider_rejection(exc: BaseException) -> bool:
    """Отклонил ли Bot API сам запрос — то есть исход ИЗВЕСТЕН и он отрицательный.

    400/403 отдаются вместо результата: сообщение не создано, повтор того же
    payload вернёт тот же отказ. Такой исход нельзя записывать как UNKNOWN,
    иначе отправитель считает, что доставка, возможно, состоялась (#V-544).
    """
    return isinstance(exc, (TelegramBadRequest, TelegramForbiddenError))


async def _reserve_file_snapshot_slot(chat_id: int) -> bool:
    """Reserve the shared per-chat rate slot before a durable provider boundary."""
    if bot is None:
        return False
    if not isinstance(bot, Bot):
        return True
    state = await _tg_delivery_state_for(chat_id)
    return bool(await _tg_reserve_rate_slot(chat_id, state, wait_for_slot=True))


_TG_TOOL_ICONS = {
    'Bash': '🖥', 'Read': '📖', 'Write': '✏️', 'Edit': '✏️',
    'Glob': '🔎', 'Grep': '🔎', 'WebSearch': '🌐', 'WebFetch': '🌐',
    'Agent': '🤖', 'ToolSearch': '🔍', 'AskUserQuestion': '❓', 'Skill': '🎓',
    # Одна правка файла — один значок, каким бы рантаймом она ни была сделана:
    # Codex пишет её как FileChange, Claude как Edit/Write (767 против 82 за трое суток).
    'FileChange': '✏️',
    'run_command': '🖥', 'read_file': '📖', 'view_file': '📖',
    'write_file': '✏️', 'edit_file': '✏️', 'replace_file_content': '✏️',
    'multi_replace_file_content': '✏️', 'grep_search': '🔎',
    'find_by_name': '🔎', 'list_dir': '🔎',
}
_TG_MCP_ICONS = {
    'orchestra': '🎼', 'websearch': '🌐', 'kesha': '🦜',
    'yougile': '📋', 'serena': '🧠', 'mailru': '📧',
    'gpb': '🏦', 'ozon': '🛒', 'gmail': '📧', 'hub-images': '🖼',
}
_ACP_MCP_HEX_RE = re.compile(r'^mcp_([a-z0-9-]+?)_[0-9a-f]{8}_(.+)$')
_ACP_MCP_PLAIN_RE = re.compile(r'^mcp_([a-z0-9-]+?)_(.+)$')


def _parse_mcp_name(name: str) -> tuple[str, str] | None:
    if name.startswith('mcp__'):
        parts = name.split('__', 2)
        if len(parts) >= 3:
            return parts[1], parts[2]
        if len(parts) == 2:
            return parts[1], name
        return None
    if name.startswith('mcp_'):
        m = _ACP_MCP_HEX_RE.match(name) or _ACP_MCP_PLAIN_RE.match(name)
        if m:
            return m.group(1), m.group(2)
    return None


def _tg_tool_icon(name: str) -> str:
    parsed = _parse_mcp_name(name)
    if parsed is not None:
        return _TG_MCP_ICONS.get(parsed[0], '🔌')
    for key, icon in _TG_TOOL_ICONS.items():
        if name == key or name.startswith(key):
            return icon
    return '🔧'


def _tg_tool_short(name: str) -> str:
    parsed = _parse_mcp_name(name)
    if parsed is not None:
        return parsed[1]
    return name


_MODEL_SHORT = {
    'claude-opus-5[1m]': 'opus-5-1M',
    'claude-sonnet-5-6[1m]': 'sonnet-5.6-1M',
    'claude-sonnet-5-5[1m]': 'sonnet-5.5-1M', 'claude-sonnet-4-6': 'sonnet-5.5-1M', 'claude-haiku-5-5': 'haiku-5.5',
    'claude-haiku-4-6': 'haiku-4.6', 'gpt-5.5': 'gpt-5.5',
}


def _short_name(name: str) -> str:
    return name.replace("-orchestrator", "")


def _ensure_owned_task(registry: dict, key, coro_factory) -> asyncio.Task:
    current = registry.get(key)
    if current is not None and not current.done():
        return current
    task = spawn_supervised(coro_factory(), f"фоновая задача TG {key}")
    registry[key] = task
    _tasks.append(task)

    def _done(_task):
        if registry.get(key) is _task:
            registry.pop(key, None)
        try:
            _tasks.remove(_task)
        except ValueError:
            pass

    task.add_done_callback(_done)
    return task


def _ensure_stream(orch_name: str, thread_id: int) -> asyncio.Task:
    key = (orch_name, thread_id)
    return _ensure_owned_task(
        _stream_tasks,
        key,
        lambda: stream_logs(orch_name, thread_id),
    )


def _session_uses_primary_topic(session: dict) -> bool:
    return (
        bool(session.get("tg_topic"))
        or "argon" in str(session.get("model") or "").lower()
        or session.get("role", "worker") == "orchestrator"
    )


def _topic_sessions(names: tuple[str, ...]) -> list[dict]:
    from app.db import get_all_sessions

    # Keep providers with the older session-list API usable. Check the
    # signature up front so an internal TypeError cannot trigger a wider read.
    from inspect import signature

    params = signature(get_all_sessions).parameters
    if "topic_names" in params:
        return get_all_sessions(include_archived=True, topic_names=names)
    if "include_archived" in params:
        return get_all_sessions(include_archived=True)
    return get_all_sessions()


def _stale_sub_orchestrator_topics(
    sessions: list[dict],
    enabled_names: set[str],
) -> list[str]:
    """Return sub-orchestrator names with tg_topic=0 that still linger in config['topics'].

    Never touches root orchestrators (`role == 'orchestrator'`), manually enabled
    `tg_topic=1` sessions, or any name currently in `enabled_names`.
    """
    topics = config.get("topics") or {}
    if not topics:
        return []
    stale: list[str] = []
    seen: set[str] = set()
    for session in sessions:
        name = session.get("name")
        if not name or name in seen or name in enabled_names or name not in topics:
            continue
        if session.get("role", "worker") != "sub-orchestrator":
            continue
        if _session_uses_primary_topic(session):
            continue
        seen.add(name)
        stale.append(name)
    return stale


async def _stop_primary_streams(name: str) -> None:
    tasks = []
    for key, task in list(_stream_tasks.items()):
        if key[0] != name:
            continue
        _stream_tasks.pop(key, None)
        if not task.done():
            task.cancel()
        tasks.append(task)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def sync_session_topic(name: str) -> None:
    if not bot or not config.get("group_id") or not _manager:
        return
    from app.db import get_all_sessions

    session = next(
        (s for s in get_all_sessions() if s.get("name") == name),
        None,
    )
    if not session or not _session_uses_primary_topic(session):
        await _stop_primary_streams(name)
        return
    await _ensure_primary_topic(name)


async def _sync_primary_streams(sessions: list[dict]) -> None:
    enabled = [
        session["name"]
        for session in sessions
        if _session_uses_primary_topic(session)
    ]
    enabled_names = set(enabled)
    tasks = []
    for key, task in list(_stream_tasks.items()):
        name, thread_id = key
        if name in enabled_names and config["topics"].get(name) == thread_id:
            continue
        _stream_tasks.pop(key, None)
        if not task.done():
            task.cancel()
        tasks.append(task)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    for name in enabled:
        thread_id = config["topics"].get(name)
        if thread_id is not None:
            _ensure_stream(name, thread_id)


async def _cancel_orch_lifecycle(orch_name: str) -> None:
    tasks = [
        task
        for (name, _thread_id), task in list(_stream_tasks.items())
        if name == orch_name
    ]
    status_task = _topic_status_tasks.pop(orch_name, None)
    if status_task:
        tasks.append(status_task)
    create_task = _topic_create_tasks.pop(f"primary:{orch_name}", None)
    if create_task:
        tasks.append(create_task)
    _mirror_stopping.add(orch_name)
    mirror_task = _mirror_tasks.get(orch_name)
    if mirror_task:
        tasks.append(mirror_task)
    _topic_status_desired.pop(orch_name, None)
    for key in [
        key for key in list(_stream_tasks)
        if key[0] == orch_name
    ]:
        _stream_tasks.pop(key, None)
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    if _mirror_tasks.get(orch_name) is mirror_task:
        _mirror_tasks.pop(orch_name, None)
    _mirror_outboxes.pop(orch_name, None)
    _mirror_dropped.pop(orch_name, None)
    _mirror_stopping.discard(orch_name)


async def rename_orch_topic(old_name: str, new_name: str) -> dict:
    """Переименовать оркестратора в TG config — обновить ключ в topics + topic_names,
    и переименовать сам топик в TG если бот доступен."""
    mirror_create = _topic_create_tasks.get(f"mirror:{old_name}")
    if mirror_create is not None and not mirror_create.done():
        await asyncio.shield(mirror_create)
    await _cancel_orch_lifecycle(old_name)
    thread_id = config.get("topics", {}).pop(old_name, None)
    if thread_id is None:
        return {"error": f"no topic for '{old_name}'"}
    config["topics"][new_name] = thread_id
    topic_names = config.get("topic_names", {})
    old_display = topic_names.pop(old_name, None)
    new_display = _short_name(new_name)
    topic_names[new_name] = new_display
    config["topic_names"] = topic_names
    mirrors = config.get("mirrors", {})
    if old_name in mirrors:
        mirrors[new_name] = mirrors.pop(old_name)
        config["mirrors"] = mirrors
    uncertain = config.setdefault("topic_create_uncertain", {})
    for prefix in ("primary", "mirror"):
        old_key = f"{prefix}:{old_name}"
        if old_key in uncertain:
            uncertain[f"{prefix}:{new_name}"] = uncertain.pop(old_key)
    if old_name in _topic_status:
        _topic_status[new_name] = _topic_status.pop(old_name)
    if old_name in _topic_status_last_attempt:
        _topic_status_last_attempt[new_name] = _topic_status_last_attempt.pop(
            old_name,
        )
    save_config()
    if bot:
        try:
            await bot.edit_forum_topic(
                chat_id=config["group_id"],
                message_thread_id=thread_id,
                name=new_display,
            )
        except Exception as e:
            logger.warning(f"Failed to rename TG topic {old_name} → {new_name}: {e}")
    _ensure_stream(new_name, thread_id)
    return {"ok": True, "old_name": old_name, "new_name": new_name, "display": new_display, "thread_id": thread_id}


# Prefer the top-level orchestrator (no parent) so send_file routes to the scope owner's topic,
# not a sub-orchestrator. Falls back to any orchestrator if no top-level found.
def _find_orch_for_scope(scope: str) -> str | None:
    from app.db import get_all_sessions
    top_level = None
    any_orch = None
    for s in get_all_sessions():
        if s.get("scope", "").rstrip("/") != scope.rstrip("/"):
            continue
        role = s.get("role", "worker")
        if role in ("orchestrator", "sub-orchestrator"):
            if not s.get("parent_name"):
                top_level = s["name"]
            elif any_orch is None:
                any_orch = s["name"]
    return top_level or any_orch


def _mirror_target(orch_name: str) -> tuple[int, int] | None:
    mirrors = config.get("mirrors", {})
    mirror = mirrors.get(orch_name)
    if not bot or not isinstance(mirror, dict):
        return None
    chat_id, topic_id = mirror.get("chat_id"), mirror.get("topic_id")
    if type(chat_id) is not int or not chat_id or type(topic_id) is not int or topic_id <= 0:
        return None
    # Never copy into a primary topic or a mirror shared by unrelated sessions.
    if chat_id == config.get("group_id") and topic_id in config.get("topics", {}).values():
        return None
    if any(
        name != orch_name and isinstance(other, dict)
        and (other.get("chat_id"), other.get("topic_id")) == (chat_id, topic_id)
        for name, other in mirrors.items()
    ):
        return None
    return chat_id, topic_id


async def _mirror_send_file(
    orch_name: str, path: str, caption: str, is_photo: bool,
    is_video: bool = False, is_voice: bool = False,
    *, isolated_preview: bool = False, important: bool = True,
):
    target = _mirror_target(orch_name)
    if not target:
        return False
    return _mirror_submit(
        orch_name,
        _MirrorItem(
            *target,
            path=path,
            caption=caption,
            is_photo=is_photo,
            is_video=is_video,
            is_voice=is_voice,
            isolated_preview=isolated_preview,
            important=important,
        ),
    )


def _resolve_topic(scope: str, sender: str) -> tuple[str | None, int | None]:
    """Куда слать: собственный топик отправителя, иначе топик оркестратора скоупа.

    Вынесено из `send_file_to_tg`, чтобы у правила был один владелец: текстовые
    уведомления о квоте (#186) адресуются точно так же, а вторая копия этой логики
    разошлась бы с первой при ближайшей правке топиков.
    """
    topics = config.get("topics", {})
    sender_thread = topics.get(sender) if sender else None
    if sender_thread:
        return sender, sender_thread
    orch_name = _find_orch_for_scope(scope)
    return orch_name, (topics.get(orch_name) if orch_name else None)


async def send_text_to_tg(
    text: str, *, scope: str, sender: str, disable_link_preview: bool = False, read_artifact=None,
) -> dict:
    """Отправить текст в TG. Успех — ТОЛЬКО `{"ok": True, ...}`, всё иное — отказ.

    Признак успеха обязан быть явным: сосед `send_file_to_tg` сообщает об операционных
    сбоях обычным возвратом `{"error": ...}`, а не исключением. Если вызывающий сочтёт
    успехом сам факт завершившегося `await`, то при выключенном мосте или отсутствующем
    топике предупреждение о квоте будет помечено доставленным и потеряно навсегда —
    а оно случается раз в неделю (#186).
    """
    if not bot or not config["group_id"]:
        return {"error": "TG bridge not active"}
    if not text.strip():
        return {"error": "empty text"}
    orch_name, thread_id = _resolve_topic(scope, sender)
    if not thread_id:
        return {"error": f"no TG topic for scope: {scope}"}
    # Direct outbox messages have no journal row and bypass Markdown conversion.
    text = collapse_visuals(text)
    delivery = reads.direct(orch_name, config["group_id"], thread_id, read_artifact)
    msg = await _primary_send(delivery, "artifact" if read_artifact else "direct", _tg_send_safe,
        config["group_id"], text[:4096], thread_id, important=True,
        disable_link_preview=disable_link_preview,
    )
    await delivery.finish()
    if msg is None:
        return {"error": "TG text delivery failed; see tg-bridge logs"}
    if orch_name:
        await _mirror_send(
            orch_name, text[:4096], important=True, disable_link_preview=disable_link_preview,
        )
    return {"ok": True, "message_id": msg.message_id, "chat_id": msg.chat.id}


async def send_file_to_tg(path: str, caption: str, scope: str, sender: str, as_document: bool = False) -> dict:
    if not bot or not config["group_id"]:
        return {"error": "TG bridge not active"}
    from pathlib import Path as P
    fp = P(path)
    if not fp.exists():
        return {"error": f"file not found: {path}"}
    file_size = fp.stat().st_size
    if file_size == 0:
        return {"error": f"file is empty (0 bytes): {path}"}
    if file_size > MAX_UPLOAD_BYTES:
        return {"error": f"file too large (max {MAX_UPLOAD_MB} MB)"}
    orch_name, thread_id = _resolve_topic(scope, sender)
    logger.info(f"send_file: path={path} size={file_size} scope={scope!r} sender={sender!r} orch={orch_name!r} group_id={config['group_id']} thread_id={thread_id}")
    if not thread_id:
        return {"error": f"no TG topic for scope: {scope}"}
    label = f"📎 {sender}: {caption}" if caption else f"📎 {sender}: {fp.name}"
    label = label[:1024]
    is_photo = send_as_photo(
        fp.name, file_size, as_document, photo_path=str(fp),
    )
    is_video = send_as_video(fp.name, as_document)
    delivery = reads.direct(orch_name, config["group_id"], thread_id)
    msg = await _primary_send(delivery, "direct", _tg_send_file_safe,
        config["group_id"], path, label, thread_id,
        is_photo=is_photo, important=True, is_video=is_video,
    )
    await delivery.finish()
    if msg is None:
        return {"error": "TG file delivery failed; see tg-bridge logs"}
    logger.info(f"send_file: delivered msg_id={msg.message_id} chat_id={msg.chat.id} thread={getattr(msg, 'message_thread_id', None)}")
    if orch_name:
        await _mirror_send_file(orch_name, path, label, is_photo, is_video)
    return {"ok": True, "message_id": msg.message_id, "chat_id": msg.chat.id}


_topic_status = {}
_topic_waiting = {}


def _any_running_in_scope(scope: str) -> bool:
    if not _manager or not scope:
        return False
    for s in _manager.sessions.values():
        if s.scope == scope and s.status.value == "running":
            return True
    return False


def _durable_waiting_scopes() -> set[str] | None:
    from app import mailbox, quota_queue

    waiting = set()
    available = True
    for helper in (
        mailbox.pending_owner_scopes,
        quota_queue.waiting_scopes,
        _workflow_waiting_scopes,
    ):
        try:
            waiting.update(helper())
        except Exception as error:
            available = False
            logger.warning("TG waiting-status read failed: %s", error)
    return waiting if available else None


def _with_runtime_waits(waiting: set[str] | None) -> set[str] | None:
    if waiting is None:
        return None
    if _manager:
        waiting.update(
            session.scope for session in _manager.sessions.values()
            if session.scope and (
                getattr(getattr(session, "status", None), "value", None) == "waiting"
                or bool(getattr(session, "_pending_messages", None))
            )
        )
    return waiting


def _waiting_scopes() -> set[str] | None:
    return _with_runtime_waits(_durable_waiting_scopes())


async def _read_waiting_scopes() -> set[str] | None:
    return _with_runtime_waits(await asyncio.to_thread(_durable_waiting_scopes))


def _workflow_waiting_scopes() -> set[str]:
    from app import db, workflow_scheduler

    run_ids = workflow_scheduler.waiting_run_ids()
    if not run_ids:
        return set()
    with db._conn() as connection:
        rows = connection.execute(
            "SELECT target_scope, config FROM bg_jobs "
            "WHERE type='run' AND status IN ('active','triggering')",
        ).fetchall()
    scopes = set()
    for row in rows:
        try:
            command = json.loads(row["config"]).get("command", "")
            arguments = shlex.split(command)
            run_id = arguments[arguments.index("--run-id") + 1]
        except (ValueError, TypeError, AttributeError, IndexError):
            continue
        if run_id in run_ids and row["target_scope"]:
            scopes.add(str(row["target_scope"]))
    return scopes


async def _scope_is_waiting(scope: str) -> bool | None:
    waiting = await _read_waiting_scopes()
    return None if waiting is None else bool(scope and scope in waiting)


async def check_scope_idle(orch_name: str, scope: str):
    if not _any_running_in_scope(scope):
        _schedule_topic_status(orch_name, False)


async def notify_scope_running(orch_name: str):
    _schedule_topic_status(orch_name, True)


# ── Session hook handlers (wired into app.session by start_bridge) ──

def _find_scope_orch_name(s) -> str | None:
    if s.is_orchestrator:
        return s.name
    if not _manager:
        return None
    for x in _manager.sessions.values():
        if x.is_orchestrator and x.scope == s.scope:
            return x.name
    return None


async def _on_session_scope_idle(s) -> None:
    if not _manager:
        return
    orch_name = _find_scope_orch_name(s)
    if orch_name:
        await check_scope_idle(orch_name, s.scope)


async def _on_session_scope_running(s) -> None:
    if not _manager:
        return
    orch_name = _find_scope_orch_name(s)
    if orch_name:
        await notify_scope_running(orch_name)


async def _sync_all_topic_statuses(*, stabilize: bool = False):
    if not _manager or not bot:
        return
    waiting_scopes = await _read_waiting_scopes()
    if not _manager or not bot:
        return
    for s in list(_manager.sessions.values()):
        if not s.is_orchestrator:
            continue
        name = s.name
        if name not in config["topics"]:
            continue
        is_running = _any_running_in_scope(s.scope)
        task = _schedule_topic_status(
            name,
            is_running,
            (
                s.scope in waiting_scopes
                if waiting_scopes is not None
                else _topic_waiting.get(name, False)
            ),
            stabilize=stabilize,
        )
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise


# Custom topic icon IDs available to the target TG bot.
_ICON_RUNNING = "5312016608254762256"
_ICON_WAITING = "5433614043006903194"
_ICON_IDLE = "5350392020785437399"
_TG_TOPIC_STATUS_TIMEOUT = 5
_TG_TOPIC_CREATE_TIMEOUT = 5
_TOPIC_STATUS_STABLE_DELAY_SECONDS = 60
_TOPIC_STATUS_MIN_INTERVAL_SECONDS = 60


def _topic_icon_id(is_running: bool, is_waiting: bool) -> str:
    if is_running:
        return _ICON_RUNNING
    if is_waiting:
        return _ICON_WAITING
    return _ICON_IDLE


def _pick_unique_topic_name(orch_name: str) -> str:
    """Имя TG-топика для orch_name, не совпадающее с топиками других оркестраторов.

    Выбранное однажды имя живёт в config['topic_names'] и возвращается как есть.
    Новое — короткое имя оркестратора, а если оно занято — первое свободное с
    суффиксом -2, -3, … Занятыми считаются сохранённые имена и короткие имена
    старых топиков, созданных до появления topic_names.
    """
    assigned = config.setdefault("topic_names", {})
    if orch_name in assigned:
        return assigned[orch_name]
    taken = set(assigned.values())
    taken.update(_short_name(other) for other in config["topics"] if other not in assigned)
    stem = _short_name(orch_name)
    suffixed = (f"{stem}-{n}" for n in itertools.count(2))
    return next(title for title in itertools.chain([stem], suffixed) if title not in taken)


def _topic_title(orch_name: str) -> str:
    """Текущий заголовок топика: закреплённый при создании, иначе короткое имя."""
    return (config.get("topic_names") or {}).get(orch_name) or _short_name(orch_name)


async def remove_topics_for_orchs(orch_names: list[str]) -> dict:
    """Снести основные TG-топики оркестраторов и забыть их в config.

    Зеркала (mirrors) остаются: владелец заводит их руками под отдельные группы.
    Отказ Bot API — обычно топик уже удалён руками — попадает в failed, но запись
    из config уходит всё равно, иначе она висела бы без топика. Итог:
    {"deleted": [...], "failed": [{"name", "error"}], "skipped": [...]}. Мост без
    бота или группы config не трогает и возвращает все имена в skipped с
    "error": "bridge inactive".
    """
    if not (bot and config.get("group_id")):
        return {"deleted": [], "failed": [], "skipped": list(orch_names), "error": "bridge inactive"}
    outcome: dict[str, list] = {"deleted": [], "failed": [], "skipped": []}
    assigned = config.setdefault("topic_names", {})
    uncertain = config.setdefault("topic_create_uncertain", {})
    for name in orch_names:
        await _cancel_orch_lifecycle(name)
        uncertain.pop(f"primary:{name}", None)
        thread_id = config["topics"].get(name)
        if thread_id:
            try:
                await bot.delete_forum_topic(chat_id=config["group_id"], message_thread_id=thread_id)
            except Exception as e:
                logger.warning("Failed to delete TG topic for %s (thread_id=%s): %s", name, thread_id, e)
                outcome["failed"].append({"name": name, "error": str(e)})
            else:
                outcome["deleted"].append(name)
            config["topics"].pop(name, None)
        else:
            outcome["skipped"].append(name)
        assigned.pop(name, None)
        _topic_status.pop(name, None)
        _topic_waiting.pop(name, None)
        _topic_status_last_attempt.pop(name, None)
    save_config()
    return outcome


# Topic metadata is best-effort and stays outside the user-message delivery queue.
async def _update_topic_status(orch_name: str, is_running: bool):
    desired = _topic_status_desired.get(orch_name)
    is_waiting = desired[1] if desired else _topic_waiting.get(orch_name, False)
    if (
        _topic_status.get(orch_name) == is_running
        and _topic_waiting.get(orch_name, False) == is_waiting
    ):
        return
    icon_id = _topic_icon_id(is_running, is_waiting)
    cached_running = _topic_status.get(orch_name)
    if cached_running is not None and _topic_icon_id(
        cached_running, _topic_waiting.get(orch_name, False),
    ) == icon_id:
        _topic_status[orch_name] = is_running
        _topic_waiting[orch_name] = is_waiting
        return
    short = _topic_title(orch_name)

    async def _do_edit(chat_id, thread_id):
        try:
            async with asyncio.timeout(_TG_TOPIC_STATUS_TIMEOUT):
                state = await _tg_delivery_state_for(chat_id)
                reserved = await _tg_reserve_rate_slot(
                    chat_id, state, wait_for_slot=True,
                )
                if not reserved:
                    return None
                return await bot.edit_forum_topic(
                    chat_id=chat_id, message_thread_id=thread_id,
                    name=short, icon_custom_emoji_id=icon_id,
                    request_timeout=_TG_TOPIC_STATUS_TIMEOUT,
                )
        except TelegramBadRequest as e:
            if "TOPIC_NOT_MODIFIED" in str(e).upper():
                return True
            logger.warning(
                f"TG topic_status failed: {type(e).__name__}: {e}",
            )
        except Exception as e:
            logger.warning(
                f"TG topic_status failed: {type(e).__name__}: {e}",
            )
        return None

    thread_id = config["topics"].get(orch_name)
    primary_updated = False
    if thread_id and bot:
        started = time.monotonic()
        primary_updated = await _do_edit(config["group_id"], thread_id) is not None
        if primary_updated:
            display_status = (
                "running" if is_running else "waiting" if is_waiting else "idle"
            )
            logger.info(
                "TG topic_status %s -> %s (edit %.1fs)",
                orch_name, display_status, time.monotonic() - started,
            )
    mirror = _mirror_target(orch_name)
    if mirror:
        await _do_edit(*mirror)
    if primary_updated:
        _topic_status[orch_name] = is_running
        _topic_waiting[orch_name] = is_waiting


async def _wait_for_topic_status_stability() -> None:
    await asyncio.sleep(_TOPIC_STATUS_STABLE_DELAY_SECONDS)


def _topic_status_scope(orch_name: str) -> str | None:
    if not _manager:
        return None
    for session in _manager.sessions.values():
        if session.name == orch_name and session.is_orchestrator:
            return session.scope
    return None


async def _topic_status_worker(orch_name: str) -> None:
    task = asyncio.current_task()
    while orch_name in _topic_status_desired:
        desired = _topic_status_desired[orch_name]
        is_running, is_waiting, stabilize = desired
        if (
            _topic_status.get(orch_name) == is_running
            and _topic_waiting.get(orch_name, False) == is_waiting
        ):
            return
        cached_running = _topic_status.get(orch_name)
        if cached_running is not None and _topic_icon_id(
            cached_running, _topic_waiting.get(orch_name, False),
        ) == _topic_icon_id(is_running, is_waiting):
            _topic_status[orch_name] = is_running
            _topic_waiting[orch_name] = is_waiting
            return
        if stabilize:
            if task is not None:
                task._topic_status_waiting_for_status = True
            try:
                await _wait_for_topic_status_stability()
            finally:
                if task is not None:
                    task._topic_status_waiting_for_status = False
            if _topic_status_desired.get(orch_name) != desired:
                continue
            scope = _topic_status_scope(orch_name)
            actual_waiting = await _scope_is_waiting(scope) if scope else is_waiting
            if _topic_status_desired.get(orch_name) != desired:
                continue
            actual_running = _any_running_in_scope(scope) if scope else is_running
            if actual_waiting is None:
                actual_waiting = is_waiting
            if scope and (actual_running, actual_waiting) != (is_running, is_waiting):
                _schedule_topic_status(orch_name, actual_running, actual_waiting)
                continue
        last_attempt = _topic_status_last_attempt.get(orch_name)
        if last_attempt is not None:
            remaining = (
                _TOPIC_STATUS_MIN_INTERVAL_SECONDS
                - (time.monotonic() - last_attempt)
            )
            if remaining > 0:
                if task is not None:
                    task._topic_status_waiting_for_status = True
                try:
                    await asyncio.sleep(remaining)
                finally:
                    if task is not None:
                        task._topic_status_waiting_for_status = False
                if _topic_status_desired.get(orch_name) != desired:
                    continue
                scope = _topic_status_scope(orch_name)
                actual_waiting = await _scope_is_waiting(scope) if scope else is_waiting
                if _topic_status_desired.get(orch_name) != desired:
                    continue
                actual_running = _any_running_in_scope(scope) if scope else is_running
                if actual_waiting is None:
                    actual_waiting = is_waiting
                if scope and (actual_running, actual_waiting) != (is_running, is_waiting):
                    _schedule_topic_status(orch_name, actual_running, actual_waiting)
                    continue
        _topic_status_last_attempt[orch_name] = time.monotonic()
        await _update_topic_status(orch_name, is_running)
        if _topic_status_desired.get(orch_name) == desired:
            return


def _schedule_topic_status(
    orch_name: str,
    is_running: bool,
    is_waiting: bool | None = None,
    *,
    stabilize: bool = True,
) -> asyncio.Task:
    is_running = bool(is_running)
    previous = _topic_status_desired.get(orch_name)
    if is_waiting is None:
        is_waiting = previous[1] if previous else _topic_waiting.get(orch_name, False)
    desired = (is_running, bool(is_waiting), bool(stabilize))
    current = _topic_status_tasks.get(orch_name)
    _topic_status_desired[orch_name] = desired
    if (
        current is not None
        and not current.done()
        and getattr(current, "_topic_status_waiting_for_status", False)
        and previous != desired
    ):
        current.cancel()
        if _topic_status_tasks.get(orch_name) is current:
            _topic_status_tasks.pop(orch_name, None)
    task = _ensure_owned_task(
        _topic_status_tasks,
        orch_name,
        lambda: _topic_status_worker(orch_name),
    )
    if task is not current:
        task._topic_status_waiting_for_status = stabilize
    return task


@dataclass
class _MirrorItem:
    chat_id: int
    topic_id: int
    text: str | None = None
    entities: object = None
    path: str | None = None
    caption: str | None = None
    is_photo: bool = False
    is_video: bool = False
    is_voice: bool = False
    important: bool = True
    isolated_preview: bool = False
    disable_link_preview: bool = False
    md_body: str | None = None
    filename: str = ""
    progress_key: tuple[int, int] | None = None


class _MirrorOutbox(asyncio.Queue):
    """Keep the initial bubble and coalesce only adjacent, still queued edits."""

    def __init__(self):
        super().__init__(maxsize=_TG_MIRROR_OUTBOX_MAX)
        self._block = None
        self._pending_edit = None

    def put_nowait(self, item: _MirrorItem) -> None:
        block = (item.chat_id, item.topic_id, item.progress_key)
        edit = item.progress_key is not None and block == self._block
        if edit and self._pending_edit is not None:
            self._pending_edit.text = item.text
            return
        super().put_nowait(item)
        self._block = block
        self._pending_edit = item if edit else None

    def get_nowait(self) -> _MirrorItem:
        item = super().get_nowait()
        if item is self._pending_edit:
            self._pending_edit = None
        return item


async def _mirror_worker(orch_name: str, outbox: asyncio.Queue) -> None:
    # One FIFO consumer per session. Cancellation discards all message ids.
    block = message_id = last_text = None
    while True:
        item = await outbox.get()
        try:
            if _mirror_target(orch_name) != (item.chat_id, item.topic_id):
                continue
            if item.progress_key is not None:
                key = (item.chat_id, item.topic_id, item.progress_key)
                if key != block:
                    block, message_id, last_text = key, None, None
                if item.text == last_text:
                    continue
                head, _, body = item.text.partition("\n")
                text, entities = _expandable_message(head, body)
                if message_id is None:
                    completion = await _tg_send_safe(
                        item.chat_id, text, item.topic_id, entities=entities, important=True,
                    )
                else:
                    completion = await _tg_edit_message_safe(
                        item.chat_id, message_id, text, entities=entities, important=True,
                    )
            elif item.md_body is not None:
                completion = await _tg_send_md_document(
                    item.chat_id, item.md_body, filename=item.filename, caption=item.caption,
                    thread_id=item.topic_id, important=item.important,
                )
            elif item.path is not None:
                completion = await _tg_send_file_safe(
                    item.chat_id,
                    item.path,
                    item.caption,
                    item.topic_id,
                    is_photo=item.is_photo,
                    important=item.important,
                    isolated_preview=item.isolated_preview,
                    is_video=item.is_video,
                    is_voice=item.is_voice,
                )
            else:
                completion = await _tg_send_safe(
                    item.chat_id,
                    item.text or "",
                    item.topic_id,
                    entities=item.entities,
                    important=item.important,
                    best_effort=not item.important,
                    disable_link_preview=item.disable_link_preview,
                )
            if isinstance(completion, asyncio.Future):
                completion = await completion
            if item.progress_key is not None and completion is not None:
                if message_id is None:
                    message_id = getattr(completion, "message_id", None)
                if message_id is not None:
                    last_text = item.text
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            logger.warning(f"TG mirror delivery cancelled for {orch_name}")
        except Exception as e:
            logger.warning(f"TG mirror delivery failed for {orch_name}: {e}")
        finally:
            outbox.task_done()


def _mirror_submit(orch_name: str, item: _MirrorItem) -> bool:
    if orch_name in _mirror_stopping:
        logger.warning(f"TG mirror dropped for {orch_name}: outbox stopping")
        return False
    outbox = _mirror_outboxes.get(orch_name)
    if outbox is None:
        outbox = _MirrorOutbox()
        _mirror_outboxes[orch_name] = outbox
    try:
        outbox.put_nowait(item)
    except asyncio.QueueFull:
        _mirror_dropped[orch_name] = _mirror_dropped.get(orch_name, 0) + 1
        logger.warning(f"TG mirror dropped for {orch_name}: outbox full")
        return False
    _ensure_owned_task(
        _mirror_tasks,
        orch_name,
        lambda: _mirror_worker(orch_name, outbox),
    )
    return True


def _mirror_delivery_snapshot(orch_name: str) -> dict[str, int]:
    """Счётчики outbox зеркала — точка наблюдения для теста на ёмкость очереди."""
    outbox = _mirror_outboxes.get(orch_name)
    return {
        "queued": outbox.qsize() if outbox is not None else 0,
        "dropped": _mirror_dropped.get(orch_name, 0),
    }


async def _mirror_send(
    orch_name: str, text: str, entities=None, *, important: bool = False,
    disable_link_preview: bool = False,
):
    target = _mirror_target(orch_name)
    if not target:
        return False
    return _mirror_submit(
        orch_name,
        _MirrorItem(
            *target,
            text=text,
            entities=entities,
            important=important,
            disable_link_preview=disable_link_preview,
        ),
    )


def _mark_topic_create_uncertain(key: str) -> None:
    config.setdefault("topic_create_uncertain", {})[key] = (
        datetime.now(timezone.utc).isoformat()
    )
    save_config()


async def _create_primary_topic(name: str) -> None:
    key = f"primary:{name}"
    chosen = _pick_unique_topic_name(name)
    try:
        async with asyncio.timeout(_TG_TOPIC_CREATE_TIMEOUT):
            result = await bot.create_forum_topic(
                chat_id=config["group_id"],
                name=chosen,
                icon_custom_emoji_id=_ICON_IDLE,
                request_timeout=_TG_TOPIC_CREATE_TIMEOUT,
            )
    except asyncio.CancelledError:
        _mark_topic_create_uncertain(key)
        logger.error(
            f"TG topic create cancelled with uncertain result for {name}",
        )
        raise
    except (TimeoutError, TelegramNetworkError, TelegramServerError):
        _mark_topic_create_uncertain(key)
        logger.error(
            f"TG topic create uncertain for {name}; automatic retry disabled",
        )
        return
    except Exception as e:
        logger.error(f"Failed to create topic for {name}: {e}")
        return
    config["topics"][name] = result.message_thread_id
    config.setdefault("topic_names", {})[name] = chosen
    config.setdefault("topic_create_uncertain", {}).pop(key, None)
    save_config()
    logger.info(
        f"Created topic for {name} as '{chosen}': {result.message_thread_id}",
    )
    from app.db import get_all_sessions
    session = next(
        (s for s in get_all_sessions() if s.get("name") == name),
        None,
    )
    if session and _session_uses_primary_topic(session):
        _ensure_stream(name, result.message_thread_id)


async def _ensure_primary_topic(name: str) -> None:
    if name in config["topics"]:
        _ensure_stream(name, config["topics"][name])
        return
    key = f"primary:{name}"
    if key in config.setdefault("topic_create_uncertain", {}):
        return
    task = _ensure_owned_task(
        _topic_create_tasks,
        key,
        lambda: _create_primary_topic(name),
    )
    await asyncio.shield(task)


async def _create_mirror_topic(name: str, mirror: dict) -> None:
    key = f"mirror:{name}"
    chat_id = mirror.get("chat_id")
    try:
        async with asyncio.timeout(_TG_TOPIC_CREATE_TIMEOUT):
            result = await bot.create_forum_topic(
                chat_id=chat_id,
                name=_short_name(name),
                icon_custom_emoji_id=_ICON_IDLE,
                request_timeout=_TG_TOPIC_CREATE_TIMEOUT,
            )
    except asyncio.CancelledError:
        _mark_topic_create_uncertain(key)
        logger.error(
            f"TG mirror topic create cancelled with uncertain result for {name}",
        )
        raise
    except (TimeoutError, TelegramNetworkError, TelegramServerError):
        _mark_topic_create_uncertain(key)
        logger.error(
            f"TG mirror topic create uncertain for {name}; automatic retry disabled",
        )
        return
    except Exception as e:
        logger.warning(f"Mirror topic creation failed for {name}: {e}")
        return
    mirror["topic_id"] = result.message_thread_id
    config.setdefault("topic_create_uncertain", {}).pop(key, None)
    save_config()
    logger.info(f"Created mirror topic for {name}: {result.message_thread_id}")


async def _ensure_mirror_topic(name: str, mirror: dict) -> None:
    if mirror.get("topic_id") is not None or not mirror.get("chat_id"):
        return
    key = f"mirror:{name}"
    if key in config.setdefault("topic_create_uncertain", {}):
        return
    task = _ensure_owned_task(
        _topic_create_tasks,
        key,
        lambda: _create_mirror_topic(name, mirror),
    )
    await asyncio.shield(task)


async def ensure_topics():
    if not bot or not config["group_id"] or not _manager:
        return
    candidates = await asyncio.to_thread(_topic_sessions, tuple(config["topics"]))
    if not bot or not _manager:
        return
    sessions = [s for s in candidates if s.get("status", "") not in ("archived", None)]
    orchs = [s for s in sessions if _session_uses_primary_topic(s)]
    enabled_names = {s["name"] for s in orchs}
    await _sync_primary_streams(sessions)

    stale_sub_orchs = _stale_sub_orchestrator_topics(candidates, enabled_names)
    if stale_sub_orchs:
        outcome = await remove_topics_for_orchs(stale_sub_orchs)
        logger.info(
            "Reconciled sub-orchestrator TG topics: deleted=%s failed=%s",
            outcome.get("deleted"),
            outcome.get("failed"),
        )

    for o in orchs:
        if o["name"] not in config["topics"]:
            await _ensure_primary_topic(o["name"])

    mirrors = config.get("mirrors", {})
    for name, mirror in list(mirrors.items()):
        await _ensure_mirror_topic(name, mirror)




async def _mirror_notice(orch_name, chat_id, thread_id, text, entities):
    mirror = config.get("mirrors", {}).get(orch_name) or {}
    if (mirror.get("chat_id"), mirror.get("topic_id")) != (chat_id, thread_id):
        await _mirror_send(orch_name, text, entities=entities, important=True,
                           disable_link_preview=True)


async def stream_logs(orch_name: str, thread_id: int):
    from app.db import get_logs, get_session_by_name, get_all_sessions

    scope = None
    is_orch = False
    for s in get_all_sessions():
        if s["name"] == orch_name:
            scope = s.get("scope", "")
            # Воркеры отчитываются оркестратору, а не юзеру — тегать его на их ходах нечем.
            is_orch = s.get("role", "worker") in ("orchestrator", "sub-orchestrator")
            break
    if not scope:
        return

    session_id = None
    row = get_session_by_name(orch_name, scope)
    if row:
        session_id = row["id"]
    if not session_id:
        return


    from app import db as _db
    # Dedicated connection per stream loop — avoids sharing state with the request threads
    _poll_conn = _db._conn()
    last_id = _db.log_stream_cursor(get_logs, session_id, conn=_poll_conn)

    def read_destination():
        if reads.primary_topic(orch_name) == (config.get("group_id"), thread_id):
            return session_id, config["group_id"], thread_id
        return None

    await reads.checkpoint(read_destination(), last_id, recover=True)
    answer_id = attention_id = 0
    turn = _TurnState()
    # Отметка «якорь по этой строке уже ушёл» живёт ВНЕ состояния хода: состояние
    # обнуляется на границе, а откат курсора переигрывает саму строку `turn ended`.
    _anchor_sent_for = None
    attached_at = last_id
    # None — ни явного notify call, ни durable attention result в ходе не было.
    # Строка — есть хотя бы один из сигналов; explicit call остаётся fallback при сбое БД.
    _notify_reason = None
    _pending_turn_end_mention = False
    _idle_ticks = 0
    current_log_previous_id = last_id
    delivery = None
    stream_task = asyncio.current_task()

    try:
        while stream_task not in _draining_streams:
            try:
                logs = get_logs(session_id, after_id=last_id, conn=_poll_conn)
                _idle_ticks = 0 if logs else _idle_ticks + 1
                for log in logs:
                    if stream_task in _draining_streams:
                        return
                    if log["id"] <= last_id:
                        continue
                    current_log_previous_id = last_id
                    last_id = log["id"]
                    t, c = log["type"], log["content"]
                    if t == "compact_event" or (
                        t == "status" and c.startswith((
                            "compact started (context ",
                            "compact done:",
                            "agentic compact ",
                        ))
                    ) or (
                        t == "error" and c.startswith("compact attempt ")
                    ):
                        continue
                    dest = read_destination()
                    if dest:
                        _active_read_streams.add(stream_task)
                    turn.read_dest = dest
                    if delivery is None or delivery.log_id != last_id or delivery.dest != dest:
                        delivery = _StreamDelivery(dest, last_id)
                    else:
                        delivery.part_numbers.clear()
                    is_anchor = False
                    primary_chat, mirror_name = config["group_id"], orch_name
                    if t in ("text", "tool"):
                        _schedule_topic_status(orch_name, True)
                    if t == "user_message":
                        await _update_progress(turn, thread_id, orch_name, force=True)
                        turn.new_block()
                        if _is_owner_input(log):
                            primary_chat, mirror_name = _owner_input_targets(log, orch_name, thread_id)
                            if primary_chat is None and mirror_name is None:
                                continue
                            text = await _owner_input_text(log, primary_chat, thread_id, mirror_name, delivery)
                            if not text:
                                await delivery.finish()
                                continue
                        else:
                            if is_orch:
                                notice = _incoming_notice_parts(log, orch_name)
                                if notice is not None:
                                    # Explicit entities + parse_mode=None preserve literal
                                    # Markdown/HTML and prevent nested quote entities.
                                    text, entities = _expandable_message(
                                        *notice, markdown=False, log_id=last_id,
                                    )
                                    chat_id = config["group_id"]
                                    await _primary_send(delivery, "text", _tg_send_safe,
                                        chat_id, text, thread_id, entities=entities,
                                        important=True, disable_link_preview=True,
                                    )
                                    await delivery.finish()
                                    await _mirror_notice(orch_name, chat_id, thread_id, text, entities)
                                    continue
                            c = collapse_visuals(
                                user_message_display_content(log), log_url=_visual_log_url(last_id),
                            )
                            img_match = re.search(r'(/\S+\.(?:png|jpg|jpeg|gif|webp))', c, re.IGNORECASE)
                            if img_match and Path(img_match.group(1)).is_file():
                                img_path = img_match.group(1)
                                caption = c.replace(img_path, '').strip()[:1024] or None
                                try:
                                    await _primary_send(delivery, "media", _tg_send_file_safe,
                                        config["group_id"], img_path, caption, thread_id,
                                        is_photo=True, important=True,
                                    )
                                    await delivery.finish()
                                    mirror = config.get("mirrors", {}).get(orch_name)
                                    if mirror and mirror.get("chat_id"):
                                        await _mirror_send_file(
                                            orch_name, img_path, caption, True,
                                        )
                                except Exception as e:
                                    logger.warning(f"TG send photo failed: {e}")
                                continue
                            incoming_header, incoming_body = _incoming_message_parts(log, orch_name)
                            if _is_internal_chatter(log, incoming_header):
                                # V-1323: переписка агентов не раздувает топик — одна
                                # компактная строка в живом ⚙️ вместо сообщения.
                                turn.add(log["id"], _chatter_line(incoming_header))
                                await _update_progress(turn, thread_id, orch_name)
                                continue
                            if incoming_header is not None:
                                expanded_text, expanded_entities = _expandable_message(
                                    incoming_header, incoming_body, log_id=last_id,
                                )
                                await _primary_send(delivery, "text", _tg_send_safe,
                                    config["group_id"], expanded_text, thread_id,
                                    entities=expanded_entities, important=True,
                                    telemetry_key=("stream", thread_id, log["id"], 0),
                                )
                                await delivery.finish()
                                await _mirror_send(
                                    orch_name, expanded_text,
                                    entities=expanded_entities, important=True,
                                )
                                continue
                            text = f"👤\n{incoming_body}"
                    elif t == "text" and _is_platform_text_message(log):
                        incoming_header, incoming_body = _incoming_message_parts(log, orch_name)
                        if _is_internal_chatter(log, incoming_header):
                            turn.add(log["id"], _chatter_line(incoming_header))
                            await _update_progress(turn, thread_id, orch_name)
                            continue
                        expanded_text, expanded_entities = _expandable_message(
                            incoming_header, incoming_body, log_id=last_id,
                        )
                        await _primary_send(delivery, "text", _tg_send_safe,
                            config["group_id"], expanded_text, thread_id,
                            entities=expanded_entities, important=True,
                            telemetry_key=("stream", thread_id, log["id"], 0),
                        )
                        await delivery.finish()
                        await _mirror_send(
                            orch_name, expanded_text,
                            entities=expanded_entities, important=True,
                        )
                        continue
                    elif t == "text":
                        await delivery.begin()
                        await _update_progress(turn, thread_id, orch_name, force=True)
                        turn.new_block()
                        answer_id = last_id
                        raw_text = f"💬\n{c}"
                        await _send_formatted_response(
                            config["group_id"],
                            raw_text,
                            thread_id,
                            orch_name=orch_name,
                            important=True,
                            raw_markdown=c, delivery=delivery, log_id=last_id,
                            filename_prefix=f"{orch_name}_response_{log['id']}",
                        )
                        await delivery.finish()
                        continue
                    elif t in ("tool", "tool_update"):
                        tool_id = log.get("tool_use_id") or ""
                        action_id = turn.by_tool_id.get(tool_id, last_id)
                        action = turn.tools.get(action_id)
                        resuming = action is None and t == "tool_update"
                        if resuming:
                            if not (is_orch and attached_at and tool_id):
                                continue
                            action = _prior_tool(_poll_conn, session_id, log)
                            if action is None or action.log_id > attached_at or action.primary_sent:
                                continue
                        action = action or _ToolAction(last_id)
                        outgoing = action.update(log)
                        if resuming and action.name not in _OUTGOING_FIELDS:
                            # Leave unrelated pre-attachment tools and notifications alone.
                            continue
                        if action.name == TG_NOTIFY_TOOL:
                            attention_id = last_id
                            _notify_reason = _notify_reason_from_args(action.body)
                        turn.tools[action.log_id] = action
                        turn.add(action.log_id, _tool_line(action.name, action.body), tool_id)
                        turn.through_id = last_id
                        if is_orch and outgoing and not action.primary_sent:
                            turn.notice_id = last_id
                            # Resolve the original message ID before editing a
                            # queued placeholder. Never wait for cosmetic edits.
                            if turn.pending_progress and turn.msg_id is None:
                                await asyncio.wait((turn.pending_progress,))
                        await _update_progress(turn, thread_id, orch_name)
                        if is_orch and outgoing and not action.mirror_sent:
                            recipient, message = outgoing
                            header = _shorten(f"📨 {orch_name} → {recipient}", _ACTION_LINE_MAX)
                            text, entities = _expandable_message(
                                header, message, markdown=False, log_id=last_id,
                            )
                            if not action.primary_sent:
                                await _primary_send(delivery, "text", _tg_send_safe,
                                    primary_chat, text, thread_id, entities=entities,
                                    important=True, disable_link_preview=True,
                                )
                                action.primary_sent = True
                                await delivery.finish()
                            await _mirror_notice(orch_name, primary_chat, thread_id, text, entities)
                            action.mirror_sent = True
                        continue
                    elif t == "native_request":
                        try:
                            from app.acp_tg_delivery import native_markup
                            _nreq = json.loads(c)
                            _ntitle = str(_nreq.get("title") or "")
                            _ntext = (
                                "Вопрос агента"
                                if _nreq.get("kind") == "question"
                                else "Подтверждение действия"
                            ) + (f"\n{_ntitle}" if _ntitle else "")
                            if _nreq.get("details"):
                                _ntext += "\n" + json.dumps(_nreq["details"], ensure_ascii=False)
                            _nmarkup = native_markup(_nreq)
                            await _update_progress(turn, thread_id, orch_name, force=True)
                            turn.new_block()
                            for _ni, (_nconv, _nents) in enumerate(_formatted_chunks(_ntext, log_id=last_id)):
                                await _primary_send(delivery, "native", _acp_send_once,
                                    config["group_id"], _nconv,
                                    message_thread_id=thread_id, entities=_nents,
                                    reply_markup=_nmarkup if _ni == 0 else None,
                                )
                                await _mirror_send(orch_name, _nconv, entities=_nents, important=True)
                            await delivery.finish()
                        except Exception as _ne:
                            logger.warning(f"TG native_request send failed for {orch_name}: {_ne}")
                        continue
                    elif t == "tool_result":
                        # Картинка настоящего файла, который агент СМОТРЕЛ, — это содержимое,
                        # а не машинерия: она остаётся отдельным сообщением.
                        _action_id = turn.resolve(log["id"], log.get("tool_use_id") or "")
                        tool_id = log.get("tool_use_id")
                        action = turn.tools.get(_action_id)
                        tool_name = action.name if action else ""
                        resolved = (tool_name if tool_id and
                                    turn.by_tool_id.get(tool_id) == _action_id else "")
                        await reads.link_receipt(dest, log, resolved)
                        _attention_event = _notify_attention_from_tool_result(
                            c,
                            session_id,
                            str(log.get("tool_name") or ""),
                            tool_name,
                        )
                        if _attention_event is not None:
                            attention_id = last_id
                            _notify_reason = str(
                                _attention_event.get("reason") or ""
                            ).strip()
                        if tool_name in ("Read", "read_file", "view_file") and (
                            "'type': 'image'" in c or '"type": "image"' in c
                            or "'type':'image'" in c or '"type":"image"' in c
                        ):
                            raw = action.body
                            try:
                                _read_params = json.loads(raw) if raw else {}
                                _img_path = (
                                    _read_params.get("file_path")
                                    or _read_params.get("path")
                                    or _read_params.get("Path")
                                    or _read_params.get("TargetFile")
                                    or ""
                                )
                                if _img_path and Path(_img_path).is_file():
                                    caption = f"📷 {Path(_img_path).name}"
                                    await _primary_send(delivery, "media", _tg_send_file_safe,
                                        config["group_id"], _img_path,
                                        caption, thread_id,
                                        is_photo=True, important=True,
                                        isolated_preview=True,
                                    )
                                    await delivery.finish()
                                    await _mirror_send_file(
                                        orch_name, _img_path, caption, True,
                                        isolated_preview=True, important=True,
                                    )
                            except _TgDeliveryOverloaded:
                                raise
                            except Exception as _e:
                                logger.debug(f"Read image send failed: {_e}")
                        turn.close(log["id"], log.get("tool_use_id") or "",
                                   _result_mark(c, log.get("tool_is_error")))
                        await _update_progress(turn, thread_id, orch_name)
                        continue
                    elif t == "error":
                        text = "❌ " + collapse_visuals(c, log_url=_visual_log_url(last_id))
                    elif t == "status":
                        if is_internal_telemetry_status(c):
                            continue
                        if c.startswith("message queued"):
                            _schedule_topic_status(
                                orch_name,
                                _any_running_in_scope(scope),
                                True,
                            )
                        if "turn ended" in c:
                            attached_at = 0
                            delivery.ack_id = answer_id or attention_id or last_id
                            delivery.attention_id = attention_id
                            still_running = _any_running_in_scope(scope)
                            if not still_running:
                                _schedule_topic_status(orch_name, False)
                            # Граница хода — единственная durable-разметка «агент договорил»:
                            # на самой строке text её нет, мост стримит журнал вперёд и в
                            # момент отправки не знает, будет ли ещё текст (живой замер:
                            # 4777 из 6161 строк text — промежуточные).
                            _pending_turn_end_mention = (
                                is_orch and _notify_reason is not None
                            )
                            await _update_progress(turn, thread_id, orch_name,
                                                   force=True)
                            if _anchor_sent_for == log["id"]:
                                # Якорь по этой строке уже ушёл, а строка переигралась.
                                # Пропускаем ТОЛЬКО повтор якоря: дальше по строке живёт
                                # тег владельца, и `continue` здесь терял бы его молча.
                                text = ""
                            elif not turn.all_lines():
                                # Ход без действий не оставляет пустую полосу завершения.
                                # Не делаем `continue`: ниже ещё может уйти тег владельца.
                                text = ""
                            else:
                                elapsed = (time.time() - turn.started
                                           if turn.started else 0.0)
                                text = _turn_anchor(turn.all_lines(), elapsed, c)
                                is_anchor = True
                        elif c in _STATUS_AS_ACTION:
                            turn.add(log["id"], _STATUS_AS_ACTION[c])
                            await _update_progress(turn, thread_id, orch_name)
                            continue
                        elif c in _STATUS_RELIABLE:
                            text = f"⚡ {c}"
                        else:
                            continue    # телеметрия движка, юзеру не адресована
                    elif t == "subagent_end":
                        # Only the FINAL of a sub-agent (start/progress/stream = spam, dropped).
                        # Content: "desc | status=X | summary". Show desc + ok/fail.
                        # `subagent_end` also fires for background Bash tasks —
                        # 1608 of 1612 in one live week. They are not delegation
                        # and would flood the 20 msg/60 s group budget.
                        # task_type is sometimes empty in older rows, so fall back
                        # to the task_id shape: bash ids start with "b", agent
                        # ids with "a" (0 mismatches across 3238 live rows).
                        if _is_background_subagent(c):
                            continue
                        _parts = [p.strip() for p in c.split("|")]
                        _desc = _parts[0] if _parts else ""
                        _ok = "status=failed" not in c
                        text = f"{'✅' if _ok else '❌'} Sub-agent {'done' if _ok else 'failed'}: {_desc}"
                    else:
                        continue
                    # Only user-facing rows reach this point. Progress and
                    # background events have already been handled above.
                    if text and not is_anchor:
                        if primary_chat is not None:
                            await delivery.begin()
                        await _send_formatted_response(
                            primary_chat,
                            text,
                            thread_id,
                            orch_name=mirror_name,
                            important=True,
                            raw_markdown=text, delivery=delivery, log_id=last_id,
                            filename_prefix=f"{orch_name}_{t}_{log['id']}",
                            telemetry_key_prefix=("stream", thread_id, log["id"]),
                        )
                    elif text:
                        for chunk_no, (converted, aio_ents) in enumerate(
                            _formatted_chunks(text, log_id=last_id)
                        ):
                            sent = await _primary_send(delivery, "anchor", _tg_send_safe,
                                config["group_id"], converted, thread_id,
                                entities=aio_ents, important=True,
                                telemetry_key=("stream", thread_id, log["id"], chunk_no),
                            )
                            # Отмечаем СРАЗУ после доставки якоря, до зеркала: всё, что
                            # идёт следом по этой же строке, может упасть и откатить
                            # курсор — тогда строка переиграется с уже ушедшим якорем.
                            if reads._receipt(sent, (session_id, config["group_id"], thread_id)):
                                _anchor_sent_for = log["id"]
                            turn = _TurnState()
                            await _mirror_send(
                                orch_name, converted, entities=aio_ents,
                                important=True,
                            )
                    if _pending_turn_end_mention:
                        # Уведомление уходит отдельно, даже если у хода нет якоря.
                        if TG_USER_MENTION:
                            reason = collapse_visuals(_notify_reason or "", log_url=_visual_log_url(attention_id))
                            for converted, aio_ents in _formatted_chunks(
                                _mention_markup(TG_USER_MENTION, reason),
                                log_id=attention_id or last_id,
                            ):
                                await _primary_send(delivery, "notify", _tg_send_safe,
                                    config["group_id"], converted, thread_id,
                                    entities=aio_ents, important=True,
                                )
                                await _mirror_send(
                                    orch_name, converted, entities=aio_ents, important=True,
                                )
                        # Флаги гасим только ПОСЛЕ доставки: перегрузка откатывает
                        # курсор и переигрывает строки хода, а сброшенный раньше
                        # времени _notify_reason дал бы на повторе тихую потерю тега —
                        # строка вызова тула во второй раз уже не проиграется.
                        _pending_turn_end_mention = False
                        _notify_reason = None
                    await delivery.finish()
                    if t == "status" and "turn ended" in c:
                        answer_id = attention_id = 0
                if logs:
                    await reads.checkpoint(read_destination(), last_id)
            except _TgDeliveryOverloaded as e:
                last_id = current_log_previous_id
                logger.error(
                    f"Stream backpressure for {orch_name}, retaining cursor "
                    f"{last_id}: {e}"
                )
                _idle_ticks = 0
            except Exception as e:
                logger.error(f"Stream error for {orch_name}: {e}")
                _idle_ticks = 0
            finally:
                _active_read_streams.discard(stream_task)
            if stream_task in _draining_streams:
                return
            # Poll faster when active, slow down when idle to save CPU on long-running idle sessions
            await asyncio.sleep(2 if _idle_ticks < 3 else 5)
    finally:
        _poll_conn.close()


async def _get_limits_usage() -> dict:
    from app.models import is_provider_disabled
    from app.provider_safety import get_antigravity_cooldown
    from app.quota_gate import quota_policy
    import app.routes.system as system_mod
    from app.routes.system import (
        _antigravity_headroom,
        _antigravity_quota_decisions,
        _get_card_usage,
        _quota_observation_from_cache,
    )

    if not is_provider_disabled("antigravity"):
        hydrate = getattr(system_mod, "hydrate_antigravity_quota", None)
        if callable(hydrate):
            try:
                hydrate()
            except Exception as exc:
                logger.warning("Antigravity quota hydration skipped (%s)", type(exc).__name__)
        refresh_agy = getattr(system_mod, "_refresh_antigravity_usage", None)
        if callable(refresh_agy):
            try:
                await refresh_agy()
            except Exception as exc:
                logger.warning("Antigravity quota refresh skipped (%s)", type(exc).__name__)

    data = await _get_card_usage()
    agy_gate = {}
    if not is_provider_disabled("antigravity"):
        obs = _quota_observation_from_cache()
        agy_gate = {
            key: {"state": decision.state, "headroom_pp": _antigravity_headroom(decision)}
            for _, _, key, _, decision in _antigravity_quota_decisions(
                obs["providers"], obs["observed_at_by_provider"],
                now=time.time(), policy=quota_policy(),
                activity_by_provider=obs.get("activity_by_provider"),
            )
        }
    return {
        **data,
        "antigravity_gate": agy_gate,
        "antigravity_cooldown": get_antigravity_cooldown(),
    }


async def _is_limits_owner(msg: types.Message) -> bool:
    user_id = getattr(getattr(msg, "from_user", None), "id", None)
    return await _limits_owner_id(user_id)


async def _limits_owner_id(user_id: int | None) -> bool:
    group_id = config.get("group_id")
    if not bot or not group_id or type(user_id) is not int or user_id <= 0:
        return False
    try:
        member = await bot.get_chat_member(group_id, user_id)
    except Exception as e:
        logger.warning("TG /limits owner lookup failed: %s", type(e).__name__)
        return False
    return member.status == "creator"


def _to_utc_datetime(raw) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _format_limits_message_for_chat(usage: dict, *, now: datetime | None = None,
                                    limit: int | None = 1024) -> str:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local_tz = timezone(timedelta(hours=7))

    def _fmt_pct(value: float) -> str:
        return f"{max(0.0, min(100.0, value)):.1f}".rstrip("0").rstrip(".")

    def _reset_countdown(reset: datetime) -> str:
        seconds = int((reset - now).total_seconds())
        if seconds <= 0:
            return "сброс уже наступил"
        minutes_total = max(1, int((seconds + 59) // 60))
        days, minutes_total = divmod(minutes_total, 24 * 60)
        hours, minutes = divmod(minutes_total, 60)
        parts: list[str] = []
        if days:
            parts.append(f"{days} д")
        if hours:
            parts.append(f"{hours} ч")
        if minutes or not parts:
            parts.append(f"{minutes} мин")
        return f"через {' '.join(parts)}"

    # Темп и «сколько окна прошло» считает `app/limits_card.py` — тот же код, что рисует
    # картинку. Иначе подпись и картинка разъезжаются в числах, а спорить будут об одном.
    from app.limits_card import extra_limits, progress_pct, resolve_window_minutes
    from app.limits_card import pace_text as _pace_of

    brief_windows = {}

    def _window_line(label: str, window: dict | None, window_id: str | None = None) -> str:
        if not isinstance(window, dict) or not isinstance(
            window.get("utilization"), (int, float)
        ):
            return f"• {label} — нет данных"

        utilization = float(window["utilization"])
        remaining = 100.0 - utilization
        consumed_text = _fmt_pct(utilization)
        remaining_text = _fmt_pct(remaining)

        reset_value = window.get("resets_at")
        reset = _to_utc_datetime(reset_value)
        if reset is None:
            line = (
                f"• {label} — осталось {remaining_text}%; "
                f"израсходовано {consumed_text}% (окно не указано); сброс не указан"
            )
            brief_windows[line] = f"• {label} — {consumed_text}%"
            return line

        absolute = reset.astimezone(local_tz).strftime("%d.%m.%Y %H:%M UTC+7")
        resolved_window_minutes = resolve_window_minutes(window_id, window)
        progress = progress_pct(reset, resolved_window_minutes, now)
        pace = _pace_of(utilization, reset, resolved_window_minutes, now)
        parts = [f"• {label} — осталось {remaining_text}%; израсходовано {consumed_text}%"]
        if progress is not None:
            parts.append(f"окно ({progress}%)")
        parts.append(f"сброс {absolute}, {_reset_countdown(reset)}")
        parts.append(pace)
        line = "; ".join(parts)
        brief_windows[line] = f"• {label} — {consumed_text}% ↻ {reset.astimezone(local_tz):%d.%m %H:%M}"
        return line

    def _norm_agy_win(win: dict | None, window_id: str | None = None) -> dict | None:
        if not isinstance(win, dict):
            return None
        out = dict(win)
        rem = out.get("remaining_fraction")
        util = out.get("utilization")
        if (not isinstance(util, (int, float)) or isinstance(util, bool)) and isinstance(rem, (int, float)) and not isinstance(rem, bool):
            out["utilization"] = round(max(0.0, min(100.0, (1.0 - float(rem)) * 100.0)), 2)
        if not out.get("resets_at") and out.get("reset_time"):
            out["resets_at"] = out["reset_time"]
        if window_id and not out.get("window_minutes"):
            out["window_minutes"] = 300 if window_id == "five_hour" else 10080
        return out

    disabled = set(usage.get("disabled_providers") or ())
    claude_disabled = bool(disabled & {"claude", "anthropic"})
    codex_disabled = "codex" in disabled
    grok_disabled = "grok" in disabled
    agy_disabled = "antigravity" in disabled

    anthropic = usage.get("anthropic") or {}
    codex = usage.get("codex") or {}
    spark = codex.get("spark") or {}
    lines = ["📊 *Лимиты*"]
    alerts = []

    # Antigravity block at top when present/enabled so Gemini limits lead the message.
    agy_7d = usage.get("antigravity") or {}
    agy_5h = usage.get("antigravity_5h") or {}
    agy_cd = usage.get("antigravity_cooldown")
    agy_gate = usage.get("antigravity_gate") or {}
    norm_g5 = _norm_agy_win(agy_5h.get("gemini-5h"), "five_hour")
    norm_g7 = _norm_agy_win(agy_7d.get("gemini-weekly"), "seven_day")
    norm_arg = _norm_agy_win(agy_7d.get("gemini-argon-wtu-weekly"), "seven_day")
    norm_3p = _norm_agy_win(agy_7d.get("3p-weekly"), "seven_day")
    has_agy = (not agy_disabled) and (
        any(isinstance(_norm_agy_win(v), dict) and isinstance((_norm_agy_win(v) or {}).get("utilization"), (int, float)) for v in agy_7d.values())
        or any(isinstance(_norm_agy_win(v), dict) and isinstance((_norm_agy_win(v) or {}).get("utilization"), (int, float)) for v in agy_5h.values())
        or isinstance(agy_cd, dict)
        or (isinstance(agy_gate, dict) and bool(agy_gate))
    )
    if has_agy:
        def _short_agy(win: dict | None, *, time_fmt: str = "%H:%M") -> str:
            if not isinstance(win, dict) or not isinstance(win.get("utilization"), (int, float)):
                return "нет данных"
            used = float(win["utilization"])
            rem = _fmt_pct(100.0 - used)
            rst = _to_utc_datetime(win.get("resets_at"))
            rst_s = f", сброс {rst.astimezone(local_tz).strftime(time_fmt)}" if rst else ""
            return f"ост. {rem}% (исп. {_fmt_pct(used)}%{rst_s})"

        lines.append(_window_line("Antigravity Gemini 5h", norm_g5, "five_hour"))
        lines.append(_window_line("Antigravity Gemini 7d", norm_g7, "seven_day"))
        lines.append(
            f"• Antigravity Argon 7d — {_short_agy(norm_arg, time_fmt='%d.%m %H:%M')} · "
            f"Claude/3P 7d — {_short_agy(norm_3p, time_fmt='%d.%m %H:%M')}"
        )
        if isinstance(agy_gate, dict):
            gate_parts = []
            for k, v in agy_gate.items():
                if not isinstance(v, dict):
                    continue
                st = v.get("state", "?")
                hp = v.get("headroom_pp")
                gate_parts.append(f"{k}={st}({hp:+.0f}п)" if isinstance(hp, (int, float)) else f"{k}={st}")
        else:
            gate_parts = []
        if isinstance(agy_cd, dict) and agy_cd.get("until_krs"):
            status_tail = f"⛔ cooldown до {agy_cd['until_krs']} КРС"
            if gate_parts:
                status_tail += f" ({', '.join(gate_parts)})"
        elif gate_parts:
            status_tail = f"gate: {', '.join(gate_parts)}"
        else:
            status_tail = "gate: ok"
        lines.append(f"• Antigravity статус — {status_tail}")
        if isinstance(agy_cd, dict) and agy_cd.get("until_krs"):
            alerts.append(lines[-1])

    if not claude_disabled:
        lines.append(_window_line("Claude 5h", anthropic.get("five_hour"), "five_hour"))
        lines.append(_window_line("Claude 7d", anthropic.get("seven_day"), "seven_day"))

    if not codex_disabled:
        codex_primary = codex.get("primary")
        codex_primary_min = (
            resolve_window_minutes(None, codex_primary)
            if isinstance(codex_primary, dict)
            else None
        )
        codex_weekly_only = (
            codex.get("plan_type") == "prolite"
            and isinstance(codex_primary, dict)
            and codex_primary_min is not None
            and codex_primary_min >= 1440
            and codex.get("secondary") is None
        )
        if codex_weekly_only:
            lines.append(_window_line("Codex 7d", codex_primary, "seven_day"))
            if spark:
                lines.append(_window_line("Spark 5h", spark.get("primary"), "five_hour"))
                if isinstance(spark.get("secondary"), dict):
                    lines.append(_window_line("Spark 7d", spark.get("secondary"), "seven_day"))
        else:
            lines.append(_window_line("Codex 5h", codex_primary, "five_hour"))
            lines.append(_window_line("Codex 7d", codex.get("secondary"), "seven_day"))
            lines.append(_window_line("Spark 5h", spark.get("primary"), "five_hour"))
            if isinstance(spark.get("secondary"), dict):
                lines.append(_window_line("Spark 7d", spark.get("secondary"), "seven_day"))

    if not grok_disabled:
        lines.append(_window_line("Grok", (usage.get("grok") or {}).get("primary")))

    if not claude_disabled:
        headroom = usage.get("quota_headroom")
        windows_left = headroom.get("windows_left") if isinstance(headroom, dict) else None
        if (isinstance(windows_left, (int, float))
                and not isinstance(windows_left, bool)
                and math.isfinite(windows_left)
                and windows_left > 0):
            lines.append(f"• Остаток пятичасовых окон в неделе — {windows_left:.2f}")
        else:
            lines.append("• Остаток пятичасовых окон в неделе — курс не измерен: нет истории расхода")
        extra_usage = anthropic.get("extra_usage") or {}
        if extra_usage.get("spend_limit_reached") is True:
            lines.append(
                "• Claude extra usage — лимит расходов достигнут "
                "(базовые окна считаются отдельно)"
            )
            alerts.append(lines[-1])

    groups = extra_limits(usage, now)
    if groups:
        def group_line(group, *, compact=False):
            parts = [group.status] if group.status else []
            for row in group.rows:
                part = f"{row.label} {row.value}"
                if not compact and row.reset:
                    if row.pace:
                        part += f" ({row.pace})"
                    part += f" ↻ {row.reset}"
                parts.append(part)
            return f"• {group.label} — " + " · ".join(parts)

        title = "📊 *Лимиты* · занято, % · ↻ сброс UTC+7"
        text = "\n".join([title, *map(group_line, groups), *lines[1:]])
        if limit is None or _utf16_len(text) <= limit:
            return text
        # Keep whole rows and the live clock. All details remain in the image.
        # Cooldown and spend alerts have no equivalent in the PNG.
        summary = [title, *alerts]
        included = 0
        for group in groups:
            line = group_line(group, compact=True)
            if _utf16_len("\n".join([*summary, line])) > limit - 64:
                break
            summary.append(line)
            included += 1
        remaining = len(groups) - included
        if remaining:
            summary.append(f"… ещё профилей {remaining} · все лимиты на PNG")
        else:
            for line in lines[1:]:
                if line in alerts:
                    continue
                line = brief_windows.get(line, line)
                if _utf16_len("\n".join([*summary, line])) > limit - 32:
                    break
                summary.append(line)
            summary.append("Подробности на PNG")
        return _truncate_utf16("\n".join(summary), limit)

    text = "\n".join(lines)
    if limit is None:
        return text
    if _utf16_len(text) > limit and has_agy:
        compact_agy = [
            "📊 *Лимиты*",
            f"• Antigravity Gemini 5h — {_short_agy(norm_g5, time_fmt='%H:%M КРС')}",
            f"• Antigravity Gemini 7d — {_short_agy(norm_g7, time_fmt='%d.%m %H:%M')}",
        ] + lines[3:]
        text = "\n".join(compact_agy)
    if _utf16_len(text) > limit:
        compact_lines = [line.replace(" UTC+7", "").replace("; темп ok", "") for line in text.splitlines()]
        text = "\n".join(compact_lines)
    if _utf16_len(text) > limit:
        text = _truncate_utf16(text, limit - 3).rstrip() + "..."
    return text

def _live_limits_state() -> dict | None:
    from app.db import kv_get

    try:
        state = json.loads(kv_get(_LIVE_LIMITS_KV_KEY))
    except (TypeError, ValueError):
        return None
    if (not isinstance(state, dict)
            or type(state.get("chat_id")) is not int or state["chat_id"] <= 0
            or type(state.get("message_id")) is not int or state["message_id"] <= 0):
        return None
    return state


def _save_live_limits_state(chat_id: int, message_id: int, next_update: datetime) -> None:
    from app.db import kv_set

    kv_set(_LIVE_LIMITS_KV_KEY, json.dumps({
        "chat_id": chat_id,
        "message_id": message_id,
        "next_update": next_update.astimezone(timezone.utc).isoformat(),
    }))


def _live_limits_caption(usage: dict, *, now: datetime | None = None) -> tuple[str, datetime]:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    next_update = now + timedelta(seconds=_LIVE_LIMITS_INTERVAL_SECONDS)
    krasnoyarsk = ZoneInfo("Asia/Krasnoyarsk")
    updated_text = now.astimezone(krasnoyarsk).strftime("%H:%M")
    next_text = next_update.astimezone(krasnoyarsk).strftime("%H:%M")
    footer = f"\n\n🕒 Обновлено {updated_text} · следующее в {next_text}"
    caption = _format_limits_message_for_chat(usage, now=now, limit=1024 - _utf16_len(footer))
    return caption + footer, next_update


async def _refresh_live_limits_message() -> bool:
    state = _live_limits_state()
    if state is None or bot is None:
        return False
    original_message_id = state["message_id"]
    usage = await _get_limits_usage()
    from app.limits_card import render_limits_card
    from aiogram.types import FSInputFile, InputMediaDocument, InputMediaPhoto

    # A private chat id identifies its recipient. Recheck before exposing any
    # newly configured accounts to a saved message (including after restart).
    if (usage.get("quota_profiles") or usage.get("relay_capacity") or usage.get("openrouter")):
        if not await _limits_owner_id(state["chat_id"]):
            raise PermissionError("Owner access required for live /limits")
    now = datetime.now(timezone.utc)
    caption, next_update = _live_limits_caption(usage, now=now)
    path = await render_limits_card(usage, now=now)
    photo = _fits_photo_limits(path)
    media_type = InputMediaPhoto if photo else InputMediaDocument
    media = media_type(media=FSInputFile(path), caption=caption, parse_mode=None)
    try:
        await bot.edit_message_media(
            chat_id=state["chat_id"],
            message_id=state["message_id"],
            media=media,
        )
    except TelegramBadRequest as e:
        error = str(e).lower()
        if "message is not modified" not in error:
            if not any(term in error for term in (
                "message to edit not found", "message_id_invalid", "message can't be edited",
            )):
                raise
            current = _live_limits_state()
            if (current is None or current["chat_id"] != state["chat_id"]
                    or current["message_id"] != original_message_id):
                return True
            delivery = await _tg_send_file_safe(
                state["chat_id"], path, caption, thread_id=None,
                is_photo=photo, important=True,
            )
            message_id = getattr(delivery, "message_id", None)
            if not isinstance(message_id, int):
                raise RuntimeError("новое сообщение лимитов не доставлено")
            state["message_id"] = message_id
    current = _live_limits_state()
    if (current is None or current["chat_id"] != state["chat_id"]
            or current["message_id"] != original_message_id):
        return True
    _save_live_limits_state(state["chat_id"], state["message_id"], next_update)
    return True


async def _live_limits_loop():
    while True:
        wake = _live_limits_wake
        if wake is None:
            await asyncio.sleep(_LIVE_LIMITS_RETRY_SECONDS)
            continue
        wake.clear()
        try:
            state = _live_limits_state()
        except Exception:
            logger.exception("Could not load saved live /limits message; retrying later")
            await asyncio.sleep(_LIVE_LIMITS_RETRY_SECONDS)
            continue
        if state is None:
            await wake.wait()
            continue
        due = _to_utc_datetime(state.get("next_update"))
        delay = max(0.0, (due - datetime.now(timezone.utc)).total_seconds()) if due else 0.0
        try:
            await asyncio.wait_for(wake.wait(), timeout=delay)
            continue
        except asyncio.TimeoutError:
            pass
        try:
            await _refresh_live_limits_message()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Live /limits refresh failed; retrying later")
            try:
                await asyncio.wait_for(wake.wait(), timeout=_LIVE_LIMITS_RETRY_SECONDS)
            except asyncio.TimeoutError:
                pass


@dp.message.outer_middleware()
async def route_project_channel_message(handler, event, data):
    bindings = tg_project_channels.load_bindings()
    actor_id = getattr(event.from_user, "id", None)
    if tg_project_channels.claim_event(bindings, event.chat.id, actor_id):
        for binding in bindings:
            if (binding.chat_id, binding.thread_id) == (event.chat.id, event.message_thread_id):
                await tg_project_channels.handle_message(event, binding, bot, config)
                break
        return None
    update_id = getattr(data.get("event_update"), "update_id", None)
    if update_id is not None:
        # Keep transport metadata out of model_extra. Unknown Telegram types
        # are identified and serialized from those public fields.
        event = event.model_copy()
        event._bridge_update_id = update_id
    return await handler(event, data)


@dp.callback_query.outer_middleware()
async def isolate_project_channel_callbacks(handler, event, data):
    chat_id = getattr(getattr(event.message, "chat", None), "id", None)
    if tg_project_channels.claim_event(tg_project_channels.load_bindings(), chat_id, event.from_user.id):
        return None
    return await handler(event, data)


@dp.message(F.chat.type == "private", F.text == "/project_id")
async def handle_project_id(msg: types.Message):
    """Let an unbound participant obtain their own numeric ID for owner verification."""
    actor = msg.from_user
    if (actor and not actor.is_bot and actor.id == msg.chat.id
            and not msg.sender_chat and not msg.forward_origin):
        await _tg_send_safe(msg.chat.id, f"Твой Telegram ID — {actor.id}")


@dp.message(F.chat.type == "private", F.text, lambda msg: msg.text and msg.text.strip() == "/limits")
async def handle_limits(msg: types.Message):
    if not await _is_limits_owner(msg):
        await _tg_send_safe(msg.chat.id, "⛔ Нет доступа.", important=False)
        return
    from app.owner_activity import note_owner_activity

    note_owner_activity("telegram_message")

    try:
        usage = await _get_limits_usage()
        now = datetime.now(timezone.utc)
        response, next_update = _live_limits_caption(usage, now=now)
        from app.limits_card import render_limits_card

        path = await render_limits_card(usage, now=now)
        delivery = await _tg_send_file_safe(
            msg.chat.id,
            path,
            response,
            thread_id=None,
            is_photo=True,
            important=True,
        )
        if delivery is None:
            raise RuntimeError("изображение не доставлено")
        message_id = getattr(delivery, "message_id", None)
        if isinstance(message_id, int):
            _save_live_limits_state(msg.chat.id, message_id, next_update)
            if _live_limits_wake is not None:
                _live_limits_wake.set()
        return
    except Exception as e:
        detail = "изображение не доставлено" if str(e) == "изображение не доставлено" else "(без сообщения)"
        error_text = f"❌ /limits: {type(e).__name__}: {detail}"
        if "response" in locals():
            delivery_text = _format_limits_message_for_chat(usage, now=now, limit=None)
            response = f"{error_text}\n{delivery_text}"
        else:
            response = error_text

    await _tg_send_safe(
        msg.chat.id,
        response,
        important=False,
    )


def _is_primary_command_source(msg: types.Message) -> bool:
    chat_id, thread_id = _telegram_source(msg)
    if chat_id != config.get("group_id"):
        return False
    # A mirror may be another thread in the same forum.
    if not thread_id or thread_id in config.get("topics", {}).values():
        return True
    return not any(
        isinstance(mirror, dict) and (mirror.get("chat_id"), mirror.get("topic_id")) == (chat_id, thread_id)
        for mirror in config.get("mirrors", {}).values()
    )


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.text, lambda msg: msg.text and msg.text.strip() == "/restart")
async def handle_restart(msg: types.Message):
    if not _is_primary_command_source(msg):
        return
    thread_id = getattr(msg, "message_thread_id", None)
    paired = thread_id and any(
        tid == thread_id and name in config.get("mirrors", {})
        for name, tid in config.get("topics", {}).items()
    )
    if paired:
        if not await _is_primary_group_owner(msg):
            await msg.reply("⛔ Only the primary group owner can restart from this topic.")
            return
    else:
        member = await msg.chat.get_member(msg.from_user.id)
        if member.status not in ("administrator", "creator"):
            await msg.reply("⛔ Only admins can restart.")
            return
    # Прямой `systemctl` отсюда убивал живые ходы мимо дренажа: мост живёт в ТОМ ЖЕ
    # процессе, поэтому зовём тот же серверный workflow, что и кнопка дашборда (#220 T4).
    # Второго пути рестарта не оставляем — именно из-за него дренаж и обходили бы.
    from app.routes import system

    await msg.reply(
        "🔄 Перезапуск Orchestra: дренаж запущен, ждём живые ходы. "
        "Кого всё-таки разорвало — узнает из своего журнала после старта."
    )
    await system.restart_server()


_TG_MODEL_SWITCH_COMMANDS: dict[str, str] = {
    "gemini": "antigravity/gemini-4-neon-medium",
    "codex": "gpt-6.2-sol",
}
_TG_MODEL_SWITCH_RE = re.compile(
    r"^/(gemini|codex)(?:@([A-Za-z0-9_]+))?$",
    re.IGNORECASE,
)


def _parse_model_switch_command(text: str | None) -> tuple[str, str | None] | None:
    """Parse `/gemini` or `/codex` with optional `@botname` (case-insensitive)."""
    if not isinstance(text, str):
        return None
    match = _TG_MODEL_SWITCH_RE.match(text.strip())
    if not match:
        return None
    return match.group(1).lower(), match.group(2)


async def _is_addressed_to_other_bot(mention: str | None) -> bool:
    if not mention or not bot:
        return False
    me_fn = getattr(bot, "me", None)
    if not callable(me_fn):
        return False
    try:
        me = await me_fn()
    except Exception as exc:
        logger.debug("TG bot.me() check skipped: %s: %s", type(exc).__name__, exc)
        return False
    username = getattr(me, "username", None)
    if isinstance(username, str) and username.strip():
        return mention.casefold() != username.strip().casefold()
    return False


async def _is_primary_group_owner(msg: types.Message) -> bool:
    """True only for the Telegram creator posting inside the primary Orchestra group."""
    group_id = config.get("group_id")
    actor = getattr(msg, "from_user", None)
    user_id = getattr(actor, "id", None)
    if (
        not bot
        or not group_id
        or not _is_primary_command_source(msg)
        or not user_id
        or getattr(actor, "is_bot", False)
        or getattr(msg, "sender_chat", None)
    ):
        return False
    try:
        member = await bot.get_chat_member(group_id, user_id)
    except Exception as exc:
        logger.warning("TG owner lookup failed: %s: %s", type(exc).__name__, exc)
        return False
    return getattr(member, "status", None) == "creator"


async def _reply_command_safe(msg: types.Message, text: str) -> None:
    try:
        reply_fn = getattr(msg, "reply", None)
        if callable(reply_fn):
            await reply_fn(text)
            return
    except Exception as exc:
        logger.warning(
            "TG command reply failed, falling back to send: %s: %s",
            type(exc).__name__,
            exc,
        )
    if bot is None or getattr(msg, "chat", None) is None:
        return
    try:
        await _tg_send_safe(
            msg.chat.id,
            text,
            thread_id=getattr(msg, "message_thread_id", None),
            important=True,
        )
    except Exception as exc:
        logger.warning(
            "TG command fallback send failed: %s: %s",
            type(exc).__name__,
            exc,
        )


def _format_model_switch_error(error: str) -> str:
    text = str(error or "").strip() or "неизвестная ошибка смены модели"
    if text == "cannot change model while running":
        return "агент сейчас работает — дождись завершения хода (cannot change model while running)"
    if text == "cannot change model while compacting":
        return "агент сейчас сжимает контекст — повтори позже (cannot change model while compacting)"
    return text


_PULSE_COMMAND = re.compile(r"^/pulse(?:@([a-zA-Z0-9_]+))?(?:\s+(.*))?$", re.I | re.S)


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.text,
            lambda msg: _PULSE_COMMAND.fullmatch(msg.text.strip()) is not None)
async def handle_pulse(msg: types.Message):
    from app.main import mutating_admission_open
    from app.pulse import chat_command

    match = _PULSE_COMMAND.fullmatch(msg.text.strip())
    if not match or await _is_addressed_to_other_bot(match[1]):
        return
    if not await _is_primary_group_owner(msg):
        return await _reply_command_safe(msg, "Pulse requires the primary group owner.")
    topic = getattr(msg, "message_thread_id", None)
    names = [name for name, tid in config.get("topics", {}).items() if tid == topic]
    if not topic or len(names) != 1:
        return await _reply_command_safe(msg, "Select a project topic for Pulse.")
    command = " ".join((match[2] or "").lower().split())
    if command != "status" and not mutating_admission_open():
        return await _reply_command_safe(msg, "Restart in progress. Retry after startup.")
    try:
        answer = await asyncio.to_thread(chat_command, names[0], command)
    except ValueError as exc:
        answer = str(exc)
    await _reply_command_safe(msg, answer)


@dp.message(
    F.chat.type.in_({"group", "supergroup"}),
    F.text,
    lambda msg: _parse_model_switch_command(msg.text) is not None,
)
async def handle_model_switch(msg: types.Message):
    parsed = _parse_model_switch_command(getattr(msg, "text", None))
    if parsed is None:
        return
    cmd_name, mention = parsed
    if await _is_addressed_to_other_bot(mention):
        return

    if not await _is_primary_group_owner(msg):
        await _reply_command_safe(
            msg,
            "⛔ Нет доступа: переключение модели доступно только владельцу в основной группе.",
        )
        return

    from app.main import mutating_admission_open

    if not mutating_admission_open():
        await _reply_command_safe(
            msg,
            "⏳ Orchestra сейчас перезапускается — повтори команду после запуска.",
        )
        return

    if not _manager:
        await _reply_command_safe(msg, "❌ Orchestra manager не инициализирован.")
        return
    if not getattr(msg, "message_thread_id", None):
        await _reply_command_safe(msg, "⚠️ Отправь команду внутри топика нужного агента.")
        return

    target_raw = _TG_MODEL_SWITCH_COMMANDS[cmd_name]
    try:
        orch_name, session = await _resolve_orch(msg)
    except Exception as exc:
        detail = err_text(exc)
        logger.warning("TG /%s session lookup failed: %s", cmd_name, detail)
        await _reply_command_safe(
            msg,
            f"❌ Не удалось загрузить сессию топика для /{cmd_name}: {detail}",
        )
        return

    if not session:
        if orch_name is None:
            await _reply_command_safe(msg, "⚠️ Этот топик не привязан к агенту Orchestra.")
        return

    scope = getattr(session, "scope", "") or ""
    try:
        from app.models import (
            MODELS,
            ensure_dashboard_visible,
            ensure_hub_worker_allowed,
            resolve_model,
        )

        new_model = resolve_model(target_raw)
        if new_model not in MODELS:
            raise ValueError(f"unknown model: {new_model}")
        display = MODELS.get(new_model, new_model)
        current_model = str(getattr(session, "model", "") or "")
        if current_model == new_model:
            await _reply_command_safe(
                msg,
                f"ℹ️ {orch_name} уже на модели {display} ({new_model}).",
            )
            return
        ensure_hub_worker_allowed(new_model, scope=scope)
        from app.models import scope_gate_kwargs

        # Isolated accounts enforce `allowed_scopes` and pinned scopes enforce
        # `scope_policies`; other routes keep the established gate signature.
        ensure_dashboard_visible(new_model, **scope_gate_kwargs(new_model, scope))
        result = await session.change_model(new_model)
    except Exception as exc:
        detail = err_text(exc)
        logger.warning(
            "TG /%s model switch failed for %s: %s",
            cmd_name,
            orch_name,
            detail,
        )
        await _reply_command_safe(
            msg,
            f"❌ Не удалось переключить {orch_name} на {target_raw}: {detail}",
        )
        return

    if not isinstance(result, dict) or not result.get("ok"):
        raw_error = result.get("error") if isinstance(result, dict) else ""
        detail = _format_model_switch_error(raw_error)
        logger.warning(
            "TG /%s model switch refused for %s: %s",
            cmd_name,
            orch_name,
            raw_error or detail,
        )
        await _reply_command_safe(
            msg,
            f"❌ Не удалось переключить {orch_name} на {new_model}: {detail}",
        )
        return

    if not result.get("changed", True):
        await _reply_command_safe(
            msg,
            f"ℹ️ {orch_name} уже на модели {display} ({new_model}).",
        )
        return

    if (
        not getattr(session, "tg_topic", False)
        and not getattr(session, "is_orchestrator", False)
        and "argon" in current_model.lower()
        and callable(getattr(_manager, "update_session_fields", None))
    ):
        try:
            _manager.update_session_fields(orch_name, scope, tg_topic=True)
        except Exception as exc:
            logger.warning(
                "TG /%s failed to preserve tg_topic for %s: %s",
                cmd_name,
                orch_name,
                err_text(exc),
            )

    topic_updater = getattr(_manager, "tg_topic_updater", None)
    if callable(topic_updater):
        try:
            await topic_updater(orch_name)
        except Exception as exc:
            logger.warning(
                "TG /%s topic update failed for %s: %s",
                cmd_name,
                orch_name,
                err_text(exc),
            )

    from app import quota_queue

    try:
        await quota_queue.release_waiting()
    except Exception:
        logger.exception("quota release after TG model change failed")

    old_model = str(result.get("old_model") or current_model or "")
    if old_model and old_model != new_model:
        await _reply_command_safe(
            msg,
            f"✅ Модель {orch_name} переключена: {old_model} → {display} ({new_model}).",
        )
    else:
        await _reply_command_safe(
            msg,
            f"✅ Модель {orch_name} переключена на {display} ({new_model}).",
        )


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.voice)
async def handle_voice(msg: types.Message):
    orch_name, session = await _resolve_orch(msg)
    if not session:
        return
    t_total = time.monotonic()

    token = await _register_media(msg, session)
    path = await _download_file(msg.voice.file_id, _media_name("voice", ".ogg", msg), msg.voice.file_unique_id)
    tag = _sender_tag(msg)
    if not path:
        await _resolve_media(token, f"{tag}{_forward_meta(msg)}[voice: file too large]")
        return
    if supports_native_audio_input(session):
        total_ms = (time.monotonic() - t_total) * 1000
        logger.info(f"handle_voice native_audio=True total={total_ms:.0f}ms duration={msg.voice.duration}s")
        voice_tag = format_native_voice_tag(path, getattr(msg.voice, "duration", None), source="voice")
        await _resolve_media(token, f"{tag}{_forward_meta(msg)}{voice_tag}")
        return
    text, err = await _transcribe_audio(
        path,
        msg.voice.file_unique_id,
        session_name=session.name,
        scope=session.scope,
    )
    total_ms = (time.monotonic() - t_total) * 1000
    logger.info(f"handle_voice total={total_ms:.0f}ms duration={msg.voice.duration}s")
    if text:
        await _resolve_media(token, f"{tag}{_forward_meta(msg)}[voice: {path} | {text}]")
    elif err:
        await _resolve_media(token, f"{tag}{_forward_meta(msg)}[voice: {path} | ❌ {err}]")
    else:
        await _resolve_media(token, f"{tag}{_forward_meta(msg)}[voice: {path}]")


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.video_note)
async def handle_video_note(msg: types.Message):
    orch_name, session = await _resolve_orch(msg)
    if not session:
        return

    token = await _register_media(msg, session)
    tag = _sender_tag(msg)
    path = await _download_file(msg.video_note.file_id, _media_name("videonote", ".mp4", msg), msg.video_note.file_unique_id)
    if not path:
        await _resolve_media(token, f"{tag}{_forward_meta(msg)}[video_note: file too large]")
        return
    audio_path = path.replace(".mp4", ".ogg") if path.endswith(".mp4") else str(Path(path).with_suffix(".ogg"))
    p = await asyncio.create_subprocess_exec(
        "ffmpeg", "-i", path, "-vn", "-acodec", "libopus", "-y", audio_path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    await p.communicate()
    if p.returncode == 0:
        if supports_native_audio_input(session):
            logger.info(f"handle_video_note native_audio=True duration={getattr(msg.video_note, 'duration', None)}s")
            vnote_tag = format_native_voice_tag(
                audio_path, getattr(msg.video_note, "duration", None),
                source="video_note", companion_video=path,
            )
            await _resolve_media(token, f"{tag}{_forward_meta(msg)}{vnote_tag}")
            return
        text, err = await _transcribe_audio(
            audio_path,
            msg.video_note.file_unique_id,
            session_name=session.name,
            scope=session.scope,
        )
        if text:
            await _resolve_media(token, f"{tag}{_forward_meta(msg)}[video_note: {path} | {text}]")
            return
        if err:
            await _resolve_media(token, f"{tag}{_forward_meta(msg)}[video_note: {path} | ❌ {err}]")
            return
    await _resolve_media(token, f"{tag}{_forward_meta(msg)}[video_note: {path}]")


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.photo)
async def handle_photo(msg: types.Message):
    orch_name, session = await _resolve_orch(msg)
    if not session:
        return

    await _handle_coalesced_media(
        msg,
        session,
        lambda: _download_file(
            msg.photo[-1].file_id,
            _media_name("photo", ".jpg", msg),
            msg.photo[-1].file_unique_id,
        ),
        lambda path: f"[photo: {path}]" if path else "[photo: file too large]",
    )


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.document)
async def handle_document(msg: types.Message):
    orch_name, session = await _resolve_orch(msg)
    if not session:
        return

    doc = msg.document
    ext = os.path.splitext(doc.file_name or "file")[1] or ".bin"
    await _handle_coalesced_media(
        msg,
        session,
        lambda: _download_file(
            doc.file_id,
            doc.file_name or _media_name("doc", ext, msg),
            doc.file_unique_id,
        ),
        lambda path: f"[file: {path} | {doc.file_name}]" if path else f"[file: too large | {doc.file_name}]",
    )


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.video)
async def handle_video(msg: types.Message):
    orch_name, session = await _resolve_orch(msg)
    if not session:
        return

    await _handle_coalesced_media(
        msg,
        session,
        lambda: _download_file(
            msg.video.file_id,
            msg.video.file_name or _media_name("video", ".mp4", msg),
            msg.video.file_unique_id,
        ),
        lambda path: f"[video: {path}]" if path else "[video: file too large]",
    )


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.audio)
async def handle_audio(msg: types.Message):
    orch_name, session = await _resolve_orch(msg)
    if not session:
        return

    name = msg.audio.file_name or _media_name("audio", ".mp3", msg)

    def _audio_tag(path: str | None) -> str:
        if path and supports_native_audio_input(session):
            return format_native_voice_tag(
                path, getattr(msg.audio, "duration", None), source="audio", filename=name,
            )
        return f"[audio: {path} | {name}]" if path else f"[audio: too large | {name}]"

    await _handle_coalesced_media(
        msg,
        session,
        lambda: _download_file(msg.audio.file_id, name, msg.audio.file_unique_id),
        _audio_tag,
    )


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.sticker)
async def handle_sticker(msg: types.Message):
    orch_name, session = await _resolve_orch(msg)
    if not session:
        return
    emoji = msg.sticker.emoji or "?"
    await _send_to_agent(msg, session, f"[sticker: {emoji}]")


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.text)
async def handle_group_message(msg: types.Message):
    orch_name, session = await _resolve_orch(msg)
    if not session:
        return
    reply_prefix = ""
    if msg.reply_to_message and msg.reply_to_message.text:
        quoted = msg.reply_to_message.text[:200]
        reply_prefix = f"> {quoted}\n\n"
    content = f"{reply_prefix}{_forward_meta(msg)}{msg.text}"
    await _send_to_agent(msg, session, content)


def _fallback_payload(msg: types.Message) -> tuple[str, object]:
    content_type = getattr(msg.content_type, "value", msg.content_type) or "unknown"
    payload = getattr(msg, content_type, None) if content_type != "unknown" else None
    if content_type == "unknown":
        extra = {
            key: value
            for key, value in (msg.model_extra or {}).items()
            if value is not None
        }
        if "rich_message" in extra:
            return "rich_message", extra["rich_message"]
        if len(extra) == 1:
            content_type, payload = next(iter(extra.items()))
        elif extra:
            return "+".join(sorted(extra)), extra
    return content_type, payload if payload is not None else msg


def _serialize_fallback_payload(payload: object) -> str:
    model_dump_json = getattr(payload, "model_dump_json", None)
    if model_dump_json:
        return model_dump_json(exclude_none=True, by_alias=True)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


_SERVICE_MESSAGE_TYPES = frozenset(
    content_type.value
    for content_type in (
        ContentType.FORUM_TOPIC_CREATED,
        ContentType.FORUM_TOPIC_EDITED,
        ContentType.FORUM_TOPIC_CLOSED,
        ContentType.FORUM_TOPIC_REOPENED,
        ContentType.GENERAL_FORUM_TOPIC_HIDDEN,
        ContentType.GENERAL_FORUM_TOPIC_UNHIDDEN,
        ContentType.NEW_CHAT_MEMBERS,
        ContentType.LEFT_CHAT_MEMBER,
        ContentType.NEW_CHAT_TITLE,
        ContentType.NEW_CHAT_PHOTO,
        ContentType.DELETE_CHAT_PHOTO,
        ContentType.PINNED_MESSAGE,
        ContentType.MESSAGE_AUTO_DELETE_TIMER_CHANGED,
        ContentType.GROUP_CHAT_CREATED,
        ContentType.SUPERGROUP_CHAT_CREATED,
        ContentType.CHANNEL_CHAT_CREATED,
        ContentType.MIGRATE_TO_CHAT_ID,
        ContentType.MIGRATE_FROM_CHAT_ID,
    )
)


@dp.message()
async def handle_unhandled_message(msg: types.Message):
    content_type, payload = _fallback_payload(msg)
    logger.warning(
        "TG ingress fallback: chat=%s thread=%s message=%s type=%s",
        msg.chat.id,
        msg.message_thread_id,
        msg.message_id,
        content_type,
    )
    if content_type in _SERVICE_MESSAGE_TYPES:
        return
    orch_name, session = await _resolve_orch(msg)
    if not session:
        return
    serialized = _serialize_fallback_payload(payload)
    await _send_to_agent(
        msg,
        session,
        f"{_forward_meta(msg)}[{content_type}] {serialized}",
    )


async def topic_sync_loop():
    while True:
        await asyncio.sleep(30)
        try:
            await ensure_topics()
            await _sync_all_topic_statuses(stabilize=True)
        except Exception as e:
            logger.error(f"Topic sync error: {e}")


class UnmanagedInstanceError(RuntimeError):
    """This Orchestra is not the one systemd runs, so it must not hold the bot token."""


def _unmanaged_instance_reason() -> str | None:
    """Why this process may NOT poll Telegram, or None if it is the canonical instance.

    Telegram serves getUpdates to one consumer per token. Local worker worktrees can
    receive `.env` with the production TG_BRIDGE_TOKEN in it (22 of 42 copies on
    18.08.2026), so any app an agent starts there steals the user's incoming messages
    — #324: 383 TelegramConflictError in one hour from two orphaned instances.

    The canonical instance is the process systemd socket-activates: sd_listen_fds sets
    LISTEN_PID to the pid of the very process systemd EXEC'D. Measured on the live
    service: MainPID 2577299, LISTEN_PID=2577299.

    Presence of the systemd variables proves nothing — a worker's shell inherits
    LISTEN_PID, LISTEN_FDS, NOTIFY_SOCKET, INVOCATION_ID and SYSTEMD_EXEC_PID from the
    service (measured in an agent worktree, all five visible). Only the pid identity
    distinguishes the process that owns them from the processes that inherited them.

    What satisfies this is the DIRECT exec of the interpreter, NOT the `--fd 3` argument:
    an ExecStart of the form `uv run uvicorn … --fd 3` serves HTTP perfectly (fd 3 is
    inherited by the child) while failing this check, because `uv run` forks instead of
    exec'ing. Measured (#324): `uv run` -> LISTEN_PID=2751595 pid=2751601; direct
    interpreter -> 2751602 == 2751602. On this host the direct form comes from the
    untracked drop-in 60-runtime-isolation.conf (#303); deploy/orchestra.service carries
    it too, so the base unit is safe without that drop-in. Changing ExecStart back to a
    wrapper takes the bridge down silently — the log says so, the user's Telegram just
    goes quiet. app/fdstore.py:92 relies on the same identity for agent adoption.
    """
    listen_pid = os.environ.get("LISTEN_PID")
    if not listen_pid:
        return "LISTEN_PID is unset — this process was not socket-activated by systemd"
    if listen_pid != str(os.getpid()):
        return (
            f"LISTEN_PID={listen_pid} does not match this process ({os.getpid()}) — the "
            "value was inherited from the canonical instance, not assigned to this one"
        )
    return None


async def start_bridge(manager):
    global bot, _manager, _live_limits_wake
    reason = _unmanaged_instance_reason()
    if reason is not None:
        raise UnmanagedInstanceError(
            f"TG bridge refused to start: {reason}. Only orchestra.service "
            "(`uvicorn app.main:app --fd 3`, socket-activated) may hold TG_BRIDGE_TOKEN; a "
            "second poller silently swallows the user's Telegram messages (#324). Nothing "
            f"else about this instance is affected. cwd={os.getcwd()}"
        )
    from dotenv import load_dotenv
    load_dotenv()
    await _reset_tg_delivery_state()

    # Wire callbacks regardless of bridge state: handlers no-op while _manager is
    # None, and remove_topics_for_orchs has its own bridge-inactive guard — this
    # preserves the legacy always-callable semantics without session/manager
    # importing tg_bridge.
    from app import session as _session_mod
    _session_mod.on_scope_idle = _on_session_scope_idle
    _session_mod.on_scope_running = _on_session_scope_running
    manager.tg_topics_remover = remove_topics_for_orchs
    manager.tg_topic_updater = sync_session_topic

    load_config()
    token = os.getenv("TG_BRIDGE_TOKEN", "")
    group = int(os.getenv("TG_BRIDGE_GROUP", config.get("group_id", 0)))

    if not token or not group:
        logger.info("TG Bridge disabled (no TG_BRIDGE_TOKEN/TG_BRIDGE_GROUP)")
        return

    config["group_id"] = group
    await reads.startup()
    _manager = manager
    _live_limits_wake = asyncio.Event()
    save_config()

    local_api = os.getenv("TG_LOCAL_API_URL", "")
    if local_api:
        import aiohttp as _aio
        for _attempt in range(10):
            try:
                async with client_session() as _s:
                    async with _s.get(local_api, timeout=_aio.ClientTimeout(total=2)):
                        pass
                break
            except Exception as _e:
                # Без текста ошибки все 10 попыток выглядят одинаково и не говорят,
                # почему Local Bot API не поднимается (порт? proxychains? бинарник?).
                logger.info(
                    f"Waiting for Local Bot API ({_attempt+1}/10): {type(_e).__name__}: {_e}"
                )
                await asyncio.sleep(2)
        from aiogram.client.telegram import TelegramAPIServer
        server = TelegramAPIServer(base=f"{local_api}/bot{{token}}/{{method}}", file=f"{local_api}/file/bot{{token}}/{{path}}")
        from aiogram.client.session.aiohttp import AiohttpSession
        # Дефолт aiogram — 60 с на вызов, и на большом файле его срубает раньше, чем
        # Local Bot API успевает дописать файл на диск: `get_file` для .wav на 494 МБ
        # упал на 60 948 мс, хотя файл уже лежал в `data/tg-bot-api/`. Ждём мы СВОЙ
        # локальный сервер на том же диске, а не сеть Telegram, поэтому бюджет щедрый:
        # цена ожидания — задержка одного сообщения, цена таймаута — потерянный файл.
        session = AiohttpSession(api=server, timeout=1800)
        bot = Bot(token=token, default=DefaultBotProperties(parse_mode=None), session=session)
        logger.info(f"TG Bot using LOCAL API: {local_api}")
    else:
        bot = Bot(token=token, default=DefaultBotProperties(parse_mode=None))

    if uses_libuv():
        bot.session._connector_type = UvloopConnector
    _tasks.append(asyncio.create_task(_safe_polling()))
    _tasks.append(asyncio.create_task(_report_pending_media()))
    _tasks.append(asyncio.create_task(_deferred_startup()))
    _tasks.append(asyncio.create_task(_live_limits_loop()))
    _tasks.append(asyncio.create_task(tg_project_channels.relay_loop(bot, config, _formatted_chunks)))
    if local_api:
        _tasks.append(asyncio.create_task(_bot_api_health_loop(local_api)))
    logger.info(f"TG Bridge started (polling immediate, topics deferred) | group={group}")


async def _deferred_startup():
    try:
        from app.db import get_all_sessions
        await _sync_primary_streams(get_all_sessions())
        await asyncio.sleep(0)
        _ensure_owned_task(
            _bridge_tasks,
            "topic_sync",
            topic_sync_loop,
        )
        await _sync_all_topic_statuses()
        await ensure_topics()
        logger.info(f"TG deferred startup done | topics={len(config['topics'])}")
    except Exception as e:
        logger.error(f"TG deferred startup failed: {e}")


# Poll the local Bot API and log once per sustained outage.
async def _bot_api_health_loop(local_api: str):
    import aiohttp as _aio
    alert_threshold = 3
    fails = 0
    while True:
        await asyncio.sleep(120)
        try:
            async with client_session() as s:
                async with s.get(local_api, timeout=_aio.ClientTimeout(total=5)) as r:
                    if r.status < 500:
                        if fails >= alert_threshold:
                            logger.info("Local Bot API health check recovered")
                        fails = 0
                        continue
        except Exception as error:
            logger.debug("Bot API health probe error: %s", type(error).__name__)
        if fails < alert_threshold:
            fails += 1
            if fails == alert_threshold:
                logger.error("Local Bot API unresponsive after %s consecutive health checks", fails)


# Polling loop with auto-restart — network blips or TG downtime shouldn't kill the bridge permanently
async def _safe_polling():
    while True:
        try:
            logger.info("TG polling started")
            # Uvicorn owns process signals. Aiogram's default handlers overwrite
            # them, so SIGINT would restart only polling instead of stopping Orchestra.
            await dp.start_polling(bot, handle_signals=False)
        except Exception as e:
            logger.error(f"TG polling crashed: {e}, restarting in 10s")
            await asyncio.sleep(10)
        else:
            logger.warning("TG polling exited cleanly, restarting in 5s")
            await asyncio.sleep(5)


async def _report_pending_media():
    """The inbox drain starts before the bot. Send notices only once it is ready."""
    from app import db, restart_inbox

    if bot is None:
        return
    for row in await asyncio.to_thread(restart_inbox.pending):
        if not row["body"].startswith(restart_inbox.MEDIA_FAILURE):
            continue
        try:
            items = json.loads(row["body"].removeprefix(restart_inbox.MEDIA_FAILURE))
            ids = ", ".join(str(item["message_id"]) for item in items)
            notice = (f"⚠️ При перезапуске не удалось обработать вложения из сообщений {ids}. "
                      "Агент их не получил. Пожалуйста, отправьте эти вложения ещё раз.")
            if await db.run_write(restart_inbox.record_media_failure, row, notice):
                result = await _tg_send_safe(row["chat_id"], notice, row["thread_id"] or None,
                                             important=True, retry_ambiguous=False)
                if result is None or result is _TG_UNKNOWN:
                    logger.warning("TG media failure notice unconfirmed for inbox row %s", row["id"])
        except Exception:
            logger.exception("Could not report incomplete media for inbox row %s", row["id"])


def _message_ids(msg):
    return {
        "message_id": getattr(msg, "message_id", None),
        "update_id": getattr(msg, "_bridge_update_id", getattr(msg, "update_id", None)),
        "media_group_id": getattr(msg, "media_group_id", None),
    }


def _park_inbound():
    """Snapshot without yielding so a late download cannot also flush the same input."""
    from app import restart_inbox

    batches = {}
    incomplete = {}

    def add(sid, msg, content, album=()):
        if not sid:
            return
        source = (sid, *_telegram_source(msg))
        if content is None:
            incomplete.setdefault(source, []).append(_message_ids(msg))
            return
        metadata = []
        for item in album or (msg,):
            ids = " ".join(f"{k}={v}" for k, v in _message_ids(item).items() if v is not None)
            metadata.append(f"[Telegram {ids}]")
        batches.setdefault(source, []).append((msg, " ".join(metadata) + "\n" + content))

    for sid, buf in _buffers.items():
        for msg, content, reservation in buf.entries:
            if content is not None or reservation not in buf.downloads:
                add(sid, msg, content, reservation if isinstance(reservation, tuple) else ())
        for token in buf.downloads.values():
            add(sid, token.msg, None)
    for sid, msg in _single_downloads.values():
        add(sid, msg, None)
    for group in _media_groups.values():
        sid = str(getattr(group.session, "id", "") or "")
        for msg in group.downloading.values():
            add(sid, msg, None)
        if group.items:
            messages, content = _album_content(group.items)
            add(sid, messages[0], _sender_tag(messages[0]) + content, messages)
    messages = []
    for (sid, chat, thread), entries in batches.items():
        entries.sort(key=lambda pair: getattr(pair[0], "message_id", 0) or 0)
        messages.append((sid, _batch_body(entries), chat or 0, thread or 0))
    for (sid, chat, thread), items in incomplete.items():
        messages.append((sid, restart_inbox.MEDIA_FAILURE + json.dumps(items), chat or 0, thread or 0))
    if messages:
        restart_inbox.enqueue_many(messages)
    for buf in _buffers.values():
        for token in buf.downloads.values():
            token.consumed = True
    _buffers.clear()
    _single_downloads.clear()
    _media_groups.clear()


async def stop_bridge():
    global bot, _manager, _live_limits_wake
    # unhook so a restarted bridge (or tests) never fire stale callbacks
    from app import session as _session_mod
    _session_mod.on_scope_idle = None
    _session_mod.on_scope_running = None
    if _manager:
        _manager.tg_topics_remover = None
        _manager.tg_topic_updater = None
    _mirror_stopping.update(config.get("mirrors", {}))
    # Give the current row a short chance to record its real result while
    # dispatchers are still running. Never start the next row during drain.
    draining = _active_read_streams.intersection(_stream_tasks.values())
    if draining:
        _draining_streams.update(draining)
        try:
            await asyncio.wait(draining, timeout=0.25)
        finally:
            _draining_streams.difference_update(draining)
    owners = set(_tasks)
    owners.update(_stream_tasks.values())
    owners.update(_topic_status_tasks.values())
    owners.update(_topic_create_tasks.values())
    owners.update(_bridge_tasks.values())
    owners.update(_mirror_tasks.values())
    owners.update(buf.debounce_task for buf in _buffers.values() if buf.debounce_task)
    owners.update(group.timer_task for group in _media_groups.values() if group.timer_task)
    current = asyncio.current_task()
    for task in owners:
        if task is not current and not task.done():
            task.cancel()
    await asyncio.gather(
        *(task for task in owners if task is not current),
        return_exceptions=True,
    )
    _tasks.clear()
    _stream_tasks.clear()
    _topic_status_tasks.clear()
    _topic_status_desired.clear()
    _topic_status.clear()
    _topic_status_last_attempt.clear()
    _topic_create_tasks.clear()
    _bridge_tasks.clear()
    _mirror_tasks.clear()
    _mirror_outboxes.clear()
    _mirror_dropped.clear()
    # Include any timer armed while polling was being cancelled.
    for timer in [b.debounce_task for b in _buffers.values()] + [g.timer_task for g in _media_groups.values()]:
        if timer and not timer.done():
            timer.cancel()
    try:
        try:
            _park_inbound()
        finally:
            await reads.drain_observers()
            await _reset_tg_delivery_state()
            if bot:
                await bot.session.close()
    finally:
        # A handler racing past the unhook must see inactive state even if close fails.
        bot = None
        _manager = None
        _live_limits_wake = None
        _mirror_stopping.clear()


@dp.callback_query(F.data.startswith("acpn:"))
async def native_request_callback(query):
    from app import native_requests,db
    try:
        prefix,rid,choice=query.data.split(":",2)
        message=query.message
        if message is None or message.chat.id!=config.get("group_id"):raise PermissionError("Wrong native request destination")
        member=await bot.get_chat_member(message.chat.id,query.from_user.id)
        if member.status!="creator":raise PermissionError("Native response requires chat owner")
        row=native_requests.get(rid)
        if row is None:raise ValueError("Unknown native request")
        session=db.get_session(row["owner_id"])
        if not session or config.get("topics",{}).get(session["name"])!=message.message_thread_id:
            raise PermissionError("Native request belongs to another topic")
        option=None if choice=="cancel" else row["options"][int(choice)]["optionId"]
        result=native_requests.resolve(rid,owner_id=row["owner_id"],binding=row["binding"],option_id=option,cancel=choice=="cancel")
        await query.answer("Ответ принят")
        return result
    except (ValueError,KeyError,IndexError,PermissionError) as error:
        await query.answer(str(error)[:180],show_alert=True)
        return {"error":str(error)}


async def _acp_wait_for_rate(chat_id):
    state=await _tg_delivery_state_for(chat_id)
    if not await _tg_reserve_rate_slot(chat_id,state,wait_for_slot=True):
        raise RuntimeError("Telegram bridge stopped before native delivery")


async def _acp_send_once(chat_id,text,*,message_thread_id,entities,reply_markup):
    """Exactly one transport attempt; rate admission happens before durable SENDING."""
    try:
        return await bot.send_message(chat_id,text,message_thread_id=message_thread_id,
            entities=entities,reply_markup=reply_markup)
    except TelegramRetryAfter as error:
        loop = asyncio.get_running_loop()
        _tg_flood_until[chat_id] = max(_tg_flood_until.get(chat_id, 0),
            loop.time() + error.retry_after + _TG_RETRY_AFTER_MARGIN)
        raise
