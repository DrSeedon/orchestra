"""Turn-scoped tool and budget guards, and a session-scoped cache diagnostic."""

from dataclasses import dataclass
import hashlib
import json
import os
import re

LOOP_DETECT_ENABLED = os.getenv("ORCHESTRA_LOOP_DETECT_ENABLED", "1") != "0"
LOOP_WARN_STREAK = int(os.getenv("ORCHESTRA_LOOP_DETECT_WARN_STREAK", "3"))
LOOP_STOP_STREAK = int(os.getenv("ORCHESTRA_LOOP_DETECT_STOP_STREAK", "5"))


def fingerprint(value) -> str:
    normalized = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(normalized.encode()).hexdigest()


_MCP_HINT = "\n[orchestra loop guard] "
_MCP_HINT_PATTERN = re.compile(r'(?:\n|\\n)\[orchestra loop guard\] (?:[^"\r\n\\]|\\u[0-9a-fA-F]{4})*')


def mcp_guard_hint(reminder: str) -> str:
    return _MCP_HINT + reminder


def result_fingerprint(content: str, *, is_error: bool) -> str:
    return fingerprint((_MCP_HINT_PATTERN.sub("", content), is_error))


@dataclass(frozen=True)
class LoopObservation:
    streak: int
    warn: bool
    stop: bool

    def reminder(self, *, same_result: bool = True) -> str:
        result = " с тем же результатом" if same_result else ""
        return f"Повторяющийся идентичный вызов #{self.streak}{result}. Смени подход или остановись."


class LoopDetector:
    def __init__(self, *, enabled: bool = LOOP_DETECT_ENABLED,
                 warn_streak: int = LOOP_WARN_STREAK, stop_streak: int = LOOP_STOP_STREAK):
        self.enabled = enabled
        self.warn_streak = warn_streak
        self.stop_streak = stop_streak
        self._previous = None
        self._streak = 0

    def observe(self, tool_name: str, args_hash: str | None,
                result_hash: str | None = None) -> LoopObservation:
        signature = (tool_name, args_hash, result_hash) if tool_name and args_hash else None
        if not self.enabled or signature is None:
            self._previous = None
            self._streak = 0
        else:
            self._streak = self._streak + 1 if signature == self._previous else 1
            self._previous = signature
        return LoopObservation(
            self._streak,
            0 < self.warn_streak == self._streak,
            0 < self.stop_streak <= self._streak,
        )


class CacheBustDetector:
    _FIELDS = {
        "system_prompt_changed": "system_prompt",
        "tool_schemas_changed": "tool_schemas",
        "skills_index_changed": "skill_index",
        "worker_memory_changed": "worker_memory",
        "history_compacted_or_rewritten": "history_prefix",
    }

    def __init__(self):
        self._previous: tuple[str, str, float, int] | None = None

    def observe(self, *, runtime: str, model: str, start: float, end: float,
                input_tokens: int, cache_read: int | None, ttl: float,
                prefix_changes=()) -> dict | None:
        previous = self._previous
        self._previous = (runtime, model, end, cache_read) if cache_read is not None else None
        if previous is None or previous[:2] != (runtime, model) or cache_read is None:
            return None
        elapsed = max(0, start - previous[2])
        prev_cache_read = previous[3]
        if (prev_cache_read < 20_000 or elapsed >= ttl or input_tokens < 20_000
                or cache_read >= 0.25 * prev_cache_read):
            return None
        return {
            "prev_cache_read": prev_cache_read,
            "curr_cache_read": cache_read,
            "elapsed_s": round(elapsed, 3),
            "model": model,
            "changed_fields": [field for reason, field in self._FIELDS.items()
                               if reason in prefix_changes],
        }
