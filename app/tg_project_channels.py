"""Allowlisted project topics on the existing Telegram bot.

A project topic supports delegated requests and an optional text relay.
Telegram group membership is the visibility boundary. Topic IDs route events
inside an already private project group.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re
import uuid
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.events import MessageProvenance
from app.publication_secrets import HUB_SECRET_SHAPES, literal_rules, safe_text

logger = logging.getLogger(__name__)
BINDINGS_PATH = Path(__file__).resolve().parents[1] / "data" / "tg-project-channels.json"
PROVENANCE = "telegram_project_channel"
OWNER_PROVENANCE = "telegram_project_owner"
_PROJECT_INGRESS = frozenset({PROVENANCE, OWNER_PROVENANCE})
Slug = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
Label = Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[^\r\n]+$")]
PositiveId = Annotated[int, Field(strict=True, gt=0)]


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: uuid.UUID
    scope: Annotated[str, Field(pattern=r"^/\S")]
    chat_id: Annotated[int, Field(strict=True, lt=0)]
    thread_id: Annotated[int, Field(strict=True, gt=1)]
    owner_id: PositiveId
    access_mode: Literal["allowlist", "members"] = "allowlist"
    operators: dict[Label, PositiveId] = Field(default_factory=dict, max_length=10)
    label: Label
    enabled_after: PositiveId
    targets: dict[Slug, Label] = Field(min_length=1, max_length=20)
    symptoms: dict[Slug, Label] = Field(min_length=1, max_length=20)
    statuses: dict[Slug, Label] = Field(min_length=1, max_length=20)
    mirror_from_log_id: Annotated[int, Field(strict=True, ge=0)] | None = None

    @property
    def revision(self) -> str:
        return hashlib.sha256(self.model_dump_json(exclude={"mirror_from_log_id"}).encode()).hexdigest()

    @property
    def principal(self) -> str:
        return f"telegram:project:{self.revision}"


def load_bindings() -> tuple[Binding, ...]:
    try:
        rows = json.loads(BINDINGS_PATH.read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            raise ValueError("bindings array required")
        bindings = tuple(Binding.model_validate(item) for item in rows)
        if (len({(b.chat_id, b.thread_id) for b in bindings}) != len(bindings)
                or len({b.session_id for b in bindings}) != len(bindings)):
            raise ValueError("duplicate destination or session")
        for binding in bindings:
            operator_ids = set(binding.operators.values())
            if (len(operator_ids) != len(binding.operators) or binding.owner_id in operator_ids
                    or (binding.access_mode == "allowlist" and not operator_ids)):
                raise ValueError("ambiguous participant")
        return bindings
    except FileNotFoundError:
        return ()
    except (OSError, ValueError, ValidationError):
        logger.warning("Project Telegram configuration rejected")
        return ()


def session_binding(session_id: str, scope: str) -> Binding | None:
    return next((b for b in load_bindings() if str(b.session_id) == session_id and b.scope == scope), None)


def project_target(binding: Binding) -> dict | None:
    from app import db

    row = db.get_session(str(binding.session_id))
    if (row and row["scope"] == binding.scope and row.get("is_orchestrator")
            and row["status"] != "archived"):
        return row
    return None


def protected_destination(binding: Binding, bridge_config: dict) -> bool:
    return binding.chat_id != bridge_config.get("group_id") and all(
        binding.chat_id != mirror.get("chat_id")
        for mirror in bridge_config.get("mirrors", {}).values()
    )


def claim_event(bindings: tuple[Binding, ...], chat_id: int | None, actor_id: int | None) -> bool:
    return any(chat_id == b.chat_id or actor_id in b.operators.values() for b in bindings)


def allowed_message(message, binding: Binding) -> bool:
    actor = message.from_user
    return bool(
        message.chat.id == binding.chat_id and message.chat.type == "supergroup"
        and message.message_thread_id == binding.thread_id and message.is_topic_message
        and actor and not actor.is_bot and not message.sender_chat and not message.forward_origin
        and not message.is_automatic_forward
        and message.text and int(message.date.timestamp()) >= binding.enabled_after
        and (binding.access_mode == "members" or actor.id == binding.owner_id
             or actor.id in binding.operators.values())
    )


def _current_member(member, user_id: int) -> bool:
    return member.user.id == user_id and not member.user.is_bot and (
        member.status in {"creator", "administrator", "member"}
        or (member.status == "restricted" and member.is_member)
    )


async def _verified_group(bot, binding: Binding) -> bool:
    chat, owner, me = await asyncio.gather(
        bot.get_chat(binding.chat_id),
        bot.get_chat_member(binding.chat_id, binding.owner_id),
        bot.me(),
    )
    if (chat.id != binding.chat_id or chat.type != "supergroup" or not chat.is_forum
            or chat.username or chat.active_usernames or chat.linked_chat_id
            or not me.is_bot or me.id in {binding.owner_id, *binding.operators.values()}
            or not _current_member(owner, binding.owner_id)
            or owner.status not in {"creator", "administrator"}):
        return False
    bot_member = await bot.get_chat_member(binding.chat_id, me.id)
    if bot_member.user.id != me.id or bot_member.status != "administrator":
        return False
    if binding.access_mode == "members":
        return True
    operators = list(binding.operators.values())
    count, *members = await asyncio.gather(
        bot.get_chat_member_count(binding.chat_id),
        *(bot.get_chat_member(binding.chat_id, user_id) for user_id in operators),
    )
    return count == len(operators) + 2 and all(
        _current_member(member, user_id) and member.status == "member"
        for member, user_id in zip(members, operators, strict=True)
    )


def _delivery_id(binding: Binding, incident: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{binding.principal}:{incident}"))


def _actor_label(binding: Binding, actor_id: int) -> str:
    if actor_id == binding.owner_id:
        return "Владелец проекта"
    return next((alias for alias, user_id in binding.operators.items() if user_id == actor_id),
                f"Участник Telegram {actor_id}")


async def _accept(
    binding: Binding, target: dict, actor: str, message_id: int, action: str, *, owner_text: bool = False,
):
    body = action if owner_text else (
        f"[Проектный Telegram «{binding.label}», событие #{message_id}] {actor}: {action}.\n"
        "Используй только разрешённую проектом диагностику без изменений оборудования, "
        "публикаций, доступа или настроек. Событие передаёт наблюдение или запрос проверки "
        "и не заменяет разрешение владельца на изменения. "
        "Для ответа в проектную тему вызови publish_project_status. "
        f"Доступные коды статусов: {', '.join(binding.statuses)}."
    )
    task = target.get("task_id") or ""
    generation = (
        f"session={target['id']}|task={task}|branch={target.get('branch') or ''}|"
        f"needs_switch={int(bool(target.get('needs_switch')))}"
    )
    from app import message_deliveries

    return await message_deliveries.accept_message_delivery(
        delivery_id=_delivery_id(binding, message_id), source_principal=binding.principal,
        source_name=actor, source_scope=binding.scope, target_session_id=target["id"],
        target_name=target["name"], target_scope=target["scope"], target_task_id=task,
        target_generation=generation, message=body, rendered_message=body,
        provenance=MessageProvenance(
            origin="user" if owner_text else "platform",
            senders=("user",) if owner_text else (actor,),
            subtype=OWNER_PROVENANCE if owner_text else PROVENANCE, ref=binding.revision,
        ),
    )


def _command(binding: Binding, text: str) -> tuple[str, str] | None:
    parts = text.split(maxsplit=4)
    if not parts:
        return None
    if parts[0] != "/project":
        if binding.access_mode == "members" and not parts[0].startswith("/"):
            return "event", "новое обращение в проектном топике; для выбора диагностики предложи /project"
        return None
    if len(parts) == 1:
        targets = ", ".join(binding.targets)
        symptoms = ", ".join(binding.symptoms)
        return "help", (
            "/project report <объект> <симптом> — сообщить о сбое\n"
            "/project check <объект> — запустить диагностику\n"
            "/project window <объект> — подтвердить доступность объекта для проверки\n"
            "/project recovered <объект> — сообщить, что работа восстановилась\n"
            "/project status — последний опубликованный статус\n"
            f"Объекты: {targets}\nСимптомы: {symptoms}"
        )
    if parts == ["/project", "status"]:
        return "status", ""
    if len(parts) < 3 or parts[2] not in binding.targets:
        return None
    target = binding.targets[parts[2]]
    verb = parts[1]
    if len(parts) == 4 and verb == "report" and parts[3] in binding.symptoms:
        return "event", f"сбой на объекте «{target}», {binding.symptoms[parts[3]]}"
    if len(parts) != 3:
        return None
    actions = {
        "check": f"запрошена диагностика объекта «{target}»",
        "window": f"участник подтверждает рабочее окно для проверки объекта «{target}»",
        "recovered": f"участник сообщает, что объект «{target}» снова работает; проверь результат",
    }
    return ("event", actions[verb]) if verb in actions else None


async def _send(bot, binding: Binding, text: str, entities=None, reply_to: int | None = None) -> None:
    from aiogram.types import LinkPreviewOptions, ReplyParameters

    if session_binding(str(binding.session_id), binding.scope) != binding:
        raise ValueError("project Telegram binding changed")
    await bot.send_message(
        binding.chat_id, text, message_thread_id=binding.thread_id,
        entities=entities, protect_content=True, link_preview_options=LinkPreviewOptions(is_disabled=True),
        reply_parameters=ReplyParameters(message_id=reply_to) if reply_to is not None else None,
    )


async def handle_message(message, binding: Binding, bot, bridge_config: dict) -> None:
    if bot is None or not protected_destination(binding, bridge_config) or not allowed_message(message, binding):
        return
    try:
        text = message.text.strip()
        first, _, rest = text.partition(" ")
        if first.startswith("/project@"):
            username = (await bot.me()).username or ""
            if first.partition("@")[2].casefold() != username.casefold():
                return
            text = "/project" + (f" {rest}" if rest else "")
        owner_text = (
            binding.mirror_from_log_id is not None and message.from_user.id == binding.owner_id
            and bool(text) and not text.startswith("/")
        )
        command = ("event", text) if owner_text else _command(binding, text)
        if command is None:
            return
        if not await _verified_group(bot, binding) or session_binding(str(binding.session_id), binding.scope) != binding:
            return
        if binding.access_mode == "members":
            actor_id = message.from_user.id
            member = await bot.get_chat_member(binding.chat_id, actor_id)
            if not _current_member(member, actor_id):
                return
        kind, text = command
        if kind == "status":
            from app import db

            text = await asyncio.to_thread(db.kv_get, binding.principal, "Статус пока не опубликован.")
        elif kind == "event":
            target = await asyncio.to_thread(project_target, binding)
            if target is None:
                text = "Оркестратор проекта недоступен. Событие не принято."
            else:
                actor = _actor_label(binding, message.from_user.id)
                receipt, status = await _accept(
                    binding, target, actor, message.message_id, text, owner_text=owner_text,
                )
                if status == 202 and receipt.get("delivery_state") not in {
                    "FAILED_BEFORE_SUBMIT", "DELIVERY_UNKNOWN_ORPHANED", "CANCELLED",
                }:
                    if owner_text or (binding.mirror_from_log_id is not None and not message.text.lstrip().startswith("/")):
                        return
                    text = f"Событие #{message.message_id} · {actor}: {text}."
                else:
                    text = "Доставка события оркестратору не подтверждена."
        await _send(bot, binding, text, reply_to=message.message_id)
    except Exception as error:
        logger.warning("Project Telegram message failed: %s", type(error).__name__)


async def publish_status(
    binding: Binding, bot, bridge_config: dict, status: str,
    incident: int | None, address: str | None,
) -> None:
    if status not in binding.statuses or (address is not None and address not in binding.operators):
        raise ValueError("unknown project status or recipient")
    if bot is None or not protected_destination(binding, bridge_config) or not await _verified_group(bot, binding):
        raise ValueError("project group is unavailable")
    if incident is not None:
        from app import message_deliveries

        row = await asyncio.to_thread(message_deliveries._row, _delivery_id(binding, incident))
        if not row or row["source_principal"] != binding.principal or row["target_session_id"] != str(binding.session_id):
            raise ValueError("incident not found")
    prefix = f"Оркестратор · {binding.label}"
    if incident is not None:
        prefix += f" · событие #{incident}"
    text = f"{prefix}\n{binding.statuses[status]}"
    entities = None
    if address is not None:
        text = f"{address},\n{text}"
        from aiogram.types import MessageEntity

        entities = [MessageEntity(type="text_link", offset=0, length=len(address.encode("utf-16-le")) // 2,
                                  url=f"tg://user?id={binding.operators[address]}")]
    from app import db

    await _send(bot, binding, text, entities=entities, reply_to=incident)
    await asyncio.to_thread(db.kv_set, binding.principal, text)


# The topic gets the user-facing transcript. Platform notices, files, tool
# output and project-side inputs already printed by Telegram have no relay.
_ATTACHMENT = re.compile(r"\[(?:voice|photo|video|video_note|document|audio|file|image):[^\]]*\]", re.I)
_PRIVATE_LINK = re.compile(
    r"(?:sandbox:|file:|tg://)[^\s<>]+|"
    r"https?://t\.me/(?:c/|\+)[^\s<>]+|"
    r"(?:https?://[^\s/<>]+)?/(?:api/(?:files?|uploads|artifacts)|data/uploads)/[^\s<>]+",
    re.I,
)
_SECRET_MARKER = re.compile(r"\[secret [^\]]*\]")


def _relay_text(row: dict, rules: list[tuple[str, str]]) -> str | None:
    from app.secret_mask import mask_secrets
    from app.user_message_display import user_message_display_content

    kind, origin = row["type"], row["origin"]
    subtype = row["origin_detail"].get("subtype")
    if subtype in _PROJECT_INGRESS:
        return None
    if kind == "user_message" and origin == "user":
        prefix = "👤"
        body = user_message_display_content(row)
    elif kind == "text" and origin in {"unknown", "user"}:
        prefix = "💬"
        body = row["content"] or ""
    else:
        return None
    if not body.strip():
        return None
    body = _ATTACHMENT.sub("[Вложение в личной переписке]", body)
    body = _PRIVATE_LINK.sub("[Приватная ссылка скрыта]", body)
    body = safe_text(body, rules)
    for _, pattern in HUB_SECRET_SHAPES:
        body = pattern.sub("[redacted]", body)
    body = _SECRET_MARKER.sub("[redacted]", mask_secrets(body))
    return f"{prefix}\n{body}"


def _mirror_cursor_key(binding: Binding) -> str:
    identity = f"{binding.session_id}|{binding.scope}|{binding.chat_id}|{binding.thread_id}"
    return "telegram:project:mirror:" + hashlib.sha256(identity.encode()).hexdigest()


def _relay_batch(binding: Binding) -> list[tuple[int, str | None]]:
    from app import db

    cursor = max(binding.mirror_from_log_id or 0, int(db.kv_get(_mirror_cursor_key(binding), "0")))
    with db._conn() as conn:
        rows = conn.execute(
            """SELECT id, ts, type, content, origin, origin_detail FROM logs
               WHERE session_id=? AND id>? AND type IN ('text', 'user_message')
               ORDER BY id LIMIT 40""",
            (str(binding.session_id), cursor),
        ).fetchall()
    if not rows:
        return []
    rules = literal_rules(binding.scope)
    return [(row["id"], _relay_text(db._decode_log_provenance(dict(row)), rules)) for row in rows]


def _relay_chunks(format_chunks, text: str, log_id: int):
    if "```" not in text and "~~~" not in text:
        return format_chunks(text)
    # Keep one-argument formatters usable without retrying a failed conversion.
    try:
        inspect.signature(format_chunks).bind(text, log_id=log_id)
    except (TypeError, ValueError):
        from app.tg_rich_markdown import collapse_visuals

        return format_chunks(collapse_visuals(text))
    return format_chunks(text, log_id=log_id)


async def relay_project_text(bot, binding: Binding, bridge_config: dict, format_chunks) -> None:
    if binding.mirror_from_log_id is None or not protected_destination(binding, bridge_config):
        return
    if not await asyncio.to_thread(project_target, binding):
        return
    rows = await asyncio.to_thread(_relay_batch, binding)
    if any(text is not None for _, text in rows) and not await _verified_group(bot, binding):
        return
    for log_id, text in rows:
        if text is not None:
            for chunk, entities in _relay_chunks(format_chunks, text, log_id):
                await _send(bot, binding, chunk, entities=entities)
        from app import db

        await asyncio.to_thread(db.kv_set, _mirror_cursor_key(binding), str(log_id))


async def relay_loop(bot, bridge_config: dict, format_chunks) -> None:
    while True:
        for binding in load_bindings():
            if binding.mirror_from_log_id is None:
                continue
            try:
                async with asyncio.timeout(30):
                    await relay_project_text(bot, binding, bridge_config, format_chunks)
            except Exception as error:
                logger.warning("Project Telegram transcript relay failed: %s", type(error).__name__)
        await asyncio.sleep(2)
