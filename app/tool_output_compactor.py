"""Deterministic first-delivery previews and process-local, expiring raw archives.

Errors and the final summary outrank the preview budget. The archive contains the
original text, never the filtered preview. No persisted conversation is rewritten.
"""

from __future__ import annotations

import io
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import unicodedata
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass
from re import _parser as regex_parser
from typing import Iterable, TextIO

DEFAULT_PREVIEW_CHARS = 12_000
MAX_PAGE_CHARS = 30_000
_REGEX_LINE_CHARS = 2048
_REGEX_MAX_CHOICES = 4096
_REGEX_SCAN_SECONDS = 5
_REGEX_ATOMS = (regex_parser.LITERAL, regex_parser.NOT_LITERAL, regex_parser.IN, regex_parser.ANY)
_IMPORTANT = re.compile(r"error|fail(?:ed|ure)?|traceback|exception|exit[_ ]?code", re.I)


def _is_emoji_codepoint(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x1F000 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2300 <= cp <= 0x23FF
        or 0x2B00 <= cp <= 0x2BFF
        or 0x2194 <= cp <= 0x21AA
        or 0x25AA <= cp <= 0x25FE
        or cp in (0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x2139, 0x3030, 0x303D, 0x3297, 0x3299)
    )


def _is_invisible_strip_char(ch: str) -> bool:
    cp = ord(ch)
    if cp < 0x80:
        return False
    if 0xE0000 <= cp <= 0xE007F:
        return True
    return unicodedata.category(ch) == "Cf"


def strip_invisible_unicode(text: str) -> str:
    """Strip invisible formatting/control Unicode characters used for prompt injection.

    Removes Unicode category Cf (zero-width spaces/marks U+200B..U+200F, bidi overrides
    and isolates U+202A..U+202E / U+2066..U+2069, soft hyphen U+00AD, BOM U+FEFF) and
    Unicode tag characters (U+E0000..U+E007F), while preserving U+200D (ZWJ) only when
    joining valid emoji code points.
    """
    if not text or text.isascii():
        return text
    has_candidate = False
    for ch in text:
        if _is_invisible_strip_char(ch):
            has_candidate = True
            break
    if not has_candidate:
        return text

    out: list[str] = []
    n = len(text)
    for i, ch in enumerate(text):
        if not _is_invisible_strip_char(ch):
            out.append(ch)
            continue
        if ch == "\u200d" and out and i + 1 < n:
            prev = out[-1]
            left_ok = (
                (_is_emoji_codepoint(out[-2]) if len(out) >= 2 else False)
                if prev == "\ufe0f"
                else _is_emoji_codepoint(prev)
            )
            if left_ok and _is_emoji_codepoint(text[i + 1]):
                out.append(ch)
    return "".join(out)


@dataclass(frozen=True)
class CompactPreview:
    preview: str
    total_chars: int
    omitted_chars: int


def compact_lines(lines: Iterable[str], budget: int = DEFAULT_PREVIEW_CHARS) -> CompactPreview:
    """Stream RTK runs plus head/error/tail selection with bounded ordinary text.

    Exact repeated non-error lines are folded. Diff headers, grep paths and build
    summaries survive in the head/tail; every error line and traceback survives,
    even when this makes the preview exceed its soft budget.
    """
    budget = max(32, budget)
    edge = budget // 3
    head: dict[int, tuple[str, int]] = {}
    head_raw_sizes: dict[int, int] = {}
    tail: deque[tuple[int, str, int]] = deque()
    important: dict[int, tuple[str, int]] = {}
    short: list[str] = []
    total = tail_chars = head_chars = seq = 0
    previous = None
    repeated = 0
    traceback = False

    def retain(text: str, raw_chars: int, critical: bool = False) -> None:
        nonlocal seq, tail_chars, head_chars
        seq += 1
        if head_chars < edge:
            part = text[:edge - head_chars]
            head[seq] = (part, min(raw_chars, len(part)))
            head_raw_sizes[seq] = raw_chars
            head_chars += len(part)
        if critical:
            important[seq] = (text, raw_chars)
        # A single huge ordinary line must not make the preview unbounded.
        suffix = text[-edge:]
        tail.append((seq, suffix, min(raw_chars, len(suffix))))
        tail_chars += len(suffix)
        while len(tail) > 1 and tail_chars > edge:
            _, old, _ = tail.popleft()
            tail_chars -= len(old)

    for raw_line in lines:
        line = strip_invisible_unicode(raw_line)
        total += len(line)
        if total <= budget:
            short.append(line)
        else:
            short.clear()
        critical = bool(_IMPORTANT.search(line))
        if "Traceback (most recent call last)" in line:
            traceback = True
        in_traceback = traceback
        if traceback and line.strip() and not line[0].isspace() and "Traceback" not in line:
            traceback = False
        if line == previous and not critical and not in_traceback:
            repeated += 1
            continue
        if repeated:
            retain(f"... [repeated {repeated} times]\n", 0)
            repeated = 0
        retain(line, len(line), critical or in_traceback)
        previous = line
    if repeated:
        retain(f"... [repeated {repeated} times]\n", 0)
    # Preserve every byte of short output, including trailing newlines, for API compatibility.
    if total <= budget:
        text = ''.join(short)
        return CompactPreview(text, total, 0)
    selected = dict(head)
    for n, text, size in tail:
        # A line selected as both a clipped head and tail must retain both edges.
        if n in selected and head_raw_sizes[n] > selected[n][1]:
            prefix, prefix_size = selected[n]
            raw_size = head_raw_sizes[n]
            if raw_size > prefix_size + size:
                selected[n] = (prefix + '\n... (truncated line) ...\n' + text, prefix_size + size)
            else:
                selected[n] = (prefix + text[prefix_size + size - raw_size:], raw_size)
        elif n not in selected:
            selected[n] = (text, size)
    selected.update(important)
    preview = []
    last = 0
    for n, (text, _) in sorted(selected.items()):
        if n > last + 1:
            preview.append('\n... (truncated) ...\n')
        preview.append(text)
        last = n
    retained = sum(size for _, size in selected.values())
    return CompactPreview(''.join(preview), total, max(0, total - retained))


def compact_text(text: str, budget: int = DEFAULT_PREVIEW_CHARS) -> CompactPreview:
    return compact_lines(io.StringIO(text), budget)


def tool_result_preview(text: str) -> str:
    """Expose the original status header to existing tool-error classifiers."""
    if not text.startswith('{'):
        return text
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return text
    if (isinstance(value, dict) and value.get('result_id') and value.get('complete') is False
            and isinstance(value.get('preview'), str)):
        return value['preview']
    return text


@dataclass
class _ArchivedResult:
    owner: str
    stream: TextIO
    total_chars: int
    created_at: float
    cursor: int = 0


class ToolResultUnavailable(ValueError):
    """The result is missing, expired, or outside the caller's scope."""


def validate_tool_result_search(*, query: str, regex: bool, cursor: int,
                                limit: int, context_lines: int) -> bool:
    """Validate raw arguments before an RPC layer can coerce their types."""
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    if not isinstance(regex, bool):
        raise ValueError("regex must be a boolean")
    if not regex and not query.strip():
        return False
    max_query = 256 if regex else 512
    if len(query) > max_query:
        raise ValueError(f"query must be at most {max_query} characters")
    if regex and not query:
        raise ValueError("regex query must not be empty")
    if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
        raise ValueError("cursor must be a nonnegative hunk index")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("limit must be a positive character count")
    if (isinstance(context_lines, bool) or not isinstance(context_lines, int)
            or not 0 <= context_lines <= 10):
        raise ValueError("context_lines must be an integer from 0 to 10")
    return True


def _regex_choices(pattern: regex_parser.SubPattern) -> int:
    """Bound backtracking paths per starting position on a capped line."""
    choices = 1
    for op, value in pattern:
        if op in _REGEX_ATOMS or op == regex_parser.AT:
            continue
        if op == regex_parser.SUBPATTERN:
            choices *= _regex_choices(value[3])
        elif op == regex_parser.BRANCH:
            choices *= sum(_regex_choices(branch) for branch in value[1])
        elif op in (regex_parser.MAX_REPEAT, regex_parser.MIN_REPEAT, regex_parser.POSSESSIVE_REPEAT):
            minimum, maximum, body = value
            # Repeated bodies must consume a fixed number of characters per
            # iteration, with no branches, assertions, or inner repetitions.
            atoms = body
            while len(atoms) == 1 and atoms[0][0] == regex_parser.SUBPATTERN:
                atoms = atoms[0][1][3]
            if not atoms or any(atom not in _REGEX_ATOMS for atom, _ in atoms):
                raise ValueError("unsafe regex: repeated groups must contain fixed-width character matches")
            if op != regex_parser.POSSESSIVE_REPEAT:
                choices *= max(1, min(maximum, _REGEX_LINE_CHARS // len(atoms)) - minimum + 1)
        else:
            raise ValueError("unsafe regex: lookarounds, backreferences, and other complex constructs are unsupported")
        if choices > _REGEX_MAX_CHOICES:
            raise ValueError("unsafe regex: too many combinations of repetitions or alternatives")
    return choices


def _compile_search_regex(query: str) -> re.Pattern:
    try:
        pattern = re.compile(query, re.IGNORECASE)
        parsed = regex_parser.parse(query, re.IGNORECASE)
    except (re.error, OverflowError) as err:
        raise ValueError(f"invalid regex: {err}") from err
    _regex_choices(parsed)
    return pattern


class _ArchiveReader(io.RawIOBase):
    """Read an immutable archive with a private offset, even after eviction."""

    def __init__(self, fd: int):
        self._fd = fd
        self._offset = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_END:
            offset += os.fstat(self._fd).st_size
        elif whence == os.SEEK_CUR:
            offset += self._offset
        self._offset = offset
        return offset

    def readinto(self, buffer) -> int:
        data = os.pread(self._fd, len(buffer), self._offset)
        buffer[:len(data)] = data
        self._offset += len(data)
        return len(data)

    def close(self) -> None:
        if not self.closed:
            super().close()
            os.close(self._fd)


@dataclass
class _SearchHunk:
    start: int
    end: int
    offset: int
    matches: int
    score: int


def _scan_search(stream: TextIO, query: str, pattern: re.Pattern | None,
                 context: int) -> tuple[str, list[_SearchHunk], int]:
    phrase = query.lower()
    tokens = phrase.split()
    terms = tuple(dict.fromkeys(tokens)) if len(tokens) >= 2 else ()
    exact: list[_SearchHunk] = []
    all_terms: list[_SearchHunk] = []
    any_term: list[_SearchHunk] = []
    offsets: deque[int] = deque(maxlen=context + 1)
    total_lines = 0
    deadline = time.monotonic() + _REGEX_SCAN_SECONDS
    while True:
        offset = stream.tell()
        line = stream.readline()
        if not line:
            break
        offsets.append(offset)
        total_lines += 1
        score = 1
        if pattern is not None:
            if time.monotonic() > deadline:
                raise ValueError("regex search exceeded its time budget")
            if not pattern.search(line[:_REGEX_LINE_CHARS].rstrip("\r\n")):
                continue
            hunks = exact
        else:
            lowered = line.rstrip("\r\n").lower()
            if phrase in lowered:
                if not exact:
                    all_terms.clear()
                    any_term.clear()
                hunks = exact
            elif terms and not exact:
                score = sum(term in lowered for term in terms)
                if score == len(terms):
                    if not all_terms:
                        any_term.clear()
                    hunks = all_terms
                elif score and not all_terms:
                    hunks = any_term
                else:
                    continue
            else:
                continue
        start = max(1, total_lines - context)
        end = total_lines + context
        if hunks and start <= hunks[-1].end + 1:
            previous = hunks[-1]
            previous.end = end
            previous.matches += 1
            previous.score = max(previous.score, score)
        else:
            hunks.append(_SearchHunk(start, end, offsets[0], 1, score))

    if pattern is not None:
        mode, hunks = "regex", exact
    elif exact or not terms:
        mode, hunks = "phrase", exact
    elif all_terms:
        mode, hunks = "all_terms", all_terms
    else:
        mode, hunks = "any_term", any_term
    if hunks:
        hunks[-1].end = min(hunks[-1].end, total_lines)
    if mode == "any_term":
        # Rank a hunk by its strongest matching line, breaking ties by line number.
        hunks.sort(key=lambda hunk: (-hunk.score, hunk.start))
    return mode, hunks, total_lines


def _format_search_hunk(stream: TextIO, hunk: _SearchHunk, limit: int) -> tuple[str, bool]:
    stream.seek(hunk.offset)
    parts = [f"@@ lines {hunk.start}-{hunk.end} @@"]
    length = len(parts[0])
    for number in range(hunk.start, hunk.end + 1):
        if length > limit:
            break
        # Read just enough to include the visible line and detect truncation.
        line = stream.readline(limit - length + 2).rstrip("\r\n")
        part = f"\n{number:>5}: {line}"
        parts.append(part)
        length += len(part)
    text = "".join(parts)
    if length <= limit:
        return text, True
    return text[:limit - 1].rstrip() + "…", False


class ToolResultStore:
    """Bounded number of disk-backed archives; opaque IDs and workspace/session scope.

    Expiry/restart is explicit on read. Never imply that an evicted result is empty.
    Text cursors count Unicode characters, not UTF-8 bytes or text seek cookies.
    """

    def __init__(self, max_results: int = 64, ttl_seconds: float = 1800):
        self.max_results = max_results
        self.ttl_seconds = ttl_seconds
        self._results: OrderedDict[str, _ArchivedResult] = OrderedDict()
        self._lock = threading.RLock()
        self._id_salt = uuid.uuid4().bytes

    def _expire(self) -> None:
        now = time.monotonic()
        for key, value in list(self._results.items()):
            if now - value.created_at >= self.ttl_seconds:
                self._results.pop(key).stream.close()
        while len(self._results) > self.max_results:
            _, old = self._results.popitem(last=False)
            old.stream.close()

    def present(self, text: str, *, owner: str, budget: int = DEFAULT_PREVIEW_CHARS,
                reader_tool: str = "read_tool_result_page", hard_limit: bool = False) -> str:
        return self.present_stream(io.StringIO(text), owner=owner, budget=budget,
                                   reader_tool=reader_tool, hard_limit=hard_limit)

    def present_stream(self, source: TextIO, *, owner: str,
                       budget: int = DEFAULT_PREVIEW_CHARS,
                       reader_tool: str = "read_tool_result_page", hard_limit: bool = False) -> str:
        archive = tempfile.SpooledTemporaryFile(max_size=256_000, mode='w+t',
                                               encoding='utf-8', newline='')
        digest = hashlib.sha256(self._id_salt + owner.encode('utf-8') + b'\0')

        def tee():
            for raw_line in source:
                line = strip_invisible_unicode(raw_line)
                digest.update(line.encode('utf-8'))
                archive.write(line)
                yield line

        try:
            result = compact_lines(tee(), budget)
            # A single error line can exhaust a model window. Callers with a hard
            # limit still archive the entire result, including every diagnostic.
            limit = max(32, budget)
            if hard_limit and len(result.preview) > limit:
                edge = (limit - 5) // 2
                preview = result.preview[:edge] + " ... " + result.preview[-edge:]
                result = CompactPreview(preview, result.total_chars, result.total_chars - edge * 2)
            if result.omitted_chars == 0:
                archive.close()
                return result.preview
            # Stable for exact repeats in this store, opaque across restarts/owners.
            # This also preserves the existing repeat-result loop guard.
            result_id = digest.hexdigest()[:32]
            archive.seek(0)
            with self._lock:
                previous = self._results.pop(result_id, None)
                if previous:
                    previous.stream.close()
                self._results[result_id] = _ArchivedResult(owner, archive, result.total_chars, time.monotonic())
                self._expire()
            envelope = {
                "preview": result.preview, "result_id": result_id,
                "total_chars": result.total_chars, "omitted_chars": result.omitted_chars,
                "complete": False, "next_cursor": 0,
            }
            if budget >= 512:
                envelope.update(read_with=f'{reader_tool}(result_id, cursor=0, limit=12000, query="")',
                                archive_ttl_seconds=self.ttl_seconds)
            elif hard_limit or reader_tool != "read_tool_result_page":
                envelope["read_with"] = reader_tool
            return json.dumps(envelope, ensure_ascii=False, separators=(',', ':'))
        except BaseException:
            archive.close()
            raise

    def read(self, result_id: str, *, owner: str, cursor: int = 0,
             limit: int = DEFAULT_PREVIEW_CHARS, query: str = "", regex: bool = False,
             context_lines: int = 2) -> dict:
        if validate_tool_result_search(query=query, regex=regex, cursor=cursor,
                                       limit=limit, context_lines=context_lines):
            return self._search(result_id, owner, cursor, min(limit, MAX_PAGE_CHARS),
                                query, regex, context_lines)
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            raise ValueError('cursor must be a nonnegative character offset')
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError('limit must be a positive character count')
        limit = min(limit, MAX_PAGE_CHARS)
        with self._lock:
            self._expire()
            entry = self._owned_entry(result_id, owner)
            if cursor > entry.total_chars:
                raise ValueError('cursor is beyond the end of the result')
            if cursor < entry.cursor:
                entry.stream.seek(0)
                entry.cursor = 0
            remaining = cursor - entry.cursor
            while remaining:
                skipped = entry.stream.read(min(remaining, 65536))
                remaining -= len(skipped)
            text = entry.stream.read(limit)
            end = cursor + len(text)
            entry.cursor = end
            return {"result_id": result_id, "text": text, "cursor": cursor,
                    "total_chars": entry.total_chars, "omitted_chars": entry.total_chars - len(text),
                    "complete": end == entry.total_chars,
                    "next_cursor": end if end < entry.total_chars else None}

    def _owned_entry(self, result_id: str, owner: str) -> _ArchivedResult:
        entry = self._results.get(result_id)
        if entry is None or entry.owner != owner:
            raise ToolResultUnavailable('tool result unavailable: unknown, expired, or outside caller scope')
        return entry

    def _search(self, result_id: str, owner: str, cursor: int, limit: int,
                query: str, regex: bool, context_lines: int) -> dict:
        pattern = _compile_search_regex(query) if regex else None
        with self._lock:
            self._expire()
            entry = self._owned_entry(result_id, owner)
            fd = os.dup(entry.stream.fileno())
        with io.TextIOWrapper(io.BufferedReader(_ArchiveReader(fd)), encoding="utf-8", newline="") as stream:
            mode, hunks, total_lines = _scan_search(stream, query, pattern, context_lines)
            if cursor > 0 and cursor >= len(hunks):
                raise ValueError("cursor is beyond the end of the search results")
            parts = []
            used = returned_matches = 0
            for index in range(cursor, len(hunks)):
                remaining = limit - used - bool(parts)  # newline between hunks
                if remaining <= 0:
                    break
                hunk = hunks[index]
                text, fits = _format_search_hunk(stream, hunk, remaining)
                if parts and not fits:
                    break
                parts.append(text)
                used = limit - remaining + len(text)
                returned_matches += hunk.matches
            end = cursor + len(parts)
        next_cursor = end if end < len(hunks) else None
        return {
            "result_id": result_id, "query": query, "regex": regex, "context_lines": context_lines,
            "match_mode": mode, "text": "\n".join(parts), "cursor": cursor,
            "next_cursor": next_cursor, "complete": next_cursor is None,
            "total_matches": sum(hunk.matches for hunk in hunks), "returned_matches": returned_matches,
            "total_hunks": len(hunks), "returned_hunks": len(parts),
            "total_lines": total_lines, "total_chars": entry.total_chars,
        }

    def close(self) -> None:
        with self._lock:
            for entry in self._results.values():
                entry.stream.close()
            self._results.clear()


TOOL_RESULTS = ToolResultStore()
