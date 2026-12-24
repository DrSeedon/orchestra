"""Focused offline regressions for expired profile windows in the /limits card projection."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock

import pytest

from app import db, hub_pool, limits_card as card, provider_accounts, quota_gate, tg_bridge as tg
from app.routes import system
from tests.test_usage_profiles import iso, registry, save  # noqa: F401 (reused fixture)

NOW = datetime(2026, 8, 14, 8, 0, tzinfo=timezone.utc)
NOW_TS = NOW.timestamp()
HIDDEN = "synthetic-hidden-marker"


def _win(used: float, minutes: int, reset: float | None) -> dict:
    return {"utilization": used, "window_minutes": minutes, "resets_at": None if reset is None else iso(reset)}


@pytest.fixture(autouse=True)
def _isolated_sandbox(tmp_path, monkeypatch):
    """Keep tests offline and isolated under both standard pytest and --noconftest."""
    home, catalog = tmp_path / "home", tmp_path / "catalog"
    home.mkdir()
    (catalog / "scopes").mkdir(parents=True)
    (catalog / "projects.yaml").write_text("version: 1\nprojects: []\n", encoding="utf-8")
    db_path, prod_db, real_connect = tmp_path / "usage.db", db._DEFAULT_DB_PATH.resolve(), sqlite3.connect

    def guarded(database, *args, **kwargs):
        if str(database) != ":memory:" and Path(str(database)).resolve() == prod_db:
            raise AssertionError(f"test attempted to open production DB: {prod_db}")
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", guarded)
    monkeypatch.setattr(db, "DB_PATH", db_path)
    for key, value in (
        ("HOME", home), ("ORCHESTRA_DB_PATH", db_path), ("ORCHESTRA_PROJECT_CATALOG", catalog / "projects.yaml"),
        ("ORCHESTRA_PROJECT_CATALOG_ROOT", catalog / "scopes"),
        ("ORCHESTRA_CLAUDE_PROFILES_FILE", tmp_path / "claude_profiles.json"),
        ("GEMINI_WEB_AUTH_FILE", tmp_path / "absent.json"),
    ):
        monkeypatch.setenv(key, str(value))
    monkeypatch.setattr(hub_pool, "_fetch_relay_limits", AsyncMock(side_effect=AssertionError("unexpected relay")))
    monkeypatch.setattr(hub_pool, "_cache", {"ts": 0.0, "ttl": 300, "payload": None})
    for source in ("claude_profile", "codex_account", "antigravity_account"):
        monkeypatch.setattr(system, f"_fetch_{source}_usage", AsyncMock(side_effect=AssertionError(source)))


def _seed_profiles(registry_fn):
    accounts = registry_fn(
        alpha=("claude", {"badge": "Alpha", "display_name": HIDDEN}),
        beta=("codex", {"badge": "Beta", "display_name": HIDDEN}),
        gamma=("antigravity", {"badge": "Gamma", "display_name": HIDDEN}),
    )
    system._profile_cache(accounts["alpha"]).update(
        data={"five_hour": _win(97, 300, NOW_TS - 60), "seven_day": _win(83, 10080, NOW_TS - 10)},
        ts=NOW_TS - 30, error=None, failed_at=0.0,
    )
    system._profile_cache(accounts["beta"]).update(
        data={"five_hour": _win(93, 300, None), "seven_day": _win(22, 10080, NOW_TS + 5000 * 60)},
        ts=NOW_TS - 301 * 60, error=HIDDEN, failed_at=NOW_TS - 5,
    )
    system._profile_cache(accounts["gamma"]).update(
        data={
            "five_hour": _win(91, 300, NOW_TS), "seven_day": _win(14, 10080, NOW_TS + 4000 * 60),
            "third_party_five_hour": _win(88, 300, NOW_TS - 5), "third_party_seven_day": _win(41, 10080, NOW_TS + 3000 * 60),
        },
        ts=NOW_TS - 20, error=None, failed_at=0.0,
    )
    return accounts


@pytest.mark.asyncio
async def test_card_projection_expired_and_mixed_in_text_html_and_card_scope(registry, tmp_path, monkeypatch):
    accounts = _seed_profiles(registry)
    monkeypatch.setattr(system.time, "time", lambda: NOW_TS)
    before = {pid: copy.deepcopy(system._profile_cache(acc)["data"]) for pid, acc in accounts.items()}

    usage = await system._get_usage_data(projection="card")
    assert len(usage["_card_profile_refs"]) == 3
    assert all(system._profile_cache(acc)["data"] == before[pid] for pid, acc in accounts.items())

    by_id = {p["profile_id"]: p["data"] for p in usage["quota_profiles"]}
    assert by_id["alpha"]["five_hour"] == {"expired": True, "window_minutes": 300, "resets_at": iso(NOW_TS - 60)}
    assert by_id["alpha"]["seven_day"] == {"expired": True, "window_minutes": 10080, "resets_at": iso(NOW_TS - 10)} and by_id["alpha"]["resets_at"] is None
    assert by_id["beta"]["five_hour"] == {"expired": True, "window_minutes": 300, "resets_at": None}
    assert by_id["beta"]["seven_day"]["utilization"] == 22 and by_id["beta"]["resets_at"] == iso(NOW_TS + 5000 * 60)
    for wid in ("five_hour", "third_party_five_hour"):
        assert by_id["gamma"][wid]["expired"] is True and "utilization" not in by_id["gamma"][wid]

    assert [(g.label, g.status, [(r.label, r.value, r.percent) for r in g.rows]) for g in card.extra_limits(usage, NOW)] == [
        ("#1 Claude Alpha", "", [("5h", "истекло", None), ("7d", "истекло", None)]),
        ("#2 Codex Beta", "устарело", [("5h", "истекло", None), ("7d", "22%", 22)]),
        ("#3 Antigravity Gamma", "", [
            ("Gemini 5h", "истекло", None), ("Gemini 7d", "14%", 14), ("3P 5h", "истекло", None), ("3P 7d", "41%", 41),
        ]),
    ]

    scopes, html_out, png_stub = [], [], tmp_path / "limits.png"
    png_stub.write_bytes(b"")

    async def spy_render(card_usage):
        assert "_card_profile_refs" not in card_usage
        scopes.append(card.limits_card_cache_scope.get())
        html_out.append(card.build_html(card.collect(card_usage, now=NOW)))
        return str(png_stub)

    monkeypatch.setattr(card, "render_limits_card", spy_render)
    await system.get_usage_card()
    assert len(scopes) == 1 and scopes[0][:2] == ("http-usage-card", "owner") and len(scopes[0]) == 5 and card.limits_card_cache_scope.get() is None

    for out in (tg._format_limits_message_for_chat(usage, now=NOW, limit=None), tg._format_limits_message_for_chat(usage, now=NOW, limit=1024), tg._live_limits_caption(usage, now=NOW)[0], html_out[0]):
        assert "истекло" in out and "22%" in out and "14%" in out and "41%" in out
        assert all(bad not in out for bad in ("97%", "83%", "93%", "91%", "88%", HIDDEN))


@pytest.mark.asyncio
async def test_non_card_projections_and_quota_gate_preserve_existing_semantics(registry, monkeypatch):
    _seed_profiles(registry)
    monkeypatch.setattr(system.time, "time", lambda: NOW_TS)

    obs_before = system._quota_observation_from_cache()
    gate_before = quota_gate.evaluate_worker_admission("codex", obs_before["providers"], obs_before["observed_at_by_provider"], now=NOW_TS)
    await system._get_usage_data(projection="card")
    obs_after = system._quota_observation_from_cache()
    assert obs_after == obs_before
    assert quota_gate.evaluate_worker_admission("codex", obs_after["providers"], obs_after["observed_at_by_provider"], now=NOW_TS) == gate_before

    for non_card in (await system._get_usage_data(projection="full"), await system._get_usage_data(projection="header"), await system.get_usage()):
        assert "_card_profile_refs" not in non_card
        by_id = {p["profile_id"]: p["data"] for p in non_card["quota_profiles"]}
        assert by_id["alpha"] is None and "five_hour" not in by_id["beta"] and by_id["beta"]["seven_day"]["utilization"] == 22
        assert "five_hour" not in by_id["gamma"] and "third_party_five_hour" not in by_id["gamma"]
        assert by_id["gamma"]["seven_day"]["utilization"] == 14 and by_id["gamma"]["third_party_seven_day"]["utilization"] == 41

    snap = await system.current_provider_usage()
    assert {w["id"]: w["utilization"] for w in snap["isolated_claude"]["windows"]}["five_hour"] == 97
    assert {w["id"]: w["utilization"] for w in snap["isolated_codex"]["windows"]}["seven_day"] == 22


@pytest.mark.asyncio
async def test_cold_cache_restart_expired_only_fallback_and_older_active_preference(registry, monkeypatch):
    accounts = registry(**{"expired-only": ("claude", {"badge": "Restarted"}), "older-active": ("codex", {"badge": "PreferActive"})})
    monkeypatch.setattr(system.time, "time", lambda: NOW_TS)
    save(NOW_TS - 400, {"isolated_claude": {"profile_id": "expired-only", "windows": [{"id": "five_hour", **_win(42, 180, NOW_TS - 300)}]}})
    save(NOW_TS - 80, {"isolated_claude": {"profile_id": "expired-only", "windows": [{"id": "five_hour", **_win(95, 300, NOW_TS - 5)}]}})
    save(NOW_TS - 30, {"isolated_claude": {"profile_id": "expired-only", "status": "unavailable", "windows": [], "error": HIDDEN}})
    save(NOW_TS - 300, {"isolated_codex": {"profile_id": "older-active", "windows": [
        {"id": "five_hour", **_win(77, 300, NOW_TS - 120)}, {"id": "seven_day", **_win(31, 10080, NOW_TS + 3600)},
    ]}})
    save(NOW_TS - 60, {"isolated_codex": {"profile_id": "older-active", "windows": [{"id": "five_hour", **_win(92, 300, NOW_TS - 10)}]}})
    for acc in accounts.values():
        system._profile_cache(acc).update(data=None, ts=0.0, error=HIDDEN, failed_at=NOW_TS - 1)

    queries, orig_conn = [], db._conn

    def traced(*args, **kwargs):
        conn = orig_conn(*args, **kwargs)
        conn.set_trace_callback(lambda sql: queries.append(sql) if "usage_snapshots" in sql.lower() else None)
        return conn

    monkeypatch.setattr(db, "_conn", traced)
    card_data = await system._get_usage_data(projection="card")
    full_data, header_data = await system._get_usage_data(projection="full"), await system._get_usage_data(projection="header")
    assert len(queries) == 1
    assert not {"isolated_claude", "isolated_codex"} & set(system._quota_observation_from_cache()["providers"])

    for non_card in (full_data, header_data):
        by_id = {p["profile_id"]: p["data"] for p in non_card["quota_profiles"]}
        assert by_id["expired-only"] is None and "five_hour" not in by_id["older-active"]
        assert by_id["older-active"]["fetched_at"] == pytest.approx(NOW_TS - 300, abs=1e-5) and by_id["older-active"]["seven_day"]["utilization"] == 31

    card_by_id = {p["profile_id"]: p["data"] for p in card_data["quota_profiles"]}
    assert card_by_id["expired-only"]["fetched_at"] == pytest.approx(NOW_TS - 80, abs=1e-5)
    assert card_by_id["expired-only"]["five_hour"] == {"expired": True, "window_minutes": 300, "resets_at": iso(NOW_TS - 5)}
    assert card_by_id["older-active"]["fetched_at"] == pytest.approx(NOW_TS - 300, abs=1e-5)
    assert card_by_id["older-active"]["five_hour"]["expired"] is True and "utilization" not in card_by_id["older-active"]["five_hour"]
    assert [(g.status, [(r.label, r.value) for r in g.rows]) for g in card.extra_limits(card_data, NOW)] == [
        ("устарело", [("5h", "истекло")]), ("устарело", [("5h", "истекло"), ("7d", "31%")]),
    ]
    for rendered in (tg._format_limits_message_for_chat(card_data, now=NOW, limit=None), card.build_html(card.collect(card_data, now=NOW))):
        assert "истекло" in rendered and "31%" in rendered and all(bad not in rendered for bad in ("95%", "42%", "77%", "92%", HIDDEN))


@pytest.mark.asyncio
async def test_card_projection_clock_skew_privacy_and_marker_guards(registry, monkeypatch):
    accounts = registry(ok=("codex", {"badge": "Ok"}), skew=("claude", {"badge": "Skew"}), off=("codex", {"disabled": True}), hidden=("codex", {"allow_dashboard": False}), latched="codex")
    provider_accounts.set_provider_account_disabled("latched", True)
    monkeypatch.setattr(system.time, "time", lambda: NOW_TS)
    for pid in ("off", "hidden", "latched"):
        system._profile_cache(accounts[pid]).update(data={"five_hour": _win(77, 300, NOW_TS - 10)}, ts=NOW_TS - 5, error=None, failed_at=0.0)
    system._profile_cache(accounts["skew"]).update(data={"five_hour": _win(55, 300, NOW_TS - 10)}, ts=NOW_TS + 60, error=None, failed_at=0.0)
    system._profile_cache(accounts["ok"]).update(data={"five_hour": _win(60, 300, NOW_TS + 5)}, ts=NOW_TS - 5, error=None, failed_at=0.0)
    card_data = await system._get_usage_data(projection="card")
    by_id = {p["profile_id"]: p["data"] for p in card_data["quota_profiles"]}
    assert set(by_id) == {"ok", "skew"} and by_id["skew"] is None
    assert card.extra_limits(card_data, NOW + timedelta(seconds=10))[0].rows == [card.LimitRow("5h", "истекло")]
    assert "60%" not in tg._format_limits_message_for_chat(card_data, now=NOW + timedelta(seconds=10), limit=None)

    guarded = card.extra_limits({"quota_profiles": [{"provider": "claude", "label": "Claude Guard", "data": {
        "five_hour": {"expired": True, "utilization": 99, "window_minutes": 120},
        "seven_day": {"expired": 1, "window_minutes": 10080}, "third_party_five_hour": {"expired": True, "window_minutes": 300},
        "fetched_at": NOW_TS,
    }}]}, NOW)[0]
    assert [(r.label, r.value, r.percent) for r in guarded.rows] == [("2h", "истекло", None)]
