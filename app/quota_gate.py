"""Единственное правило допуска по квоте местного пула (#343, V-1121).

Claude и местный Codex используют одну линию: день/ночь Красноярска, запас
восемь часов и огибающую правил текущего окна. Сброс начинает огибающую заново.
Названия полей ``claude_*`` сохранены для совместимости с историей политик.
Местные Codex-оркестраторы проходят тот же гейт; Claude-оркестраторы сохраняют
своё исключение. Hub использует собственный пул и собственный допуск.

Неизвестная квота ПРОПУСКАЕТ. Это сквозное решение, а не послабление одного вызова:
отказ на `unknown` при спавне создавал сессию, которую следующий обязательный `/send`
отбивал 429 — мёртвую (#227).
"""

from __future__ import annotations

import math
import time
import os
import json
import logging
import sqlite3
from dataclasses import dataclass, fields, replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Awaitable, Callable, Mapping
from zoneinfo import ZoneInfo

import httpx
from dotenv import dotenv_values

from app.models import (
    PersistentModeError, backend_for_model, claude_profile_for_model,
    provider_account_for_model, resolve_model,
)
from app.runtime_registry import get_runtime


async def require_persistent_capacity() -> None:
    """No cache, inactive-slot fallback or unknown-quota allowance for persistent."""
    from app.hub_relay import relay_base_url

    try:
        async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
            response = await client.get(f"{relay_base_url()}/relay/limits")
        if response.status_code != 200:
            raise ValueError
        raw = response.json()
        if raw.get("error") or raw.get("available", True) is not True:
            raise ValueError
        codex = raw["providers"]["codex"]
        active = codex["active_id"]
        if (codex.get("error") or not isinstance(active, str) or not active.strip()
                or not isinstance(codex["ids"], list)):
            raise ValueError
        slot, = (item for item in codex["ids"] if item["id"] == active)
        if (slot.get("error") or slot.get("rejected") or slot.get("creds_loaded", True) is not True
                or slot["plan"].strip().lower() not in {"pro", "chatgpt pro"}
                or not isinstance(slot["windows"], list)):
            raise ValueError
        weekly, = (window for window in slot["windows"] if window["kind"] == "weekly")
        used = weekly["used_pct"]
        if "resets_at" in weekly and (parse_quota_timestamp(weekly["resets_at"]) or 0) <= time.time():
            raise ValueError
        if (weekly.get("window_minutes", 10080) != 10080
                or type(used) not in (int, float) or not 0 <= used <= 100):
            raise ValueError
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, TypeError, KeyError,
            AttributeError, RecursionError, OverflowError) as exc:
        raise PersistentModeError(
            "persistent refused: /relay/limits cannot confirm active Hub Codex Pro weekly usage", 403,
        ) from exc
    if used >= 70:
        raise PersistentModeError("persistent requires active Hub Codex Pro weekly usage < 70%", 403)


def _env_float_var(name: str, default: float, *, minimum: float, maximum: float) -> float:
    if name not in os.environ:
        return default
    return _parse_float(os.environ[name], name, minimum, maximum)


def _parse_float(raw: object, name: str, minimum: float, maximum: float) -> float:
    raw = str(raw).strip()
    if not raw:
        raise ValueError(f"{name}: value must be a finite number in [{minimum}, {maximum}]")
    try:
        value = float(raw)
    except ValueError as error:
        raise ValueError(f"{name}: value must be a finite number in [{minimum}, {maximum}], got {raw!r}") from error
    if not math.isfinite(value) or not (minimum <= value <= maximum):
        raise ValueError(f"{name}: value must be in [{minimum}, {maximum}], got {raw!r}")
    return value


def _env_gated_lanes(name: str, default: tuple[str, ...]) -> frozenset[str]:
    if name not in os.environ:
        return frozenset(default)
    return _parse_lanes(os.environ[name], name, default)


def _parse_lanes(raw: object, name: str, default: tuple[str, ...]) -> frozenset[str]:
    if raw is None:
        raise ValueError(f"{name}: value must be a comma-separated list of lane names")
    raw = str(raw)
    if raw == "":
        return frozenset()
    raw_parts = [part.strip() for part in raw.split(",")]
    if any(part == "" for part in raw_parts):
        raise ValueError(f"{name}: empty lane name in {raw!r}")
    return frozenset(part.lower() for part in raw_parts)


def _parse_lane_floats(
    raw: object, name: str, minimum: float, maximum: float,
) -> dict[str, float]:
    """Разобрать `lane=pct,lane=pct` — потолок отдельных полос."""
    if raw is None:
        raise ValueError(f"{name}: value must be a comma-separated list of 'lane=percent'")
    raw = str(raw)
    if raw.strip() == "":
        return {}
    result: dict[str, float] = {}
    for part in raw.split(","):
        lane, separator, value = part.partition("=")
        lane = lane.strip().lower()
        if not separator or not lane:
            raise ValueError(f"{name}: expected 'lane=percent', got {part!r}")
        result[lane] = _parse_float(value, f"{name}[{lane}]", minimum, maximum)
    return result


_ENV_TOLERANCE_START_DEFAULT = 10.0
_ENV_TOLERANCE_END_DEFAULT = 1.0
_ENV_HARD_STOP_DEFAULT = 99.0
# Явные потолки владельца сохраняются; прежнего резерва Sol под Luna больше нет.
ANTIGRAVITY_LANES = {
    "antigravity_gemini": "agy_gemini",
    "antigravity_argon": "agy_argon",
    "antigravity_3p": "agy_3p",
}
_ENV_LANE_HARD_STOP_DEFAULT = ()
_ENV_GATED_LANES_DEFAULT = ("claude", "sol", "luna", "spark", *ANTIGRAVITY_LANES.values())

# Жёсткий стоп по умолчанию — для полос без своего потолка, поверх диагонали.
HARD_STOP_PCT = _env_float_var(
    "QUOTA_HARD_STOP_PCT", _ENV_HARD_STOP_DEFAULT, minimum=1.0, maximum=100.0,
)
# Допуск: линейная интерполяция от начала окна к моменту сброса.
TOLERANCE_START_PP = _env_float_var(
    "QUOTA_TOLERANCE_START_PP", _ENV_TOLERANCE_START_DEFAULT, minimum=0.0, maximum=100.0,
)
TOLERANCE_END_PP = _env_float_var(
    "QUOTA_TOLERANCE_END_PP", _ENV_TOLERANCE_END_DEFAULT, minimum=0.0, maximum=100.0,
)
# Старые параметры кривизны читаются для совместимости с историей политик.
_ENV_CURVE_EXPONENT_DEFAULT = 2.5
CURVE_EXPONENT = _env_float_var(
    "QUOTA_CURVE_EXPONENT", _ENV_CURVE_EXPONENT_DEFAULT, minimum=1.0, maximum=10.0,
)
_ENV_CURVED_LANES_DEFAULT = ()
# Наблюдение старше этого возраста считается отсутствующим.
QUOTA_OBSERVATION_MAX_AGE = 300.0
# При подтверждённом простое Antigravity (без фонового поллинга) кэш до 24ч остаётся валидным.
ANTIGRAVITY_IDLE_MAX_AGE = 86400.0
ANTIGRAVITY_ACTIVITY_GRACE_SECONDS = 60.0

_QUOTA_ENV_NAMES = (
    "QUOTA_HARD_STOP_PCT",
    "QUOTA_LANE_HARD_STOP_PCT",
    "QUOTA_TOLERANCE_START_PP",
    "QUOTA_TOLERANCE_END_PP",
    "QUOTA_CURVE_EXPONENT",
    "QUOTA_GATED_LANES",
    "QUOTA_CURVED_LANES",
)
_DOTENV_PATH = Path(__file__).resolve().parent.parent / ".env"
_startup_quota_env = {name: os.environ.get(name) for name in _QUOTA_ENV_NAMES}


def _dotenv_owned_names(startup_env: Mapping[str, str | None]) -> frozenset[str]:
    """Ключи, чьё стартовое значение — копия `.env`, а не чужая настройка.

    Без этого горячая перечитка файла мертва в бою: systemd отдаёт нам весь `.env`
    через `EnvironmentFile`, поэтому КАЖДЫЙ ключ приходит ещё и в окружении, а
    окружение старта перебивало файл. 15.09.2026 из-за этого пустой
    `QUOTA_GATED_LANES=` пережил правку того же файла, и снятый гейт нельзя было
    вернуть иначе как рестартом. Совпало со снимком файла на старте → владелец
    файл; отличается → это настоящая внешняя настройка (шелл, юнит), и она держится.
    """
    try:
        parsed = dotenv_values(_DOTENV_PATH)
    except OSError:
        return frozenset()
    return frozenset(
        name for name, value in startup_env.items()
        if value is not None and parsed.get(name) == value
    )


_dotenv_owned_at_startup = _dotenv_owned_names(_startup_quota_env)
_dotenv_mtime_ns: int | None = None
_dotenv_values: dict[str, str | None] = {}
_dotenv_quota_keys: frozenset[str] = frozenset()
_dotenv_loaded = False
_UNSET = object()
_dotenv_lock = Lock()
_policy_history_lock = Lock()
_last_policy_history_json: dict[str, str] = {}
_initialized_policy_history_paths: set[str] = set()
_KRASNOYARSK_TZ = ZoneInfo("Asia/Krasnoyarsk")


@dataclass(frozen=True)
class QuotaPolicy:
    hard_stop_pct: float
    tolerance_start_pp: float
    tolerance_end_pp: float
    curve_exponent: float
    gated_lanes: frozenset[str]
    curved_lanes: frozenset[str]
    lane_hard_stop_pct: Mapping[str, float]
    claude_weekly_shift_hours: float = 8.0
    claude_day_start_hour: float = 8.0
    claude_night_quota_share: float | None = 0.057
    # Stored in the existing policy epochs so past Codex curves remain historical.
    codex_claude_pacing: bool = True
    antigravity_default_hard_stop_pct: float = 95.0
    antigravity_gemini_worker_5h_cap_pct: float = 60.0

    def hard_stop_for(self, lane: str | None) -> float:
        """Жёсткий стоп конкретной полосы.

        `min` намеренный: общий стоп остаётся общим — опустив его, владелец опускает
        и полосы со своим потолком, а не открывает им дорогу выше.
        """
        if lane is None:
            return self.hard_stop_pct
        default = self.antigravity_default_hard_stop_pct if lane in ANTIGRAVITY_LANES.values() else self.hard_stop_pct
        return min(self.hard_stop_pct, self.lane_hard_stop_pct.get(lane, default))


def _live_quota_env() -> dict[str, object]:
    """Read one coherent quota environment snapshot, refreshing `.env` by mtime."""
    global _dotenv_mtime_ns, _dotenv_values, _dotenv_quota_keys
    global _dotenv_loaded
    with _dotenv_lock:
        try:
            mtime_ns = _DOTENV_PATH.stat().st_mtime_ns
        except OSError:
            mtime_ns = None
        if not _dotenv_loaded or mtime_ns != _dotenv_mtime_ns:
            try:
                parsed = dotenv_values(_DOTENV_PATH)
            except OSError:
                parsed = {}
            _dotenv_values = {name: parsed.get(name) for name in _QUOTA_ENV_NAMES}
            _dotenv_quota_keys = frozenset(name for name in _QUOTA_ENV_NAMES if name in parsed)
            _dotenv_mtime_ns = mtime_ns
            _dotenv_loaded = True
        return {
            name: (
                _startup_quota_env[name]
                if _startup_quota_env.get(name) is not None
                and name not in _dotenv_owned_at_startup
                else _dotenv_values[name]
                if name in _dotenv_quota_keys
                else _UNSET
            )
            for name in _QUOTA_ENV_NAMES
        }


def quota_policy() -> QuotaPolicy:
    """Return the current quota policy, including edits made to `.env` live."""
    values = _live_quota_env()

    def float_value(name: str, default: float, minimum: float, maximum: float) -> float:
        raw = values[name]
        if raw is _UNSET:
            return default
        return _parse_float(raw, name, minimum, maximum)

    def lanes_value(name: str, default: tuple[str, ...]) -> frozenset[str]:
        raw = values[name]
        if raw is _UNSET:
            return frozenset(default)
        return _parse_lanes(raw, name, default)

    def lane_floats_value(
        name: str, default: tuple[tuple[str, float], ...],
    ) -> dict[str, float]:
        raw = values[name]
        if raw is _UNSET:
            return dict(default)
        return _parse_lane_floats(raw, name, 1.0, 100.0)

    policy = QuotaPolicy(
        hard_stop_pct=float_value("QUOTA_HARD_STOP_PCT", _ENV_HARD_STOP_DEFAULT, 1.0, 100.0),
        lane_hard_stop_pct=lane_floats_value(
            "QUOTA_LANE_HARD_STOP_PCT", _ENV_LANE_HARD_STOP_DEFAULT,
        ),
        tolerance_start_pp=float_value("QUOTA_TOLERANCE_START_PP", _ENV_TOLERANCE_START_DEFAULT, 0.0, 100.0),
        tolerance_end_pp=float_value("QUOTA_TOLERANCE_END_PP", _ENV_TOLERANCE_END_DEFAULT, 0.0, 100.0),
        curve_exponent=float_value("QUOTA_CURVE_EXPONENT", _ENV_CURVE_EXPONENT_DEFAULT, 1.0, 10.0),
        gated_lanes=lanes_value("QUOTA_GATED_LANES", _ENV_GATED_LANES_DEFAULT),
        curved_lanes=lanes_value("QUOTA_CURVED_LANES", _ENV_CURVED_LANES_DEFAULT),
    )
    return policy


def _is_live_service_process() -> bool:
    # systemd activation variables are inherited by child commands; only the
    # process named by LISTEN_PID owns the live service and its history.
    try:
        return (
            os.environ.get("LISTEN_PID") == str(os.getpid())
            and int(os.environ.get("LISTEN_FDS", "0")) > 0
        )
    except ValueError:
        return False


def observe_quota_policy_history() -> bool:
    """Persist a changed policy only when the socket-activated service observes it."""
    if not _is_live_service_process():
        return False
    return _persist_quota_policy(quota_policy())


def quota_policy_snapshot(policy: QuotaPolicy) -> dict:
    """Serialize every policy field so future line parameters join history automatically."""
    snapshot = {}
    for item in fields(policy):
        value = getattr(policy, item.name)
        if isinstance(value, Mapping):
            value = dict(sorted(value.items()))
        elif isinstance(value, (set, frozenset)):
            value = sorted(value)
        snapshot[item.name] = value
    return snapshot


def _persist_quota_policy(policy: QuotaPolicy, *, effective_from: float | None = None) -> bool:
    snapshot = quota_policy_snapshot(policy)
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    from app import db

    database_path = str(db.DB_PATH.resolve())
    with _policy_history_lock:
        if _last_policy_history_json.get(database_path) == encoded:
            return False
        inserted = db.append_quota_policy_history(
            snapshot,
            time.time() if effective_from is None else effective_from,
            source="observed",
        )
        _last_policy_history_json[database_path] = encoded
        return inserted


def initialize_quota_policy_history(*, effective_from: float | None = None) -> int:
    """Seed the evidenced September baseline and record the policy active at startup."""
    if not _is_live_service_process():
        return 0
    policy = quota_policy()
    current = quota_policy_snapshot(policy)
    from app import db

    database_path = str(db.DB_PATH.resolve())
    with _policy_history_lock:
        initialized = database_path in _initialized_policy_history_paths
    if initialized:
        return int(_persist_quota_policy(policy, effective_from=effective_from))
    baseline = dict(current)
    baseline.update({
        "hard_stop_pct": 99.0,
        "lane_hard_stop_pct": {"sol": 95.0},
        "tolerance_start_pp": 10.0,
        "tolerance_end_pp": 1.0,
        "curve_exponent": 2.5,
        "gated_lanes": ["claude", "sol"],
        "curved_lanes": ["sol"],
        "claude_weekly_shift_hours": 0.0,
        "claude_night_quota_share": None,
        "codex_claude_pacing": False,
    })
    shifted = dict(baseline)
    shifted["claude_weekly_shift_hours"] = 8.0
    reconstructed = [
        {
            "effective_from": datetime(2026, 9, 29, tzinfo=timezone.utc).timestamp(),
            "policy": baseline,
            "source": "reconstructed: baseline as of 2026-09-29; see V-743 report",
        },
        {
            "effective_from": datetime(2026, 10, 6, 4, 43, tzinfo=timezone.utc).timestamp(),
            "policy": shifted,
            "source": "reconstructed: owner-reported restart at 11:43 Krasnoyarsk; see V-743 report",
        },
    ]
    inserted = db.initialize_quota_policy_history(
        reconstructed,
        current,
        effective_from=time.time() if effective_from is None else effective_from,
    )
    with _policy_history_lock:
        _initialized_policy_history_paths.add(database_path)
        _last_policy_history_json[database_path] = json.dumps(
            current, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        )
    return inserted

WEEKLY_WINDOW_MINUTES = 10080
SPARK_MODEL = "gpt-5.3-codex-spark"
LUNA_MODEL = "gpt-6-luna"

# Полосы, которым диагональ применяется. Всё, чего здесь нет, ограничено только
# жёстким стопом.
GATED_LANES = _env_gated_lanes("QUOTA_GATED_LANES", _ENV_GATED_LANES_DEFAULT)
CURVED_LANES = _env_gated_lanes("QUOTA_CURVED_LANES", _ENV_CURVED_LANES_DEFAULT)

LANE_LABELS = {
    "claude": "Claude workers",
    "sol": "Sol",
    "luna": "Luna",
    "spark": "Spark",
    "agy_gemini": "Gemini · 7d",
    "agy_argon": "Argon · 7d",
    "agy_3p": "Claude/3P · 7d",
}

# Временное снятие гейта владельцем (#V-578). Снимается ТОЛЬКО наша дополнительная
# осторожность — диагональ и потолок отдельной полосы; общий жёсткий стоп остаётся,
# потому что за ним стоит предел провайдера. Абсолютное окончание хранится в kv,
# восстанавливается после старта и ограничено 14 днями.
MAX_GATE_OVERRIDE_SECONDS = 14 * 24 * 3600.0
_GATE_OVERRIDE_KV_KEY = "quota_gate_override_until"
_gate_override_logger = logging.getLogger(__name__)
_gate_override_lock = Lock()
_gate_override_until = 0.0


def initialize_gate_override() -> None:
    """Restore the owner-set expiry from the active database; absent/invalid data closes the gate."""
    global _gate_override_until
    from app import db

    with _gate_override_lock:
        try:
            raw = db.kv_get(_GATE_OVERRIDE_KV_KEY)
        except Exception as error:
            if "no such table: kv" not in str(error).lower():
                _gate_override_logger.warning(
                    "quota gate override could not be restored: %s: %s",
                    type(error).__name__, error,
                )
            _gate_override_until = 0.0
            return
        now = time.time()
        try:
            until = float(raw) if raw else 0.0
            if not math.isfinite(until) or until - now > MAX_GATE_OVERRIDE_SECONDS:
                raise ValueError("stored expiry is invalid or exceeds 14 days")
        except (TypeError, ValueError):
            _gate_override_logger.warning("discarding invalid stored quota gate override")
            try:
                db.kv_delete(_GATE_OVERRIDE_KV_KEY)
            except Exception as error:
                _gate_override_logger.warning(
                    "invalid quota gate override could not be removed: %s: %s",
                    type(error).__name__, error,
                )
            until = 0.0
        _gate_override_until = until if until > now else 0.0


def set_gate_override(seconds: float, *, now: float | None = None) -> float:
    """Снять диагональ и потолки полос на `seconds`; вернуть момент истечения."""
    global _gate_override_until
    seconds = float(seconds)
    if not math.isfinite(seconds) or not (0.0 < seconds <= MAX_GATE_OVERRIDE_SECONDS):
        raise ValueError(
            f"override duration must be in (0, {MAX_GATE_OVERRIDE_SECONDS:g}] seconds (14 days), got {seconds!r}"
        )
    moment = time.time() if now is None else float(now)
    return set_gate_override_until(moment + seconds, now=moment)


def set_gate_override_until(until: float, *, now: float | None = None) -> float:
    """Persist an absolute Unix expiry, enforcing a positive duration of at most 14 days."""
    global _gate_override_until
    until = float(until)
    moment = time.time() if now is None else float(now)
    seconds = until - moment
    if not math.isfinite(until) or not math.isfinite(moment) or not (0.0 < seconds <= MAX_GATE_OVERRIDE_SECONDS):
        raise ValueError(
            f"override expiry must be in the future and within 14 days, got {until!r}"
        )
    from app import db

    with _gate_override_lock:
        db.kv_set(_GATE_OVERRIDE_KV_KEY, repr(until))
        _gate_override_until = until
        return until


def clear_gate_override() -> None:
    global _gate_override_until
    from app import db

    with _gate_override_lock:
        db.kv_delete(_GATE_OVERRIDE_KV_KEY)
        _gate_override_until = 0.0


def gate_override_remaining(now: float | None = None) -> float:
    """Сколько секунд снятие ещё действует; 0.0 — гейт работает обычным порядком."""
    moment = time.time() if now is None else float(now)
    with _gate_override_lock:
        return max(0.0, _gate_override_until - moment)


def gate_override_expiry() -> str | None:
    """The active expiry in UTC ISO-8601, or None when the additional gate is on."""
    if gate_override_remaining() <= 0:
        return None
    with _gate_override_lock:
        return datetime.fromtimestamp(_gate_override_until, timezone.utc).isoformat()


def tolerance_pp(progress: float, policy: QuotaPolicy | None = None) -> float:
    """Допуск в п.п. в точке окна."""
    policy = policy or quota_policy()
    return policy.tolerance_start_pp + (policy.tolerance_end_pp - policy.tolerance_start_pp) * progress


def _line_progress(progress: float, lane: str | None, policy: QuotaPolicy) -> float:
    if lane == "claude":
        return progress + policy.claude_weekly_shift_hours * 60.0 / WEEKLY_WINDOW_MINUTES
    return progress


def _day_hours_between(start_local_hour: float, elapsed_hours: float, day_start_hour: float) -> float:
    def cumulative_day_hours(position: float) -> float:
        full_days = math.floor(position / 24.0)
        local_hour = position - full_days * 24.0
        day_length = 24.0 - day_start_hour
        return full_days * day_length + min(day_length, max(0.0, local_hour - day_start_hour))

    return cumulative_day_hours(start_local_hour + elapsed_hours) - cumulative_day_hours(start_local_hour)


def _window_start_local_hour(window_start_at: float | str | None) -> float:
    timestamp = (
        parse_quota_timestamp(window_start_at)
        if isinstance(window_start_at, str)
        else window_start_at
    )
    if isinstance(timestamp, (int, float)) and math.isfinite(timestamp):
        local = datetime.fromtimestamp(float(timestamp), tz=timezone.utc).astimezone(_KRASNOYARSK_TZ)
        return local.hour + local.minute / 60.0 + local.second / 3600.0
    return 14.0


def _claude_day_night_limit(
    progress: float,
    policy: QuotaPolicy,
    window_minutes: float | None,
    window_start_at: float | str | None,
) -> float:
    span_hours = (
        float(window_minutes) / 60.0
        if isinstance(window_minutes, (int, float)) and not isinstance(window_minutes, bool)
        and math.isfinite(window_minutes) and window_minutes > 0
        else WEEKLY_WINDOW_MINUTES / 60.0
    )
    elapsed_hours = min(1.0, max(0.0, progress)) * span_hours
    start_hour = _window_start_local_hour(window_start_at)
    day_start = min(23.999999, max(0.0, policy.claude_day_start_hour))
    total_day_hours = _day_hours_between(start_hour, span_hours, day_start)
    elapsed_day_hours = _day_hours_between(start_hour, elapsed_hours, day_start)
    total_night_hours = span_hours - total_day_hours
    elapsed_night_hours = elapsed_hours - elapsed_day_hours

    rise = max(0.0, policy.hard_stop_for("claude") - policy.tolerance_start_pp)
    night_share = min(1.0, max(0.0, float(policy.claude_night_quota_share or 0.0)))
    day_weight = 1.0 - night_share if total_day_hours > 0 else 0.0
    night_weight = night_share if total_night_hours > 0 else 0.0
    weight_total = day_weight + night_weight
    if weight_total == 0.0:
        return policy.hard_stop_for("claude")
    day_rate = rise * day_weight / weight_total / total_day_hours if total_day_hours else 0.0
    night_rate = rise * night_weight / weight_total / total_night_hours if total_night_hours else 0.0
    legacy_slope = 100.0 + policy.tolerance_end_pp - policy.tolerance_start_pp
    headroom = legacy_slope * policy.claude_weekly_shift_hours / span_hours
    raw = (
        policy.tolerance_start_pp
        + day_rate * elapsed_day_hours
        + night_rate * elapsed_night_hours
        + headroom
    )
    return min(policy.hard_stop_for("claude"), raw)


def _policy_from_snapshot(snapshot: Mapping) -> QuotaPolicy:
    return QuotaPolicy(
        hard_stop_pct=float(snapshot.get("hard_stop_pct", _ENV_HARD_STOP_DEFAULT)),
        tolerance_start_pp=float(snapshot.get("tolerance_start_pp", _ENV_TOLERANCE_START_DEFAULT)),
        tolerance_end_pp=float(snapshot.get("tolerance_end_pp", _ENV_TOLERANCE_END_DEFAULT)),
        curve_exponent=float(snapshot.get("curve_exponent", _ENV_CURVE_EXPONENT_DEFAULT)),
        gated_lanes=frozenset(snapshot.get("gated_lanes", _ENV_GATED_LANES_DEFAULT)),
        curved_lanes=frozenset(snapshot.get("curved_lanes", _ENV_CURVED_LANES_DEFAULT)),
        lane_hard_stop_pct=dict(snapshot.get("lane_hard_stop_pct", _ENV_LANE_HARD_STOP_DEFAULT)),
        claude_weekly_shift_hours=float(snapshot.get("claude_weekly_shift_hours", 8.0)),
        claude_day_start_hour=float(snapshot.get("claude_day_start_hour", 8.0)),
        claude_night_quota_share=snapshot.get("claude_night_quota_share"),
        codex_claude_pacing=bool(snapshot.get("codex_claude_pacing", False)),
        antigravity_default_hard_stop_pct=float(snapshot.get("antigravity_default_hard_stop_pct", 95.0)),
        antigravity_gemini_worker_5h_cap_pct=float(snapshot.get("antigravity_gemini_worker_5h_cap_pct", 60.0)),
    )


def _claude_policy_history(
    window_start_at: float | str | None,
    window_minutes: float | None,
    progress: float,
) -> list[dict]:
    start = parse_quota_timestamp(window_start_at)
    if (start is None or isinstance(window_minutes, bool)
            or not isinstance(window_minutes, (int, float)) or window_minutes <= 0):
        return []
    at = start + min(1.0, max(0.0, progress)) * float(window_minutes) * 60.0
    from app import db

    try:
        return db.quota_policy_history_for_window(start, at)
    except (sqlite3.Error, OSError, ValueError) as error:
        logging.getLogger(__name__).warning(
            "quota policy history unavailable: %s", type(error).__name__,
        )
        return []


def _line_limit_for_policy(
    progress: float,
    lane: str | None,
    policy: QuotaPolicy,
    window_minutes: float | None,
    window_start_at: float | str | None,
) -> float:
    if lane == "claude" and policy.claude_night_quota_share is not None:
        return _claude_day_night_limit(progress, policy, window_minutes, window_start_at)
    line_progress = _line_progress(progress, lane, policy)
    norm = line_progress
    if lane is not None and lane in policy.curved_lanes and line_progress > 0.0:
        norm = line_progress ** (1.0 / policy.curve_exponent)
    return min(
        policy.hard_stop_for(lane),
        norm * 100.0 + tolerance_pp(line_progress, policy),
    )


def line_limit(
    progress: float,
    lane: str | None = None,
    policy: QuotaPolicy | None = None,
    *,
    window_minutes: float | None = None,
    window_start_at: float | str | None = None,
    policy_history: list[dict] | None = None,
) -> float:
    """Порог гейтящейся полосы: норма + допуск, но никогда выше жёсткого стопа полосы.

    Местный Codex использует формулу и историю Claude, с началом своего окна.
    Явный потолок полосы остаётся отдельным ограничением владельца.
    """
    policy = policy or quota_policy()
    if policy.codex_claude_pacing and lane in {"sol", "luna", "spark"}:
        return min(policy.hard_stop_for(lane), line_limit(
            progress, "claude", policy, window_minutes=window_minutes,
            window_start_at=window_start_at, policy_history=policy_history,
        ))
    active = _line_limit_for_policy(
        progress, lane, policy, window_minutes, window_start_at,
    )
    if lane != "claude" or window_start_at is None:
        return active
    history = policy_history
    if history is None:
        history = _claude_policy_history(window_start_at, window_minutes, progress)
    start = parse_quota_timestamp(window_start_at)
    at = None
    if (start is not None and isinstance(window_minutes, (int, float))
            and not isinstance(window_minutes, bool) and window_minutes > 0):
        at = start + min(1.0, max(0.0, progress)) * float(window_minutes) * 60.0
    values = [active]
    for event in history:
        effective_from = event.get("effective_from")
        if at is not None and isinstance(effective_from, (int, float)) and effective_from > at:
            continue
        snapshot = event.get("policy")
        if isinstance(snapshot, Mapping) and "claude" in snapshot.get("gated_lanes", ()):
            values.append(_line_limit_for_policy(
                progress, lane, _policy_from_snapshot(snapshot),
                window_minutes, window_start_at,
            ))
    return max(values)


def line_release_progress(
    utilization: float,
    lane: str | None = None,
    policy: QuotaPolicy | None = None,
    *,
    window_minutes: float | None = None,
    window_start_at: float | str | None = None,
    policy_history: list[dict] | None = None,
) -> float:
    """Доля окна, где линия достигает `utilization`.

    Для степенной и day/night-линий корень ищется делением пополам. Все поддержанные
    формы монотонно растут по `progress`, поэтому прогноз «откроется через» остаётся
    согласованным с порогом гейта.
    """
    policy = policy or quota_policy()
    if policy.codex_claude_pacing and lane in {"sol", "luna", "spark"}:
        if utilization > policy.hard_stop_for(lane):
            return float("inf")
        return line_release_progress(
            utilization, "claude", policy, window_minutes=window_minutes,
            window_start_at=window_start_at, policy_history=policy_history,
        )
    if lane == "claude" and window_start_at is not None and policy_history is None:
        policy_history = _claude_policy_history(window_start_at, window_minutes, 1.0)
    curved = lane is not None and lane in policy.curved_lanes
    claude_day_night = lane == "claude" and policy.claude_night_quota_share is not None
    claude_policy_history = lane == "claude" and bool(policy_history)
    if curved or claude_day_night or claude_policy_history:
        if utilization <= line_limit(
            0.0, lane, policy, window_minutes=window_minutes, window_start_at=window_start_at,
            policy_history=policy_history,
        ):
            return 0.0
        if utilization > line_limit(
            1.0, lane, policy, window_minutes=window_minutes, window_start_at=window_start_at,
            policy_history=policy_history,
        ):
            return float("inf")
        low, high = 0.0, 1.0
        for _ in range(60):
            middle = (low + high) / 2.0
            if line_limit(
                middle, lane, policy,
                window_minutes=window_minutes, window_start_at=window_start_at,
                policy_history=policy_history,
            ) < utilization:
                low = middle
            else:
                high = middle
        return high

    line_denominator = 100.0 + policy.tolerance_end_pp - policy.tolerance_start_pp
    if line_denominator == 0:
        return float("inf")
    progress = (utilization - policy.tolerance_start_pp) / line_denominator
    if lane == "claude" and policy.claude_night_quota_share is None:
        progress -= policy.claude_weekly_shift_hours * 60.0 / WEEKLY_WINDOW_MINUTES
        if utilization <= line_limit(0.0, lane, policy):
            return 0.0
        if utilization > line_limit(1.0, lane, policy):
            return float("inf")
    return progress


def _line_release_in_seconds(
    utilization: float,
    progress: float | None,
    gated: bool,
    hard_stop_pct: float,
    window_minutes: float | None,
    reset_at: float | None,
    *,
    now: float,
    lane: str | None = None,
    policy: QuotaPolicy | None = None,
    window_start_at: float | str | None = None,
    policy_history: list[dict] | None = None,
) -> tuple[str, float | None]:
    """Возвращает статус открытия и секунды до открытия/сброса окна.

    - open: уже открыто или не гейтингуется;
    - opens_in: откроется до конца окна;
    - at_reset: откроется только после сброса окна;
    - no_data: нельзя посчитать.
    """
    policy = policy or quota_policy()
    if utilization >= hard_stop_pct:
        if reset_at is None:
            return "at_reset", 0.0
        return "at_reset", max(0.0, reset_at - now)

    if not gated:
        return "open", None
    if not gated_window_open(progress, window_minutes):
        return "no_data", None

    p_release = line_release_progress(
        utilization, lane, policy,
        window_minutes=window_minutes,
        window_start_at=window_start_at,
        policy_history=policy_history,
    )
    if p_release <= progress:
        return "open", None
    if p_release <= 1.0:
        return "opens_in", (p_release - progress) * window_minutes * 60.0
    if reset_at is None:
        return "at_reset", None
    return "at_reset", max(0.0, reset_at - now)


def gated_window_open(progress: float | None, window_minutes: float | None) -> bool:
    """Есть ли параметры окна для вычисления времени до открытия полосы."""
    return (
        progress is not None
        and window_minutes is not None
        and progress >= 0
        and window_minutes > 0
    )


@dataclass(frozen=True)
class QuotaDecision:
    state: str
    model: str
    provider: str
    provider_label: str
    lane: str | None
    gated: bool
    utilization: float | None
    progress: float | None
    tolerance_pp: float | None
    limit_pct: float | None
    observed_at: float | None
    valid_until: float | None
    reset_at: str | None
    window_starts_at: str | None
    reason: str
    hard_limit_pct: float = HARD_STOP_PCT
    release_status: str = "open"
    release_in_seconds: float | None = None
    override_seconds_left: float = 0.0
    # Стабильный машинный код причины + уже отформатированные подстановки: панель
    # переводит их через i18n.js, а `reason` остаётся готовой английской строкой для
    # остальных потребителей (ошибки 429, MCP, логи).
    reason_key: str = "unknown"
    reason_params: Mapping[str, str] | None = None
    alternatives: tuple[dict, ...] = ()

    @property
    def allowed(self) -> bool:
        return self.state != "blocked"

    def to_dict(self) -> dict:
        return {
            "state": self.state,
            "allowed": self.allowed,
            "model": self.model,
            "provider": self.provider,
            "provider_label": self.provider_label,
            "lane": self.lane,
            "gated": self.gated,
            "utilization": self.utilization,
            "progress": self.progress,
            "tolerance_pp": self.tolerance_pp,
            "limit_pct": self.limit_pct,
            "hard_limit_pct": self.hard_limit_pct,
            "observed_at": self.observed_at,
            "valid_until": self.valid_until,
            "reset_at": self.reset_at,
            "window_starts_at": self.window_starts_at,
            "reason": self.reason,
            "reason_key": self.reason_key,
            "reason_params": dict(self.reason_params or {}),
            "release_status": self.release_status,
            "release_in_seconds": self.release_in_seconds,
            "override_seconds_left": self.override_seconds_left,
            "alternatives": list(self.alternatives),
        }


WORKER_ADMISSION_RULE = "worker_quota_admission"


class QuotaGateError(RuntimeError):
    """Структурированный отказ новому ходу воркера."""

    status_code = 429
    retryable = False
    code = "weekly_quota_blocked"
    rule = WORKER_ADMISSION_RULE

    def __init__(self, decision: QuotaDecision):
        if decision.state != "blocked":
            raise ValueError(f"cannot refuse quota decision {decision.state!r}")
        self.decision = decision
        from app.models import hub_alternative_hint

        try:
            hint = hub_alternative_hint(getattr(decision, "model", None))
        except Exception:   # a routing hint must never turn a refusal into a crash
            hint = ""
        if decision.provider.startswith("hub_"):
            super().__init__(f"Rule '{self.rule}': {decision.reason}")
            return
        super().__init__(
            f"Rule '{self.rule}': New worker turn blocked: {decision.provider_label} quota is "
            f"{decision.utilization:g}% — {decision.reason}. {hint}".rstrip()
        )

    def envelope(self) -> dict:
        return {
            "error": {
                "code": self.code,
                "message": str(self),
                "retryable": False,
                "details": {**self.decision.to_dict(), "rule": self.rule},
            }
        }


def quota_observation_max_age(bucket: str | None) -> float:
    if bucket in ANTIGRAVITY_LANES:
        from app.backend_antigravity import QUOTA_CACHE_TTL

        return QUOTA_CACHE_TTL
    return QUOTA_OBSERVATION_MAX_AGE


def antigravity_activity_for_bucket(
    activity_by_provider: Mapping[str, object] | None,
    bucket: str | None,
) -> Mapping[str, object] | None:
    if not isinstance(activity_by_provider, Mapping):
        return None
    entry = activity_by_provider.get(bucket) or activity_by_provider.get("antigravity")
    return entry if isinstance(entry, Mapping) else None


def _project_antigravity_window(
    window: Mapping[str, object],
    *,
    now: float,
    observed_at: float,
    last_activity_at: float,
) -> dict[str, object]:
    item = dict(window)
    reset_at = parse_quota_timestamp(item.get("resets_at"))
    minutes = item.get("window_minutes")
    if (
        reset_at is None
        or reset_at > now
        or isinstance(minutes, bool)
        or not isinstance(minutes, (int, float))
        or not math.isfinite(minutes)
        or minutes <= 0
    ):
        return item
    if last_activity_at > reset_at or (now - observed_at) >= ANTIGRAVITY_IDLE_MAX_AGE:
        return item
    span = float(minutes) * 60.0
    cycles = math.floor((now - reset_at) / span) + 1
    new_reset = reset_at + cycles * span
    item["utilization"] = 0.0
    item["resets_at"] = datetime.fromtimestamp(new_reset, timezone.utc).isoformat().replace("+00:00", "Z")
    return item


def antigravity_effective_freshness_and_provider(
    bucket: str | None,
    provider: object,
    observed_at: float | None,
    *,
    now: float,
    activity_info: Mapping[str, object] | None = None,
) -> tuple[bool, float, str | None, object]:
    """Evaluate idle-aware freshness and roll expired Antigravity windows to 0% when idle."""
    if observed_at is None:
        return False, 0.0, "timestamp_missing", provider
    age = now - observed_at
    if age < 0:
        return False, 0.0, "timestamp_future", provider
    if activity_info is None:
        max_age = quota_observation_max_age(bucket)
        if age >= max_age:
            return False, max_age, "observation_stale", provider
        return True, max_age, None, provider
    if age >= ANTIGRAVITY_IDLE_MAX_AGE:
        return False, ANTIGRAVITY_IDLE_MAX_AGE, "observation_stale", provider

    last_act = parse_quota_timestamp(activity_info.get("last_activity_at")) or 0.0
    unobs_since = parse_quota_timestamp(activity_info.get("unobserved_since"))
    if last_act <= observed_at + ANTIGRAVITY_ACTIVITY_GRACE_SECONDS:
        effective_max_age = ANTIGRAVITY_IDLE_MAX_AGE
    else:
        streak_start = (
            unobs_since
            if unobs_since is not None and unobs_since > observed_at + ANTIGRAVITY_ACTIVITY_GRACE_SECONDS
            else last_act
        )
        active_without_quota = now - streak_start
        if age >= QUOTA_OBSERVATION_MAX_AGE and active_without_quota > QUOTA_OBSERVATION_MAX_AGE:
            return False, QUOTA_OBSERVATION_MAX_AGE, "observation_stale", provider
        effective_max_age = max(QUOTA_OBSERVATION_MAX_AGE, age + 60.0)

    if not isinstance(provider, Mapping):
        return True, effective_max_age, None, provider
    raw_windows = provider.get("windows")
    if not isinstance(raw_windows, list):
        return True, effective_max_age, None, provider
    projected_windows = [
        _project_antigravity_window(w, now=now, observed_at=observed_at, last_activity_at=last_act)
        if isinstance(w, Mapping) else w
        for w in raw_windows
    ]
    projected_provider = {**provider, "windows": projected_windows}
    return True, effective_max_age, None, projected_provider


def _model_target(model: str) -> tuple[str, str | None, str]:
    if not isinstance(model, str):
        raise ValueError("model must be a string")
    resolved = resolve_model(model)
    runtime = backend_for_model(resolved)
    get_runtime(runtime)
    if runtime in ("grok", "harness", "hub", "opencode"):
        return resolved, None, runtime
    if runtime == "claude":
        # Isolated Claude profiles are separate subscriptions: the personal
        # `anthropic` bucket (and its ~/.claude polling) never governs them.
        if claude_profile_for_model(resolved):
            return resolved, None, runtime
        return resolved, "anthropic", runtime
    if runtime == "codex":
        if provider_account_for_model(resolved):
            return resolved, None, runtime
        return resolved, "codex_spark" if resolved == SPARK_MODEL else "codex", runtime
    if runtime == "antigravity":
        # Isolated Antigravity accounts are separate subscriptions: the personal
        # antigravity_* buckets (and personal quota polling) never govern them.
        if provider_account_for_model(resolved):
            return resolved, None, runtime
        if resolved.startswith("antigravity/gemini-4-argon-") or resolved in {
            "antigravity/gemini-pro-orchestrator-g1-pro",
            "antigravity/gemini-pro-orchestrator-argon",
        }:
            return resolved, "antigravity_argon", runtime
        if resolved.startswith("antigravity/gemini-"):
            return resolved, "antigravity_gemini", runtime
        if resolved.startswith(("antigravity/claude-", "antigravity/gpt-oss-")):
            return resolved, "antigravity_3p", runtime
    raise ValueError(f"runtime '{runtime}' has no worker quota policy")


def quota_bucket_for_model(model: str) -> str | None:
    """Точный бакет квоты; None отдаёт только положительно опознанный Grok."""
    _resolved, bucket, _runtime = _model_target(model)
    return bucket


def session_requires_quota(runtime: str, *, is_orchestrator: bool) -> bool:
    """All orchestrators are exempt from policy admission, for every runtime.

    Keep runtime in the interface for existing callers, including legacy models.
    Provider refusals and runtime readiness are separate from this policy.
    """
    return not is_orchestrator


def lane_for_model(resolved_model: str, bucket: str | None) -> str | None:
    """Полоса одной модели — единственный владелец этого отображения."""
    if bucket in ANTIGRAVITY_LANES:
        return ANTIGRAVITY_LANES[bucket]
    if bucket == "codex_spark":
        return "spark"
    if resolved_model == LUNA_MODEL:
        return "luna"
    if bucket == "codex":
        return "sol"
    if bucket in {"anthropic", "anthropic_fable"}:
        return "claude"
    return None


def parse_quota_timestamp(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
    elif isinstance(value, datetime):
        if value.tzinfo is None:
            return None
        result = value.timestamp()
    elif isinstance(value, str):
        trimmed = value.strip()
        if not trimmed:
            return None
        try:
            result = float(trimmed)
        except ValueError:
            parsed = None
        else:
            return result if math.isfinite(result) and result > 0 else None
        try:
            parsed = datetime.fromisoformat(trimmed.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        result = parsed.timestamp()
    else:
        return None
    return result if math.isfinite(result) and result > 0 else None


def _utilization(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    if not math.isfinite(result) or result < 0:
        return None
    return result


def deciding_window(provider: object, bucket: str) -> Mapping | None:
    """Окно, по которому принимается решение для бакета.

    Решает НЕДЕЛЬНОЕ окно — оно длиннее и упирается первым; пятичасовое остаётся
    справочным. Выбор идёт по `window_minutes`, а НЕ по имени поля: 19.08.2026 OpenAI
    переставил Spark с одного окна (`primary` = 7d) на два (`primary` = 5h,
    `secondary` = 7d), и выбор по имени показал 0% при выжранном на 100% недельном —
    гейт пропускал воркеров в мёртвый пул (#360). Имена принадлежат провайдеру,
    длина принадлежит смыслу.

    У Claude недельное окно обязательно: его отсутствие — «данных нет», подставлять
    пятичасовое нельзя. У пулов Codex состав окон задаёт провайдер, поэтому берём
    самое ДЛИННОЕ из присланных — оно и упирается первым.
    """
    if not isinstance(provider, Mapping):
        return None
    windows = provider.get("windows")
    if not isinstance(windows, list):
        return None
    candidates = [item for item in windows if isinstance(item, Mapping)]

    def _length(item: Mapping) -> float:
        value = item.get("window_minutes")
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value) and value > 0):
            return float(value)
        return 0.0

    if bucket in {"anthropic", "anthropic_fable", *ANTIGRAVITY_LANES}:
        for item in candidates:
            if item.get("window_minutes") == WEEKLY_WINDOW_MINUTES:
                return item
        return None
    sized = [item for item in candidates if _length(item) > 0]
    return max(sized, key=_length) if sized else None


def window_progress(window: Mapping, now: float) -> tuple[float | None, str | None]:
    """Доля пройденного окна и его начало в ISO.

    Начало окна = `resets_at − window_minutes`: у Claude это фиксированный вторник,
    у Codex — скользящее окно, и одна формула покрывает оба случая.
    """
    reset_at = parse_quota_timestamp(window.get("resets_at"))
    minutes = window.get("window_minutes")
    if reset_at is None or isinstance(minutes, bool):
        return None, None
    if not isinstance(minutes, (int, float)) or not math.isfinite(minutes) or minutes <= 0:
        return None, None
    span = float(minutes) * 60.0
    start = reset_at - span
    try:
        started_at = datetime.fromtimestamp(start, timezone.utc).isoformat()
    except (ValueError, OSError, OverflowError):
        return None, None
    # Зажим намеренный: окно, чей сброс уже прошёл, пройдено целиком — и правило
    # вырождается в жёсткий стоп, потому что `line_limit(1.0)` равен ему.
    return min(1.0, max(0.0, (now - start) / span)), started_at


_CODEX_BUCKETS = frozenset({"codex", "codex_spark"})


def _exhausted_window_reset(provider: object, now: float) -> float | None:
    """Самый поздний будущий сброс среди окон, выжранных до 100%; иначе None."""
    if not isinstance(provider, Mapping) or not isinstance(provider.get("windows"), list):
        return None
    resets = []
    for item in provider["windows"]:
        if not isinstance(item, Mapping):
            continue
        used = _utilization(item.get("utilization"))
        reset = parse_quota_timestamp(item.get("resets_at"))
        if used is not None and used >= 100.0 and reset is not None and reset > now:
            resets.append(reset)
    return max(resets) if resets else None


# Suggestions attached to a blocked Antigravity decision, never an automatic switch: the
# other Antigravity bucket first, then the Hub Gemini stack (separate pool).
ANTIGRAVITY_ALTERNATIVES: dict[str, tuple[str, ...]] = {
    "antigravity_gemini": ("hub-gemini-4-neon", "hub-gpt-6.2-sol", "hub-gpt-6.3-astra", "hub-gpt-6.2-astra", "gpt-6-luna"),
    "antigravity_argon": ("antigravity/gemini-4-hydrogen-high", "hub-gemini-4-neon"),
    "antigravity_3p": ("hub-gemini-4-neon", "hub-gpt-6.2-sol"),
}


def evaluate_worker_admission(
    model: str,
    providers: Mapping[str, object],
    observed_at_by_provider: Mapping[str, object],
    *,
    now: float | None = None,
    policy: QuotaPolicy | None = None,
    activity_by_provider: Mapping[str, object] | None = None,
    _include_alternatives: bool = True,
    _window: str | None = None,
) -> QuotaDecision:
    checked_at = time.time() if now is None else float(now)
    policy = policy or quota_policy()
    override_left = gate_override_remaining(checked_at)

    def lane_gated(lane: str | None) -> bool:
        return _window != "5h" and lane in policy.gated_lanes and not override_left

    def lane_hard_stop(lane: str | None) -> float:
        # Снятие убирает явный потолок полосы, общий жёсткий стоп остаётся.
        return policy.hard_stop_pct if override_left else policy.hard_stop_for(lane)

    def unknown(
        reason: str,
        *,
        resolved: str = "",
        bucket: str = "",
        label: str = "",
        lane: str | None = None,
        observed_at: float | None = None,
        utilization: float | None = None,
        reason_key: str = "unknown",
    ) -> QuotaDecision:
        return QuotaDecision(
            state="unknown", model=resolved or str(model), provider=bucket,
            provider_label=label or bucket or "Unknown provider",
            lane=lane, gated=lane_gated(lane),
            utilization=utilization, progress=None, tolerance_pp=None, limit_pct=None,
            release_status="no_data", release_in_seconds=None,
            observed_at=observed_at, valid_until=None, reset_at=None,
            window_starts_at=None, reason=reason,
            hard_limit_pct=lane_hard_stop(lane),
            override_seconds_left=override_left,
            reason_key=reason_key,
        )

    try:
        resolved, bucket, runtime = _model_target(model)
    except (TypeError, ValueError) as error:
        return unknown(str(error))
    if runtime == "antigravity" and bucket is None:
        # Isolated Antigravity account: only its own cooldown can block it.
        from app.provider_safety import get_antigravity_cooldown

        account_id = provider_account_for_model(resolved)
        cooldown = get_antigravity_cooldown(now=checked_at, account_id=account_id) if account_id else None
        if cooldown is not None:
            return QuotaDecision(
                state="blocked", model=resolved, provider=f"account:{account_id}",
                provider_label="Isolated Antigravity account", lane=None, gated=True,
                utilization=None, progress=None, tolerance_pp=None, limit_pct=None,
                observed_at=None, valid_until=cooldown["until"], reset_at=None,
                window_starts_at=None, reason=cooldown["message"],
                hard_limit_pct=policy.hard_stop_pct, release_status="blocked",
                release_in_seconds=cooldown["remaining_seconds"],
                override_seconds_left=override_left, reason_key="antigravity_cooldown",
                reason_params={"until_krs": cooldown["until_krs"]},
            )
    if runtime in ("grok", "harness", "hub", "claude", "antigravity", "codex") and bucket is None:
        label = {
            "grok": "Grok", "hub": "Relay Hub", "claude": "Isolated Claude profile",
            "antigravity": "Isolated Antigravity account", "codex": "Isolated Codex account",
        }.get(runtime, "OpenRouter")
        return QuotaDecision(
            state="not_applicable", model=resolved, provider=runtime, provider_label=label,
            lane=None, gated=False, utilization=None, progress=None,
            tolerance_pp=None, limit_pct=None, observed_at=None, valid_until=None,
            reset_at=None, window_starts_at=None, release_status="not_applicable",
            release_in_seconds=None,
            reason=f"{label} is outside the subscription quota policy",
            hard_limit_pct=policy.hard_stop_pct,
        )

    lane = lane_for_model(resolved, bucket)
    gated = lane_gated(lane)
    hard_stop = lane_hard_stop(lane)
    if runtime == "antigravity":
        from app.provider_safety import get_antigravity_cooldown

        cooldown = get_antigravity_cooldown(now=checked_at)
        if cooldown is not None:
            return QuotaDecision(
                state="blocked",
                model=resolved,
                provider=bucket,
                provider_label=str((providers.get(bucket) or {}).get("label") or bucket),
                lane=lane,
                gated=True,
                utilization=None,
                progress=None,
                tolerance_pp=None,
                limit_pct=None,
                observed_at=parse_quota_timestamp(observed_at_by_provider.get(bucket)),
                valid_until=cooldown["until"],
                reset_at=None,
                window_starts_at=None,
                reason=cooldown["message"],
                hard_limit_pct=hard_stop,
                release_status="blocked",
                release_in_seconds=cooldown["remaining_seconds"],
                override_seconds_left=override_left,
                reason_key="antigravity_cooldown",
                reason_params={"until_krs": cooldown["until_krs"]},
                alternatives=(
                    {"provider": "codex", "model": "gpt-6.2-sol"},
                ) if _include_alternatives else (),
            )
    provider = providers.get(bucket)
    label = provider.get("label") if isinstance(provider, Mapping) else None
    label = str(label or bucket)

    observed_at = parse_quota_timestamp(observed_at_by_provider.get(bucket))
    if observed_at is None:
        return unknown("observation timestamp is missing or malformed",
                       resolved=resolved, bucket=bucket, label=label, lane=lane,
                       reason_key="timestamp_missing")
    age = checked_at - observed_at
    if age < 0:
        return unknown("observation timestamp is in the future", resolved=resolved,
                       bucket=bucket, label=label, lane=lane, observed_at=observed_at,
                       reason_key="timestamp_future")
    if runtime == "antigravity":
        activity_info = antigravity_activity_for_bucket(activity_by_provider, bucket)
        is_fresh, max_age, stale_key, provider = antigravity_effective_freshness_and_provider(
            bucket, provider, observed_at, now=checked_at, activity_info=activity_info,
        )
        if not is_fresh:
            return unknown("observation is stale", resolved=resolved, bucket=bucket,
                           label=label, lane=lane, observed_at=observed_at,
                           reason_key=stale_key or "observation_stale")
    else:
        max_age = quota_observation_max_age(bucket)
        if age >= max_age:
            return unknown("observation is stale", resolved=resolved, bucket=bucket,
                           label=label, lane=lane, observed_at=observed_at,
                           reason_key="observation_stale")

    window = deciding_window(provider, bucket)
    if runtime == "antigravity" and isinstance(provider, Mapping):
        def active(item):
            reset = item.get("resets_at")
            return reset is None or (parse_quota_timestamp(reset) or 0) > checked_at

        if window is not None and not active(window):
            window = None
        short = next((item for item in provider.get("windows", [])
                      if isinstance(item, Mapping) and item.get("window_minutes") == 300
                      and _utilization(item.get("utilization")) is not None and active(item)), None)
        short_hard_stop = hard_stop
        if bucket == "antigravity_gemini" and not override_left:
            # Reserve 40% of the local Gemini 5h window for orchestrators and Kesha.
            short_hard_stop = min(hard_stop, policy.antigravity_gemini_worker_5h_cap_pct)
        if _window == "5h":
            window = short
            hard_stop = short_hard_stop
        elif _window is None and short is not None and short["utilization"] >= short_hard_stop:
            # An active 5h hard stop wins over a weekly line with an earlier release.
            weekly_util = _utilization(window.get("utilization")) if window else None
            weekly_reset = parse_quota_timestamp(window.get("resets_at")) if window else None
            short_reset = parse_quota_timestamp(short.get("resets_at"))
            if weekly_util is None or weekly_util < hard_stop or (
                weekly_reset is not None and (short_reset is None or short_reset > weekly_reset)
            ):
                window, gated, hard_stop = short, False, short_hard_stop
    if window is None:
        return unknown("deciding window is missing", resolved=resolved, bucket=bucket,
                       label=label, lane=lane, observed_at=observed_at,
                       reason_key="window_missing")
    utilization = _utilization(window.get("utilization"))
    if utilization is None:
        return unknown("utilization is missing or malformed", resolved=resolved,
                       bucket=bucket, label=label, lane=lane, observed_at=observed_at,
                       reason_key="utilization_missing")

    progress, started_at = window_progress(window, checked_at)
    reset_at = parse_quota_timestamp(window.get("resets_at"))
    reset_at_str = str(window.get("resets_at")) if reset_at else None
    window_minutes = window.get("window_minutes")
    window_minutes = (
        float(window_minutes)
        if isinstance(window_minutes, (int, float)) and not isinstance(window_minutes, bool) and window_minutes > 0
        else None
    )
    tolerance = None if progress is None else tolerance_pp(progress, policy)
    policy_history = (
        _claude_policy_history(started_at, window_minutes, 1.0)
        if gated and (lane == "claude" or policy.codex_claude_pacing) else None
    )
    limit = None if (progress is None or not gated) else line_limit(
        progress, lane, policy, window_minutes=window_minutes,
        window_start_at=started_at, policy_history=policy_history,
    )
    release_status, release_in_seconds = _line_release_in_seconds(
        utilization=utilization,
        progress=progress,
        gated=gated,
        hard_stop_pct=hard_stop,
        window_minutes=window_minutes,
        reset_at=reset_at,
        now=checked_at,
        lane=lane,
        policy=policy,
        window_start_at=started_at,
        policy_history=policy_history,
    )

    util_text = f"{utilization:g}"
    if utilization >= hard_stop:
        state = "blocked"
        reason_key = "hard_stop"
        reason_params = {"util": util_text, "hard_stop": f"{hard_stop:g}", "lane": str(lane)}
        reason = (
            f"utilization {util_text}% is at or above the hard stop "
            f"{reason_params['hard_stop']}% for lane '{lane}'"
        )
    elif limit is not None and utilization > limit:
        state = "blocked"
        reason_key = "above_line"
        reason_params = {
            "util": util_text, "limit": f"{limit:.4g}",
            "norm": f"{limit - tolerance:.4g}", "tolerance": f"{tolerance:.4g}",
        }
        reason = (
            f"utilization {util_text}% is above the line limit {reason_params['limit']}% "
            f"(norm {reason_params['norm']}% + tolerance {reason_params['tolerance']} pp)"
        )
    elif gated and limit is None:
        state = "available"
        reason_key = "no_reset_window"
        reason_params = {"util": util_text, "hard_stop": f"{hard_stop:g}"}
        reason = (
            f"utilization {util_text}% is below the hard stop {reason_params['hard_stop']}%; "
            "the window has no parseable reset, so the line is not applied"
        )
    elif gated:
        state = "available"
        reason_key = "within_line"
        reason_params = {"util": util_text, "limit": f"{limit:.4g}"}
        reason = f"utilization {util_text}% is at or below the line limit {reason_params['limit']}%"
    elif override_left:
        # Отказ снят рукой владельца — говорим это прямо, а не выдаём за обычный допуск.
        state = "available"
        reason_key = "override_active"
        reason_params = {
            "seconds": f"{override_left:.0f}", "util": util_text,
            "hard_stop": f"{hard_stop:g}",
        }
        reason = (
            f"gate override active for {reason_params['seconds']} more seconds; utilization "
            f"{util_text}% is below the hard stop {reason_params['hard_stop']}%"
        )
    else:
        state = "available"
        reason_key = "lane_not_gated"
        reason_params = {"lane": str(lane), "util": util_text, "hard_stop": f"{hard_stop:g}"}
        reason = (
            f"lane '{lane}' is not gated by the line; utilization {util_text}% "
            f"is below the hard stop {reason_params['hard_stop']}%"
        )

    # Решающее окно — самое длинное, поэтому исчерпанное короткое окно (5h на 100%
    # при недельном ниже стопа) его не останавливает, и доставка падала в мёртвый
    # пул. Снятие гейта владельцем (override) сюда не относится: исчерпанный провайдером
    # пул не даёт ходу состояться (V-993: 21.10 override скрыл V-983 и ходы падали).
    # Подтверждённое исчерпание = окно ≥100% с ещё не наступившим сбросом.
    exhausted_reset = (
        _exhausted_window_reset(provider, checked_at)
        if _window is None and (bucket in _CODEX_BUCKETS or runtime == "antigravity") else None
    )
    if exhausted_reset is not None and (
        state != "blocked" or release_in_seconds is None
        or exhausted_reset - checked_at > release_in_seconds
    ):
        state = "blocked"
        reset_at_str = datetime.fromtimestamp(exhausted_reset, timezone.utc).isoformat()
        release_status, release_in_seconds = "at_reset", max(0.0, exhausted_reset - checked_at)
        reason = f"a pool window is exhausted (100%) until its reset at {reset_at_str}"
        reason_key = "pool_exhausted"
        reason_params = {"reset_at": reset_at_str}

    alternatives = ()
    if runtime == "antigravity" and state == "blocked" and _include_alternatives:
        found = []
        for other in ANTIGRAVITY_ALTERNATIVES.get(bucket, ()):
            alternative = evaluate_worker_admission(
                other, providers, observed_at_by_provider, now=checked_at, policy=policy,
                activity_by_provider=activity_by_provider, _include_alternatives=False,
            )
            # Hub routes answer `not_applicable`: their pool quota is outside this policy.
            if alternative.state in ("available", "not_applicable"):
                found.append({"provider": alternative.provider, "model": other})
        alternatives = tuple(found)
    return QuotaDecision(
        state=state, model=resolved, provider=bucket, provider_label=label,
        lane=lane, gated=gated, utilization=utilization, progress=progress,
        tolerance_pp=tolerance, limit_pct=limit, observed_at=observed_at,
        valid_until=observed_at + max_age,
        reset_at=reset_at_str, window_starts_at=started_at, reason=reason,
        release_status=release_status, release_in_seconds=release_in_seconds,
        hard_limit_pct=hard_stop,
        override_seconds_left=override_left,
        reason_key=reason_key, reason_params=reason_params,
        alternatives=alternatives,
    )


ObservationLoader = Callable[..., Awaitable[Mapping[str, object]]]


async def get_worker_admission(
    model: str,
    observation_loader: ObservationLoader | None = None,
) -> QuotaDecision:
    from app.hub_pool import provider_for_model, hub_admission

    if provider_for_model(model) is not None:
        return await hub_admission(model)
    try:
        bucket = quota_bucket_for_model(model)
    except (TypeError, ValueError):
        return evaluate_worker_admission(model, {}, {})
    if bucket is None:
        return evaluate_worker_admission(model, {}, {})
    if observation_loader is None:
        from app.routes.system import current_quota_observation

        observation_loader = current_quota_observation
    try:
        observation = await observation_loader(required_provider=bucket)
    except Exception as error:
        return replace(
            evaluate_worker_admission(model, {}, {}),
            reason=f"quota observation failed: {type(error).__name__}: {error}",
            reason_key="observation_failed",
            reason_params={"error": f"{type(error).__name__}: {error}"},
        )
    if not isinstance(observation, Mapping):
        observation = {}
    providers = observation.get("providers")
    timestamps = observation.get("observed_at_by_provider")
    activity_by_provider = observation.get("activity_by_provider")
    decision = evaluate_worker_admission(
        model,
        providers if isinstance(providers, Mapping) else {},
        timestamps if isinstance(timestamps, Mapping) else {},
        activity_by_provider=activity_by_provider if isinstance(activity_by_provider, Mapping) else None,
    )
    return decision


def require_worker_admission(decision: QuotaDecision) -> None:
    """Отказать только состоявшемуся блоку. `unknown` пропускает — см. модуль."""
    if decision.state == "blocked":
        raise QuotaGateError(decision)
