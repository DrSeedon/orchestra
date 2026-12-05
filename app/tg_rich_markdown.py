"""Convert dashboard semantic markup before Telegram creates UTF-16 entities."""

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
