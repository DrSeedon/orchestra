import pytest
from telegramify_markdown import convert, markdownify

from app.tg_rich_markdown import telegram_rich_fallback


@pytest.mark.parametrize(
    ("kind", "prefix"),
    [
        ("ok", "🟢 "), ("green", "🟢 "), ("good", "🟢 "), ("success", "🟢 "), ("pass", "🟢 "),
        ("err", "🔴 "), ("red", "🔴 "), ("bad", "🔴 "), ("fail", "🔴 "), ("error", "🔴 "), ("danger", "🔴 "), ("crit", "🔴 "),
        ("warn", "🟡 "), ("amber", "🟡 "), ("warning", "🟡 "), ("yellow", "🟡 "),
        ("info", ""), ("blue", ""),
        ("violet", ""), ("accent", ""), ("purple", ""),
        ("grad", ""),
        ("muted", ""), ("gray", ""), ("grey", ""),
    ],
)
def test_badges_convert_to_telegram_text_and_entities(kind, prefix):
    source = f"Метрика 🚀 :{kind}[A_B]"
    text, entities = convert(telegram_rich_fallback(source))

    assert text == f"Метрика 🚀 {prefix}A_B"
    if kind in {"muted", "gray", "grey"}:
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
        ("CAUTION", "🔴 Осторожно"), ("ViOlEt", "🟣 Важно"), ("MUTED", "⚪ Нейтрально"),
    ],
)
def test_callout_default_header_and_nested_body(marker, heading):
    source = f"> [!{marker}]\n> - **Metric :ok[PASS]** \n> - :bar[5% | 7d]"
    text, entities = convert(telegram_rich_fallback(source))
    assert text.startswith(heading + "\n")
    assert "Metric 🟢 PASS" in text
    assert "5% · 7d" in text
    assert {entity.type for entity in entities} == {"bold", "blockquote"}


def test_muted_callout_in_telegram_bridge_and_plain_fallback(monkeypatch):
    from app import tg_bridge

    source = (
        "> [!MuTeD] 4. Example <literal> `🔧`\r\n"
        "> **Quoted** [Docs](https://example.test/)\r\n\r\nOutside"
    )
    prefix = "🧪\n"
    text, entities = tg_bridge._md_entities(source, base_offset=3)
    quote = "⚪ 4. Example <literal> 🔧\nQuoted Docs"
    assert text == quote + "\n\nOutside"
    encoded = (prefix + text).encode("utf-16-le")
    spans = []
    for entity in entities:
        start = 2 * entity.offset
        end = start + 2 * entity.length
        spans.append((entity.type, encoded[start:end].decode("utf-16-le")))
    assert spans == [
        ("code", "🔧"),
        ("bold", "4. Example <literal> 🔧"),
        ("bold", "Quoted"),
        ("text_link", "Docs"),
        ("blockquote", quote),
    ]

    def conversion_failed(_text):
        raise ValueError("synthetic converter failure")

    monkeypatch.setattr(tg_bridge, "md_convert", conversion_failed)
    expected = source.replace(
        "> [!MuTeD] 4. Example <literal> `🔧`", r"> ⚪ **4. Example \<literal\> `🔧`**",
    )
    assert tg_bridge._md_entities(source) == (expected, [])


def test_muted_callout_only_rewrites_known_quote_headers():
    literal = (
        "Inline [!muted] and `> [!violet]`\n\n"
        "> [!unknown] Title\n> [!muted] inside an existing quote\n\n"
        "> \\[!muted] Escaped\n\n"
        "\\> [!violet] Escaped quote\n\n"
        "> [!muted]tight\n\n"
        "> [!muted-extra] Unknown\n\n"
        "> `[!muted]`\n\n"
        "> ```md\n> > [!muted] Fenced\n> ```\n\n"
        "    > [!violet] Indented code"
    )
    assert telegram_rich_fallback(literal) == literal
    source = "> Ordinary quote\r> > [!muted]\r> > Nested\r\r> [!violet] End"
    assert telegram_rich_fallback(source) == "> Ordinary quote\r> > ⚪ **Нейтрально**\r> > Nested\r\r> 🟣 **End**"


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


@pytest.mark.parametrize(
    ("token", "value"),
    [
        (":bar[4.3% | 7d]", "4.3% · 7d"),
        ("`:bar[4.3% | 7d]`", "4.3% · 7d"),
        (r":bar[4.3% \| 7d]", "4.3% · 7d"),
        (":ok[A | B]", "🟢 A | B"),
        (":badge[A | B]", ":badge[A | B]"),
        (":Other_2-x[A|B|C]", ":Other_2-x[A|B|C]"),
        (r"\:ok[A | B]", ":ok[A | B]"),
        (r":badge[A \| B]", ":badge[A | B]"),
        ("`literal :ok[A | B]`", "literal :ok[A | B]"),
        (":ok[`A | B`]", "🟢 A | B"),
        (":bar[4.3% | `7d | 1d`]", "4.3% · 7d | 1d"),
    ],
)
def test_table_inline_pipes_keep_the_following_cell_and_entity_offsets(token, value):
    source = f"| Key | Value | Last |\n|---|---|---|\n| 🚀 | {token} | **Итог** |"
    text, entities = convert(telegram_rich_fallback(source))
    assert f"Value: {value}\n" in text
    assert text.endswith("Last: Итог")
    encoded = text.encode("utf-16-le")
    spans = [
        (e.type, encoded[2 * e.offset:2 * (e.offset + e.length)].decode("utf-16-le"))
        for e in entities
    ]
    assert ("bold", "Итог") in spans
    if "`" in token and " | " in value:
        assert ("code", token.split("`")[1]) in spans


def test_table_literal_header_keeps_compact_numeric_layout():
    source = "Key | :badge[A | B] | Last\n--- | --- | ---\nx | 1 | 2"
    escaped = source.replace("A | B", r"A \| B")
    assert telegram_rich_fallback(source) == telegram_rich_fallback(escaped) == escaped
    text, entities = convert(escaped)
    assert ":badge[A | B]" in text and [e.type for e in entities] == ["pre"]


def test_table_literal_link_label_keeps_internal_pipes():
    source = "| Key | Value |\n| --- | --- |\n| 🔧 | :badge[[L | R](https://example.test/a_(b)) | x] |\n"
    text, entities = convert(telegram_rich_fallback(source))
    assert "🔧: :badge[L | R | x]" in text
    assert any(e.type == "text_link" and e.url == "https://example.test/a_(b)" for e in entities)


def test_table_inline_pipe_protection_is_local_to_complete_tokens():
    literal = ":badge[A | B]\n\n```md\n| K | V |\n|---|---|\n| x | :ok[A | B] |\n```\n\n"
    assert telegram_rich_fallback(literal) == literal
    source = "| K | V |\n|---|---|\n| :badge[open | next |\n| plain | a \\| b |"
    assert telegram_rich_fallback(source) == "• **:badge[open:** next\n• **plain:** a | b"


def test_two_column_table_renders_as_bold_key_value_list_without_pre():
    source = (
        "| Параметр | Значение |\n"
        "| --- | --- |\n"
        "| **Бюджет** | до `5 000 ₽` |\n"
        "| Статус | :ok[Готово] · [Ozon](https://ozon.ru/item/1) |\n"
    )
    text, entities = convert(telegram_rich_fallback(source))
    assert "pre" not in {e.type for e in entities}
    assert "• Бюджет: до 5 000 ₽" in text
    assert "• Статус: 🟢 Готово · Ozon" in text
    assert "**" not in text
    assert {"bold", "code", "text_link"} <= {e.type for e in entities}
    links = [e for e in entities if e.type == "text_link"]
    assert len(links) == 1 and links[0].url == "https://ozon.ru/item/1"


def test_wide_ozon_5_and_6_column_tables_render_as_mobile_cards():
    ozon_irons = (
        "| Модель | Цена | Мощность | Пар | Рейтинг |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| **Philips** `DST3030/70` | **3 490 ₽** | 2400 Вт | 40 / 180 г | :ok[4.9 ★] |\n"
        "| Tefal FV5718 | 4 290 ₽ | 2500 Вт | — | [Ozon](https://ozon.ru/t/2) |\n"
    )
    text, entities = convert(telegram_rich_fallback(ozon_irons))
    assert "pre" not in {e.type for e in entities}
    assert "🔹 Philips DST3030/70" in text
    assert "• Цена: 3 490 ₽" in text
    assert "• Рейтинг: 🟢 4.9 ★" in text
    assert "🔹 Tefal FV5718" in text
    assert "Пар:" not in text.split("🔹 Tefal FV5718", 1)[1]
    assert {"bold", "italic", "code", "text_link"} <= {e.type for e in entities}
    assert any(e.type == "text_link" and e.url == "https://ozon.ru/t/2" for e in entities)

    ozon_boards = (
        "| # | Доска | Цена | Размер | Подставка | Чехол |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| 1 | Nika Валенсия | 2 890 ₽ | 122×40 | Есть | Хлопок |\n"
        "| 2 | Dogrular Eco | 3 650 ₽ | 125×42 | - | Хлопок\\|тефлон |\n"
    )
    text2, entities2 = convert(telegram_rich_fallback(ozon_boards))
    assert "pre" not in {e.type for e in entities2}
    assert "🔹 1. Nika Валенсия" in text2
    assert "🔹 2. Dogrular Eco" in text2
    assert "Чехол: Хлопок|тефлон" in text2
    assert "Подставка:" not in text2.split("🔹 2. Dogrular Eco", 1)[1]
    assert {"bold", "italic"} <= {e.type for e in entities2}


def test_compact_numeric_3_col_table_stays_aligned_pre():
    source = (
        "| Версия | D1 | D7 |\n"
        "| --- | --- | --- |\n"
        "| v1.0 | 42% | 18% |\n"
        "| v1.1 | 46% | 21% |\n"
    )
    text, entities = convert(telegram_rich_fallback(source))
    assert [e.type for e in entities] == ["pre"]
    assert "Версия" in text and "42%" in text and "21%" in text


def test_narrow_table_with_link_uses_cards_so_links_survive():
    source = (
        "| A | B | C |\n"
        "| --- | --- | --- |\n"
        "| x | 1 | [url](https://example.com) |\n"
    )
    text, entities = convert(telegram_rich_fallback(source))
    assert "pre" not in {e.type for e in entities}
    assert "🔹 x" in text
    assert any(e.type == "text_link" and e.url == "https://example.com" for e in entities)


def test_table_without_outer_pipes_and_table_inside_code_fence():
    source = (
        "Модель | Цена | Оценка\n"
        "--- | --- | ---\n"
        "Braun SI5006 | 5 190 ₽ | 4.8 из 5 (320 отзывов)\n\n"
        "```markdown\n"
        "| Модель | Цена | Рейтинг |\n"
        "| --- | --- | --- |\n"
        "| Raw | 100 | 5.0 |\n"
        "```\n"
    )
    text, entities = convert(telegram_rich_fallback(source))
    assert "🔹 Braun SI5006" in text
    assert "• Цена: 5 190 ₽" in text
    assert "| Raw | 100 | 5.0 |" in text
    assert {"bold", "italic", "pre"} <= {e.type for e in entities}


def test_table_inside_callout_preserves_blockquote():
    source = (
        "> [!ok] Итог\n"
        "> | Модель | Цена |\n"
        "> | --- | --- |\n"
        "> | Philips | 3 490 ₽ |\n"
    )
    text, entities = convert(telegram_rich_fallback(source))
    assert "🟢 Итог" in text
    assert "• Philips: 3 490 ₽" in text
    assert "blockquote" in {e.type for e in entities}
    assert "pre" not in {e.type for e in entities}


def test_wide_table_cards_split_cleanly_at_utf16_limit():
    from app.tg_rich_markdown import split_utf16_entities, utf16_len

    rows = "\n".join(
        f"| Модель №{i} с длинным названием | {2500 + i * 10} ₽ | 2400 Вт | 4.9 ★ | [Ozon](https://ozon.ru/{i}) |"
        for i in range(60)
    )
    source = "| Модель | Цена | Мощность | Рейтинг | Ссылка |\n| --- | --- | --- | --- | --- |\n" + rows
    text, entities = convert(telegram_rich_fallback(source))
    assert utf16_len(text) > 4096
    assert "pre" not in {e.type for e in entities}
    chunks = split_utf16_entities(text, entities, limit=4096)
    assert len(chunks) > 1
    for chunk_text, chunk_ents in chunks:
        chunk_u16 = utf16_len(chunk_text)
        assert chunk_u16 <= 4096
        assert chunk_ents
        for ent in chunk_ents:
            assert 0 <= ent.offset < chunk_u16
            assert ent.length > 0
            assert ent.offset + ent.length <= chunk_u16


def test_callout_title_renders_inline_badges_without_duplicate_overlap():
    source = (
        "> [!warn] Заявление № `384989` (Seedon Orchestra) — статус :warn[**«Подготовка голосования»**]\n"
        "> Карточка: :ok[`PASS`] · :info[_проверено_]"
    )
    rewritten = telegram_rich_fallback(source)
    assert ":warn[" not in rewritten
    assert rewritten.count("«Подготовка голосования»") == 1
    assert rewritten == (
        "> 🟡 **Заявление № `384989` (Seedon Orchestra) — статус 🟡 «Подготовка голосования»**\n"
        "> Карточка: 🟢 **`PASS`** · **_проверено_**"
    )
    text, entities = convert(rewritten)
    assert "🟡 Заявление № 384989 (Seedon Orchestra) — статус 🟡 «Подготовка голосования»" in text
    assert text.count("«Подготовка голосования»") == 1
    assert ":warn[" not in text
    assert {"bold", "blockquote", "code"} <= {e.type for e in entities}


def test_callout_title_preserves_code_spans_and_renders_code_inside_badge():
    source = "> [!info] Литерал `\\:warn[raw]` и `literal :warn[raw]` и статус :ok[`PASS`] · :bar[64.5% | 7d]\n> Детали"
    rewritten = telegram_rich_fallback(source)
    assert "`\\:warn[raw]`" in rewritten
    assert "`literal :warn[raw]`" in rewritten
    assert "🟢 `PASS`" in rewritten
    assert "64.5% · 7d" in rewritten
    assert rewritten.count("PASS") == 1
    text, _ = convert(rewritten)
    assert "\\:warn[raw]" in text
    assert "literal :warn[raw]" in text
    assert "🟢 PASS" in text
    assert "64.5% · 7d" in text


def test_single_backticked_semantic_badges_and_bars_render_with_bare_parity():
    assert telegram_rich_fallback("`:info[3/4]`") == telegram_rich_fallback(":info[3/4]")
    assert convert(telegram_rich_fallback("`:info[3/4]`")) == convert(telegram_rich_fallback(":info[3/4]"))

    pair = "`:violet[hubneon]` + `:violet[hubastra]`"
    assert telegram_rich_fallback(pair) == telegram_rich_fallback(":violet[hubneon] + :violet[hubastra]")
    pair_text, pair_entities = convert(telegram_rich_fallback(pair))
    assert pair_text == "hubneon + hubastra"
    assert [e.type for e in pair_entities] == ["bold", "bold"]

    bar = "`:bar[64.5% | 7d]`"
    assert telegram_rich_fallback(bar) == "64.5% · 7d"
    assert convert(telegram_rich_fallback(bar)) == ("64.5% · 7d", [])

    # Bold wrapper does not produce double bold markers.
    bold_wrapped = "**`:violet[hubneon]`**"
    assert telegram_rich_fallback(bold_wrapped) == "**hubneon**"
    assert convert(telegram_rich_fallback(bold_wrapped))[0] == "hubneon"

    # Callout title, callout body, list items, and Markdown table cells.
    callout_and_table = (
        "> [!info] Воркер `:violet[hubneon]` · `:bar[64.5% | 7d]` · `:info[3/4]`\n"
        "> - Пара: `:violet[hubneon]` + `:violet[hubastra]`\n"
        "> - Прогресс: `:bar[64.5% | 7d]`\n"
        "\n"
        "| Model | Status |\n"
        "| --- | --- |\n"
        "| Worker | `:violet[hubneon]` |\n"
        "| Quota | `:bar[64.5% \\| 7d]` |\n"
    )
    rewritten = telegram_rich_fallback(callout_and_table)
    assert ":violet[" not in rewritten
    assert ":bar[" not in rewritten
    assert ":info[" not in rewritten
    text, entities = convert(rewritten)
    assert "ℹ️ Воркер hubneon · 64.5% · 7d · 3/4" in text
    assert "Пара: hubneon + hubastra" in text
    assert "• Worker: hubneon" in text
    assert "• Quota: 64.5% · 7d" in text
    assert "code" not in {e.type for e in entities}
    assert {"blockquote", "bold"} <= {e.type for e in entities}

    # Double-backtick span wrapping a badge with inline code, and nested code inside an outer badge.
    assert convert(telegram_rich_fallback("`` :ok[`PASS`] ``")) == convert(telegram_rich_fallback(":ok[`PASS`]"))
    nested = telegram_rich_fallback(":muted[см. `:warn[raw]` и `code`]")
    assert nested == "см. `:warn[raw]` и `code`"
    nested_text, nested_entities = convert(nested)
    assert nested_text == "см. :warn[raw] и code"
    assert [e.type for e in nested_entities] == ["code", "code"]

    # XSS / HTML payload inside backticked badge matches bare badge escaping.
    xss = "`:ok[<img src=x onerror=alert(1)>]`"
    assert telegram_rich_fallback(xss) == telegram_rich_fallback(":ok[<img src=x onerror=alert(1)>]")
    xss_text, xss_entities = convert(telegram_rich_fallback(xss))
    assert xss_text == "🟢 <img src=x onerror=alert(1)>"
    assert [e.type for e in xss_entities] == ["bold"]


@pytest.mark.parametrize(
    "sample",
    [
        "```\n:warn[raw]\n```",
        "```md\n`:info[3/4]`\n:warn[raw]\n```",
        "~~~md\n`:violet[hubneon]`\n:warn[raw]\n~~~",
        "    :warn[raw]\n    `:ok[PASS]`",
        "`literal :ok[PASS]`",
        "``:bar[64.5%] ` [!ok]``",
        "`\\:warn[raw]`",
        "\\:ok[escaped]",
        "`:ok[incomplete`",
        "`:ok[]`",
        "`:ok[   ]`",
        "`:ok[one] :warn[two]`",
        "`:bar[unknown]`",
        "`:ok[line1\nline2]`",
        "`` `:ok[PASS]` ``",
        "\\:bad[raw]",
        "`\\:bad[raw]`",
        "```\n:bad[raw]\n```",
        "```md\n`:bad[ACTIVE]`\n:fail[raw]\n```",
        "`status :bad[raw]`",
        "`:bad[a] :good[b]`",
        ":unknown[x]",
        "`:unknown[x]`",
    ],
)
def test_fenced_indented_mixed_escaped_and_incomplete_backticked_badges_stay_raw(sample):
    assert telegram_rich_fallback(sample) == sample


def test_empirical_badge_aliases_in_tables_callouts_and_backticks():
    source = (
        "> [!warn] Статус :bad[ACTIVE — жжёт в минус] · `:warning[check]` · :good[OK]\n"
        "> Пара: :purple[tag] · :gray[dim] · :grey[old]\n"
        "\n"
        "| Кампания | Статус | Детали |\n"
        "| --- | --- | --- |\n"
        "| Direct | :bad[ACTIVE — жжёт в минус] | `:fail[CPA]` · :error[500] · :danger[stop] · :crit[P0] |\n"
        "| Search | `:bad[ACTIVE]` | :good[ROAS] · :success[live] · :pass[QA] · :yellow[slow] |\n"
    )
    rewritten = telegram_rich_fallback(source)
    for raw_tag in (
        ":bad[", ":fail[", ":error[", ":danger[", ":crit[",
        ":good[", ":success[", ":pass[", ":warning[", ":yellow[",
        ":purple[", ":gray[", ":grey[",
    ):
        assert raw_tag not in rewritten
    text, entities = convert(rewritten)
    assert "🟡 Статус 🔴 ACTIVE — жжёт в минус · 🟡 check · 🟢 OK" in text
    assert "Пара: tag · dim · old" in text
    assert "• Статус: 🔴 ACTIVE — жжёт в минус" in text
    assert "🔴 CPA · 🔴 500 · 🔴 stop · 🔴 P0" in text
    assert "• Статус: 🔴 ACTIVE" in text
    assert "🟢 ROAS · 🟢 live · 🟢 QA · 🟡 slow" in text
    assert "code" not in {e.type for e in entities}
    assert {"blockquote", "bold", "italic"} <= {e.type for e in entities}

    # Backticked alias parity with bare alias (including plain gray/grey vs bold purple).
    for alias in (
        "bad", "fail", "error", "danger", "crit",
        "good", "success", "pass", "warning", "yellow",
        "purple", "gray", "grey",
    ):
        assert telegram_rich_fallback(f"`:{alias}[X]`") == telegram_rich_fallback(f":{alias}[X]")

    # Unknown and escaped badges next to real aliases stay literal.
    mixed = telegram_rich_fallback(":bad[err] and :unknown[x] and \\:bad[raw]")
    assert mixed == "🔴 **err** and :unknown[x] and \\:bad[raw]"


def test_wide_table_bold_title_with_inline_code_never_leaks_asterisks():
    source = (
        "| Сценарий | P50 | P95 |\n"
        "| --- | --- | --- |\n"
        "| **304 Not Modified (`20–150 KiB`)** | 277,4 мс | 507,0 мс |\n"
        "| **Чат с хвостом тулов (`studio-alpha`)** | 677,5 мс | 1075,1 мс |\n"
    )
    rewritten = telegram_rich_fallback(source)
    assert "🔹 **304 Not Modified (`20–150 KiB`)**" in rewritten
    assert "🔹 **Чат с хвостом тулов (`studio-alpha`)**" in rewritten
    assert r"\*\*" not in rewritten
    assert "****" not in rewritten

    text, entities = convert(rewritten)
    assert "**" not in text
    assert "🔹 304 Not Modified (20–150 KiB)" in text
    assert "🔹 Чат с хвостом тулов (studio-alpha)" in text
    assert {"bold", "code", "italic"} <= {e.type for e in entities}

    def _u16_slice(s: str, offset: int, length: int) -> str:
        raw = s.encode("utf-16-le")
        return raw[offset * 2 : (offset + length) * 2].decode("utf-16-le")

    bold_slices = [_u16_slice(text, e.offset, e.length) for e in entities if e.type == "bold"]
    code_slices = [_u16_slice(text, e.offset, e.length) for e in entities if e.type == "code"]
    assert "304 Not Modified (20–150 KiB)" in bold_slices
    assert "Чат с хвостом тулов (studio-alpha)" in bold_slices
    assert "20–150 KiB" in code_slices
    assert "studio-alpha" in code_slices

    mdv2 = markdownify(rewritten)
    assert r"\*\*" not in mdv2
    assert "🔹 *304 Not Modified \\(`20–150 KiB`\\)*" in mdv2
    assert "🔹 *Чат с хвостом тулов \\(`studio-alpha`\\)*" in mdv2


@pytest.mark.parametrize(
    ("title_cell", "expected_text", "expected_codes"),
    [
        ("**Bold**", "🔹 Bold", []),
        ("Prefix **bold** (`x`)", "🔹 Prefix bold (x)", ["x"]),
        ("Prefix **bold (`x`)** suffix", "🔹 Prefix bold (x) suffix", ["x"]),
        ("Plain (`x`)", "🔹 Plain (x)", ["x"]),
        ("__Under (`x`)__", "🔹 Under (x)", ["x"]),
        ("****Nested (`x`)****", "🔹 Nested (x)", ["x"]),
        ("**Code (`a**b`)**", "🔹 Code (a**b)", ["a**b"]),
    ],
)
def test_wide_table_title_variants_render_bold_without_leaked_stars(
    title_cell, expected_text, expected_codes
):
    source = (
        "| Сценарий | **P50 (`ms`)** | *P95 (`ms`)* |\n"
        "| --- | --- | --- |\n"
        f"| {title_cell} | a | b |\n"
    )
    rewritten = telegram_rich_fallback(source)
    assert r"\*\*" not in rewritten
    assert r"\*" not in rewritten

    text, entities = convert(rewritten)
    first_line = text.splitlines()[0]
    assert first_line == expected_text
    assert "• P50 (ms): a" in text
    assert "• P95 (ms): b" in text

    def _u16_slice(s: str, offset: int, length: int) -> str:
        raw = s.encode("utf-16-le")
        return raw[offset * 2 : (offset + length) * 2].decode("utf-16-le")

    bold_slices = [_u16_slice(text, e.offset, e.length) for e in entities if e.type == "bold"]
    code_slices = [_u16_slice(text, e.offset, e.length) for e in entities if e.type == "code"]
    assert expected_text.removeprefix("🔹 ") in bold_slices
    for code in expected_codes:
        assert code in code_slices

    mdv2 = markdownify(rewritten)
    assert r"\*\*" not in mdv2


def test_two_column_table_and_callout_header_bold_with_inline_code():
    table_2col = (
        "| Сценарий | P50 |\n"
        "| --- | --- |\n"
        "| **304 Not Modified (`20–150 KiB`)** | 277,4 мс |\n"
    )
    rw_2col = telegram_rich_fallback(table_2col)
    assert rw_2col == "• **304 Not Modified (`20–150 KiB`):** 277,4 мс\n"
    text_2col, ents_2col = convert(rw_2col)
    assert text_2col.strip() == "• 304 Not Modified (20–150 KiB): 277,4 мс"
    assert "**" not in text_2col
    assert {"bold", "code"} <= {e.type for e in ents_2col}
    assert r"\*\*" not in markdownify(rw_2col)

    callout = "> [!ok] **304 Not Modified (`20–150 KiB`)** :warn[check]\n> Детали"
    rw_callout = telegram_rich_fallback(callout)
    assert r"\*\*" not in rw_callout
    text_callout, ents_callout = convert(rw_callout)
    assert "**" not in text_callout
    assert "🟢 304 Not Modified (20–150 KiB) 🟡 check" in text_callout
    assert {"bold", "code", "blockquote"} <= {e.type for e in ents_callout}
    assert r"\*\*" not in markdownify(rw_callout)
