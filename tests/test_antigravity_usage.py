"""Frozen RED for #249 T2: quota wire shape, cache and independent routing buckets."""

import asyncio
import importlib
import math
from pathlib import Path

import pytest

from app import quota_gate
from app.routes import system

_ANTIGRAVITY_BACKEND = Path(__file__).resolve().parents[1] / "app" / "backend_antigravity.py"
pytestmark = pytest.mark.skipif(
    not _ANTIGRAVITY_BACKEND.is_file(),
    reason="#249 phase 2 not implemented (no app/backend_antigravity.py); follow-up #279",
)


NOW = 2_000_000_000.0
RESET_GEMINI = "2033-05-20T04:33:20Z"
RESET_3P = "2033-05-23T04:33:20Z"


def _raw_quota(*, gemini=0.62, third_party=0.17):
    return {
        "conversation_id": "",
        "status": "SUCCESS",
        "response": "",
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "cache_read_tokens": 0,
            "total_tokens": 0,
        },
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [{
                            "id": "gemini-weekly",
                            "window": "weekly",
                            "remaining_fraction": gemini,
                            "reset_time": RESET_GEMINI,
                        }],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [{
                            "id": "3p-weekly",
                            "window": "weekly",
                            "remaining_fraction": third_party,
                            "reset_time": RESET_3P,
                        }],
                    },
                ],
            },
        },
    }


def _normalize():
    try:
        antigravity = importlib.import_module("app.backend_antigravity")
    except ModuleNotFoundError:
        antigravity = None

    normalize = getattr(antigravity, "normalize_antigravity_quota", None)
    assert callable(normalize), "Antigravity quota normalization is missing"
    return normalize


def test_t2_quota_wire_shape_preserves_remaining_fraction_and_exact_keys():
    normalize = _normalize()

    assert normalize(_raw_quota()) == {
        "gemini-weekly": {
            "remaining_fraction": 0.62,
            "reset_time": RESET_GEMINI,
        },
        "gemini-argon-wtu-weekly": None,
        "3p-weekly": {
            "remaining_fraction": 0.17,
            "reset_time": RESET_3P,
        },
    }


@pytest.mark.parametrize(
    "mutate,invalid_key",
    [
        (lambda raw: raw["command"]["data"].update(groups=[]), "gemini-weekly"),
        (
            lambda raw: raw["command"]["data"]["groups"][0]["buckets"][0].update(
                remaining_fraction=float("nan")
            ),
            "gemini-weekly",
        ),
        (
            lambda raw: raw["command"]["data"]["groups"][0]["buckets"][0].update(
                remaining_fraction=1.01
            ),
            "gemini-weekly",
        ),
        (
            lambda raw: raw["command"]["data"]["groups"][1]["buckets"][0].update(
                remaining_fraction=-0.01
            ),
            "3p-weekly",
        ),
        (
            lambda raw: raw["command"]["data"]["groups"][1]["buckets"][0].update(
                remaining_fraction=True
            ),
            "3p-weekly",
        ),
        (lambda raw: raw.update(status="ERROR", error="credentials expired"), "3p-weekly"),
    ],
)
def test_t2_missing_or_malformed_quota_is_null_never_guessed_zero(mutate, invalid_key):
    normalize = _normalize()
    raw = _raw_quota()
    mutate(raw)

    result = normalize(raw)

    assert list(result) == ["gemini-weekly", "gemini-argon-wtu-weekly", "3p-weekly"]
    assert result[invalid_key] is None
    for value in result.values():
        if value is None:
            continue
        fraction = value["remaining_fraction"]
        assert math.isfinite(fraction)
        assert 0 <= fraction <= 1


def test_t2_provider_snapshot_keeps_two_independent_weekly_buckets():
    normalized = _normalize()(_raw_quota())

    providers = system._provider_usage_snapshot(None, None, None, normalized)

    assert providers["antigravity_gemini"] == {
        "label": "Gemini",
        "windows": [{
            "id": "gemini-weekly",
            "label": "7d",
            "utilization": pytest.approx(38),
            "window_minutes": 10080,
            "resets_at": RESET_GEMINI,
        }],
    }
    assert providers["antigravity_3p"] == {
        "label": "Claude/3P",
        "windows": [{
            "id": "3p-weekly",
            "label": "7d",
            "utilization": pytest.approx(83),
            "window_minutes": 10080,
            "resets_at": RESET_3P,
        }],
    }


def _provider(label, utilization):
    return {
        "label": label,
        "windows": [{
            "id": "weekly",
            "window_minutes": 10080,
            "utilization": utilization,
            "resets_at": "2033-05-25T04:33:20Z",
        }],
    }


def test_t2_gemini_and_third_party_models_use_independent_gate_buckets():
    assert quota_gate.quota_bucket_for_model(
        "antigravity/gemini-3.6-flash-low"
    ) == "antigravity_gemini"
    assert quota_gate.quota_bucket_for_model(
        "antigravity/claude-opus-4-6-thinking"
    ) == "antigravity_3p"
    assert quota_gate.quota_bucket_for_model(
        "antigravity/gpt-oss-120b-medium"
    ) == "antigravity_3p"

    providers = {
        "antigravity_gemini": _provider("Antigravity Gemini", 95),
        "antigravity_3p": _provider("Antigravity Claude/GPT", 17),
    }
    observed = {
        "antigravity_gemini": NOW - 1,
        "antigravity_3p": NOW - 1,
    }
    from dataclasses import replace

    policy = replace(quota_gate.quota_policy(), gated_lanes=frozenset())
    gemini = quota_gate.evaluate_worker_admission(
        "antigravity/gemini-3.6-flash-low", providers, observed, now=NOW, policy=policy
    )
    third_party = quota_gate.evaluate_worker_admission(
        "antigravity/claude-sonnet-5-5-medium", providers, observed, now=NOW, policy=policy
    )

    assert gemini.state == "blocked"
    assert gemini.provider == "antigravity_gemini"
    # The other Antigravity bucket first, then the Hub stack (its own pool, not_applicable here).
    assert [item["model"] for item in gemini.alternatives] == [
        "antigravity/claude-sonnet-5-5-medium", "hub-gemini-4-argon",
    ]
    assert {item["provider"] for item in gemini.alternatives} == {"antigravity_3p", "hub"}
    assert third_party.state == "available"
    assert third_party.provider == "antigravity_3p"
    assert quota_gate.evaluate_worker_admission(
        "antigravity/future-model", providers, observed, now=NOW
    ).state == "unknown"


@pytest.mark.asyncio
async def test_t2_antigravity_refresh_is_singleflight_for_both_group_consumers(
    monkeypatch,
):
    from app.db import init_db

    init_db()
    normalize = _normalize()
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return normalize(_raw_quota()), {}

    monkeypatch.setattr(system, "_fetch_antigravity_usage", fetch)
    monkeypatch.setattr(system, "_antigravity_usage_cache", {"data": None, "ts": 0.0})
    monkeypatch.setattr(system, "_quota_refresh_locks", {
        **system._quota_refresh_locks,
        "antigravity": asyncio.Lock(),
    })
    monkeypatch.setattr(system.time, "time", lambda: NOW)

    await asyncio.gather(*(system._refresh_antigravity_usage(force_refresh=True) for _ in range(8)))
    results = [system._quota_observation_from_cache()]

    assert calls == 1
    assert all(
        result["observed_at_by_provider"]["antigravity_gemini"] == NOW
        and result["observed_at_by_provider"]["antigravity_3p"] == NOW
        for result in results
    )


@pytest.mark.asyncio
async def test_t2_failed_refresh_preserves_previous_data_and_observation_time(monkeypatch):
    normalize = _normalize()
    old_data = normalize(_raw_quota(gemini=0.71, third_party=0.44))
    old_ts = NOW - 901

    async def fail_fetch():
        raise RuntimeError("mock quota endpoint unavailable")

    monkeypatch.setattr(system, "_fetch_antigravity_usage", fail_fetch)
    monkeypatch.setattr(system, "_antigravity_usage_cache", {
        "data": old_data,
        "ts": old_ts,
    })
    monkeypatch.setattr(system, "_quota_refresh_locks", {
        **system._quota_refresh_locks,
        "antigravity": asyncio.Lock(),
    })
    monkeypatch.setattr(system.time, "time", lambda: NOW)

    await system._refresh_antigravity_usage()
    assert system._antigravity_usage_cache["failed_at"] == NOW
    result = system._quota_observation_from_cache()

    assert result["observed_at_by_provider"]["antigravity_gemini"] == old_ts
    assert result["observed_at_by_provider"]["antigravity_3p"] == old_ts
    assert result["providers"]["antigravity_gemini"]["windows"][0][
        "utilization"
    ] == pytest.approx(29)
    assert result["providers"]["antigravity_3p"]["windows"][0][
        "utilization"
    ] == pytest.approx(56)


@pytest.mark.asyncio
async def test_t2_usage_data_always_exposes_exact_nullable_frontend_contract(monkeypatch):
    monkeypatch.setattr(system, "_antigravity_usage_cache", {
        "data": {"gemini-weekly": None, "3p-weekly": None},
        "ts": NOW,
    })
    monkeypatch.setattr(system.time, "time", lambda: NOW)

    data = await system._get_usage_data(required_provider="antigravity_gemini")

    assert data["antigravity"] == {
        "gemini-weekly": None,
        "gemini-argon-wtu-weekly": None,
        "3p-weekly": None,
    }


@pytest.mark.asyncio
async def test_external_mux_refresh_and_passive_sync_persist_antigravity_usage_snapshots(
    monkeypatch, tmp_path,
):
    """PR-2B regression: orchestra.service persists standalone agy-acp-mux quota into usage_snapshots.

    Standalone agy-acp-mux must not write orchestra.db; instead orchestra.service
    persists Gemini + 3P (7d + 5h + resets_at) on both explicit refresh and passive
    periodic sync (refresh=False), with restart-safe duplicate and stale guards.
    """
    import json
    from types import SimpleNamespace
    from app import acp_mux_client, backend_antigravity, db, provider_safety, quota_gate

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "ext_mux_quota.db")
    db.init_db()
    provider_safety.reset_provider_safety_state_for_tests()
    monkeypatch.setattr(system, "manager", SimpleNamespace(sessions={}))
    monkeypatch.setattr(system, "is_provider_disabled", lambda p: p != "antigravity")
    monkeypatch.setattr(acp_mux_client, "external_acp_mux_enabled", lambda: True)
    monkeypatch.setattr(system, "_antigravity_usage_cache", {"data": None, "five_hour": None, "ts": 0.0, "failed_at": 0.0})
    monkeypatch.setattr(system, "_quota_refresh_locks", {
        **system._quota_refresh_locks,
        "antigravity": asyncio.Lock(),
    })

    # Float with sub-microsecond precision to verify restart ISO roundtrip dedupe.
    t1 = 1796886882.5406954
    now_ref = [t1 + 30.0]
    monkeypatch.setattr(system.time, "time", lambda: now_ref[0])
    monkeypatch.setattr(backend_antigravity.time, "time", lambda: now_ref[0])
    monkeypatch.setattr(provider_safety.time, "time", lambda: now_ref[0])

    raw1 = _raw_quota(gemini=0.27, third_party=0.24)
    snap_state = {
        "snap": {
            "data": backend_antigravity.normalize_antigravity_quota(raw1),
            "five_hour": {
                "gemini-5h": {"remaining_fraction": 0.97, "reset_time": "2026-12-10T11:26:48Z"},
                "3p-5h": {"remaining_fraction": 0.27, "reset_time": "2026-12-10T10:02:53Z"},
            },
            "ts": t1,
            "generation": "gen-1",
            "cooldown": None,
        },
        "calls": [],
    }

    class _FakeMuxClient:
        def __init__(self, _home):
            pass

        async def connect(self):
            return None

        async def disconnect(self):
            return None

        async def quota_snapshot(self, *, refresh: bool = False, force: bool = False):
            snap_state["calls"].append({"refresh": refresh, "force": force})
            return dict(snap_state["snap"])

    monkeypatch.setattr(acp_mux_client, "AcpMuxClient", _FakeMuxClient)

    # 1. Explicit refresh persists Gemini + 3P (7d + 5h + resets_at) into usage_snapshots.
    await system._refresh_antigravity_usage(force_refresh=True)
    assert snap_state["calls"] == [{"refresh": True, "force": True}]

    with db._conn() as c:
        rows = c.execute("SELECT ts, provider_usage FROM usage_snapshots ORDER BY id").fetchall()
    assert len(rows) == 1
    providers = json.loads(rows[0]["provider_usage"])
    assert set(providers.keys()) == {"antigravity_gemini", "antigravity_3p"}
    gem_wins = {w["id"]: w for w in providers["antigravity_gemini"]["windows"]}
    tp_wins = {w["id"]: w for w in providers["antigravity_3p"]["windows"]}
    assert gem_wins["gemini-weekly"]["utilization"] == pytest.approx(73.0)
    assert gem_wins["gemini-weekly"]["resets_at"] == "2033-05-20T04:33:20Z"
    assert gem_wins["gemini-5h"]["utilization"] == pytest.approx(3.0)
    assert gem_wins["gemini-5h"]["resets_at"] == "2026-12-10T11:26:48Z"
    assert tp_wins["3p-weekly"]["utilization"] == pytest.approx(76.0)
    assert tp_wins["3p-5h"]["utilization"] == pytest.approx(73.0)

    # 2. Simulate orchestra.service restart (empty RAM cache): passive sync with same mux ts
    #    must hydrate from DB and write ZERO duplicate rows despite sub-microsecond float drift.
    monkeypatch.setattr(system, "_antigravity_usage_cache", {"data": None, "five_hour": None, "ts": 0.0, "failed_at": 0.0})
    await system._collect_usage_snapshot(respect_idle=True)
    assert snap_state["calls"][-1] == {"refresh": False, "force": False}
    with db._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM usage_snapshots").fetchone()[0] == 1

    # 3. Stale mux snapshot (>= ANTIGRAVITY_IDLE_MAX_AGE) is rejected and not persisted.
    stale_snap = {**snap_state["snap"], "ts": now_ref[0] - quota_gate.ANTIGRAVITY_IDLE_MAX_AGE - 10.0}
    assert system._publish_external_mux_quota_snapshot(stale_snap, now=now_ref[0]) is False
    with db._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM usage_snapshots").fetchone()[0] == 1

    # 4. Newer mux observation (e.g., from a Kesha turn) is passively picked up on next loop tick.
    t2 = t1 + 420.0
    now_ref[0] = t2 + 15.0
    raw2 = _raw_quota(gemini=0.25, third_party=0.20)
    snap_state["snap"] = {
        "data": backend_antigravity.normalize_antigravity_quota(raw2),
        "five_hour": {
            "gemini-5h": {"remaining_fraction": 0.90, "reset_time": "2026-12-10T11:26:48Z"},
            "3p-5h": {"remaining_fraction": 0.22, "reset_time": "2026-12-10T10:02:53Z"},
        },
        "ts": t2,
        "generation": "gen-1",
        "cooldown": None,
    }
    await system._collect_usage_snapshot(respect_idle=True)
    assert snap_state["calls"][-1] == {"refresh": False, "force": False}
    with db._conn() as c:
        rows = c.execute("SELECT ts, provider_usage FROM usage_snapshots ORDER BY id").fetchall()
    assert len(rows) == 2
    p2 = json.loads(rows[1]["provider_usage"])
    gem2 = {w["id"]: w for w in p2["antigravity_gemini"]["windows"]}
    assert gem2["gemini-weekly"]["utilization"] == pytest.approx(75.0)
    assert gem2["gemini-5h"]["utilization"] == pytest.approx(10.0)


def test_external_mux_live_usage_update_publishes_local_quota_only(monkeypatch, tmp_path):
    """AntigravityBackend._apply_update publishes quota under external mux (_owner is None) for canonical profile only."""
    from types import SimpleNamespace
    from app import backend_antigravity, db, provider_safety

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "ext_mux_live_update.db")
    db.init_db()
    provider_safety.reset_provider_safety_state_for_tests()
    monkeypatch.setattr(system, "manager", SimpleNamespace(sessions={}))
    monkeypatch.setattr(system, "_antigravity_usage_cache", {"data": None, "five_hour": None, "ts": 0.0, "failed_at": 0.0})

    canonical = tmp_path / "canonical-home"
    canonical.mkdir()
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda *_a, **_kw: canonical)

    # Local external-mux backend: _owner is None, _relay_spec is None, home == canonical_profile()
    local_backend = backend_antigravity.AntigravityBackend(SimpleNamespace(
        cwd=str(tmp_path),
        model="antigravity/gemini-4-neon-medium",
        system_prompt="",
        mcp_servers={},
        context_limit=1000,
        resume_session_id=None,
        profile="",
    ))
    local_backend.home = canonical
    local_backend._owner = None
    local_backend._mux_lease = {"epoch": "mux-epoch-7"}
    local_backend._update({"sessionUpdate": "usage_update", "quota": _raw_quota(gemini=0.61, third_party=0.52)})

    with db._conn() as c:
        rows = c.execute("SELECT provider_usage FROM usage_snapshots").fetchall()
    assert len(rows) == 1
    assert system._antigravity_usage_cache["generation"] == "mux-epoch-7"

    # Hub relay backend (_relay_spec set) must NEVER publish into personal Antigravity quota history.
    hub_backend = backend_antigravity.AntigravityBackend(SimpleNamespace(
        cwd=str(tmp_path),
        model="antigravity/gemini-4-neon-medium",
        system_prompt="",
        mcp_servers={},
        context_limit=1000,
        resume_session_id=None,
        profile="",
    ))
    hub_backend.home = canonical
    hub_backend._owner = None
    hub_backend._relay_spec = SimpleNamespace(profile="hub")
    hub_backend._update({"sessionUpdate": "usage_update", "quota": _raw_quota(gemini=0.10, third_party=0.10)})

    with db._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM usage_snapshots").fetchone()[0] == 1
