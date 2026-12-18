"""Offline account, snapshot and chart contracts for owner dashboard quotas."""

import asyncio
import json
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from app import claude_profiles, db, provider_accounts
from app.routes import system


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


@pytest.fixture
def registry(tmp_path, monkeypatch):
    cfg = tmp_path / "accounts.json"
    disabled = tmp_path / "disabled.json"
    disabled.write_text(json.dumps({"disabled_providers": [
        "claude", "codex", "antigravity", "grok", "harness",
    ]}))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(cfg))
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(disabled))
    monkeypatch.setenv("OWNER_MODE", "1")
    for family in ("claude", "codex", "antigravity"):
        monkeypatch.setattr(system, f"_isolated_{family}_usage_cache", {})
    monkeypatch.setattr(system, "_sync_external_mux_antigravity_quota", AsyncMock())
    monkeypatch.setattr(system, "_refresh_antigravity_usage", AsyncMock())
    monkeypatch.setattr(system, "_maybe_refresh_openrouter_reconciliation", AsyncMock())
    monkeypatch.setattr(system, "_read_claude_profile_oauth_credentials", lambda _: ("sample", None))
    monkeypatch.setattr(system, "_read_codex_account_oauth_credentials", lambda _: ("sample", None))
    db.init_db()

    def configure(**entries):
        accounts = {}
        for pid, settings in entries.items():
            family, overrides = settings if isinstance(settings, tuple) else (settings, {})
            accounts[pid] = {"provider": family, "display_name": "Same", "badge": "Equal",
                             "auth_home": str(tmp_path / pid), **overrides}
        cfg.write_text(json.dumps({"accounts": accounts}))
        claude_profiles.reset_claude_profiles_cache_for_tests()
        loaded = provider_accounts.load_provider_accounts()
        assert not loaded.errors
        return loaded.accounts

    yield configure
    claude_profiles.reset_claude_profiles_cache_for_tests()


def save(at, providers):
    db.usage_save_snapshot(None, None, "", "", 0, 0, providers, observed_at=at)


def points(history):
    return [(key, obs) for row in history["profile_rows"] for key, obs in row["providers"].items()]


@pytest.mark.asyncio
async def test_multiple_per_family_and_reorder_preserve_identity_and_observed_times(registry, monkeypatch):
    entries = dict(red="claude", blue="claude", amber="codex", green="codex",
                   yellow="antigravity", violet="antigravity")
    registry(**entries)
    reset = iso(time.time() + 7200)
    calls = []

    async def fetch(identity, *_):
        pid = identity if isinstance(identity, str) else identity.account_id
        calls.append(pid)
        await asyncio.sleep(0)
        data = {"seven_day": {"utilization": list(entries).index(pid), "resets_at": reset}}
        if pid == "violet":
            data["third_party_five_hour"] = {"utilization": 11.5, "window_minutes": 300}
        return data

    for source in ("claude_profile", "codex_account", "antigravity_account"):
        monkeypatch.setattr(system, f"_fetch_{source}_usage", fetch)
    a, b = await asyncio.gather(system.get_usage(), system.get_usage())
    assert calls == list(entries)
    assert a["quota_profiles"] == b["quota_profiles"]
    profiles = {p["profile_id"]: p for p in a["quota_profiles"]}
    assert list(profiles) == calls
    assert len({p["history_provider"] for p in profiles.values()}) == 6
    for pid, p in profiles.items():
        assert p["provider"] == entries[pid]
        assert p["data"]["seven_day"]["utilization"] == calls.index(pid)
        assert not p["data"]["stale"] and not p["error"]
        assert "five_hour" not in p["data"]
    assert profiles["violet"]["data"]["third_party_five_hour"]["utilization"] == 11.5
    for pid in ("red", "amber", "yellow"):
        assert a[f"isolated_{entries[pid]}"]["profile_id"] == pid
    await system._collect_usage_snapshot(respect_idle=True)
    await system._collect_usage_snapshot(respect_idle=True)
    assert calls == list(entries)
    with db._conn() as conn:
        rows = conn.execute("SELECT * FROM usage_snapshots").fetchall()
    assert len(rows) == 1 and rows[0]["five_hour_pct"] is rows[0]["seven_day_pct"] is None
    raw = json.loads(rows[0]["provider_usage"])
    assert set(raw) == {p["history_provider"] for p in profiles.values()}
    assert "auth_home" not in rows[0]["provider_usage"]
    for pid, p in profiles.items():
        record = raw[p["history_provider"]]
        assert record["observed_at"] == p["data"]["fetched_at"]
        assert record["profile_id"] == pid

    registry(**dict(reversed(entries.items())))
    current = await system.get_usage()
    history = await system.usage_history()
    assert len(points(history)) == len(entries)
    assert "profile_ref" not in json.dumps(history)
    for p in current["quota_profiles"]:
        key, pid = p["history_provider"], p["profile_id"]
        obs = history["rows"][0]["providers"][key]
        assert obs["profile_id"] == pid
        assert obs["windows"][0]["utilization"] == calls.index(pid)
        assert obs["windows"][0]["resets_at"] == reset
        assert (key, obs) in points(history)
    assert current["isolated_claude"]["profile_id"] == "blue"
    await system._get_usage_data(required_provider="isolated_codex", force_refresh=True)
    assert calls == [*entries, "green"]


@pytest.mark.asyncio
async def test_cold_cache_recovers_only_valid_current_windows_and_keeps_failures(registry, monkeypatch):
    registry(**{"sample-a": "claude", "sample-b": "claude"})
    now = time.time()
    reset = iso(now + 3600)
    good = {"id": "seven_day", "utilization": 19.25, "resets_at": reset}
    old = {"id": "five_hour", "utilization": 9, "resets_at": iso(now - 1)}
    save(now - 250, {"anthropic": {"windows": [good]}})
    save(now - 240, {"sample_a": {"windows": [good, old]}})
    save(now - 210, {"isolated_claude": {"profile_id": "sample-a", "status": "unavailable",
                                         "windows": [], "error": "old error"}})
    save(now - 180, {"codex": {"windows": [good]}})
    save(now - 120, {"isolated_claude": {"label": "Claude Equal", "windows": [good]}})
    save(now - 110, {"isolated_codex": {"profile_id": "sample-b", "windows": [good]}})
    save(now - 90, {"isolated_claude": {"profile_id": "unknown", "windows": [good]}})
    save(now - 80, {"isolated_claude": {"profile_id": "sample-b", "windows": [old]}})
    failed = AsyncMock(side_effect=PermissionError())
    monkeypatch.setattr(system, "_fetch_claude_profile_usage", failed)

    data = await system.get_usage()
    first, second = data["quota_profiles"]
    assert data["isolated_claude"] is None
    assert "isolated_claude" not in system._quota_observation_from_cache()["providers"]
    assert first["data"]["stale"] and first["error"] and first["data"]["stale_reason"]
    assert first["data"]["fetched_at"] == pytest.approx(now - 240, abs=1e-5)
    assert first["data"]["seven_day"]["utilization"] == 19.25
    assert first["data"]["seven_day"]["resets_at"] == reset
    assert "five_hour" not in first["data"]
    assert second["data"] is None and second["error"]
    await system.get_usage()
    assert failed.await_count == 2
    await system._collect_usage_snapshot(respect_idle=True)
    history = await system.usage_history(hours=252)
    observed = points(history)
    assert len(observed) == 5
    assert observed[0][1]["windows"][1]["utilization"] == 19.25
    assert observed[0][1]["profile_id"] == "sample-a"
    assert observed[1][1]["status"] == "unavailable"
    assert all(obs["status"] == "unavailable" and not obs["windows"] for _, obs in observed[-2:])
    assert [row["ts"] for row in history["profile_rows"][:3]] == [
        iso(now - delta) for delta in (240, 210, 80)
    ]
    assert failed.await_count == 2
    with pytest.raises(RuntimeError, match="unavailable"):
        await system.current_provider_usage(provider="isolated_claude", force_refresh=True)

    monkeypatch.setattr(system, "_fetch_claude_profile_usage", AsyncMock(return_value={
        "five_hour": {"utilization": 0, "resets_at": reset},
    }))
    result = await system._get_usage_data(force_refresh=True)
    for p in result["quota_profiles"]:
        assert p["data"]["five_hour"]["utilization"] == 0
        assert not p["data"]["stale"] and p["error"] is None
        assert "seven_day" not in p["data"]


@pytest.mark.asyncio
async def test_disabled_missing_and_ambiguous_aliases_do_not_cross_accounts(registry, monkeypatch):
    registry(**{"one-a": "claude", "one_a": ("claude", {"disabled": True}),
                "two": ("codex", {"allow_dashboard": False}), "three": "antigravity",
                "four": "codex"})
    provider_accounts.set_provider_account_disabled("three", True)
    monkeypatch.setattr(system, "_read_claude_profile_oauth_credentials", lambda _: (None, None))
    monkeypatch.setattr(system, "_read_codex_account_oauth_credentials", lambda _: (None, None))
    now = time.time()
    record = {"windows": [{"id": "seven_day", "utilization": 95}], "label": "Same"}
    save(now - 60, {"one_a": record, "isolated_codex": dict(record, profile_id="two"),
                    "isolated_antigravity": dict(record, profile_id="three"),
                    "isolated_claude:one-a": dict(record, profile_id="four"),
                    "anthropic": record})
    data = await system.get_usage()
    assert [p["profile_id"] for p in data["quota_profiles"]] == ["one-a", "four"]
    assert all(p["data"] is None and p["error"] for p in data["quota_profiles"])
    history = await system.usage_history()
    assert history["profile_rows"] == []
    assert set(history["rows"][0]["providers"]) == {"anthropic"}
    await system._collect_usage_snapshot(respect_idle=True)
    with db._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM usage_snapshots").fetchone()[0] == 1
    monkeypatch.setenv("OWNER_MODE", "0")
    assert await system.get_usage() is None
    assert not (await system.usage_history()).get("profile_rows")


@pytest.mark.asyncio
async def test_new_login_and_latch_during_probe_cannot_inherit_observations(registry, monkeypatch, tmp_path):
    registry(first="codex", second="codex")
    good = {"seven_day": {"utilization": 55}}

    async def fetch(pid, *_):
        if pid == "second":
            provider_accounts.set_provider_account_disabled("first", True)
        return good

    monkeypatch.setattr(system, "_fetch_codex_account_usage", fetch)
    data = await system.get_usage()
    assert [p["profile_id"] for p in data["quota_profiles"]] == ["second"]
    assert data["isolated_codex"]["profile_id"] == "second"
    await system._collect_usage_snapshot(respect_idle=True)
    assert len(points(await system.usage_history())) == 1

    registry(second=("codex", {"auth_home": str(tmp_path / "replacement")}))
    monkeypatch.setattr(system, "_read_codex_account_oauth_credentials", lambda _: (None, None))
    assert (await system.get_usage())["quota_profiles"][0]["data"] is None
    assert points(await system.usage_history()) == []


@pytest.mark.asyncio
async def test_malformed_readings_are_unavailable_not_zero(registry, monkeypatch):
    registry(first="claude", second="antigravity")
    bad = {"five_hour": {"utilization": False}, "seven_day": {"utilization": float("nan")}}
    monkeypatch.setattr(system, "_fetch_claude_profile_usage", AsyncMock(return_value=bad))
    monkeypatch.setattr(system, "_fetch_antigravity_account_usage", AsyncMock(return_value=bad))
    data = await system.get_usage()
    assert all(p["data"] is None and p["error"] for p in data["quota_profiles"])
    await system._collect_usage_snapshot(respect_idle=True)
    rows = points(await system.usage_history())
    assert len(rows) == 2 and all(obs["status"] == "unavailable" for _, obs in rows)


@pytest.mark.asyncio
async def test_failure_cooldown_does_not_restamp_warm_cache_or_delay_other_accounts(registry, monkeypatch):
    accounts = registry(first="claude", second="claude")
    now = time.time()
    old = now - system._USAGE_CACHE_TTL - 10
    for account in accounts.values():
        system._isolated_cache(account).update(
            data={"seven_day": {"utilization": 12}}, ts=old, persisted_ts=old,
        )

    async def fetch(pid, *_):
        if pid == "first":
            raise TimeoutError()
        return {"seven_day": {"utilization": 21}}

    probe = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(system, "_fetch_claude_profile_usage", probe)
    await system._collect_usage_snapshot(respect_idle=True)
    first, second = (await system.get_usage())["quota_profiles"]
    assert first["data"]["stale"] and first["data"]["fetched_at"] == old
    assert second["data"]["seven_day"]["utilization"] == 21
    await system._collect_usage_snapshot(respect_idle=True)
    assert probe.await_count == 2
    raw = dict(points(await system.usage_history()))
    assert not raw[first["history_provider"]]["windows"]
    assert raw[first["history_provider"]]["status"] == "unavailable"
    assert raw[second["history_provider"]]["observed_at"] == second["data"]["fetched_at"]
    system._isolated_cache(accounts["first"])["failed_at"] = now - system._USAGE_FAILURE_TTL - 1
    await system.get_usage()
    assert probe.await_count == 3 and probe.await_args.args[0] == "first"


@pytest.mark.asyncio
async def test_partial_response_filters_nonfinite_and_non_usage_fields(registry, monkeypatch):
    registry(first="claude")
    sample = {"five_hour": {"utilization": float("nan")},
              "seven_day": {"utilization": 10, "raw": "ignore-this"}, "metadata": "ignore-this"}
    monkeypatch.setattr(system, "_fetch_claude_profile_usage", AsyncMock(return_value=sample))
    usage = await system.get_usage()
    assert "ignore-this" not in json.dumps(usage, allow_nan=False)
    assert "five_hour" not in usage["quota_profiles"][0]["data"]
    assert usage["isolated_claude"]["seven_day"]["utilization"] == 10


def test_coarse_timeline_does_not_collapse_resets_or_sparse_accounts(registry):
    registry(first="codex", second="codex")
    start = int(time.time() // 1800) * 1800 - 20 * 86400
    for offset, pid, usage, reset in (
        (10, "first", 55, 60), (20, "first", 61, 60),
        (30, "second", 31, 1800), (65, "first", 0, 1800),
    ):
        save(start + offset, {"isolated_codex": {"profile_id": pid, "windows": [{
            "id": "five_hour", "utilization": usage, "resets_at": iso(start + reset),
        }]}})
    history = system.usage_history_data(hours=24 * 21)
    assert [(p["profile_id"], p["windows"][0]["utilization"]) for _, p in points(history)] == [
        ("first", 61), ("second", 31), ("first", 0),
    ]
