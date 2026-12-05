"""Compress line-oriented accessibility snapshots for one browser tab.

Refs are opaque strings supplied by the browser. Deltas are for readers, not a
patch protocol: "-" lines (and "< " parent context) describe the old snapshot
and must not be used as click targets.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Literal

_REF = re.compile(r"\[ref=([^\s\[\]]+)\]|(?<![\w@])@(e[0-9]+)(?!\w)")


@dataclass(frozen=True)
class SnapshotDelta:
    """Metrics use Unicode characters, not UTF-8 bytes.

    preserved_refs_count counts distinct current-side IDs visible in text.
    truncated means labels were shortened or full-snapshot lines were omitted;
    it is not set just because a delta leaves out unchanged lines.
    """

    mode: Literal["full", "delta", "unchanged"]
    text: str
    raw_chars: int
    output_chars: int
    savings_pct: float
    preserved_refs_count: int
    truncated: bool


def _lines(text: str) -> list[str]:
    return [line for raw in text.splitlines() if (line := raw.rstrip())]


def _excerpt(label: str) -> str:
    # Cutting e.g. "@e123owner" halfway must not invent an actionable "@e123".
    if invented := _REF.search(label + "…"):
        label = label[: invented.start()]
    return label.rstrip() + "…"


def _clip(line: str, limit: int, prefix: str = "") -> str | None:
    if len(prefix) + len(line) <= limit:
        return prefix + line
    room = limit - len(prefix)
    if room <= 0:
        return None

    refs = list(_REF.finditer(line))
    tokens = " ".join(dict.fromkeys(match[0] for match in refs))
    if len(tokens) > room:
        return None  # An indivisible ref must never be split or silently altered.
    if not tokens:
        return prefix + _excerpt(line[: room - 1])

    before_ref = line[:refs[0].start()]
    label_room = room - len(tokens) - 2  # separator and ellipsis
    if label_room <= 0:
        return prefix + tokens
    if not before_ref.strip():
        # Retain leading refs and still leave a readable role/label after them.
        indent = before_ref[: label_room - 1]
        label = _REF.sub(" ", line[refs[0].start():]).lstrip()
        return prefix + indent + tokens + " " + _excerpt(label[: label_room - len(indent)])
    return prefix + _excerpt(before_ref[:label_room]) + " " + tokens


def _footer(omitted: int, limit: int) -> str:
    for marker in (f"[… {omitted} lines omitted]", f"…{omitted}", str(omitted), "…"):
        if len(marker) <= limit:
            return marker
    return ""


def _full(
    lines: list[str], max_chars: int, max_line_chars: int
) -> tuple[list[str], str, bool]:
    kept: list[str] = []
    size = 0
    truncated = False
    line_limit = min(max_chars, max_line_chars)
    for line in lines:
        clipped = _clip(line, line_limit)
        if clipped is None:
            continue
        next_size = size + bool(kept) + len(clipped)
        if next_size > max_chars:
            break
        kept.append(clipped)
        size = next_size
        truncated |= clipped != line

    if len(kept) == len(lines):
        return kept, "", truncated

    # Reserve room for the omission count, including lines evicted for the footer.
    while True:
        footer = _footer(len(lines) - len(kept), line_limit)
        if not kept or size + (1 + len(footer) if footer else 0) <= max_chars:
            return kept, footer, True
        size -= len(kept.pop()) + bool(kept)


def _parents(lines: list[str]) -> list[int | None]:
    parents: list[int | None] = []
    stack: list[tuple[int, int]] = []
    for index, line in enumerate(lines):
        indent = len(line) - len(line.lstrip())
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parents.append(stack[-1][1] if stack else None)
        stack.append((indent, index))
    return parents


def _edits(old: list[str], new: list[str]) -> Iterator[tuple[int, int, int, int]]:
    # Remove matching edges before matching the middle. Repetitive AX tables can
    # contain thousands of identical cells; keep difflib's autojunk heuristic.
    start = 0
    for before, after in zip(old, new):
        if before != after:
            break
        start += 1
    old_end, new_end = len(old), len(new)
    while old_end > start and new_end > start and old[old_end - 1] == new[new_end - 1]:
        old_end -= 1
        new_end -= 1
    matcher = SequenceMatcher(None, old[start:old_end], new[start:new_end])
    for tag, i, j, k, end in matcher.get_opcodes():
        if tag != "equal":
            yield i + start, j + start, k + start, end + start


def _delta(
    old: list[str], new: list[str], full_chars: int, max_line_chars: int
) -> tuple[list[str], list[str], bool] | None:
    rendered: list[str] = []
    current: list[str] = []
    size = 0
    truncated = False

    def append(line: str, prefix: str = "", *, live: bool = False) -> bool:
        nonlocal size, truncated
        clipped = _clip(line, max_line_chars, prefix) if prefix else line
        if clipped is None or len(clipped) > max_line_chars:
            return False
        size += len(clipped) + bool(rendered)
        if 4 * size >= 3 * full_chars:
            return False
        rendered.append(clipped)
        if live:
            current.append(clipped)
        truncated |= clipped != prefix + line
        return True

    old_parents, new_parents = _parents(old), _parents(new)
    for i, j, k, end in _edits(old, new):
        # Zero-based offsets and counts in the normalized old/new snapshots.
        if not append(f"@@ -{i},{j - i} +{k},{end - k} @@"):
            return None
        live = k < end
        lines, parents, start = (new, new_parents, k) if live else (old, old_parents, i)
        if (parent := parents[start]) is not None:
            if not append(lines[parent], "> " if live else "< ", live=live):
                return None
        for index in range(i, j):
            if not append(old[index], "- "):
                return None
        for index in range(k, end):
            if not append(new[index], "+ ", live=True):
                return None
    return rendered, current, truncated


def compute_snapshot_delta(
    prev_text: str | None,
    curr_text: str,
    *,
    max_chars: int = 6000,
    max_line_chars: int = 200,
    url_changed: bool = False,
) -> SnapshotDelta:
    """Compare snapshots after dropping blank lines and trailing whitespace.

    A delta must fit in strictly less than 75% of the bounded full output.
    Whole lines (and their refs) can be omitted from full output due to budgets;
    extremely small caps may only fit a compact omission count or an ellipsis.
    """
    if max_chars < 0 or max_line_chars < 0:
        raise ValueError("snapshot character limits must be non-negative")

    raw_chars = len(curr_text)

    def result(
        mode: Literal["full", "delta", "unchanged"],
        output: str,
        current: list[str],
        truncated: bool,
    ) -> SnapshotDelta:
        refs = {bracket or at for line in current for bracket, at in _REF.findall(line)}
        output_chars = len(output)
        savings = 100 * (raw_chars - output_chars) / raw_chars if raw_chars else 0.0
        return SnapshotDelta(mode, output, raw_chars, output_chars, savings, len(refs), truncated)

    new = _lines(curr_text)
    old = None if prev_text is None or url_changed else _lines(prev_text)
    if old == new:
        marker = "[unchanged]"
        limit = min(max_chars, max_line_chars)
        return result("unchanged", marker if len(marker) <= limit else "="[:limit], [], False)

    content, footer, truncated = _full(new, max_chars, max_line_chars)
    full = "\n".join([*content, footer] if footer else content)
    if old is not None and (delta := _delta(old, new, len(full), max_line_chars)):
        rendered, current, delta_truncated = delta
        return result("delta", "\n".join(rendered), current, delta_truncated)
    return result("full", full, content, truncated)


class BrowserSnapshotTracker:
    """Track one sequential tab; pass its URL or explicit navigation signal.

    A missing URL leaves the last known URL in place. The tracker stores the
    unabridged snapshot, including lines omitted from the emitted output. Use
    reset() when switching tabs or when the reader loses its snapshot history.
    """

    def __init__(self, *, max_chars: int = 6000, max_line_chars: int = 200) -> None:
        self.max_chars = max_chars
        self.max_line_chars = max_line_chars
        self.reset()

    def reset(self) -> None:
        self._prev_text: str | None = None
        self._url: str | None = None

    def update(
        self, curr_text: str, *, url: str | None = None, url_changed: bool = False
    ) -> SnapshotDelta:
        navigated = url_changed or (
            url is not None and self._url is not None and url != self._url
        )
        result = compute_snapshot_delta(
            self._prev_text,
            curr_text,
            max_chars=self.max_chars,
            max_line_chars=self.max_line_chars,
            url_changed=navigated,
        )
        self._prev_text = curr_text
        if url is not None or navigated:
            self._url = url
        return result
