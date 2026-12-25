"""Convert dashboard semantic markup before Telegram creates UTF-16 entities."""

import copy
import json
import re
import shlex
from bisect import bisect_right
from html import unescape
from html.parser import HTMLParser

import pyromark


_BADGES = {
    b"ok": "🟢 ", b"green": "🟢 ", b"good": "🟢 ", b"success": "🟢 ", b"pass": "🟢 ",
    b"err": "🔴 ", b"red": "🔴 ", b"bad": "🔴 ", b"fail": "🔴 ", b"error": "🔴 ", b"danger": "🔴 ", b"crit": "🔴 ",
    b"warn": "🟡 ", b"amber": "🟡 ", b"warning": "🟡 ", b"yellow": "🟡 ",
    b"info": "", b"blue": "",
    b"violet": "", b"accent": "", b"purple": "",
    b"muted": "", b"gray": "", b"grey": "",
    b"grad": "", b"bar": "",
}
_PLAIN_BADGES = frozenset({b"muted", b"gray", b"grey", b"bar"})
_CALLOUTS = {
    b"ok": ("🟢", "Успех"), b"err": ("🔴", "Ошибка"),
    b"warn": ("🟡", "Предупреждение"), b"info": ("ℹ️", "Сведения"),
    b"tip": ("💡", "Совет"), b"note": ("ℹ️", "Заметка"),
    b"warning": ("🟡", "Предупреждение"), b"caution": ("🔴", "Осторожно"),
    b"important": ("❗", "Важно"), b"violet": ("🟣", "Важно"),
    b"muted": ("⚪", "Нейтрально"),
}
_INLINE_START = re.compile(rb":(" + b"|".join(_BADGES) + rb")\[")
_INLINE = re.compile(rb"(?<!\\)(?:\\\\)*(" + _INLINE_START.pattern + rb"((?:`[^`\r\n]+`|[^\[\]\r\n`])+)\])")
_SINGLE_CODE_BADGE = re.compile(rb"^" + _INLINE_START.pattern + rb"((?:`[^`\r\n]+`|[^\[\]\r\n`])+)\]$")
_CODE_SPAN_SPLIT = re.compile(r"(`[^`\r\n]+`)")
_CALLOUT = re.compile(
    rb">[ \t]*\[!(" + b"|".join(_CALLOUTS) + rb")\](?:[ \t]+([^\r\n]*))?(?=[\r\n]|$)",
    re.IGNORECASE,
)
_BAR = re.compile(r"([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))\s*%?(?:\s*\\?\|\s*(.*))?")

# Maximum rendered line width (chars) for a 3+ column numeric table to stay compact <pre>.
TG_COMPACT_TABLE_MAX_WIDTH = 36
_EMPTY_CELL_MARKERS = frozenset({"", "-", "—", "–"})
_TABLE_RICH_OR_LINK_RE = re.compile(
    r"(?:\[[^\]]+\]\([^)]+\)|https?://|[*`~]|(?<!\w)_[^_\s]+_(?!\w))"
)
_COMPACT_VALUE_CELL_RE = re.compile(
    r"^[A-Za-zА-Яа-яЁё0-9%₽$€£.,:/+\-±×→←≈<>≤≥()\[\]#_ ]+$"
)
_UNESCAPED_DOUBLE_STAR_RE = re.compile(r"\\.|(\*\*)")
_UNESCAPED_STAR_RE = re.compile(r"\\.|(\*)")
_UNDERSCORE_ITALIC_RE = re.compile(r"(?<!\w)_([^\r\n_]+?)_(?!\w)")
_ESCAPED_PIPE_RE = re.compile(r"\\\|")
# Table boundaries also respect literal (unknown or escaped) :name[...] tokens.
# Keep the label on one line and allow code spans and Markdown links inside it.
_TABLE_INLINE = re.compile(
    rb":[A-Za-z][A-Za-z0-9_-]*\[(?:[^`\[\]\r\n]++|`[^`\r\n]+`|"
    rb"\[[^\[\]\r\n]+\]\((?:[^\s()<>]++|\([^\s()<>]*\))++\))++\]"
)


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _transform_outside_code(text: str, fn) -> str:
    if "`" not in text:
        return fn(text)
    return "".join(
        part if len(part) >= 2 and part[0] == "`" and part[-1] == "`" else fn(part)
        for part in _CODE_SPAN_SPLIT.split(text)
    )


def _clean_cell_text(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    return _transform_outside_code(text, lambda s: _ESCAPED_PIPE_RE.sub("|", s))


def _strip_inline_emphasis(text: str, *, strip_italic: bool, escape_stray: bool = True) -> str:
    """Strip CommonMark Strong (and optionally Emphasis) delimiters without breaking code spans."""
    if not text or ("*" not in text and "_" not in text):
        return text
    source = text.encode("utf-8")
    opts = pyromark.Options.ENABLE_STRIKETHROUGH
    remove_spans: list[tuple[int, int]] = []
    protected_spans: list[tuple[int, int]] = []
    for event, span in pyromark.events_with_range(text, options=opts):
        if not isinstance(event, dict):
            continue
        start, end = span["start"], span["end"]
        start_ev = event.get("Start")
        if "Code" in event or (isinstance(start_ev, dict) and "CodeBlock" in start_ev):
            protected_spans.append((start, end))
        elif start_ev == "Strong":
            if (
                end - start >= 4
                and source[start:start + 2] in (b"**", b"__")
                and source[end - 2:end] in (b"**", b"__")
            ):
                remove_spans.append((start, start + 2))
                remove_spans.append((end - 2, end))
        elif strip_italic and start_ev == "Emphasis":
            if (
                end - start >= 2
                and source[start:start + 1] in (b"*", b"_")
                and source[end - 1:end] in (b"*", b"_")
            ):
                remove_spans.append((start, start + 1))
                remove_spans.append((end - 1, end))

    remove_spans = _merge_spans(remove_spans)
    protected_spans = _merge_spans(protected_spans)

    escape_re = _UNESCAPED_STAR_RE if strip_italic else _UNESCAPED_DOUBLE_STAR_RE
    escape_rep = r"\*" if strip_italic else r"\*\*"

    def _process_plain(chunk: bytes) -> str:
        if not chunk:
            return ""
        s = chunk.decode("utf-8")
        if not escape_stray or "*" not in s:
            return s
        return escape_re.sub(lambda m: escape_rep if m.group(1) else m.group(0), s)

    spans_to_walk: list[tuple[int, int, str]] = [
        *((s, e, "drop") for s, e in remove_spans),
        *((s, e, "keep") for s, e in protected_spans),
    ]
    spans_to_walk.sort()

    out: list[str] = []
    pos = 0
    for s, e, kind in spans_to_walk:
        if s > pos:
            out.append(_process_plain(source[pos:s]))
        if kind == "keep":
            out.append(source[max(pos, s):e].decode("utf-8"))
        pos = max(pos, e)
    if pos < len(source):
        out.append(_process_plain(source[pos:]))
    return "".join(out)


def _prepare_bold_content(text: str) -> str:
    """Strip nested bold markers outside code spans so outer **...** stays clean."""
    return _strip_inline_emphasis(text.strip(), strip_italic=False).strip()


def _prepare_italic_header(text: str) -> str:
    """Strip bold/italic markers and escape stray '*' outside code spans for *Header:*."""
    return _strip_inline_emphasis(text.strip(), strip_italic=True).strip()


def _is_compact_numeric_table(
    headers: list[str],
    data_rows: list[list[str]],
    *,
    max_width: int = TG_COMPACT_TABLE_MAX_WIDTH,
) -> bool:
    """Keep ultra-compact 3+ col numeric tables (<= max_width chars, no links/markup) as <pre>."""
    ncols = len(headers)
    if ncols < 3 or not data_rows:
        return False
    all_rows = [headers, *data_rows]
    col_widths = [0] * ncols
    has_numeric_data = False
    for row_idx, row in enumerate(all_rows):
        for col_idx in range(ncols):
            cell = row[col_idx] if col_idx < len(row) else ""
            if _TABLE_RICH_OR_LINK_RE.search(cell):
                return False
            if len(cell) > col_widths[col_idx]:
                col_widths[col_idx] = len(cell)
            if row_idx > 0 and cell not in _EMPTY_CELL_MARKERS:
                if not _COMPACT_VALUE_CELL_RE.fullmatch(cell):
                    return False
                if col_idx == 0 and len(cell) > 12:
                    return False
                if col_idx > 0:
                    if len(cell.split()) > 2:
                        return False
                    if any(ch.isdigit() for ch in cell):
                        has_numeric_data = True
    if not has_numeric_data:
        return False
    rendered_width = sum(col_widths) + 3 * (ncols - 1)
    return rendered_width <= max_width


def _format_table_for_telegram(
    headers: list[str],
    data_rows: list[list[str]],
    *,
    quote_prefix: str = "",
) -> str | None:
    """Render Markdown table as smart Telegram-friendly list/cards, or None to keep <pre>."""
    ncols = len(headers)
    if ncols < 2 or not data_rows:
        return None
    if ncols == 2:
        out_lines: list[str] = []
        for row in data_rows:
            k_raw = row[0] if len(row) > 0 else ""
            v_raw = row[1] if len(row) > 1 else ""
            if not k_raw and not v_raw:
                continue
            k_clean = _prepare_bold_content(k_raw)
            if k_clean and v_raw:
                out_lines.append(f"• **{k_clean}:** {v_raw}")
            elif k_clean:
                out_lines.append(f"• **{k_clean}**")
            else:
                out_lines.append(f"• {v_raw}")
        if not out_lines:
            return None
        if quote_prefix:
            return "\n".join(f"{quote_prefix}{line}" for line in out_lines)
        return "\n".join(out_lines)

    if _is_compact_numeric_table(headers, data_rows):
        return None

    cards: list[str] = []
    for row_num, row in enumerate(data_rows, start=1):
        if not any(cell and cell not in _EMPTY_CELL_MARKERS for cell in row):
            continue
        title_idx = 0
        skip_indices = {0}
        title_raw = row[0] if row else ""
        if not title_raw or title_raw in _EMPTY_CELL_MARKERS:
            for idx, cell in enumerate(row):
                if cell and cell not in _EMPTY_CELL_MARKERS:
                    title_idx = idx
                    skip_indices = {idx}
                    title_raw = cell
                    break
        title_clean = _prepare_bold_content(title_raw) or f"#{row_num}"
        hdr0_clean = _prepare_italic_header(headers[0]) if headers else ""
        if (
            title_idx == 0
            and hdr0_clean in ("#", "№")
            and title_clean.isdigit()
            and len(row) > 1
            and row[1]
            and row[1] not in _EMPTY_CELL_MARKERS
        ):
            title_clean = f"{title_clean}. {_prepare_bold_content(row[1])}"
            skip_indices.add(1)
        card_lines = [f"🔹 **{title_clean}**"]
        limit = max(len(row), ncols)
        for idx in range(limit):
            if idx in skip_indices:
                continue
            val = row[idx] if idx < len(row) else ""
            if not val or val in _EMPTY_CELL_MARKERS:
                continue
            hdr_raw = headers[idx] if idx < ncols and headers[idx] else f"#{idx + 1}"
            hdr_clean = _prepare_italic_header(hdr_raw) or f"#{idx + 1}"
            card_lines.append(f"\u00a0\u00a0• *{hdr_clean}:* {val}")
        cards.append("\n".join(card_lines))
    if not cards:
        return None
    joined = "\n\n".join(cards)
    if quote_prefix:
        return "\n".join(
            f"{quote_prefix}{line}" if line else quote_prefix.rstrip()
            for line in joined.split("\n")
        )
    return joined


def _rewrite_tables_for_telegram(source: bytes, table_source: bytes) -> str:
    """Rewrite Markdown tables outside code blocks into mobile-friendly Telegram lists/cards."""
    if b"|" not in table_source:
        return source.decode()
    opts = pyromark.Options.ENABLE_TABLES | pyromark.Options.ENABLE_STRIKETHROUGH
    edits: list[tuple[int, int, bytes]] = []
    bq_depth = 0
    in_table = False
    table_start = 0
    table_bq_depth = 0
    in_head = False
    headers: list[str] = []
    rows: list[list[str]] = []
    cur_row: list[str] | None = None
    for event, span in pyromark.events_with_range(table_source.decode(), options=opts):
        if not isinstance(event, dict):
            continue
        start_ev = event.get("Start")
        end_ev = event.get("End")
        if isinstance(start_ev, dict) and "BlockQuote" in start_ev:
            bq_depth += 1
        elif end_ev == "BlockQuote" or (isinstance(end_ev, dict) and "BlockQuote" in end_ev):
            bq_depth = max(0, bq_depth - 1)
        elif isinstance(start_ev, dict) and "Table" in start_ev:
            in_table = True
            table_start = span["start"]
            table_bq_depth = bq_depth
            in_head = False
            headers = []
            rows = []
            cur_row = None
        elif in_table and start_ev == "TableHead":
            in_head = True
            cur_row = headers
        elif in_table and end_ev == "TableHead":
            in_head = False
            cur_row = None
        elif in_table and start_ev == "TableRow":
            cur_row = []
            rows.append(cur_row)
        elif in_table and end_ev == "TableRow":
            cur_row = None
        elif in_table and start_ev == "TableCell" and cur_row is not None:
            raw_cell = source[span["start"]:span["end"]].decode("utf-8")
            cur_row.append(_clean_cell_text(raw_cell))
        elif in_table and (end_ev == "Table" or (isinstance(end_ev, dict) and "Table" in end_ev)):
            table_end = span["end"]
            quote_prefix = "> " * table_bq_depth if table_bq_depth > 0 else ""
            rendered = _format_table_for_telegram(headers, rows, quote_prefix=quote_prefix)
            if rendered is not None:
                # Preserve trailing newline if the parsed table span included one.
                if table_end > table_start and source[table_end - 1:table_end] == b"\n":
                    rendered += "\n"
                edits.append((table_start, table_end, rendered.encode("utf-8")))
            elif source[table_start:table_end] != table_source[table_start:table_end]:
                # The converter parses retained tables again. Escape only the
                # hidden separators that aren't already escaped in Markdown.
                for pos in range(table_start, table_end):
                    if source[pos] != table_source[pos] and source[pos - 1] != ord("\\"):
                        edits.append((pos, pos, b"\\"))
            in_table = False
            in_head = False
            cur_row = None

    if not edits:
        return source.decode()
    parts: list[bytes] = []
    offset = 0
    for start, end, replacement in sorted(edits):
        parts.extend((source[offset:start], replacement))
        offset = end
    parts.append(source[offset:])
    return b"".join(parts).decode("utf-8")


def _literal(text: str) -> str:
    return re.sub(r"([\\`*_\[\]<>~|])", r"\\\1", text)


def _literal_preserve_italic(text: str) -> str:
    if "_" not in text:
        return _literal(text)
    out: list[str] = []
    pos = 0
    for match in _UNDERSCORE_ITALIC_RE.finditer(text):
        start, end = match.span()
        if start > pos:
            out.append(_literal(text[pos:start]))
        out.append(f"_{_literal(match.group(1))}_")
        pos = end
    if pos < len(text):
        out.append(_literal(text[pos:]))
    return "".join(out)


def _literal_with_code(text: str, *, unwrap_bold: bool = False) -> str:
    if unwrap_bold:
        text = _strip_inline_emphasis(text, strip_italic=False, escape_stray=False)
    if "`" not in text:
        return _literal_preserve_italic(text)
    return "".join(
        part if len(part) >= 2 and part[0] == "`" and part[-1] == "`" else _literal_preserve_italic(part)
        for part in _CODE_SPAN_SPLIT.split(text)
    )


def _badge(kind: bytes, label: str, already_bold: bool) -> str:
    if kind == b"bar":
        bar = _BAR.fullmatch(label)
        if bar:
            number, caption = bar.groups()
            pct = float(number)
            if pct <= 0:
                number = "0"
            elif pct >= 100:
                number = "100"
            else:
                whole, _, fraction = number.lstrip("+").partition(".")
                number = whole.lstrip("0") or "0"
                if fraction := fraction.rstrip("0"):
                    number += "." + fraction
            return f"{number}%" + (f" · {_literal_with_code(caption, unwrap_bold=True)}" if caption else "")
    is_bold_badge = already_bold or kind not in _PLAIN_BADGES
    label = _literal_with_code(label, unwrap_bold=is_bold_badge)
    if label and not already_bold and kind not in _PLAIN_BADGES:
        label = f"**{label}**"
    return _BADGES[kind] + label


def _match_single_code_badge(code_text: str, raw_bytes: bytes) -> tuple[bytes, str] | None:
    """Match a single-line inline code span whose entire content is one semantic badge/bar."""
    if b"\n" in raw_bytes or b"\r" in raw_bytes or "\n" in code_text or "\r" in code_text:
        return None
    candidate = code_text.strip()
    if not candidate.startswith(":"):
        return None
    match = _SINGLE_CODE_BADGE.fullmatch(candidate.encode("utf-8"))
    if not match:
        return None
    kind = match.group(1)
    label = match.group(2).decode("utf-8").strip()
    if not label:
        return None
    if kind == b"bar" and not _BAR.fullmatch(label):
        return None
    return kind, label


def _in_merged_spans(spans: list[tuple[int, int]], pos: int) -> bool:
    if not spans:
        return False
    idx = bisect_right(spans, (pos, 1 << 62)) - 1
    return idx >= 0 and spans[idx][0] <= pos < spans[idx][1]


def _rewrite_callout_title(title_bytes: bytes) -> str:
    """Render inline semantic badges/bars inside a callout title (already bold) without breaking code spans."""
    title_text = title_bytes.decode("utf-8")
    if not _INLINE_START.search(title_bytes):
        return _literal_with_code(title_text, unwrap_bold=True)
    code_spans: list[tuple[int, int]] = []
    code_badges: list[tuple[int, int, bytes, str]] = []
    literal_codes: list[tuple[int, int]] = []
    strong_delims: list[tuple[int, int]] = []
    for event, span in pyromark.events_with_range(title_text):
        if not isinstance(event, dict):
            continue
        if "Code" in event:
            c_start, c_end = span["start"], span["end"]
            code_spans.append((c_start, c_end))
            matched = _match_single_code_badge(event["Code"], title_bytes[c_start:c_end])
            if matched is not None:
                code_badges.append((c_start, c_end, matched[0], matched[1]))
            else:
                literal_codes.append((c_start, c_end))
        elif event.get("Start") == "Strong":
            s_start, s_end = span["start"], span["end"]
            if (
                s_end - s_start >= 4
                and title_bytes[s_start:s_start + 2] in (b"**", b"__")
                and title_bytes[s_end - 2:s_end] in (b"**", b"__")
            ):
                strong_delims.append((s_start, s_start + 2))
                strong_delims.append((s_end - 2, s_end))
    code_spans = _merge_spans(code_spans)
    replacements: list[tuple[int, int, str]] = []
    inline_spans: list[tuple[int, int]] = []
    for match in _INLINE.finditer(title_bytes):
        m_start, m_end = match.span(1)
        if _in_merged_spans(code_spans, m_start):
            continue
        inline_spans.append((m_start, m_end))
        replacements.append((m_start, m_end, _badge(match[2], match[3].decode("utf-8").strip(), already_bold=True)))
    inline_spans = _merge_spans(inline_spans)
    skip_delims = _merge_spans(inline_spans + code_spans)
    filtered_delims = [
        (d_start, d_end)
        for d_start, d_end in strong_delims
        if not _in_merged_spans(skip_delims, d_start) and not _in_merged_spans(skip_delims, d_end - 1)
    ]
    for d_start, d_end in _merge_spans(filtered_delims):
        replacements.append((d_start, d_end, ""))
    for c_start, c_end, kind, label in code_badges:
        if not _in_merged_spans(inline_spans, c_start):
            replacements.append((c_start, c_end, _badge(kind, label, already_bold=True)))
    for c_start, c_end in literal_codes:
        if not _in_merged_spans(inline_spans, c_start):
            replacements.append((c_start, c_end, title_bytes[c_start:c_end].decode("utf-8")))
    out: list[str] = []
    pos = 0
    for r_start, r_end, r_text in sorted(replacements):
        if r_start > pos:
            out.append(_literal_with_code(title_bytes[pos:r_start].decode("utf-8"), unwrap_bold=True))
        out.append(r_text)
        pos = r_end
    if pos < len(title_bytes):
        out.append(_literal_with_code(title_bytes[pos:].decode("utf-8"), unwrap_bold=True))
    return "".join(out)


def _semantic_edits(text: str, source: bytes) -> list[tuple[int, int, bytes]]:
    """Find semantic tokens in prose while keeping the original code bytes."""
    if not _INLINE_START.search(source) and b"[!" not in source:
        return []

    edits: list[tuple[int, int, bytes]] = []
    protected: list[tuple[int, int]] = []
    callout_protected: list[tuple[int, int]] = []
    code_badges: list[tuple[int, int, bytes, str]] = []
    bold_ranges: list[tuple[int, int]] = []
    # pyromark is also the parser behind telegramify-markdown. Its source offsets
    # are UTF-8 bytes, including in fenced code nested in quotes or lists.
    for event, span in pyromark.events_with_range(text):
        if not isinstance(event, dict):
            continue
        start, end = span["start"], span["end"]
        block = event.get("Start")
        if "Code" in event:
            protected.append((start, end))
            matched = _match_single_code_badge(event["Code"], source[start:end])
            if matched is not None:
                code_badges.append((start, end, matched[0], matched[1]))
        elif isinstance(block, dict) and "CodeBlock" in block:
            protected.append((start, end))
        elif block == "Strong":
            bold_ranges.append((start, end))
        elif isinstance(block, dict) and "BlockQuote" in block:
            header = _CALLOUT.match(source, start, end)
            if header:
                icon, default_title = _CALLOUTS[header[1].lower()]
                title = (header[2] or b"").rstrip()
                if title:
                    title_start = header.start(2)
                    title_end = title_start + len(title)
                    clean_title = _rewrite_callout_title(title)
                    edits.append((start, title_end, f"> {icon} **{clean_title}**".encode()))
                    bold_ranges.append((title_start, title_end))
                    protected.append((start, title_end))
                    callout_protected.append((start, title_end))
                else:
                    edits.append((start, header.end(), f"> {icon} **{default_title}**".encode()))
                    protected.append((start, header.end()))
                    callout_protected.append((start, header.end()))

    bold_ranges.sort()
    # Store sorted start offsets with their outermost end for nested strong spans.
    bold_ends = []
    for _, end in bold_ranges:
        bold_ends.append(max(end, bold_ends[-1]) if bold_ends else end)
    protected = _merge_spans(protected)
    inline_spans: list[tuple[int, int]] = []
    code = iter(protected)
    code_start, code_end = next(code, (len(source), len(source)))
    for match in _INLINE.finditer(source):
        start, end = match.span(1)
        while code_end <= start:
            code_start, code_end = next(code, (len(source), len(source)))
        if code_start <= start < code_end:
            continue
        inline_spans.append((start, end))
        bold = bisect_right(bold_ranges, (start, len(source))) - 1
        replacement = _badge(match[2], match[3].decode().strip(), bold >= 0 and end <= bold_ends[bold])
        edits.append((start, end, replacement.encode()))

    skip_code_badges = _merge_spans(callout_protected + inline_spans)
    for c_start, c_end, kind, label in code_badges:
        if _in_merged_spans(skip_code_badges, c_start):
            continue
        bold = bisect_right(bold_ranges, (c_start, len(source))) - 1
        replacement = _badge(kind, label, bold >= 0 and c_end <= bold_ends[bold])
        edits.append((c_start, c_end, replacement.encode()))

    return edits


class _WidgetMetadata(HTMLParser):
    """Only take a complete title and a description meta tag from the fragment."""

    def __init__(self):
        super().__init__()
        self.title = self.desc = ""
        self._title = None

    def handle_starttag(self, tag, attrs):
        self._title = [] if tag == "title" else None
        if tag == "meta":
            fields = dict(attrs)
            if (fields.get("name") or "").lower() == "description":
                self.desc = fields.get("content") or ""

    def handle_data(self, data):
        if self._title is not None:
            self._title.append(data)

    def handle_endtag(self, tag):
        if tag == "title" and self._title is not None:
            self.title = "".join(self._title)
        self._title = None


def _visual_metadata(widget: bool, body: str) -> tuple[object, object]:
    try:
        if widget:
            parser = _WidgetMetadata()
            parser.feed(body)
            parser.close()
            return parser.title, parser.desc
        option = json.loads(body)
        if isinstance(option, dict):
            title = option.get("title")
            if isinstance(title, list):
                title = title[0] if title else None
            if isinstance(title, dict):
                return title.get("text"), option.get("description") or title.get("subtext")
            return "", option.get("description")
    except (ValueError, RecursionError, AssertionError):
        # Broken, truncated or deeply nested input still gets a summary.
        pass
    return "", ""


def _visual_literal(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    # JSON strings may contain lone surrogates, control characters or newlines.
    value = " ".join("".join(c if c.isprintable() else " " for c in value).split())
    if len(value) > limit:
        value = value[:limit - 1] + "…"
    # Also protect math, character references and block markers on the desc line.
    value = re.sub(r"([$&]|^[#=+-])", r"\\\1", _literal(value))
    return re.sub(r"^(\d+)([.)])", r"\1\\\2", value)


def _visual_summary(widget: bool, header: str, body: str, log_url: str | None) -> str:
    try:
        attrs = dict(word.split("=", 1) for word in shlex.split(header) if "=" in word)
    except ValueError:
        attrs = {}
    title = unescape(attrs.get("title", ""))
    desc = unescape(attrs.get("desc", ""))
    if not (title and desc) and body:
        body_title, body_desc = _visual_metadata(widget, body)
        title, desc = title or body_title, desc or body_desc
    title = _visual_literal(title, 160)
    desc = _visual_literal(desc, 400)
    if widget:
        heading = f"⚡ Виджет: {title}" if title else "⚡ Интерактивный виджет"
    else:
        heading = f"📊 График: {title}" if title else "📊 Интерактивный график"
    link = (f"↗️ Интерактивно в дашборде: {log_url}" if log_url
            else "↗️ Интерактивно в веб-дашборде Orchestra")
    return "\n".join(filter(None, (heading, desc, link)))


_VISUAL_INFO = re.compile(
    r"(?<!`)(`{3,}[ \t]*(?:chart|echarts|widget|html-widget)[ \t]+)([^\r\n]*)",
    re.IGNORECASE,
)


def _mask_metadata_ticks(match: re.Match) -> str:
    # A stray inline code span in an info string invalidates the entire opener
    # in CommonMark. Mask only its ticks for parsing, keeping byte offsets intact.
    # A same-line closing fence may instead delimit an ordinary inline example.
    if "```" in match[2]:
        return match[0]
    return match[1] + match[2].replace("`", " ")


def collapse_visuals(text: str, *, log_url: str | None = None) -> str:
    """Replace visual fences by UTF-8 source range, including unclosed fences."""
    if "```" not in text and "~~~" not in text:
        return text
    source = text.encode()
    parts = []
    offset = 0
    events = iter(pyromark.events_with_range(_VISUAL_INFO.sub(_mask_metadata_ticks, text)))
    for event, span in events:
        block = event.get("Start") if isinstance(event, dict) else None
        code = block.get("CodeBlock") if isinstance(block, dict) else None
        if not isinstance(code, dict):
            continue
        info = code.get("Fenced", "").split(None, 1)
        if not info or info[0].lower() not in ("chart", "echarts", "widget", "html-widget"):
            continue
        widget = info[0].lower() in ("widget", "html-widget")
        start, end = span["start"], span["end"]
        # The AST already unescaped quotes in the info string. Read the original
        # attributes, but use AST text for the body to drop quote/list prefixes.
        header = source[start:min(end, start + 4096)].splitlines()[0].decode(errors="ignore")
        body = []
        for child, _ in events:
            if child == {"End": "CodeBlock"}:
                break
            if end - start <= 256 * 1024 and isinstance(child, dict) and "Text" in child:
                body.append(child["Text"])
        summary = _visual_summary(widget, header, "".join(body), log_url)
        parts.extend((source[offset:start], summary.encode()))
        # An unclosed fence may end with the line break that ends its container.
        if source[end - 1:end] in (b"\r", b"\n"):
            parts.append(b"\r\n" if source[end - 2:end] == b"\r\n" else source[end - 1:end])
        offset = end
    if not parts:
        return text
    parts.append(source[offset:])
    return b"".join(parts).decode()


def telegram_rich_fallback(text: str, *, log_url: str | None = None) -> str:
    """Rewrite visual fences, semantic markup and tables before Telegram entity conversion."""
    text = collapse_visuals(text, log_url=log_url)
    source = text.encode()
    edits = _semantic_edits(text, source)
    if not edits and b"|" not in source:
        return text

    # Only the table parser sees the mask. One ASCII byte per pipe keeps its
    # UTF-8 ranges valid for slicing the real text, including inline code.
    table_source = source
    if b"|" in source and b":" in source:
        table_source = _TABLE_INLINE.sub(lambda m: m[0].replace(b"|", b"x"), source)
    parts = []
    table_parts = []
    offset = 0
    for start, end, replacement in sorted(edits):
        parts.extend((source[offset:start], replacement))
        table_parts.extend((table_source[offset:start], replacement.replace(b"|", b"x")))
        offset = end
    parts.append(source[offset:])
    table_parts.append(table_source[offset:])
    return _rewrite_tables_for_telegram(b"".join(parts), b"".join(table_parts))


def utf16_len(text: str) -> int:
    """Return length of text in UTF-16 code units (Telegram Bot API entity unit)."""
    return len(text.encode("utf-16-le")) // 2


def _utf16_prefix_offsets(text: str) -> list[int]:
    offsets = [0] * (len(text) + 1)
    acc = 0
    for idx, ch in enumerate(text):
        acc += 2 if ord(ch) > 0xFFFF else 1
        offsets[idx + 1] = acc
    return offsets


def _entity_span(entity) -> tuple[int, int]:
    if isinstance(entity, dict):
        return int(entity["offset"]), int(entity["length"])
    return int(entity.offset), int(entity.length)


def _entity_type(entity) -> str:
    if isinstance(entity, dict):
        raw = entity.get("type", "")
    else:
        raw = getattr(entity, "type", "")
    return str(getattr(raw, "value", raw) or "").lower()


def _clone_entity(entity, *, offset: int, length: int):
    model_copy = getattr(entity, "model_copy", None)
    if callable(model_copy):
        return model_copy(update={"offset": offset, "length": length})
    if isinstance(entity, dict):
        return {**entity, "offset": offset, "length": length}
    to_dict = getattr(entity, "to_dict", None)
    if callable(to_dict):
        data = to_dict()
        data["offset"] = offset
        data["length"] = length
        return type(entity)(**data)
    copied = copy.copy(entity)
    copied.offset = offset
    copied.length = length
    return copied


def _slice_entities(entities: list | None, c_start: int, c_end: int) -> list | None:
    if not entities or c_end <= c_start:
        return None
    sliced = []
    for entity in entities:
        e_offset, e_length = _entity_span(entity)
        if e_length <= 0:
            continue
        e_end = e_offset + e_length
        if e_end <= c_start or e_offset >= c_end:
            continue
        ov_start = max(e_offset, c_start)
        ov_end = min(e_end, c_end)
        if ov_end > ov_start:
            sliced.append(
                _clone_entity(entity, offset=ov_start - c_start, length=ov_end - ov_start)
            )
    return sliced or None


def _choose_utf16_cut(
    text: str,
    u16_offsets: list[int],
    pos: int,
    limit: int,
    pre_spans: list[tuple[int, int]],
) -> tuple[int, int]:
    """Choose a clean (chunk_end, next_pos) within `limit` UTF-16 code units."""
    n = len(text)
    base_u16 = u16_offsets[pos]
    if u16_offsets[n] - base_u16 <= limit:
        return n, n

    max_end = bisect_right(u16_offsets, base_u16 + limit, pos, n + 1) - 1
    if max_end <= pos:
        max_end = pos + 1

    min_u16 = base_u16 + max(1, limit // 4)
    min_end = bisect_right(u16_offsets, min_u16, pos, max_end + 1) - 1
    min_end = max(pos + 1, min_end)

    def _inside_pre(u16_pos: int) -> bool:
        return any(s <= u16_pos < e for s, e in pre_spans)

    # 1. Paragraph break ("\n\n")
    para = text.rfind("\n\n", min_end, min(n, max_end + 2))
    if para >= min_end and para <= max_end:
        next_pos = para + 2
        while next_pos < n and text[next_pos] == "\n" and not _inside_pre(u16_offsets[next_pos]):
            next_pos += 1
        return para, next_pos

    # 2. Line break ("\n")
    nl = text.rfind("\n", min_end, min(n, max_end + 1))
    if nl >= min_end and nl <= max_end:
        return nl, nl + 1

    # 3. Word boundary (space/tab)
    for k in range(min(n - 1, max_end), min_end - 1, -1):
        if text[k] in (" ", "\t"):
            return k, k + 1

    # 4. Hard cut at UTF-16 boundary without splitting ZWJ/variation-selector clusters.
    cut = max_end
    while cut > pos + 1 and (
        text[cut] in ("\u200d", "\ufe0f", "\ufe0e") or text[cut - 1] == "\u200d"
    ):
        cut -= 1
    return cut, cut


def split_utf16_entities(
    text: str,
    entities: list | None,
    limit: int = 4096,
) -> list[tuple[str, list | None]]:
    """Split text into UTF-16-bounded chunks while preserving and re-opening spanning entities."""
    if not text:
        return [("", None)]
    u16_offsets = _utf16_prefix_offsets(text)
    if u16_offsets[-1] <= limit:
        return [(text, list(entities) if entities else None)]

    pre_spans: list[tuple[int, int]] = []
    if entities:
        for entity in entities:
            if _entity_type(entity) == "pre":
                e_off, e_len = _entity_span(entity)
                if e_len > 0:
                    pre_spans.append((e_off, e_off + e_len))

    chunks: list[tuple[str, list | None]] = []
    pos = 0
    n = len(text)
    while pos < n:
        chunk_end, next_pos = _choose_utf16_cut(text, u16_offsets, pos, limit, pre_spans)
        chunk_text = text[pos:chunk_end]
        if chunk_text:
            chunk_ents = _slice_entities(entities, u16_offsets[pos], u16_offsets[chunk_end])
            chunks.append((chunk_text, chunk_ents))
        if next_pos <= pos:
            break
        pos = next_pos

    return chunks or [("", None)]


def truncate_utf16_entities(
    text: str,
    entities: list | None,
    limit: int,
) -> tuple[str, list | None]:
    """Truncate text and entities cleanly at a paragraph/line/word boundary within `limit` UTF-16 units."""
    if not text or limit <= 0:
        return "", None
    u16_offsets = _utf16_prefix_offsets(text)
    if u16_offsets[-1] <= limit:
        return text, list(entities) if entities else None
    chunk_end, _ = _choose_utf16_cut(text, u16_offsets, 0, limit, pre_spans=[])
    trimmed = text[:chunk_end].rstrip()
    trimmed_end_u16 = u16_offsets[len(trimmed)]
    return trimmed, _slice_entities(entities, 0, trimmed_end_u16)
