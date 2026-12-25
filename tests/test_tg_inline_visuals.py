"""Offline Telegram rendering and delivery of dashboard visual fences."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

from app import db, tg_bridge as tg, tg_project_channels as channels
from app.tg_rich_markdown import collapse_visuals, telegram_rich_fallback, utf16_len
from tests.test_tg_mirror_full_sync import MIRROR, PRIMARY, bridge, row  # noqa: F401
from tests.test_tg_project_channels import project  # noqa: F401


ORIGIN = "https://dash.example.test"
NO_LINK = "↗️ Интерактивно в веб-дашборде Orchestra"
CHART = '```chart title="QQ-plot" desc="Y ~ N(0,1)"\n{"series":["PAYLOAD"]}\n```'
WIDGET = '~~~html-widget\n<title>Noise</title><div>PAYLOAD</div>\n~~~'


@pytest.mark.parametrize(("fence", "summary"), [
    (CHART, "📊 График: QQ-plot\nY ~ N(0,1)"),
    ('```chart title="Mean of `x`"\nPAYLOAD\n```', "📊 График: Mean of `x`"),
    ('~~~~echarts\r\n{"title":{"text":"QQ","subtext":"Low"}}\r\n~~~~~', "📊 График: QQ\nLow"),
    ('```widget title="Effect" height=400\n<title>Ignored</title>'
     '<meta content="F &amp; p" name="description">\n```', "⚡ Виджет: Effect\nF & p"),
    (WIDGET, "⚡ Виджет: Noise"),
])
def test_standalone_visual_before_fast_paths(fence, summary, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", ORIGIN + "/")
    assert tg._md_entities(fence, log_id=51) == (
        f"{summary}\n↗️ Интерактивно в дашборде: {ORIGIN}/#log=51", [],
    )


def test_literal_title_and_desc_survive_entities_and_converter_failure(monkeypatch):
    title = "p_adj < 0.05 [CI 95%] F(2,57)*"
    desc = "# **A** :ok[foo] [test](x) | $x$"
    source = f'~~~chart title="{title}" desc="{desc}"\nPAYLOAD\n~~~'
    assert tg._md_entities(source) == (f"📊 График: {title}\n{desc}\n{NO_LINK}", [])
    monkeypatch.setenv("PUBLIC_BASE_URL", ORIGIN)

    def fail(_):
        raise ValueError("synthetic conversion failure")

    monkeypatch.setattr(tg, "md_convert", fail)
    text, entities = tg._md_entities(source, log_id=27)
    assert not entities and "PAYLOAD" not in text
    assert r"p\_adj \< 0.05 \[CI 95%\] F(2,57)\*" in text
    assert text.endswith(f"{ORIGIN}/#log=27")


@pytest.mark.parametrize("source", [
    '```chart\n{"series": ["PAYLOAD"]',
    '~~~~echarts title="broken\nPAYLOAD\n~~~',
    '```chart\n{"title":{"text":["PAYLOAD"]}}\n```',
    '```chart\n' + "[" * 1500 + "PAYLOAD" + "]" * 1500 + '\n```',
    '~~~widget\n<title>PAYLOAD',
    '```html-widget\n<div>PAYLOAD</div>\n```',
])
def test_malformed_or_truncated_fence_never_dumps_source(source):
    summary = telegram_rich_fallback(source)
    heading = "⚡ Интерактивный виджет" if "widget" in source else "📊 Интерактивный график"
    assert summary == f"{heading}\n{NO_LINK}"


def test_unclosed_quoted_block_keeps_following_line_separate():
    url = f"{ORIGIN}/#log=27"
    text = collapse_visuals("> ~~~chart\n> PAYLOAD\nafter", log_url=url)
    assert "PAYLOAD" not in text and text.endswith(f"{url}\nafter")


def test_ast_preserves_ordinary_code_and_surrounding_markup():
    ordinary = (
        "Example `~~~chart` and ```chart title=\"value\"```\n\n"
        "````markdown\n" + CHART + "\n````\n"
        "```html\n<title>example</title>\n```\n"
        "~~~chartjs\nordinary\n~~~\n\n    ```widget\n    code\n    ```"
    )
    assert collapse_visuals(ordinary) == ordinary
    source = (
        "🧪 :ok[ready]\n\n> [!note]\n> ~~~echarts\n"
        '> {"title":{"text":"Квантиль"},"data":"PAYLOAD"}\n> ~~~\n\n'
        "- ```widget\n  <div>PAYLOAD</div>\n  ```\n\n"
        "| Key | Value |\n|---|---|\n| low | 10 |\n\n**end**"
    )
    text, entities = tg._md_entities(source)
    assert "PAYLOAD" not in text and "🟢 ready" in text and "Заметка" in text
    assert "📊 График: Квантиль" in text and "⚡ Интерактивный виджет" in text
    assert "low" in text and "10" in text and text.endswith("end")
    assert any(e.type == "bold" and e.offset == utf16_len(text[:-3]) for e in entities)


@pytest.mark.parametrize("origin", [
    "", "http://dash.example.test", "https://user@dash.example.test", "https://dash.example.test/path",
    "https://dash.example.test?q=1", "https://dash.example.test/#bad", "https://127.0.0.1",
    "https://localhost", "https://bad host.example.test", "https://dash.example.test:bad",
])
def test_missing_or_untrusted_origin_does_not_make_link(monkeypatch, origin):
    monkeypatch.setenv("PUBLIC_BASE_URL", origin)
    text, _ = tg._formatted_chunks(CHART, log_id=71)[0]
    assert text.endswith(NO_LINK) and "http" not in text and "#log" not in text


@pytest.mark.parametrize("log_id", [None, 0, -1, True, "bad"])
def test_origin_alone_is_insufficient(monkeypatch, log_id):
    monkeypatch.setenv("PUBLIC_BASE_URL", ORIGIN)
    text, _ = tg._formatted_chunks(WIDGET, log_id=log_id)[0]
    assert text.endswith(NO_LINK) and "http" not in text and "PAYLOAD" not in text


@pytest.mark.parametrize("markdown", [True, False])
def test_expandable_body_is_collapsed_before_truncation(monkeypatch, markdown):
    monkeypatch.setenv("PUBLIC_BASE_URL", ORIGIN)
    text, entities = tg._expandable_message(
        "🧪", WIDGET.replace("PAYLOAD", "PAYLOAD" * 3000), markdown=markdown, log_id=7,
    )
    assert "PAYLOAD" not in text and text.endswith(f"{ORIGIN}/#log=7")
    assert entities[0].offset == 3 and entities[0].length == utf16_len(text) - 3


@pytest.mark.asyncio
async def test_inline_and_error_stream_share_safe_topic_and_mirror_output(bridge, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", ORIGIN)
    await bridge.stream([
        row(11, "text", CHART.replace("PAYLOAD", "PAYLOAD" * 50000)),
        row(12, "error", "~~~widget\n<div>PAYLOAD"),
    ])
    for dest in (PRIMARY, MIRROR):
        reply, error = bridge.events[dest]
        assert reply[0] == error[0] == "send"
        assert "QQ-plot" in reply[1] and reply[1].endswith(f"{ORIGIN}/#log=11")
        assert "Интерактивный виджет" in error[1] and error[1].endswith(f"{ORIGIN}/#log=12")
        assert "PAYLOAD" not in reply[1] + error[1]


@pytest.mark.asyncio
async def test_teaser_and_actual_markdown_bytes_in_topic_and_mirror(bridge, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", ORIGIN)
    monkeypatch.setattr(tg, "TG_MAX_INLINE_CHUNKS", 1)
    prose = "\n**Report**\n" + "detail 🌟\n" * 520
    await bridge.stream([row(33, "text", CHART + prose + WIDGET)])
    for dest in (PRIMARY, MIRROR):
        teaser, document = bridge.events[dest]
        assert teaser[0] == "send" and document[0] == "document" and document[2].endswith(".md")
        assert "PAYLOAD" not in teaser[1] + document[1]
        assert f"{ORIGIN}/#log=33" in teaser[1]
        assert document[1].count(f"{ORIGIN}/#log=33") == 2
        assert prose in document[1] and not document[1].startswith("💬")


@pytest.mark.asyncio
async def test_direct_outbox_collapses_before_plain_text_cutoff(bridge, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", ORIGIN)
    result = await tg.send_text_to_tg(WIDGET.replace("PAYLOAD", "PAYLOAD" * 1000), scope="", sender="orch-a")
    assert result["ok"]
    await asyncio.wait_for(tg._mirror_outboxes["orch-a"].join(), 2)
    for dest in (PRIMARY, MIRROR):
        message, = bridge.events[dest]
        assert message[1] == f"⚡ Виджет: Noise\n{NO_LINK}"


@pytest.mark.asyncio
async def test_rejected_entities_retry_only_the_collapsed_text(bridge, monkeypatch):
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    failure = TelegramBadRequest(method=SendMessage(chat_id=PRIMARY[0], text="test"), message="entities")
    send = AsyncMock(side_effect=[failure, object()])
    monkeypatch.setattr(tg.bot, "send_message", send)
    await tg._send_formatted_response(PRIMARY[0], "**Report**\n" + CHART, PRIMARY[1], log_id=4)
    first, retry = send.await_args_list
    assert first.kwargs["entities"] and retry.kwargs["entities"] is None
    assert first.args[1] == retry.args[1] and retry.args[1].endswith(NO_LINK)
    assert "PAYLOAD" not in retry.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("separate_body", [False, True])
async def test_document_uses_its_own_collapsed_source(bridge, monkeypatch, separate_body):
    monkeypatch.setenv("PUBLIC_BASE_URL", ORIGIN)
    monkeypatch.setattr(tg, "TG_MAX_INLINE_CHUNKS", 1)
    prose = "detail\n" * 800
    raw = WIDGET + "\n" + prose if separate_body else None
    await tg._send_formatted_response(
        PRIMARY[0], "💬\n" + CHART + "\n" + prose, PRIMARY[1], log_id=5, raw_markdown=raw,
    )
    teaser, document = bridge.events[PRIMARY]
    assert "QQ-plot" in teaser[1] and "PAYLOAD" not in document[1]
    assert document[1].startswith("⚡ Виджет: Noise" if separate_body else "📊 График: QQ-plot")
    assert document[1].endswith(f"{ORIGIN}/#log=5\n{prose}")


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_project_relay_scopes_links_to_their_rows_and_preserves_cursor(project, monkeypatch, legacy):
    original, bot, config = project
    binding = original.model_copy(update={"mirror_from_log_id": 0})
    config.write_text(f"[{binding.model_dump_json()}]")
    monkeypatch.setenv("PUBLIC_BASE_URL", ORIGIN)
    monkeypatch.setattr(channels, "literal_rules", lambda scope: [])
    ids = [
        db.add_log(str(binding.session_id), datetime.now(timezone.utc), "text", content)
        for content in ("plain", CHART, WIDGET)
    ]

    def plain(text):
        return [(text, None)]

    formatter = plain if legacy else tg._formatted_chunks
    for _ in range(2):
        await channels.relay_project_text(bot, binding, tg.config, formatter)
    calls = bot.send_message.await_args_list
    assert len(calls) == 3 and calls[0].args[1] == "💬\nplain"
    for call, log_id in zip(calls[1:], ids[1:], strict=True):
        assert call.args[0] == binding.chat_id and call.kwargs["message_thread_id"] == binding.thread_id
        assert call.kwargs["protect_content"] and "PAYLOAD" not in call.args[1]
        assert call.args[1].endswith(NO_LINK if legacy else f"{ORIGIN}/#log={log_id}")
