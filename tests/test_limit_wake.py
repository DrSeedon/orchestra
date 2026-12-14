import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest


NOW = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)


def _session(session_id: str, name: str, model: str, status: str = "idle") -> dict:
    return {
        "id": session_id,
        "name": name,
        "scope": "/project",
        "model": model,
        "status": status,
    }


def _log(log_id: int, kind: str, content: str) -> dict:
    return {"id": log_id, "type": kind, "content": content}


def _candidate(
    session_id: str,
    name: str,
    *,
    provider: str = "anthropic",
    limit_kind: str = "timed",
    limit_turn_id: int = 10,
) -> dict:
    model = "claude-opus-5-5[1m]" if provider == "anthropic" else "gpt-6.1-sol"
    return {
        **_session(session_id, name, model),
        "limit_kind": limit_kind,
        "provider": provider,
        "limit_turn_id": limit_turn_id,
    }


def _envelope(provider_usage: dict, *, fresh: bool = True, error=None) -> dict:
    return {"fresh": fresh, "usage": provider_usage, "error": error}


def _anthropic_usage(
    five_hour: float,
    seven_day: float,
    *,
    five_reset: str | None = None,
    seven_reset: str | None = None,
    extra_usage: dict | None = None,
) -> dict:
    usage = {
        "windows": [
            {
                "id": "five_hour",
                "utilization": five_hour,
                "resets_at": five_reset,
            },
            {
                "id": "seven_day",
                "utilization": seven_day,
                "resets_at": seven_reset,
            },
        ]
    }
    if extra_usage is not None:
        usage["extra_usage"] = extra_usage
    return usage


def test_find_limit_stopped_agents_only_returns_latest_limited_turn():
    from app.limit_wake import find_limit_stopped_agents

    sessions = [
        _session("limited", "limited-worker", "claude-opus-5-5[1m]"),
        _session("recovered", "recovered-worker", "claude-opus-5-5[1m]"),
        _session("ordinary", "ordinary-worker", "gpt-6.1-sol"),
        _session("running", "running-worker", "claude-opus-5-5[1m]", "running"),
    ]
    logs = {
        "limited": [
            _log(1, "status", "turn ended (end_turn, 2 turns)"),
            _log(2, "text", "You've hit your weekly usage limit"),
            _log(3, "error", "subscription limit — ждём сброса квоты. НЕ ретраим"),
            _log(4, "status", "turn ended (stop_sequence, 1 turns)"),
        ],
        "recovered": [
            _log(5, "text", "You've hit your weekly usage limit"),
            _log(6, "error", "subscription limit — ждём сброса квоты. НЕ ретраим"),
            _log(7, "status", "turn ended (stop_sequence, 1 turns)"),
            _log(8, "user_message", "continue"),
            _log(9, "status", "turn ended (end_turn, 2 turns)"),
        ],
        "ordinary": [
            _log(10, "text", "done"),
            _log(11, "status", "turn ended (end_turn, 1 turns)"),
        ],
        "running": [
            _log(12, "text", "You've hit your usage limit"),
            _log(13, "error", "subscription limit — ждём сброса квоты. НЕ ретраим"),
            _log(14, "status", "turn ended (stop_sequence, 1 turns)"),
        ],
    }

    assert find_limit_stopped_agents(sessions, logs) == [
        {
            **sessions[0],
            "limit_kind": "timed",
            "provider": "anthropic",
            "limit_turn_id": 4,
        }
    ]


def test_wake_provider_uses_quota_gate_model_mapping():
    from app.limit_wake import find_limit_stopped_agents

    sessions = [
        _session("spark", "spark-worker", "gpt-5.3-codex-spark"),
        _session("grok", "grok-worker", "grok-4.6"),
    ]
    logs = {
        session["id"]: [
            _log(1, "text", "usage limit"),
            _log(2, "error", "subscription limit — ждём сброса квоты. НЕ ретраим"),
            _log(3, "status", "turn ended (stop_sequence, 1 turns)"),
        ]
        for session in sessions
    }

    agents = find_limit_stopped_agents(sessions, logs)

    assert [(agent["name"], agent["provider"]) for agent in agents] == [
        ("spark-worker", "codex_spark"),
    ]


def test_legacy_limit_kind_cannot_be_inferred_from_assistant_text():
    from app.limit_wake import find_limit_stopped_agents

    session = _session("monthly", "monthly-worker", "claude-opus-5-5[1m]")
    logs = {
        "monthly": [
            _log(
                1,
                "text",
                "You've hit your monthly spend limit · raise it at "
                "claude.ai/settings/usage",
            ),
            _log(2, "error", "subscription limit — ждём сброса квоты. НЕ ретраим"),
            _log(3, "status", "turn ended (stop_sequence, 1 turns)"),
        ]
    }

    agents = find_limit_stopped_agents([session], logs)

    assert agents[0]["limit_kind"] == "timed"


def test_limit_phrase_in_normal_assistant_text_is_not_terminal_evidence():
    from app.limit_wake import find_limit_stopped_agents

    session = _session("normal", "normal-worker", "claude-opus-5-5[1m]")
    logs = {
        "normal": [
            _log(1, "text", "The weekly usage limit is documented here."),
            _log(2, "status", "turn ended (end_turn, 1 turns)"),
        ]
    }

    assert find_limit_stopped_agents([session], logs) == []


def test_limit_detection_uses_event_timestamp_when_log_ids_commit_out_of_order():
    from app.limit_wake import find_limit_stopped_agents

    session = _session("limited", "limited-worker", "claude-opus-5-5[1m]")
    logs = {
        "limited": [
            {
                **_log(12, "text", "You've hit your weekly usage limit"),
                "ts": "2026-07-25T12:00:00.100000+00:00",
            },
            {
                **_log(11, "error", "subscription limit — ждём сброса квоты. НЕ ретраим"),
                "ts": "2026-07-25T12:00:00.200000+00:00",
            },
            {
                **_log(10, "status", "turn ended (stop_sequence, 1 turns)"),
                "ts": "2026-07-25T12:00:00.300000+00:00",
            },
        ]
    }

    agents = find_limit_stopped_agents([session], logs)

    assert agents[0]["limit_turn_id"] == 10


def test_build_wake_plan_uses_latest_blocking_provider_window():
    from app.limit_wake import build_wake_plan

    agents = [
        {
            **_session("a", "claude-worker", "claude-opus-5-5[1m]"),
            "limit_kind": "timed",
            "provider": "anthropic",
            "limit_turn_id": 10,
        },
        {
            **_session("b", "codex-worker", "gpt-6.1-sol"),
            "limit_kind": "timed",
            "provider": "codex",
            "limit_turn_id": 20,
        },
    ]
    provider_usage = {
        "anthropic": _envelope({
            "windows": [
                {
                    "id": "five_hour",
                    "utilization": 100,
                    "resets_at": (NOW + timedelta(hours=2)).isoformat(),
                },
                {
                    "id": "seven_day",
                    "utilization": 100,
                    "resets_at": (NOW + timedelta(days=2)).isoformat(),
                },
            ]
        }),
        "codex": _envelope({
            "windows": [
                {
                    "id": "primary",
                    "utilization": 100,
                    "resets_at": (NOW + timedelta(hours=3)).isoformat(),
                }
            ]
        }),
    }

    plan = build_wake_plan(agents, provider_usage, now=NOW)

    assert plan["manual_agents"] == []
    assert [(item["provider"], item["reset_at"]) for item in plan["schedules"]] == [
        ("anthropic", (NOW + timedelta(days=2)).isoformat()),
        ("codex", (NOW + timedelta(hours=3)).isoformat()),
    ]


def test_monthly_spend_limit_uses_known_base_reset():
    from app.limit_wake import build_wake_plan

    monthly = _candidate(
        "monthly",
        "monthly-worker",
        limit_kind="monthly",
    )
    provider_usage = {
        "anthropic": _envelope(_anthropic_usage(
            100,
            8,
            five_reset=(NOW + timedelta(hours=1)).isoformat(),
        )),
    }

    plan = build_wake_plan([monthly], provider_usage, now=NOW)

    assert plan["manual_agents"] == []
    assert plan["schedules"][0]["reason"] == "base_reset"
    assert plan["schedules"][0]["agents"][0]["name"] == "monthly-worker"


def test_monthly_spend_limit_wakes_now_when_complete_base_is_open():
    from app.limit_wake import build_wake_plan

    monthly = _candidate(
        "monthly",
        "monthly-worker",
        limit_kind="monthly",
    )
    provider_usage = {
        "anthropic": _envelope(_anthropic_usage(
            0,
            9,
            extra_usage={
                "spend_limit_reached": True,
                "is_enabled": False,
                "disabled_reason": "org_level_disabled_until",
            },
        )),
    }

    plan = build_wake_plan([monthly], provider_usage, now=NOW)

    assert plan["schedules"][0]["reason"] == "available_now"
    assert plan["manual_agents"] == []


def test_mixed_anthropic_limit_labels_share_one_base_reset_schedule():
    from app.limit_wake import build_wake_plan

    agents = [
        _candidate("monthly", "monthly-worker", limit_kind="monthly"),
        _candidate("timed", "timed-worker", limit_turn_id=20),
    ]
    provider_usage = {
        "anthropic": _envelope(_anthropic_usage(
            100,
            9,
            five_reset=(NOW + timedelta(hours=1)).isoformat(),
        )),
    }

    plan = build_wake_plan(agents, provider_usage, now=NOW)

    assert [agent["name"] for agent in plan["schedules"][0]["agents"]] == [
        "monthly-worker",
        "timed-worker",
    ]
    assert plan["manual_agents"] == []
    assert plan["unavailable_agents"] == []


@pytest.mark.parametrize("missing_window", ["five_hour", "seven_day"])
def test_anthropic_readiness_fails_closed_when_base_window_is_missing(
    missing_window,
):
    from app.limit_wake import provider_readiness

    usage = _anthropic_usage(
        0,
        0,
        extra_usage={"spend_limit_reached": False, "is_enabled": True},
    )
    usage["windows"] = [
        window for window in usage["windows"] if window["id"] != missing_window
    ]

    readiness = provider_readiness(_envelope(usage), "anthropic", now=NOW)

    assert readiness["state"] == "unavailable"


def test_anthropic_extra_usage_cannot_authorize_exhausted_base():
    from app.limit_wake import provider_readiness

    readiness = provider_readiness(
        _envelope(_anthropic_usage(
            100,
            9,
            five_reset=(NOW + timedelta(hours=1)).isoformat(),
            extra_usage={
                "spend_limit_reached": False,
                "is_enabled": True,
                "balance": 1000,
            },
        )),
        "anthropic",
        now=NOW,
    )

    assert readiness["state"] == "reset"


def test_anthropic_reset_requires_every_exhausted_window_to_have_future_reset():
    from app.limit_wake import provider_readiness

    readiness = provider_readiness(
        _envelope(_anthropic_usage(
            100,
            100,
            five_reset=(NOW + timedelta(hours=1)).isoformat(),
        )),
        "anthropic",
        now=NOW,
    )

    assert readiness["state"] == "manual"


@pytest.mark.parametrize("provider", ["codex", "grok"])
def test_non_anthropic_keeps_valid_reset_when_another_exhausted_reset_is_missing(
    provider,
):
    from app.limit_wake import provider_readiness

    readiness = provider_readiness(
        _envelope({
            "windows": [
                {
                    "id": "primary",
                    "utilization": 100,
                    "resets_at": (NOW + timedelta(hours=2)).isoformat(),
                },
                {
                    "id": "secondary",
                    "utilization": 100,
                    "resets_at": None,
                },
            ]
        }),
        provider,
        now=NOW,
    )

    assert readiness["state"] == "reset"
    assert readiness["reset_at"] == (NOW + timedelta(hours=2)).isoformat()


@pytest.fixture
def wake_db(tmp_path, monkeypatch):
    db_path = tmp_path / "wake.db"
    monkeypatch.setattr("app.db.DB_PATH", db_path)
    from app.db import init_db

    init_db()
    return db_path


@pytest.mark.asyncio
async def test_schedule_wake_uses_fresh_base_capacity_and_returns_click_decision(
    monkeypatch,
):
    from app.limit_wake import schedule_wake_after_reset
    from app.routes import system

    monthly = _candidate(
        "monthly",
        "monthly-worker",
        limit_kind="monthly",
    )
    monkeypatch.setattr(
        "app.limit_wake._load_limit_stopped_agents",
        lambda: [monthly],
    )
    monkeypatch.setattr("app.limit_wake._active_wake_jobs", lambda: [])
    fresh = AsyncMock(return_value={
        "anthropic": _anthropic_usage(
            0,
            8,
            extra_usage={"spend_limit_reached": True, "is_enabled": False},
        ),
    })
    monkeypatch.setattr(system, "current_provider_usage", fresh)
    manager = MagicMock()
    manager.create = AsyncMock(return_value={"id": "wake-now"})
    manager.cancel = AsyncMock()
    monkeypatch.setattr("app.bg_jobs.bg_manager", manager)

    result = await schedule_wake_after_reset()

    fresh.assert_awaited_once_with(
        provider="anthropic",
        force_refresh=True,
    )
    config = manager.create.await_args.args[1]
    assert config["reason"] == "available_now"
    assert config["agents"][0]["limit_turn_id"] == monthly["limit_turn_id"]
    assert result["scheduled"] == [{
        "provider": "anthropic",
        "reason": "available_now",
        "reset_at": None,
        "agents": ["monthly-worker"],
        "preserved": False,
    }]
    assert result["manual"] == []
    assert result["unavailable"] == []


@pytest.mark.asyncio
async def test_refresh_failure_preserves_job_but_not_same_agent_new_turn(
    monkeypatch,
):
    from app.limit_wake import schedule_wake_after_reset
    from app.routes import system

    current = _candidate(
        "agent-a",
        "worker-a",
        limit_kind="monthly",
        limit_turn_id=20,
    )
    old_config = {
        "action": "wake_subscription_limited",
        "provider": "anthropic",
        "reason": "base_reset",
        "agents": [{
            "id": "agent-a",
            "name": "worker-a",
            "scope": "/project",
            "limit_turn_id": 10,
        }],
        "replace_key": "wake-limit-anthropic",
    }
    old_job = {
        "id": "old-job",
        "trigger_at": "2026-07-29T12:00:00+00:00",
        "config": old_config,
    }
    monkeypatch.setattr(
        "app.limit_wake._load_limit_stopped_agents",
        lambda: [current],
    )
    monkeypatch.setattr(
        "app.limit_wake._active_wake_jobs",
        lambda: [old_job],
    )
    monkeypatch.setattr(
        system,
        "current_provider_usage",
        AsyncMock(side_effect=RuntimeError("usage refresh failed")),
    )
    manager = MagicMock()
    manager.create = AsyncMock()
    manager.cancel = AsyncMock()
    monkeypatch.setattr("app.bg_jobs.bg_manager", manager)

    result = await schedule_wake_after_reset()

    manager.create.assert_not_awaited()
    manager.cancel.assert_not_awaited()
    assert old_job["config"] == old_config
    assert result["scheduled"][0]["preserved"] is True
    assert result["scheduled"][0]["agents"] == []
    assert result["unavailable"][0]["agents"] == ["worker-a"]
    assert result["warnings"][0]["agents"] == ["worker-a"]


@pytest.mark.asyncio
async def test_refresh_failure_preserved_coverage_matches_turn_pair(monkeypatch):
    from app.limit_wake import schedule_wake_after_reset
    from app.routes import system

    current = _candidate(
        "agent-a",
        "worker-a",
        limit_kind="monthly",
        limit_turn_id=10,
    )
    old_job = {
        "id": "old-job",
        "trigger_at": "2026-07-29T12:00:00+00:00",
        "config": {
            "action": "wake_subscription_limited",
            "provider": "anthropic",
            "reason": "base_reset",
            "agents": [{
                "id": "agent-a",
                "name": "worker-a",
                "scope": "/project",
                "limit_turn_id": 10,
            }],
            "replace_key": "wake-limit-anthropic",
        },
    }
    monkeypatch.setattr(
        "app.limit_wake._load_limit_stopped_agents",
        lambda: [current],
    )
    monkeypatch.setattr(
        "app.limit_wake._active_wake_jobs",
        lambda: [old_job],
    )
    monkeypatch.setattr(
        system,
        "current_provider_usage",
        AsyncMock(side_effect=RuntimeError("usage refresh failed")),
    )
    manager = MagicMock()
    manager.create = AsyncMock()
    manager.cancel = AsyncMock()
    monkeypatch.setattr("app.bg_jobs.bg_manager", manager)

    result = await schedule_wake_after_reset()

    assert result["scheduled"][0]["agents"] == ["worker-a"]
    assert result["unavailable"] == []
    assert result["warnings"] == []


@pytest.mark.asyncio
async def test_refresh_failure_does_not_report_timer_that_finished_while_awaiting(
    monkeypatch,
):
    from app.limit_wake import schedule_wake_after_reset
    from app.routes import system

    current = _candidate(
        "agent-a",
        "worker-a",
        limit_kind="monthly",
        limit_turn_id=10,
    )
    old_job = {
        "id": "old-job",
        "trigger_at": "2026-07-29T12:00:00+00:00",
        "config": {
            "action": "wake_subscription_limited",
            "provider": "anthropic",
            "reason": "base_reset",
            "agents": [current],
            "replace_key": "wake-limit-anthropic",
        },
    }
    active_reads = 0

    def active_jobs():
        nonlocal active_reads
        active_reads += 1
        return [old_job] if active_reads == 1 else []

    monkeypatch.setattr(
        "app.limit_wake._load_limit_stopped_agents",
        lambda: [current],
    )
    monkeypatch.setattr("app.limit_wake._active_wake_jobs", active_jobs)
    monkeypatch.setattr(
        system,
        "current_provider_usage",
        AsyncMock(side_effect=RuntimeError("usage refresh failed")),
    )
    manager = MagicMock()
    manager.create = AsyncMock()
    manager.cancel = AsyncMock()
    monkeypatch.setattr("app.bg_jobs.bg_manager", manager)

    result = await schedule_wake_after_reset()

    assert result["scheduled"] == []
    assert result["unavailable"][0]["agents"] == ["worker-a"]
    assert result["state"]["scheduled"] == []


@pytest.mark.asyncio
async def test_provider_refresh_cannot_borrow_another_provider_snapshot(
    monkeypatch,
):
    from app.limit_wake import schedule_wake_after_reset
    from app.routes import system

    candidate = _candidate("agent-a", "worker-a")
    monkeypatch.setattr(
        "app.limit_wake._load_limit_stopped_agents",
        lambda: [candidate],
    )
    monkeypatch.setattr("app.limit_wake._active_wake_jobs", lambda: [])
    monkeypatch.setattr(
        system,
        "current_provider_usage",
        AsyncMock(return_value={
            "codex": {
                "windows": [{
                    "id": "primary",
                    "utilization": 0,
                    "resets_at": None,
                }]
            }
        }),
    )
    manager = MagicMock()
    manager.create = AsyncMock()
    manager.cancel = AsyncMock()
    monkeypatch.setattr("app.bg_jobs.bg_manager", manager)

    result = await schedule_wake_after_reset()

    manager.create.assert_not_awaited()
    assert result["unavailable"][0]["agents"] == ["worker-a"]
    assert "missing" in result["unavailable"][0]["reason"]


@pytest.mark.asyncio
async def test_missing_requested_provider_preserves_existing_timer(monkeypatch):
    from app.limit_wake import schedule_wake_after_reset
    from app.routes import system

    candidate = _candidate("agent-a", "worker-a")
    old_job = {
        "id": "old-job",
        "trigger_at": "2026-07-29T12:00:00+00:00",
        "config": {
            "provider": "anthropic",
            "reason": "base_reset",
            "replace_key": "wake-limit-anthropic",
            "agents": [candidate],
        },
    }
    monkeypatch.setattr(
        "app.limit_wake._load_limit_stopped_agents",
        lambda: [candidate],
    )
    monkeypatch.setattr(
        "app.limit_wake._active_wake_jobs",
        lambda: [old_job],
    )
    monkeypatch.setattr(
        system,
        "current_provider_usage",
        AsyncMock(return_value={
            "codex": {
                "windows": [{
                    "id": "primary",
                    "utilization": 0,
                    "resets_at": None,
                }]
            }
        }),
    )
    manager = MagicMock()
    manager.create = AsyncMock()
    manager.cancel = AsyncMock()
    monkeypatch.setattr("app.bg_jobs.bg_manager", manager)

    result = await schedule_wake_after_reset()

    manager.create.assert_not_awaited()
    manager.cancel.assert_not_awaited()
    assert result["scheduled"][0]["preserved"] is True
    assert result["scheduled"][0]["agents"] == ["worker-a"]
    assert result["unavailable"] == []


@pytest.mark.asyncio
async def test_successful_manual_decision_cancels_obsolete_timer(monkeypatch):
    from app.limit_wake import schedule_wake_after_reset
    from app.routes import system

    candidate = _candidate(
        "agent-a",
        "worker-a",
        limit_kind="monthly",
    )
    old_job = {
        "id": "old-job",
        "trigger_at": "2026-07-29T12:00:00+00:00",
        "config": {
            "provider": "anthropic",
            "replace_key": "wake-limit-anthropic",
            "agents": [candidate],
        },
    }
    monkeypatch.setattr(
        "app.limit_wake._load_limit_stopped_agents",
        lambda: [candidate],
    )
    monkeypatch.setattr(
        "app.limit_wake._active_wake_jobs",
        lambda: [old_job],
    )
    monkeypatch.setattr(
        system,
        "current_provider_usage",
        AsyncMock(return_value={
            "anthropic": _anthropic_usage(100, 100),
        }),
    )
    manager = MagicMock()
    manager.create = AsyncMock()
    manager.cancel = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr("app.bg_jobs.bg_manager", manager)

    result = await schedule_wake_after_reset()

    manager.create.assert_not_awaited()
    manager.cancel.assert_awaited_once_with("old-job")
    assert result["manual"][0]["agents"] == ["worker-a"]


@pytest.mark.asyncio
async def test_concurrent_clicks_cannot_restore_an_older_capacity_decision(
    monkeypatch,
):
    from app import limit_wake
    from app.routes import system

    candidate = _candidate("agent-a", "worker-a")
    active_jobs = [{
        "id": "initial-job",
        "trigger_at": "2026-07-29T12:00:00+00:00",
        "config": {
            "provider": "anthropic",
            "replace_key": "wake-limit-anthropic",
            "agents": [candidate],
        },
    }]
    monkeypatch.setattr(
        limit_wake,
        "_load_limit_stopped_agents",
        lambda: [candidate],
    )
    monkeypatch.setattr(
        limit_wake,
        "_active_wake_jobs",
        lambda: list(active_jobs),
    )
    monkeypatch.setattr(limit_wake, "_schedule_lock", asyncio.Lock())

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    fetch_calls = 0

    async def fresh_usage(**_kwargs):
        nonlocal fetch_calls
        fetch_calls += 1
        if fetch_calls == 1:
            first_started.set()
            await release_first.wait()
            return {"anthropic": _anthropic_usage(0, 0)}
        return {"anthropic": _anthropic_usage(100, 100)}

    async def create(_kind, config, *_args, **kwargs):
        active_jobs[:] = [{
            "id": "new-job",
            "trigger_at": config.get("reset_at"),
            "config": {
                **config,
                "replace_key": kwargs["replace_key"],
            },
        }]
        return {"id": "new-job"}

    async def cancel(job_id):
        active_jobs[:] = [job for job in active_jobs if job["id"] != job_id]
        return {"ok": True}

    monkeypatch.setattr(system, "current_provider_usage", fresh_usage)
    manager = MagicMock()
    manager.create = AsyncMock(side_effect=create)
    manager.cancel = AsyncMock(side_effect=cancel)
    monkeypatch.setattr("app.bg_jobs.bg_manager", manager)

    older = asyncio.create_task(limit_wake.schedule_wake_after_reset())
    await asyncio.wait_for(first_started.wait(), timeout=1)
    newer = asyncio.create_task(limit_wake.schedule_wake_after_reset())
    await asyncio.sleep(0)
    assert fetch_calls == 1
    release_first.set()
    await asyncio.gather(older, newer)

    assert fetch_calls == 2
    assert active_jobs == []
    manager.cancel.assert_awaited_once_with("new-job")


def test_wake_status_exposes_active_job_names_and_reason(monkeypatch):
    from app.limit_wake import wake_status

    monkeypatch.setattr(
        "app.limit_wake._load_limit_stopped_agents",
        lambda: [_candidate("agent-a", "worker-a", limit_kind="monthly")],
    )
    monkeypatch.setattr(
        "app.limit_wake._active_wake_jobs",
        lambda: [{
            "id": "wake-job",
            "trigger_at": "2026-07-29T12:00:00+00:00",
            "config": {
                "provider": "anthropic",
                "reason": "base_reset",
                "agents": [{
                    "id": "agent-a",
                    "name": "worker-a",
                    "scope": "/project",
                    "limit_turn_id": 10,
                }],
            },
        }],
    )

    status = wake_status()

    assert status["scheduled"][0]["agents"] == ["worker-a"]
    assert status["scheduled"][0]["reason"] == "base_reset"
    assert status["manual"] == []
    assert status["unavailable"] == []


@pytest.mark.asyncio
async def test_replaceable_timer_is_idempotent(wake_db, monkeypatch):
    from app.bg_jobs import BgJobManager
    from app.db import bg_get_active_all

    manager = BgJobManager()
    monkeypatch.setattr(manager, "_start_task", lambda *args, **kwargs: None)

    first = await manager.create(
        "timer",
        {"delay_seconds": 600, "action": "wake_subscription_limited"},
        "",
        "__system__",
        "__system__",
        "__global__",
        "dashboard",
        replace_key="wake-anthropic",
    )
    second = await manager.create(
        "timer",
        {"delay_seconds": 1200, "action": "wake_subscription_limited"},
        "",
        "__system__",
        "__system__",
        "__global__",
        "dashboard",
        replace_key="wake-anthropic",
    )

    active = bg_get_active_all()
    assert first["id"] != second["id"]
    assert len(active) == 1
    assert json.loads(active[0]["config"])["delay_seconds"] == 1200


@pytest.mark.asyncio
async def test_wake_job_stops_before_second_agent_when_limit_closes(
    wake_db, monkeypatch
):
    from app.db import bg_get_jobs, bg_save_job
    from app.limit_wake import run_wake_job
    from app.session_state import AgentStatus
    from app.routes import system

    targets = [
        {
            "id": "a",
            "name": "worker-a",
            "scope": "/project",
            "limit_turn_id": 10,
        },
        {
            "id": "b",
            "name": "worker-b",
            "scope": "/project",
            "limit_turn_id": 20,
        },
    ]
    now = datetime.now(timezone.utc)
    bg_save_job({
        "id": "wake-job",
        "type": "timer",
        "config": json.dumps({
            "action": "wake_subscription_limited",
            "provider": "anthropic",
            "agents": targets,
        }),
        "message": "",
        "target_session_id": "__system__",
        "target_name": "__system__",
        "target_scope": "__global__",
        "created_by_name": "dashboard",
        "status": "active",
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "trigger_at": now.isoformat(),
        "created_at": now.isoformat(),
        "last_output": "",
    })
    candidates = [
        {
            **_session("a", "worker-a", "claude-opus-5-5[1m]"),
            "limit_kind": "timed",
            "provider": "anthropic",
            "limit_turn_id": 10,
        },
        {
            **_session("b", "worker-b", "claude-opus-5-5[1m]"),
            "limit_kind": "timed",
            "provider": "anthropic",
            "limit_turn_id": 20,
        },
    ]
    monkeypatch.setattr(
        "app.limit_wake._load_limit_stopped_agents",
        lambda: candidates,
    )
    monkeypatch.setattr(
        system,
        "current_provider_usage",
        AsyncMock(side_effect=[
            {"anthropic": _anthropic_usage(0, 0)},
            {"anthropic": _anthropic_usage(100, 0)},
        ]),
    )
    session = MagicMock(status=AgentStatus.IDLE)
    session.id = "a"
    session.send = AsyncMock()
    manager = MagicMock()
    manager.ensure_loaded = AsyncMock(return_value=session)

    async def deliver(_session_id, message, *, provenance):
        assert provenance.origin == "system"
        assert provenance.subtype == "limit_wake"
        assert provenance.ref
        await session.send(message)

    manager.send = AsyncMock(side_effect=deliver)

    await run_wake_job(
        "wake-job",
        {
            "provider": "anthropic",
            "agents": targets,
        },
        manager,
        stagger_seconds=0,
    )

    manager.send.assert_awaited_once()
    session.send.assert_awaited_once()
    row = next(job for job in bg_get_jobs() if job["id"] == "wake-job")
    assert row["status"] == "triggered"
    assert "base capacity has no timed reset" in row["last_output"]
    config = json.loads(row["config"])
    assert config["deliveries"]["a"]["state"] == "delivered"


@pytest.mark.asyncio
async def test_wake_job_reconciles_claimed_delivery_without_duplicate_send(
    wake_db, monkeypatch
):
    from app.db import bg_get_jobs, bg_save_job
    from app.limit_wake import run_wake_job
    from app.routes import system

    target = {
        "id": "a",
        "name": "worker-a",
        "scope": "/project",
        "limit_turn_id": 10,
    }
    config = {
        "action": "wake_subscription_limited",
        "provider": "anthropic",
        "agents": [target],
        "deliveries": {
            "a": {"state": "claimed", "token": "durable-token"},
        },
    }
    now = datetime.now(timezone.utc)
    bg_save_job({
        "id": "replayed-wake",
        "type": "timer",
        "config": json.dumps(config),
        "message": "",
        "target_session_id": "__system__",
        "target_name": "__system__",
        "target_scope": "__global__",
        "created_by_name": "dashboard",
        "status": "active",
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "trigger_at": now.isoformat(),
        "created_at": now.isoformat(),
        "last_output": "",
    })
    monkeypatch.setattr(
        "app.limit_wake._load_limit_stopped_agents",
        lambda: [{
            **_session("a", "worker-a", "claude-opus-5-5[1m]"),
            "limit_kind": "timed",
            "provider": "anthropic",
            "limit_turn_id": 10,
        }],
    )
    monkeypatch.setattr(
        "app.limit_wake._wake_token_seen",
        lambda session_id, token: token == "durable-token",
    )
    monkeypatch.setattr(
        system,
        "current_provider_usage",
        AsyncMock(return_value={
            "anthropic": _anthropic_usage(0, 0),
        }),
    )
    manager = MagicMock()
    manager.ensure_loaded = AsyncMock()

    await run_wake_job(
        "replayed-wake",
        config,
        manager,
        stagger_seconds=0,
    )

    manager.ensure_loaded.assert_not_awaited()
    row = next(job for job in bg_get_jobs() if job["id"] == "replayed-wake")
    assert json.loads(row["config"])["deliveries"]["a"]["state"] == "delivered"


@pytest.mark.asyncio
async def test_wake_timer_restores_from_database(wake_db, monkeypatch):
    from app.bg_jobs import BgJobManager

    creator = BgJobManager()
    monkeypatch.setattr(creator, "_start_task", lambda *args, **kwargs: None)
    result = await creator.create(
        "timer",
        {
            "delay_seconds": 3600,
            "action": "wake_subscription_limited",
            "provider": "anthropic",
            "agents": [],
        },
        "",
        "__system__",
        "__system__",
        "__global__",
        "dashboard",
        replace_key="wake-limit-anthropic",
    )

    restored = []
    replacement = BgJobManager()
    monkeypatch.setattr(
        replacement,
        "_start_task",
        lambda *args, **kwargs: restored.append((args, kwargs)),
    )
    await replacement.restore_from_db()

    assert len(restored) == 1
    assert restored[0][0][0] == result["id"]
    assert restored[0][0][2]["action"] == "wake_subscription_limited"


@pytest.mark.asyncio
async def test_interrupted_triggering_wake_timer_replays_after_restart(
    wake_db, monkeypatch
):
    from app.bg_jobs import BgJobManager
    from app.db import bg_save_job

    now = datetime.now(timezone.utc)
    bg_save_job({
        "id": "interrupted-wake",
        "type": "timer",
        "config": json.dumps({
            "delay_seconds": 1,
            "action": "wake_subscription_limited",
            "provider": "anthropic",
            "agents": [],
        }),
        "message": "",
        "target_session_id": "__system__",
        "target_name": "__system__",
        "target_scope": "__global__",
        "created_by_name": "dashboard",
        "status": "triggering",
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "trigger_at": (now - timedelta(seconds=30)).isoformat(),
        "created_at": (now - timedelta(minutes=1)).isoformat(),
        "last_output": "woke 1 agents",
    })
    restored = []
    manager = BgJobManager()
    monkeypatch.setattr(
        manager,
        "_start_task",
        lambda *args, **kwargs: restored.append((args, kwargs)),
    )

    await manager.restore_from_db()

    assert len(restored) == 1
    assert restored[0][0][0] == "interrupted-wake"


# ── automatic wake trigger (#156) ──


@pytest.fixture
def _reset_auto_debounce():
    from app import limit_wake

    limit_wake._last_auto_schedule = None
    yield
    limit_wake._last_auto_schedule = None


@pytest.mark.asyncio
async def test_auto_wake_debounces_a_burst_into_one_scheduling(
    monkeypatch, _reset_auto_debounce
):
    """A burst of limited agents must trigger exactly one provider refresh."""
    from app import limit_wake

    calls = []
    monkeypatch.setattr(
        limit_wake,
        "schedule_wake_after_reset",
        AsyncMock(side_effect=lambda: calls.append(1) or {}),
    )

    await limit_wake.schedule_wake_auto()
    await limit_wake.schedule_wake_auto()
    await limit_wake.schedule_wake_auto()

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_auto_wake_debounce_stamped_before_await_survives_concurrency(
    monkeypatch, _reset_auto_debounce
):
    """Ten agents limited in the same event-loop tick still schedule once."""
    from app import limit_wake

    calls = []

    async def _slow():
        calls.append(1)
        await asyncio.sleep(0.01)
        return {}

    monkeypatch.setattr(limit_wake, "schedule_wake_after_reset", _slow)

    await asyncio.gather(*(limit_wake.schedule_wake_auto() for _ in range(10)))

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_auto_wake_runs_again_after_the_debounce_window(
    monkeypatch, _reset_auto_debounce
):
    from app import limit_wake

    calls = []
    monkeypatch.setattr(
        limit_wake,
        "schedule_wake_after_reset",
        AsyncMock(side_effect=lambda: calls.append(1) or {}),
    )

    await limit_wake.schedule_wake_auto()
    limit_wake._last_auto_schedule = datetime.now(timezone.utc) - timedelta(
        seconds=limit_wake.WAKE_AUTO_DEBOUNCE_SECONDS + 1
    )
    await limit_wake.schedule_wake_auto()

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_auto_wake_failure_never_propagates_into_the_turn(
    monkeypatch, _reset_auto_debounce
):
    """Waking is best-effort: a scheduling error must not break the finished turn."""
    from app import limit_wake

    monkeypatch.setattr(
        limit_wake,
        "schedule_wake_after_reset",
        AsyncMock(side_effect=RuntimeError("provider usage unavailable")),
    )

    await limit_wake.schedule_wake_auto()


@pytest.mark.asyncio
async def test_turn_end_on_limit_wakes_only_after_status_left_running(monkeypatch):
    """The seam must fire after finish_turn_status, never mid-turn."""
    from app import mailbox
    from app.session_state import AgentStatus
    from app.session_turns import TurnManager

    observed = {}
    monkeypatch.setattr(mailbox, "claim", lambda _name, _scope: [])

    class _Session:
        name = "limit-worker"
        scope = "/scope"
        status = AgentStatus.RUNNING
        _compact_ack_event = None
        _turn_gen = 0
        _compact_ack_gen = -1
        _pending_messages = []
        _log = lambda self, *a, **kw: None

        def _spawn_bg(self, coro):
            name = getattr(coro, "cr_code", None)
            name = name.co_name if name is not None else ""
            if name == "schedule_wake_auto":
                observed["called"] = name
                observed["status"] = self.status
            if hasattr(coro, "close"):
                coro.close()

    session = _Session()
    session.status = AgentStatus.IDLE  # finish_turn_status() already ran
    turns = TurnManager.__new__(TurnManager)
    turns.s = session
    turns.schedule_context_compaction = lambda _pct: None
    turns.fire_auto_report = lambda: None
    session._hibernate = MagicMock()
    session._notify_scope_idle = lambda: None

    turns.after_turn_idle_actions(10, subscription_limited=True)

    assert observed["called"] == "schedule_wake_auto"
    assert observed["status"] is not AgentStatus.RUNNING


@pytest.mark.asyncio
async def test_normal_turn_end_does_not_schedule_a_wake(monkeypatch):
    from app import mailbox
    from app.session_state import AgentStatus
    from app.session_turns import TurnManager

    spawned = []
    monkeypatch.setattr(mailbox, "claim", lambda _name, _scope: [])

    class _Session:
        name = "normal-worker"
        scope = "/scope"
        status = AgentStatus.IDLE
        _compact_ack_event = None
        _turn_gen = 0
        _compact_ack_gen = -1
        _pending_messages = []
        _log = lambda self, *a, **kw: None

        def _spawn_bg(self, coro):
            code = getattr(coro, "cr_code", None)
            spawned.append(code.co_name if code is not None else "")
            if hasattr(coro, "close"):
                coro.close()

    session = _Session()
    turns = TurnManager.__new__(TurnManager)
    turns.s = session
    turns.schedule_context_compaction = lambda _pct: None
    turns.fire_auto_report = lambda: None
    session._hibernate = MagicMock()
    session._notify_scope_idle = lambda: None

    turns.after_turn_idle_actions(10)

    assert "schedule_wake_auto" not in spawned


def test_subscription_limit_never_takes_the_auto_continue_early_return():
    """AC from plan review: the seam at 287 must be reachable on a limited turn.

    Measured, not assumed — the branch requires max_turns AND ok=True, while a
    subscription limit ends the turn with stop_sequence.
    """
    import inspect

    from app.session_turns import TurnManager

    source = inspect.getsource(TurnManager.handle_turn_end)
    branch = source.split("if sr in (\"error_max_turns\", \"max_turns\") and ok:")
    assert len(branch) == 2, "auto-continue branch shape changed — re-verify the seam"
    # The early return lives in that branch only; a stop_sequence turn cannot enter it.
    assert "stop_sequence" not in branch[0]


# ── V-953: the 18.10 reset wake that never happened ──

def test_v953_exhausted_windows_past_their_reset_are_available_not_manual():
    from app.limit_wake import provider_readiness

    stale = (NOW - timedelta(seconds=1)).isoformat()
    readiness = provider_readiness(
        _envelope(_anthropic_usage(100, 40, five_reset=stale, seven_reset=None)),
        "anthropic",
        now=NOW,
    )
    assert readiness["state"] == "available"

    # A window with no reset moment at all still cannot be timed: that stays manual.
    no_reset = provider_readiness(
        _envelope(_anthropic_usage(100, 40, five_reset=None)), "anthropic", now=NOW,
    )
    assert no_reset["state"] == "manual"

    # And an exhausted window whose reset is still ahead keeps waiting for it.
    ahead = (NOW + timedelta(minutes=5)).isoformat()
    waiting = provider_readiness(
        _envelope(_anthropic_usage(100, 40, five_reset=ahead)), "anthropic", now=NOW,
    )
    assert (waiting["state"], waiting["reset_at"]) == ("reset", ahead)


def test_v953_duplicate_empty_turn_end_keeps_the_limit_of_the_turn():
    from app.limit_wake import find_limit_stopped_agents

    limited = json.dumps({"status": "rejected", "rate_limit_type": "five_hour"})
    sessions = [
        _session("sales", "sales", "claude-sonnet-5-5[1m]", "waiting"),
        _session("quiet", "quiet", "claude-sonnet-5-5[1m]", "waiting"),
    ]
    logs = {
        "sales": [
            _log(1, "status", "turn ended (end_turn, 2 turns)"),
            _log(2, "user_message", "work"),
            _log(3, "provider_limit", limited),
            _log(4, "error", "subscription limit — ждём сброса квоты. НЕ ретраим"),
            _log(5, "status", "turn ended (stop_sequence, 1 turns)"),
            _log(6, "status", "turn ended (stop_sequence, 1 turns)"),
        ],
        # An ordinary finished turn followed by an empty duplicate end is not a limit.
        "quiet": [
            _log(7, "text", "done"),
            _log(8, "status", "turn ended (end_turn, 1 turns)"),
            _log(9, "status", "turn ended (end_turn, 1 turns)"),
        ],
    }
    found = find_limit_stopped_agents(sessions, logs)
    assert [(a["name"], a["limit_turn_id"]) for a in found] == [("sales", 6)]


def _wake_job_row(job_id, targets, attempt=0):
    from app.db import bg_save_job

    now = datetime.now(timezone.utc)
    bg_save_job({
        "id": job_id, "type": "timer",
        "config": json.dumps({
            "action": "wake_subscription_limited", "provider": "anthropic",
            "agents": targets, "attempt": attempt,
        }),
        "message": "", "target_session_id": "__system__", "target_name": "__system__",
        "target_scope": "__global__", "created_by_name": "dashboard", "status": "active",
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "trigger_at": now.isoformat(), "created_at": now.isoformat(), "last_output": "",
    })


def _wake_fixture(monkeypatch, usage_sequence):
    from app.routes import system
    from app.session_state import AgentStatus

    targets = [
        {"id": "a", "name": "worker-a", "scope": "/project", "limit_turn_id": 10},
        {"id": "b", "name": "worker-b", "scope": "/project", "limit_turn_id": 20},
    ]
    candidates = [_candidate("a", "worker-a", limit_turn_id=10), _candidate("b", "worker-b", limit_turn_id=20)]
    monkeypatch.setattr("app.limit_wake._load_limit_stopped_agents", lambda: candidates)
    monkeypatch.setattr(system, "current_provider_usage", AsyncMock(side_effect=usage_sequence))
    session = MagicMock(status=AgentStatus.IDLE)
    manager = MagicMock()
    manager.ensure_loaded = AsyncMock(return_value=session)
    manager.send = AsyncMock()
    return targets, manager


@pytest.mark.asyncio
async def test_v953_stale_snapshot_at_the_reset_moment_still_wakes_everyone(wake_db, monkeypatch):
    from app.db import bg_get_jobs
    from app.limit_wake import run_wake_job

    just_passed = (datetime.now(timezone.utc) - timedelta(milliseconds=1)).isoformat()
    stale = {"anthropic": _anthropic_usage(100, 30, five_reset=just_passed)}
    targets, manager = _wake_fixture(monkeypatch, [stale, stale])
    _wake_job_row("wake-v953", targets)

    await run_wake_job(
        "wake-v953", {"provider": "anthropic", "agents": targets}, manager, stagger_seconds=0,
    )

    assert manager.send.await_count == 2
    row = next(job for job in bg_get_jobs() if job["id"] == "wake-v953")
    assert row["last_output"] == "woke 2 agents"


@pytest.mark.asyncio
async def test_v953_closed_capacity_rearms_the_undelivered_cohort_instead_of_dropping_it(
    wake_db, monkeypatch,
):
    from app.bg_jobs import bg_manager
    from app.db import bg_get_jobs
    from app.limit_wake import run_wake_job

    closed = {"anthropic": _anthropic_usage(100, 30, five_reset=None)}
    targets, manager = _wake_fixture(monkeypatch, [closed])
    _wake_job_row("wake-v953b", targets)
    created = []

    async def fake_create(job_type, config, *args, **kwargs):
        created.append((job_type, config, kwargs))
        return {"id": "retry"}

    monkeypatch.setattr(bg_manager, "create", fake_create)

    await run_wake_job(
        "wake-v953b", {"provider": "anthropic", "agents": targets}, manager, stagger_seconds=0,
    )

    manager.send.assert_not_awaited()
    assert len(created) == 1
    _, config, kwargs = created[0]
    assert config["attempt"] == 1
    assert [agent["id"] for agent in config["agents"]] == ["a", "b"]
    assert kwargs["replace_key"] == "wake-limit-anthropic"
    row = next(job for job in bg_get_jobs() if job["id"] == "wake-v953b")
    assert "retry 1/" in row["last_output"]


@pytest.mark.asyncio
async def test_v953_rearming_gives_up_after_the_attempt_cap(wake_db, monkeypatch):
    from app.bg_jobs import bg_manager
    from app.limit_wake import WAKE_RETRY_MAX_ATTEMPTS, run_wake_job

    closed = {"anthropic": _anthropic_usage(100, 30, five_reset=None)}
    targets, manager = _wake_fixture(monkeypatch, [closed])
    _wake_job_row("wake-v953c", targets, attempt=WAKE_RETRY_MAX_ATTEMPTS)
    monkeypatch.setattr(
        bg_manager, "create", AsyncMock(side_effect=AssertionError("must not re-arm")),
    )

    await run_wake_job(
        "wake-v953c",
        {"provider": "anthropic", "agents": targets, "attempt": WAKE_RETRY_MAX_ATTEMPTS},
        manager,
        stagger_seconds=0,
    )
    manager.send.assert_not_awaited()


def test_v953_refusal_at_99_percent_still_waits_for_the_reset_the_provider_named():
    from app.limit_wake import build_wake_plan, find_limit_stopped_agents

    reset = int((NOW + timedelta(minutes=20)).timestamp())
    limited = json.dumps({"status": "rejected", "rate_limit_type": "five_hour", "resets_at": reset})
    sessions = [_session("a", "worker-a", "claude-opus-5-5[1m]")]
    logs = {"a": [
        _log(1, "user_message", "work"),
        _log(2, "provider_limit", limited),
        _log(3, "status", "turn ended (stop_sequence, 1 turns)"),
    ]}
    agents = find_limit_stopped_agents(sessions, logs)
    assert agents[0]["limit_reset_at"] == (NOW + timedelta(minutes=20)).isoformat()

    plan = build_wake_plan(
        agents, {"anthropic": _envelope({"windows": [
            {"id": "five_hour", "utilization": 99, "resets_at": (NOW + timedelta(minutes=20)).isoformat()},
            {"id": "seven_day", "utilization": 30, "resets_at": None},
        ]})}, now=NOW,
    )
    assert [(s["reason"], s["reset_at"]) for s in plan["schedules"]] == [
        ("base_reset", (NOW + timedelta(minutes=20)).isoformat())
    ]

    # Once the named moment has passed, the same refusal wakes immediately.
    later = build_wake_plan(
        agents, {"anthropic": _envelope(_anthropic_usage(0, 0))}, now=NOW + timedelta(minutes=21),
    )
    assert later["schedules"][0]["reason"] == "available_now"


# ── V-955: stagger and the "who will wake when" mark ──

def test_v955_wake_stagger_is_ten_seconds():
    from app.limit_wake import WAKE_STAGGER_SECONDS

    assert WAKE_STAGGER_SECONDS == 10


@pytest.mark.asyncio
async def test_v955_default_stagger_spaces_wakes_by_ten_seconds(wake_db, monkeypatch):
    from app import limit_wake
    from app.limit_wake import run_wake_job

    usage = {"anthropic": _anthropic_usage(0, 0)}
    targets, manager = _wake_fixture(monkeypatch, [usage, usage])
    _wake_job_row("wake-v955", targets)
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(limit_wake.asyncio, "sleep", fake_sleep)

    await run_wake_job("wake-v955", {"provider": "anthropic", "agents": targets}, manager)

    assert manager.send.await_count == 2
    assert sleeps == [10]


def test_v955_marks_show_scheduled_time_unscheduled_reason_and_vanish_after_wake(monkeypatch):
    from app import limit_wake

    trigger = NOW + timedelta(minutes=30)
    candidates = [
        _candidate("a", "worker-a", limit_turn_id=10),
        _candidate("b", "worker-b", limit_turn_id=20),
        _candidate("c", "worker-c", limit_turn_id=30),
        _candidate("m", "worker-m", limit_kind="monthly", limit_turn_id=40),
    ]
    job = {
        "id": "bg-1",
        "trigger_at": trigger.isoformat(),
        "config": {
            "provider": "anthropic",
            "agents": [
                {"id": "a", "name": "worker-a", "limit_turn_id": 10},
                {"id": "b", "name": "worker-b", "limit_turn_id": 20},
            ],
        },
    }
    monkeypatch.setattr(limit_wake, "_load_limit_stopped_agents", lambda: candidates)
    monkeypatch.setattr(limit_wake, "_active_wake_jobs", lambda: [job])

    marks = limit_wake.limit_wake_marks(fresh=True)

    assert marks["a"]["wake_at"] == trigger.isoformat()
    assert marks["b"]["wake_at"] == (trigger + timedelta(seconds=10)).isoformat()
    assert marks["a"]["label"] == f"⏳ лимит, проснётся ~{trigger:%H:%M} UTC"
    assert marks["c"]["state"] == "no_timer" and "таймер ещё не создан" in marks["c"]["label"]
    assert marks["m"]["state"] == "no_timer" and "месячный" in marks["m"]["label"]
    # An agent the limit did not stop (or that already woke up) is not a candidate: no mark.
    assert "ordinary" not in marks

    monkeypatch.setattr(limit_wake, "_load_limit_stopped_agents", lambda: candidates[2:])
    assert "a" not in limit_wake.limit_wake_marks(fresh=True)


def test_v955_listing_never_waits_for_the_candidate_scan(monkeypatch):
    """The scan took 27 s on a cold cache: a listing must get the last ready value at once."""
    import threading
    import time

    from app import limit_wake

    release = threading.Event()
    started = threading.Event()

    def slow_scan():
        started.set()
        release.wait(5)
        return [_candidate("a", "worker-a", limit_turn_id=10)]

    monkeypatch.setattr(limit_wake, "_load_limit_stopped_agents", slow_scan)
    monkeypatch.setattr(limit_wake, "_active_wake_jobs", lambda: [])
    monkeypatch.setattr(limit_wake, "_marks_cache", (float("-inf"), {}))
    monkeypatch.setattr(limit_wake, "_marks_refreshing", False)

    before = time.monotonic()
    first = limit_wake.safe_limit_wake_marks()
    elapsed = time.monotonic() - before

    assert first == {}
    assert elapsed < 0.5
    assert started.wait(2)
    release.set()
    for _ in range(100):
        if limit_wake._marks_cache[1]:
            break
        time.sleep(0.02)
    assert "a" in limit_wake.safe_limit_wake_marks()


def test_v955_index_walk_loader_finds_limited_agents_and_skips_the_rest(wake_db):
    """The per-session index walk replaced a whole-table scan: same answers on real rows."""
    from app.db import _conn, save_session
    from app.limit_wake import _load_limit_stopped_agents

    from tests.test_merge_operations import _session_row

    def row(session_id, name, status="idle", model="claude-sonnet-5-5[1m]"):
        return {**_session_row(session_id), "name": name, "scope": "/project", "model": model, "status": status}

    sessions = [row("lim", "limited"), row("dup", "duplicate-end"), row("fin", "finished"),
                row("run", "running", status="running"), row("cod", "codex-agent", model="gpt-6.1-sol")]
    for session in sessions:
        save_session(session)
    limited = json.dumps({"status": "rejected", "rate_limit_type": "five_hour", "resets_at": 1792319400})
    script = {
        "lim": [("status", "turn ended (end_turn, 2 turns)"), ("user_message", "work"),
                ("provider_limit", limited), ("status", "turn ended (stop_sequence, 1 turns)")],
        "dup": [("status", "turn ended (end_turn, 2 turns)"), ("user_message", "work"),
                ("provider_limit", limited), ("status", "turn ended (stop_sequence, 1 turns)"),
                ("status", "turn ended (stop_sequence, 1 turns)")],
        "fin": [("text", "done"), ("status", "turn ended (end_turn, 1 turns)")],
        "run": [("provider_limit", limited), ("status", "turn ended (stop_sequence, 1 turns)")],
        "cod": [("provider_limit", limited), ("status", "turn ended (stop_sequence, 1 turns)")],
    }
    with _conn() as connection:
        for session_id, entries in script.items():
            for index, (kind, content) in enumerate(entries):
                connection.execute(
                    "INSERT INTO logs (session_id, ts, type, content) VALUES (?, ?, ?, ?)",
                    (session_id, f"2026-10-18T10:00:{index:02d}+00:00", kind, content),
                )

    found = {agent["name"]: agent for agent in _load_limit_stopped_agents()}

    assert sorted(found) == ["duplicate-end", "limited"]
    assert found["limited"]["limit_reset_at"].startswith("2026-10-18T10:30:00")


def _limited_turn(origin: str, *extra: dict) -> list[dict]:
    return [
        {"id": 1, "type": "status", "content": "turn ended (stop_sequence, 1 turns)"},
        {"id": 2, "type": "user_message", "content": "", "origin": origin},
        {"id": 3, "type": "provider_limit",
         "content": json.dumps({"status": "rejected", "rate_limit_type": "seven_day"})},
        {"id": 4, "type": "status", "content": "turn ended (stop_sequence, 1 turns)"},
        *extra,
    ]


@pytest.mark.parametrize("origin,woken", [
    ("user", True), ("agent", True), ("platform", False), ("system", False),
])
def test_limit_turn_woken_only_when_triggered_by_a_person_or_agent(origin, woken):
    from app.limit_wake import _latest_limit_turn
    assert (_latest_limit_turn(_limited_turn(origin)) is not None) is woken


def test_limit_turn_not_woken_after_manual_interrupt():
    from app.limit_wake import _latest_limit_turn
    rows = _limited_turn("user", {"id": 5, "type": "status", "content": "interrupt requested"})
    assert _latest_limit_turn(rows) is None
