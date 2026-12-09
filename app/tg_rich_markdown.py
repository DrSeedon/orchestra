"""Convert dashboard semantic markup before Telegram creates UTF-16 entities."""

import copy
import re
from bisect import bisect_right

import pyromark


_BADGES = {
    b"ok": "🟢 ", b"green": "🟢 ", b"err": "🔴 ", b"red": "🔴 ",
    b"warn": "🟡 ", b"amber": "🟡 ", b"info": "", b"blue": "",
    b"violet": "", b"accent": "", b"grad": "", b"muted": "", b"bar": "",
}
_CALLOUTS = {
    b"ok": ("🟢", "Успех"), b"err": ("🔴", "Ошибка"),
    b"warn": ("🟡", "Предупреждение"), b"info": ("ℹ️", "Сведения"),
    b"tip": ("💡", "Совет"), b"note": ("ℹ️", "Заметка"),
    b"warning": ("🟡", "Предупреждение"), b"important": ("❗", "Важно"),
    b"caution": ("🔴", "Осторожно"),
}
_INLINE_START = re.compile(rb":(" + b"|".join(_BADGES) + rb")\[")
_INLINE = re.compile(rb"(?<!\\)(?:\\\\)*(" + _INLINE_START.pattern + rb"((?:`[^`\r\n]+`|[^\[\]\r\n`])+)\])")
_CODE_SPAN_SPLIT = re.compile(r"(`[^`\r\n]+`)")
_CALLOUT = re.compile(
    rb">[ \t]*\[!(" + b"|".join(_CALLOUTS) + rb")\](?:[ \t]+([^\r\n]*))?(?=\r?\n|$)",
    re.IGNORECASE,
)
_BAR = re.compile(r"([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))\s*%?(?:\s*\\?\|\s*(.*))?")


def _literal(text: str) -> str:
    return re.sub(r"([\\`*_\[\]<>~|])", r"\\\1", text)


def _literal_with_code(text: str, *, unwrap_bold: bool = False) -> str:
    if unwrap_bold:
        text = re.sub(r"\*\*([^\r\n]+?)\*\*", r"\1", text)
    if "`" not in text:
        return _literal(text)
    return "".join(
        part if len(part) >= 2 and part[0] == "`" and part[-1] == "`" else _literal(part)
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
    is_bold_badge = already_bold or kind not in (b"muted", b"bar")
    label = _literal_with_code(label, unwrap_bold=is_bold_badge)
    if label and not already_bold and kind not in (b"muted", b"bar"):
        label = f"**{label}**"
    return _BADGES[kind] + label


def telegram_rich_fallback(text: str) -> str:
    """Rewrite semantic tokens in prose while keeping the original code bytes."""
    source = text.encode("utf-8")
    if not _INLINE_START.search(source) and b"[!" not in source:
        return text

    edits: list[tuple[int, int, bytes]] = []
    protected: list[tuple[int, int]] = []
    bold_ranges: list[tuple[int, int]] = []
    # pyromark is also the parser behind telegramify-markdown. Its source offsets
    # are UTF-8 bytes, including in fenced code nested in quotes or lists.
    for event, span in pyromark.events_with_range(text):
        if not isinstance(event, dict):
            continue
        start, end = span["start"], span["end"]
        block = event.get("Start")
        if "Code" in event or (isinstance(block, dict) and "CodeBlock" in block):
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
                    clean_title = _literal_with_code(title.decode("utf-8"), unwrap_bold=True)
                    edits.append((start, title_end, f"> {icon} **{clean_title}**".encode()))
                    bold_ranges.append((title_start, title_end))
                else:
                    edits.append((start, header.end(), f"> {icon} **{default_title}**".encode()))

    bold_ranges.sort()
    # Store sorted start offsets with their outermost end for nested strong spans.
    bold_ends = []
    for _, end in bold_ranges:
        bold_ends.append(max(end, bold_ends[-1]) if bold_ends else end)
    code = iter(protected)
    code_start, code_end = next(code, (len(source), len(source)))
    for match in _INLINE.finditer(source):
        start, end = match.span(1)
        while code_end <= start:
            code_start, code_end = next(code, (len(source), len(source)))
        if code_start <= start < code_end:
            continue
        bold = bisect_right(bold_ranges, (start, len(source))) - 1
        replacement = _badge(match[2], match[3].decode().strip(), bold >= 0 and end <= bold_ends[bold])
        edits.append((start, end, replacement.encode()))

    parts = []
    offset = 0
    for start, end, replacement in sorted(edits):
        parts.extend((source[offset:start], replacement))
        offset = end
    parts.append(source[offset:])
    return b"".join(parts).decode()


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
