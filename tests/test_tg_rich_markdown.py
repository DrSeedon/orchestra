import pytest
from telegramify_markdown import convert

from app.tg_rich_markdown import telegram_rich_fallback


@pytest.mark.parametrize(
    ("kind", "prefix"),
    [
        ("ok", "🟢 "), ("green", "🟢 "), ("err", "🔴 "), ("red", "🔴 "),
        ("warn", "🟡 "), ("amber", "🟡 "), ("info", ""), ("blue", ""),
        ("violet", ""), ("accent", ""), ("grad", ""), ("muted", ""),
    ],
)
def test_badges_convert_to_telegram_text_and_entities(kind, prefix):
    source = f"Метрика 🚀 :{kind}[A_B]"
    text, entities = convert(telegram_rich_fallback(source))

    assert text == f"Метрика 🚀 {prefix}A_B"
    if kind == "muted":
        assert entities == []
    else:
        bold, = entities
        assert bold.type == "bold"
        assert bold.offset == len(f"Метрика 🚀 {prefix}".encode("utf-16-le")) // 2
        assert bold.length == 3


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("64.5%", "64.5%"), ("64.5", "64.5%"), ("64.50% | 7d", "64.5% · 7d"),
        ("-1%", "0%"), ("150", "100%"), (".5", "0.5%"), ("unknown", "unknown"),
    ],
)
def test_progress_is_compact_text(label, expected):
    assert convert(telegram_rich_fallback(f":bar[{label}]")) == (expected, [])


@pytest.mark.parametrize(
    ("marker", "heading"),
    [
        ("oK", "🟢 Успех"), ("err", "🔴 Ошибка"), ("warn", "🟡 Предупреждение"),
        ("info", "ℹ️ Сведения"), ("tip", "💡 Совет"), ("NOTE", "ℹ️ Заметка"),
        ("WARNING", "🟡 Предупреждение"), ("IMPORTANT", "❗ Важно"),
        ("CAUTION", "🔴 Осторожно"),
    ],
)
def test_callout_default_header_and_nested_body(marker, heading):
    source = f"> [!{marker}]\n> - **Metric :ok[PASS]** \n> - :bar[5% | 7d]"
    text, entities = convert(telegram_rich_fallback(source))
    assert text.startswith(heading + "\n")
    assert "Metric 🟢 PASS" in text
    assert "5% · 7d" in text
    assert {entity.type for entity in entities} == {"bold", "blockquote"}


def test_code_spans_and_fences_are_preserved_byte_for_byte():
    code = (
        "``проба ` :err[raw]``\r\n\r\n"
        "````md\r\n```\r\n> [!warn]\r\n:ok[raw]\r\n````\r\n\r\n"
        "> ~~~md\r\n> > [!err]\r\n> :grad[raw]\r\n> ~~~\r\n\r\n"
        "    > [!ok]\r\n    :bar[99%]\r\n"
    )
    source = "> [!ok] Итог\r\n> :ok[PASS]\r\n\r\n" + code + "\r\n:warn[Риск]"
    assert telegram_rich_fallback(source) == "> 🟢 **Итог**\r\n> 🟢 **PASS**\r\n\r\n" + code + "\r\n🟡 **Риск**"


def test_open_fence_and_multiline_inline_code_match_telegram_parser():
    source = "До :info[число]\n\n``текст\n:ok[код]``\n\n~~~md\n:grad[raw]\n> [!warn]"
    expected = "До **число**\n\n``текст\n:ok[код]``\n\n~~~md\n:grad[raw]\n> [!warn]"
    assert telegram_rich_fallback(source) == expected


def test_custom_callout_title_and_literal_label():
    source = "> [!ok] Итог проверки\n> :ok[<img src=x onerror=alert(1)>]"
    text, entities = convert(telegram_rich_fallback(source))
    assert text == "🟢 Итог проверки\n🟢 <img src=x onerror=alert(1)>"
    assert [entity.type for entity in entities] == ["bold", "bold", "blockquote"]


def test_inline_code_inside_semantic_badge_renders_cleanly():
    source = ":muted[Дока `yookassa.ru` и `@yookassa_hack_dev_bot`.]"
    converted = telegram_rich_fallback(source)
    assert converted == "Дока `yookassa.ru` и `@yookassa_hack_dev_bot`."
    text, entities = convert(converted)
    assert text == "Дока yookassa.ru и @yookassa_hack_dev_bot."
    assert [entity.type for entity in entities] == ["code", "code"]


def test_bold_inside_badges_and_callout_titles_never_leaks_asterisks():
    source = "> [!ok] **MVP собран и бьёт в `https://example.com`!**\n> :ok[**46/46 PASS**]"
    converted = telegram_rich_fallback(source)
    text, entities = convert(converted)
    assert "**" not in text
    assert "MVP собран и бьёт в https://example.com!" in text
    assert "🟢 46/46 PASS" in text
