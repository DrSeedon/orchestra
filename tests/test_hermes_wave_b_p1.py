"""Tests for Hermes v1.0.0 Audit Wave B: P1-2 (Hands Off Main) and P1-4 (Telegram Bridge)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import BufferedInputFile, MessageEntity

from app.backend_claude import _classify_bash_payload, _make_pretooluse_hooks, _pretool_output
from app.backend_codex import CodexBackend
from app.backend_grok import GrokBackend
from app.events import MessageProvenance
from app.harness.tools import dispatch as harness_dispatch
from app.session import AgentSession
from app.session_turns import (
    TurnManager,
    _mailbox_provenance,
    is_unattended_provenance,
    should_enforce_unattended_guard,
)
from app.shell_policy import (
    UNATTENDED_STATE_FILE_ENV,
    UNATTENDED_TURN_ENV,
    classify_shell_command,
    codex_wrapper_rule,
    unattended_shell_policy,
    violation_message,
)
from app.tg_rich_markdown import split_utf16_entities, utf16_len


def _utf16_slice(text: str, offset: int, length: int) -> str:
    raw = text.encode("utf-16-le")
    return raw[offset * 2:(offset + length) * 2].decode("utf-16-le")


# ---------------------------------------------------------------------------
# P1-2: "Hands Off Main" Unattended Turn Guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", [
    "git push",
    "git push origin",
    "git push origin main",
    "git push origin master",
    "git push origin HEAD:main",
    "git push origin HEAD:refs/heads/main",
    "git push origin HEAD:refs/heads/master",
    "git push origin :main",
    "git push origin +HEAD:feature",
    "git -C /tmp/repo push origin main",
    "git --git-dir=/tmp/repo/.git push origin main",
    "git --git-dir /tmp/repo/.git --work-tree /tmp/repo push origin master",
    "git push --force origin task-123",
    "git push -f origin task-123",
    "git push -uf origin task-123",
    "git push --force-with-lease origin task-123",
    "git push --all origin",
    "git push --mirror origin",
    "git push --no-verify origin task-123",
    "git commit --no-verify -m 'bypass hooks'",
    "git commit -n -m 'short no-verify'",
    "git commit -an -m 'combined short no-verify'",
    "git -c core.hooksPath=/dev/null commit -m 'hooks bypass'",
    "gh pr merge 123",
    "gh pr merge 123 --squash --auto",
    "gh -R org/repo pr merge 123",
    "gh-clean pr merge 123",
    "gh release create v1.2.3 --notes hi",
    "gh release delete v1.2.3 --yes",
    "gh release upload v1.2.3 dist.tar.gz",
    "gh api -X POST /repos/org/repo/issues",
    "gh api --method PUT /repos/org/repo/pulls/1/merge",
    "gh api --method=PATCH /repos/org/repo/issues/1",
    "gh api -XDELETE /repos/org/repo/releases/1",
    "gh api /repos/org/repo/issues -f title=hi",
    "gh api graphql -f query='mutation { createIssue { id } }'",
    "curl -X POST https://api.github.com/repos/org/repo/issues",
    "curl --request PUT https://api.github.com/repos/org/repo/pulls/1/merge",
    "curl --request=DELETE https://api.github.com/repos/org/repo/releases/1",
    "curl -XPATCH https://api.github.com/repos/org/repo/issues/1",
    "curl -d '{\"body\":\"hi\"}' https://api.github.com/repos/org/repo/issues/1/comments",
    "curl --json '{\"title\":\"x\"}' https://api.github.com/repos/org/repo/issues",
    "bash -c 'git push origin main'",
    "env FOO=1 git --git-dir=/repo/.git push origin main",
    "git push origin main 'unterminated",
    "gh pr merge 42 'unterminated",
])
def test_p1_2_unattended_blocks_shipping_and_bypass_commands(command):
    assert classify_shell_command(command, unattended=True) == "unattended_hands_off_main"
    with unattended_shell_policy(True):
        assert classify_shell_command(command) == "unattended_hands_off_main"


@pytest.mark.parametrize("command", [
    "git status",
    "git diff main..HEAD",
    "git log -n 5 --oneline",
    "git commit -m 'mention -n inside message'",
    "git commit -mnote",
    "git push origin task-V-1405",
    "git push origin HEAD:task-V-1405",
    "gh pr list",
    "gh pr view 42",
    "gh pr checks 42",
    "gh release list",
    "gh release view v1.0.0",
    "gh api /repos/org/repo/pulls",
    "gh api -X GET /repos/org/repo/issues -f state=open",
    "gh api graphql -f query='query { viewer { login } }'",
    "curl https://api.github.com/repos/org/repo/pulls",
    "curl -X GET https://api.github.com/repos/org/repo/pulls",
    "curl -G -d state=open https://api.github.com/repos/org/repo/issues",
    "curl -X POST https://example.com/webhook",
])
def test_p1_2_unattended_allows_safe_read_and_branch_commands(command):
    assert classify_shell_command(command, unattended=True) is None


@pytest.mark.parametrize("command", [
    "git push origin main",
    "git --git-dir=/tmp/repo/.git push origin main",
    "gh pr merge 123",
    "gh release create v1.0.0",
    "gh api -X POST /repos/org/repo/issues",
    "git commit --no-verify -m 'owner requested'",
])
def test_p1_2_owner_triggered_turns_allow_normal_commands(command):
    assert classify_shell_command(command, unattended=False) is None
    assert classify_shell_command(command) is None


def test_p1_2_env_and_state_file_activate_unattended_mode(tmp_path, monkeypatch):
    monkeypatch.setenv(UNATTENDED_TURN_ENV, "1")
    assert classify_shell_command("git push origin main") == "unattended_hands_off_main"
    monkeypatch.delenv(UNATTENDED_TURN_ENV)
    assert classify_shell_command("git push origin main") is None

    flag_file = tmp_path / "unattended.flag"
    monkeypatch.setenv(UNATTENDED_STATE_FILE_ENV, str(flag_file))
    assert classify_shell_command("git push origin main") is None
    flag_file.write_text("1\n", encoding="utf-8")
    assert classify_shell_command("git push origin main") == "unattended_hands_off_main"
    flag_file.unlink()
    assert classify_shell_command("git push origin main") is None


@pytest.mark.parametrize("provenance", [
    MessageProvenance(origin="background_task", senders=("cron-1",), subtype="cron"),
    MessageProvenance(origin="background_task", senders=("job-1",), subtype="cron_command"),
    MessageProvenance(origin="background_task", senders=("job-1",), subtype="cron_command_timeout"),
    MessageProvenance(origin="background_task", senders=("timer",), subtype="timer", ref="t-1"),
    MessageProvenance(origin="platform", senders=("github",), subtype="webhook"),
    MessageProvenance(origin="platform", senders=("external",), subtype="inbox_event"),
])
def test_p1_2_turn_manager_guards_unattended_workers_never_orchestrators(provenance):
    worker = AgentSession(id="w-1", name="watchdog-luna", scope="s", cwd="/tmp", is_orchestrator=False)
    orch = AgentSession(id="o-1", name="orchestra-cto", scope="s", cwd="/tmp", is_orchestrator=True)

    assert is_unattended_provenance(provenance) is True
    assert should_enforce_unattended_guard(worker, provenance) is True
    # CRITICAL INVARIANT: Orchestrators keep standing autonomous P0-P2 approval.
    assert should_enforce_unattended_guard(orch, provenance) is False

    assert worker._turns.begin_turn_shell_policy(provenance) is True
    assert worker._unattended_turn is True
    assert worker._turns.evaluate_shell_policy("git push origin main") == "unattended_hands_off_main"
    assert worker._turns.evaluate_shell_policy("gh pr merge 10") == "unattended_hands_off_main"

    assert orch._turns.begin_turn_shell_policy(provenance) is False
    assert orch._unattended_turn is False
    assert orch._turns.evaluate_shell_policy("git push origin main") is None
    assert orch._turns.evaluate_shell_policy("gh pr merge 10") is None

    worker._turns.publish_turn_finished()
    assert worker._unattended_turn is False
    assert worker._turns.evaluate_shell_policy("git push origin main") is None


def test_p1_2_owner_and_orchestrator_task_turns_on_worker_stay_allowed():
    worker = AgentSession(id="w-2", name="worker-sol", scope="s", cwd="/tmp", is_orchestrator=False)
    owner_prov = MessageProvenance(origin="user", senders=("user",), subtype="telegram")
    agent_prov = MessageProvenance(origin="agent", senders=("orchestra-cto",))

    assert worker._turns.begin_turn_shell_policy(owner_prov, owner_initiated=True) is False
    assert worker._turns.evaluate_shell_policy("git push origin main") is None

    assert worker._turns.begin_turn_shell_policy(agent_prov, owner_initiated=False) is False
    assert worker._turns.evaluate_shell_policy("git push origin main") is None


def test_p1_2_mailbox_provenance_preserves_unattended_inbox_trigger():
    queued = [
        {
            "id": 10,
            "provenance": MessageProvenance(origin="platform", senders=("mail-hook",), subtype="inbox_event"),
        }
    ]
    prov = _mailbox_provenance(queued)
    assert prov.orig_subtype == "inbox_event"
    worker = AgentSession(id="w-3", name="worker-mail", scope="s", cwd="/tmp", is_orchestrator=False)
    assert should_enforce_unattended_guard(worker, prov) is True


@pytest.mark.asyncio
async def test_p1_2_claude_grok_harness_and_codex_enforce_unattended_guard(tmp_path, monkeypatch):
    # 1. Claude PreToolUse hook
    unattended_state = {"active": True}
    hook = _make_pretooluse_hooks(
        _classify_bash_payload,
        is_unattended=lambda: unattended_state["active"],
    )[0].hooks[0]
    denied = await hook({"tool_input": {"command": "git push origin main"}})
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "unattended_hands_off_main" in denied["hookSpecificOutput"]["permissionDecisionReason"]
    assert violation_message("unattended_hands_off_main") in _pretool_output("unattended_hands_off_main")[
        "hookSpecificOutput"
    ]["permissionDecisionReason"]

    unattended_state["active"] = False
    allowed = await hook({"tool_input": {"command": "git push origin main"}})
    assert allowed["hookSpecificOutput"].get("permissionDecision") is None

    # 2. Grok permission gate
    grok = GrokBackend(model="grok-4.5", cwd="/tmp")
    grok._write = AsyncMock()
    grok._unattended_turn = True
    await grok._answer_server_request(
        "req-1",
        {
            "method": "session/request_permission",
            "params": {
                "toolCall": {
                    "toolCallId": "tool-gh",
                    "title": "Bash",
                    "rawInput": {"command": "gh pr merge 7"},
                },
                "options": [
                    {"kind": "allow-once", "optionId": "allow"},
                    {"kind": "reject-once", "optionId": "reject"},
                ],
            },
        },
    )
    assert grok._write.await_args.args[0]["result"]["outcome"]["optionId"] == "reject"

    # 3. Harness bash dispatch via ContextVar (without touching app/harness/*)
    with unattended_shell_policy(True):
        out, _ = await harness_dispatch("bash", {"command": "gh release create v9.9.9"}, "/tmp")
    assert out == violation_message("unattended_hands_off_main")

    # 4. Codex wrapper + state file sync via TurnManager
    monkeypatch.setattr("app.backend_codex._CODEX_HOME_ROOT", tmp_path / "managed-codex")
    codex = CodexBackend(
        model="gpt-6-luna",
        cwd="/tmp",
        mcp_servers={"orchestra": {"command": "python", "args": [], "env": {"ORCHESTRA_SESSION_ID": "sess-u"}}},
    )
    home = codex._prepare_codex_home()
    assert (home / "policy-bin" / "git").is_file()
    env = codex._build_env()
    assert env[UNATTENDED_STATE_FILE_ENV] == str(home / "unattended.flag")
    assert not (home / "unattended.flag").exists()

    worker = AgentSession(id="w-codex", name="cron-luna", scope="s", cwd="/tmp", is_orchestrator=False)
    worker._backend = codex
    worker._turns.begin_turn_shell_policy(
        MessageProvenance(origin="background_task", senders=("cron-1",), subtype="cron")
    )
    assert (home / "unattended.flag").exists()
    assert (
        codex_wrapper_rule(
            "git push origin main",
            [("/usr/lib/codex", ["codex", "app-server", "--stdio"])],
            unattended=True,
        )
        == "unattended_hands_off_main"
    )
    worker._turns.publish_turn_finished()
    assert not (home / "unattended.flag").exists()


# ---------------------------------------------------------------------------
# P1-4: Telegram UTF-16 entity-preserving split, >8 chunks .md, album coalescing
# ---------------------------------------------------------------------------


def test_p1_4_utf16_entity_preserving_split_with_cyrillic_emoji_and_spanning_entities():
    from app import tg_bridge as tb

    # Build a rich Markdown payload > 4096 UTF-16 units with Cyrillic, surrogate-pair emoji,
    # and spanning bold, text_link, inline code, blockquote, and fenced Python code block.
    intro = (
        "🚀 Привет, **важный отчёт** с 🟢 `inline_code_token` и "
        "[документацией](https://example.com/spec).\n\n"
        "> Короткая цитата для проверки blockquote.\n\n"
    )
    long_bold_body = "Кириллица 🚀 и жирный текст для проверки переноса границ чанков. " * 25
    long_link_label = "Длинная ссылка с эмодзи 🦜 на спецификацию проекта " * 15
    long_code = "\n".join(f"def step_{i:03d}():  # шаг {i} 🚀\n    return {i}" for i in range(60))
    long_quote = "\n".join(f"> Цитата строки {i} 🟡 с **выделением**" for i in range(45))

    raw = (
        intro
        + f"**{long_bold_body.strip()}**\n\n"
        + f"[{long_link_label.strip()}](https://example.com/spec)\n\n"
        + f"```python\n{long_code}\n```\n\n"
        + long_quote
    )

    converted, original_ents = tb._md_entities(raw)
    assert utf16_len(converted) > tb.TG_MSG_LIMIT
    assert original_ents

    chunks = tb._formatted_chunks(raw)
    assert len(chunks) >= 2

    all_types = set()
    pre_languages = []
    link_urls = []
    for chunk_text, chunk_ents in chunks:
        c_u16 = utf16_len(chunk_text)
        assert 0 < c_u16 <= tb.TG_MSG_LIMIT
        assert chunk_ents is not None and len(chunk_ents) > 0
        for ent in chunk_ents:
            assert 0 <= ent.offset < c_u16
            assert ent.length > 0
            assert ent.offset + ent.length <= c_u16
            # Verify exact UTF-16 slice decodes cleanly (no split surrogate pairs)
            piece = _utf16_slice(chunk_text, ent.offset, ent.length)
            assert len(piece) > 0
            all_types.add(ent.type)
            if ent.type == "pre":
                pre_languages.append(ent.language)
            if ent.type == "text_link":
                link_urls.append(ent.url)

    assert {"bold", "code", "text_link", "pre", "blockquote", "expandable_blockquote"} <= all_types
    assert all(lang == "python" for lang in pre_languages)
    assert all(url == "https://example.com/spec" for url in link_urls)


def test_p1_4_spanning_entities_close_and_reopen_across_exact_chunk_boundary():
    # Synthetic exact boundary test for bold + code + pre + expandable_blockquote + text_link
    prefix = "🚀 Тест " * 10  # surrogate pairs before spanning entities
    span_body = ("слово 🚀 " * 30).strip()
    text = prefix + span_body
    p_u16 = utf16_len(prefix)
    b_u16 = utf16_len(span_body)

    entities = [
        MessageEntity(type="expandable_blockquote", offset=0, length=utf16_len(text)),
        MessageEntity(type="bold", offset=p_u16, length=b_u16),
        MessageEntity(type="text_link", offset=p_u16, length=b_u16, url="https://example.org/doc"),
        MessageEntity(type="pre", offset=p_u16, length=b_u16, language="bash"),
    ]

    chunks = split_utf16_entities(text, entities, limit=160)
    assert len(chunks) >= 2
    for idx, (chunk_text, chunk_ents) in enumerate(chunks):
        c_u16 = utf16_len(chunk_text)
        assert c_u16 <= 160
        assert chunk_ents
        by_type = {e.type: e for e in chunk_ents}
        assert "expandable_blockquote" in by_type
        assert by_type["expandable_blockquote"].offset == 0
        assert by_type["expandable_blockquote"].length == c_u16
        if idx > 0:
            # Spanning entities re-open cleanly at offset 0 of subsequent chunks
            assert by_type["bold"].offset == 0
            assert by_type["text_link"].offset == 0
            assert by_type["text_link"].url == "https://example.org/doc"
            assert by_type["pre"].offset == 0
            assert by_type["pre"].language == "bash"


@pytest.mark.asyncio
async def test_p1_4_over_8_chunks_sends_teaser_plus_md_document_while_8_stays_inline(monkeypatch):
    from app import tg_bridge as tb

    sent_texts = []
    sent_docs = []

    async def fake_tg_send_safe(chat_id, text, thread_id=None, entities=None, important=False, **kwargs):
        sent_texts.append({"chat_id": chat_id, "text": text, "thread_id": thread_id, "entities": entities})
        return SimpleNamespace(message_id=len(sent_texts))

    async def fake_mirror_send(orch_name, text, entities=None, *, important=False):
        return True

    async def fake_send_document(chat_id, document, caption=None, message_thread_id=None):
        sent_docs.append({
            "chat_id": chat_id,
            "document": document,
            "caption": caption,
            "thread_id": message_thread_id,
        })
        return SimpleNamespace(message_id=999)

    async def fake_tg_call_safe(chat_id, call_factory, **kwargs):
        return await call_factory()

    monkeypatch.setattr(tb, "_tg_send_safe", fake_tg_send_safe)
    monkeypatch.setattr(tb, "_mirror_send", fake_mirror_send)
    monkeypatch.setattr(tb, "_tg_call_safe", fake_tg_call_safe)
    monkeypatch.setattr(tb, "bot", SimpleNamespace(send_document=fake_send_document))
    monkeypatch.setattr(tb, "TG_MAX_INLINE_CHUNKS", 8)

    # Case 1: Exactly 8 chunks -> sent inline, NO .md document
    block = ("**Заголовок секции**\n" + ("Строка отчёта с данными и метриками 1234567890.\n" * 60))
    eight_chunk_md = "\n\n".join(f"## Секция {i}\n{block}" for i in range(8))
    chunks_8 = tb._formatted_chunks(eight_chunk_md)
    # Trim/tune to guarantee <= 8 chunks and > 4 chunks
    while len(chunks_8) > 8:
        eight_chunk_md = eight_chunk_md.rsplit("## Секция ", 1)[0].rstrip()
        chunks_8 = tb._formatted_chunks(eight_chunk_md)
    assert 2 <= len(chunks_8) <= 8

    res_inline = await tb._send_formatted_response(
        -1001, f"💬\n{eight_chunk_md}", 42, orch_name="orch", raw_markdown=eight_chunk_md,
    )
    assert res_inline["mode"] == "inline"
    assert len(sent_texts) == res_inline["chunks"]
    assert len(sent_docs) == 0

    # Case 2: >8 chunks -> concise teaser + complete raw .md document
    sent_texts.clear()
    sent_docs.clear()
    huge_md = "\n\n".join(f"## Раздел {i}\n**Важно:** {block}" for i in range(14))
    assert len(tb._formatted_chunks(f"💬\n{huge_md}")) > 8

    res_doc = await tb._send_formatted_response(
        -1001,
        f"💬\n{huge_md}",
        42,
        orch_name="orch",
        raw_markdown=huge_md,
        filename_prefix="orch_response_77",
    )
    assert res_doc["mode"] == "document"
    assert res_doc["chunks"] > 8
    assert len(sent_texts) == 1
    assert len(sent_docs) == 1

    teaser = sent_texts[0]
    assert len(teaser["text"]) <= tb.TG_MD_TEASER_MAX_CHARS + 200
    assert res_doc["filename"] in teaser["text"]
    assert teaser["entities"]  # formatted teaser retains entities

    doc_call = sent_docs[0]
    doc_file = doc_call["document"]
    assert isinstance(doc_file, BufferedInputFile)
    assert doc_file.filename.endswith(".md")
    assert doc_file.data.decode("utf-8") == huge_md
    assert doc_call["thread_id"] == 42


@pytest.mark.asyncio
async def test_p1_4_incoming_album_coalesces_3_photos_into_1_turn_and_single_has_zero_delay(monkeypatch):
    from app import tg_bridge as tb

    tb._media_groups.clear()
    tb._buffers.clear()
    monkeypatch.setattr(tb, "MEDIA_GROUP_COALESCE_SEC", 0.05)
    monkeypatch.setattr(tb, "DEBOUNCE_SEC", 0)

    session = SimpleNamespace(id="sess-album", name="orch", scope="s")
    delivered_turns = []

    async def fake_manager_send(sid, combined, *, provenance, **_kw):
        delivered_turns.append((sid, combined, provenance))

    monkeypatch.setattr(tb, "_manager", SimpleNamespace(send=fake_manager_send, get=lambda sid: session))
    monkeypatch.setattr(tb, "_resolve_orch", AsyncMock(return_value=("orch", session)))
    monkeypatch.setattr("app.main.mutating_admission_open", lambda: True)

    async def fake_download(file_id, filename, unique_id=""):
        # Make photo 1 slower than photo 3 to verify ordering by message_id & waiting on pending downloads
        if file_id == "fid-1":
            await asyncio.sleep(0.03)
        return f"/uploads/{file_id}.jpg"

    monkeypatch.setattr(tb, "_download_file", fake_download)

    def make_photo_msg(mid: int, fid: str, *, caption: str | None = None, group_id: str | None = None):
        return SimpleNamespace(
            message_id=mid,
            date=None,
            chat=SimpleNamespace(id=-100500),
            message_thread_id=77,
            from_user=SimpleNamespace(id=1, first_name="Owner", last_name=None),
            photo=[SimpleNamespace(file_id=fid, file_unique_id=f"u-{fid}")],
            caption=caption,
            media_group_id=group_id,
            forward_origin=None,
            forward_date=None,
        )

    # 1. Send 3-photo album concurrently -> must produce ONE combined turn
    m1 = make_photo_msg(101, "fid-1", caption="Посмотри три скриншота", group_id="alb-999")
    m2 = make_photo_msg(102, "fid-2", caption=None, group_id="alb-999")
    m3 = make_photo_msg(103, "fid-3", caption="И третий отдельно", group_id="alb-999")

    await asyncio.gather(
        tb.handle_photo(m1),
        tb.handle_photo(m2),
        tb.handle_photo(m3),
    )
    # Wait for coalescing window + debounce flush
    await asyncio.sleep(0.15)

    assert len(delivered_turns) == 1
    sid, combined, prov = delivered_turns[0]
    assert sid == "sess-album"
    assert prov.origin == "user"
    assert "[album: 3 items]" in combined
    assert "/uploads/fid-1.jpg" in combined
    assert "/uploads/fid-2.jpg" in combined
    assert "/uploads/fid-3.jpg" in combined
    assert combined.index("fid-1.jpg") < combined.index("fid-2.jpg") < combined.index("fid-3.jpg")
    assert "Посмотри три скриншота" in combined
    assert "И третий отдельно" in combined

    # 2. Single message WITHOUT media_group_id must have ZERO added delay even if coalesce window is huge
    monkeypatch.setattr(tb, "MEDIA_GROUP_COALESCE_SEC", 5.0)
    direct_calls = []

    async def capture_send_to_agent(msg, sess, content):
        direct_calls.append((msg.message_id, content))

    monkeypatch.setattr(tb, "_send_to_agent", capture_send_to_agent)

    t0 = time.monotonic()
    single_photo = make_photo_msg(201, "fid-single", caption="Одиночное фото", group_id=None)
    await tb.handle_photo(single_photo)
    single_text = SimpleNamespace(
        message_id=202,
        chat=SimpleNamespace(id=-100500),
        message_thread_id=77,
        from_user=SimpleNamespace(id=1, first_name="Owner", last_name=None),
        text="Обычный текст",
        reply_to_message=None,
        forward_origin=None,
        forward_date=None,
    )
    await tb.handle_group_message(single_text)
    elapsed = time.monotonic() - t0

    assert elapsed < 0.25  # zero album coalescing wait (would be >= 5.0s if delayed)
    assert [mid for mid, _ in direct_calls] == [201, 202]
    assert "[photo: /uploads/fid-single.jpg]\nОдиночное фото" in direct_calls[0][1]
    assert "Обычный текст" in direct_calls[1][1]
