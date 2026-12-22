"""Offline usage header, billing and limit-card contracts."""

import asyncio
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app import db
from app.routes import system


@pytest.fixture
def usage_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "usage.db")
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(db.DB_PATH))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("GEMINI_WEB_AUTH_FILE", str(tmp_path / "absent.json"))
    monkeypatch.setenv("OWNER_MODE", "1")
    monkeypatch.setenv("SUBSCRIPTION_COST", "sample")
    disabled = tmp_path / "disabled.json"
    disabled.write_text('["antigravity","harness","codex","grok"]')
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(disabled))
    monkeypatch.delenv("ORCHESTRA_DISABLED_PROVIDERS", raising=False)
    monkeypatch.setattr(system, "_usage_cache", {
        "ts": time.time(),
        "data": {"five_hour": {"utilization": 13}, "seven_day": {"utilization": 29}},
    })
    for name in ("_headroom_cache_key", "_headroom_cache_value", "_headroom_cache_ts"):
        monkeypatch.setattr(system, name, None)
    db.init_db()
    reads = []
    original = db._conn

    def connection(*args, **kwargs):
        conn = original(*args, **kwargs)
        conn.set_trace_callback(lambda sql: reads.append((threading.get_ident(), sql.lower())))
        return conn

    monkeypatch.setattr(db, "_conn", connection)
    return reads


def insert_sessions(rows):
    with db._conn() as conn:
        conn.executemany(
            """INSERT INTO sessions
               (id, name, scope, cwd, created_at, model, cost_usd, cost_usd_cached,
                total_input_tokens, total_output_tokens, total_cache_read_tokens, total_cache_create_tokens)
               VALUES (:name, :name, '', '', '2025-01-01', :model, :cost, :cached, 1000, 500, :reads, NULL)""",
            [dict(name=name, model=model, cost=cost, cached=cached, reads=reads)
             for name, model, cost, cached, reads in rows],
        )


@pytest.mark.asyncio
async def test_header_matches_full_and_reads_billing_off_loop(usage_db, monkeypatch):
    insert_sessions([
        ("legacy", "unknown", 1.23456, 0.12345, None),
        ("tier", "claude-haiku-5-5", 2, 0.23456, 300),
        ("reprice", "claude-opus-5[1m]", 0.25, 999, 300),
        ("credit", "unknown", -1, -0.02, None),
        ("zero", "unknown", 0, 0.02, None),
        ("tiny", "unknown", 0.00001, None, None),
    ])
    db.voice_cost_add("sample", "", 2, 0.123456, "sample")
    app = FastAPI()
    app.include_router(system.router)
    usage_db.clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        headers = {"X-Usage-Projection": "header"}
        light = await client.get("/api/usage", headers=headers)
        billing = [(thread, sql) for thread, sql in usage_db
                   if any(table in sql for table in ("from sessions", "from voice_costs", "from usage_snapshots"))]
        assert all(thread != threading.get_ident() for thread, _ in billing)
        assert any("from voice_costs" in sql for _, sql in billing)
        assert sum("from sessions" in sql for _, sql in billing) == 1
        assert not any("name" in sql for _, sql in billing if "from sessions" in sql)
        full = await client.get("/api/usage")
        assert full.status_code == light.status_code == 200
        assert full.headers["vary"] == light.headers["vary"] == "X-Usage-Projection"
        expected = full.json()
        assert "_card_profile_refs" not in expected
        assert expected == await system.get_usage()
        assert (await client.get("/api/usage", headers={"X-Usage-Projection": "other"})).json() == expected
        details = expected["orchestra"].pop("agents")
        assert [row["name"] for row in details] == ["tier", "legacy", "reprice", "tiny"]
        assert details[0]["cost_usd_cached"] == 0.2346
        assert details[1]["cost_usd_cached"] == round(0.12345, 4)
        assert 0 < details[2]["cost_usd_cached"] < 1
        assert details[3]["cost_usd"] == details[3]["cost_usd_cached"] == 0
        assert expected["orchestra"]["total_cost_usd"] == 2.4846
        assert expected["orchestra"]["agents_count"] == 4
        assert expected["voice_cost_usd"] == 0.1235
        assert expected["subscription_cost"] == "sample"
        assert light.json() == expected

        monkeypatch.setenv("OWNER_MODE", "0")
        usage_db.clear()
        assert (await client.get("/api/usage", headers=headers)).json() is None
        assert (await client.get("/api/usage/card")).status_code == 404
        assert usage_db == []


@pytest.mark.parametrize("value", [0.00005, 0.00015, 1.23445, -0.00015])
def test_billing_uses_python_round_on_the_total(usage_db, value):
    insert_sessions([("boundary", "unknown", value, value, None)])
    expected = round(value, 4)
    header = system._get_agents_cost(include_agents=False)
    assert header["total_cost_usd"] == header["total_cost_usd_cached"] == expected
    assert header["agents_count"] == int(value > 0)


def test_empty_null_and_cancellation_keep_unrounded_totals(usage_db):
    assert system._get_agents_cost() == {
        "total_cost_usd": 0, "total_cost_usd_cached": 0, "agents_count": 0, "agents": [],
    }
    insert_sessions([
        ("missing", "unknown", None, 0.25, None),
        ("large", "unknown", 1e16, 1e16, 0),
        ("small", "unknown", 0.00007, 0.00007, 0),
        ("refund", "unknown", -1e16, -1e16, 0),
    ])
    full = system._get_agents_cost()
    assert len(full.pop("agents")) == 2
    assert full == system._get_agents_cost(include_agents=False) == {
        "total_cost_usd": 0.0001, "total_cost_usd_cached": 0.2501, "agents_count": 2,
    }


@pytest.mark.asyncio
async def test_limit_card_and_text_skip_billing(usage_db):
    from app import limits_card, tg_bridge

    data = await system._get_card_usage()
    telegram = await tg_bridge._get_limits_usage()
    assert data["anthropic"] == telegram["anthropic"] == system._usage_cache["data"]
    assert telegram["quota_headroom"] == data["quota_headroom"]
    assert "_card_profile_refs" not in data and "_card_profile_refs" not in telegram
    assert not any("from sessions" in sql or "from voice_costs" in sql for _, sql in usage_db)
    assert limits_card.collect(data)["pools"] == limits_card.collect(telegram)["pools"]
    assert "13%" in tg_bridge._format_limits_message_for_chat(telegram)


@pytest.mark.asyncio
async def test_http_card_scopes_same_content_by_account_and_restores_context(usage_db, tmp_path, monkeypatch):
    from app import limits_card

    scopes = []
    contents = []

    async def skip_provider_refresh(**kwargs):
        pass

    async def render(usage):
        contents.append(usage)
        scopes.append(limits_card.limits_card_cache_scope.get())
        if len(scopes) == 3:
            raise RuntimeError("render failed")
        return str(tmp_path / "card.png")

    monkeypatch.setattr(system, "_refresh_dashboard_profiles", skip_provider_refresh)
    monkeypatch.setattr(limits_card, "render_limits_card", render)
    for index, home in enumerate(("first", "first", "moved-login")):
        path = tmp_path / f"accounts-{index}.json"
        path.write_text(json.dumps({"accounts": {
            "sample": {"provider": "codex", "display_name": "Sample", "auth_home": str(tmp_path / home)},
        }}))
        monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(path))
        if index < 2:
            await system.get_usage_card()
        else:
            with pytest.raises(RuntimeError, match="render failed"):
                await system.get_usage_card()
        assert limits_card.limits_card_cache_scope.get() is None
    assert scopes[0] == scopes[1] != scopes[2]
    assert contents[0] == contents[1] == contents[2]
    assert "_card_profile_refs" not in contents[0]
    assert str(tmp_path) not in repr(scopes)


@pytest.mark.asyncio
async def test_http_card_scope_follows_usage_view_during_account_change(usage_db, tmp_path, monkeypatch):
    from app import limits_card

    accounts = tmp_path / "accounts.json"

    def select(home):
        accounts.write_text(json.dumps({"accounts": {
            "sample": {"provider": "codex", "display_name": "Sample", "auth_home": str(tmp_path / home)},
        }}))
        account = system.UsageProfiles().accounts["sample"]
        return ("http-usage-card", "owner", system.profile_ref(account))

    view_read = asyncio.Event()
    release = asyncio.Event()
    scopes = []
    read_profiles = system._dashboard_profile_usage

    async def pause_first_read(*args):
        result = await read_profiles(*args)
        if not view_read.is_set():
            view_read.set()
            await release.wait()
        return result

    async def skip_provider_refresh(**kwargs):
        pass

    async def render(usage):
        assert usage["quota_profiles"][0]["profile_id"] == "sample"
        scopes.append(limits_card.limits_card_cache_scope.get())
        return str(tmp_path / "card.png")

    monkeypatch.setattr(system, "_dashboard_profile_usage", pause_first_read)
    monkeypatch.setattr(system, "_refresh_dashboard_profiles", skip_provider_refresh)
    monkeypatch.setattr(limits_card, "render_limits_card", render)
    first_scope = select("first-login")
    first = asyncio.create_task(system.get_usage_card())
    try:
        await asyncio.wait_for(view_read.wait(), 2)
        later_scope = select("later-login")
        await system.get_usage_card()
    finally:
        release.set()
        await first
    assert scopes == [later_scope, first_scope]
    assert limits_card.limits_card_cache_scope.get() is None


@pytest.mark.asyncio
async def test_http_card_renders_uncached_when_account_view_is_invalid(usage_db, tmp_path, monkeypatch):
    from app import limits_card

    (tmp_path / "accounts.json").write_text('{"accounts":')
    scopes = []

    async def render(usage):
        assert usage["quota_profiles"] == []
        scopes.append(limits_card.limits_card_cache_scope.get())
        return str(tmp_path / "card.png")

    monkeypatch.setattr(limits_card, "render_limits_card", render)
    inherited = limits_card.limits_card_cache_scope.set(("unrelated",))
    try:
        assert (await system.get_usage_card()).filename == "limits.png"
        assert limits_card.limits_card_cache_scope.get() == ("unrelated",)
    finally:
        limits_card.limits_card_cache_scope.reset(inherited)
    assert scopes == [None]


def test_usage_refresh_order_maps_stale_replies_and_agent_switch():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the offline JavaScript contract")
    source = (Path(__file__).parents[1] / "app/static/js/usage.js").read_text()
    harness = r"""
const assert = require('node:assert/strict');
const tick = () => new Promise(resolve => setImmediate(resolve));
const requests = [], snapshots = [], stale = [], errors = [], paints = [];
let now = 1000000, selectedAgent = 'first', _quotaMapFetchPromise = null;
Date.now = () => now;
const old = {data:{value:1}, ts:now-120000};
const snapshotLoad = () => old;
const snapshotSave = (_, data) => snapshots.push([data.value, now]);
const Connection = {ownsErrors:()=>false, clear(){}, stale:(_, ts)=>stale.push(ts)};
const T = String;
console.error = msg => errors.push(msg);
renderUsageBar = () => paints.push([_usageData?.value, _quotaMapData?.id, _usageFreshnessHtml()]);
function api(url, opts) {
    return new Promise((resolve,reject) => requests.push({url,opts,resolve,reject}));
}
function _fetchQuotaMapShared() {return api('/api/usage/quota-map')}
(async()=>{
    const first = fetchUsage();
    const joined = fetchUsage();
    await tick();
    assert.equal(requests.length,1);
    const usage = requests.shift();
    assert.equal(usage.url,'/api/usage');
    assert.equal(usage.opts.timeoutMs,30000);
    assert.equal(usage.opts.headers['X-Usage-Projection'],'header');
    usage.reject(new Error('offline'));
    await tick();
    assert.deepEqual(stale,[old.ts]);
    assert.equal(_usageLastSuccessAt,old.ts);
    assert.equal(paints.at(-1)[0],1);
    requests.shift().resolve({id:1});
    await Promise.all([first,joined]);
    assert.equal(_usageFetchPromise,null);

    let release;
    _quotaMapFetchPromise = new Promise(resolve=>{release=resolve});
    const second = fetchUsage({manual:true});
    await tick();
    requests.shift().resolve({value:2});
    await tick();
    assert.deepEqual(paints.at(-1).slice(0,2),[2,1]);
    assert(!paints.at(-1)[2].includes('updating'));
    assert.equal(requests.length,0);
    assert.deepEqual(snapshots,[[2,now]]);
    assert.equal(_usageError,false);
    selectedAgent = 'second';
    release({id:'stale'});
    _quotaMapFetchPromise=null;
    await tick();
    now += 5000;
    const map = requests.shift();
    assert.equal(map.url,'/api/usage/quota-map');
    map.resolve({id:2});
    await second;
    assert.deepEqual(paints.at(-1).slice(0,2),[2,2]);
    assert.equal(_usageLastSuccessAt,now-5000);
    assert.equal(selectedAgent,'second');

    const third = fetchUsage();
    await tick();
    requests.shift().resolve({value:3});
    await tick();
    requests.shift().reject(new Error('map offline'));
    await third;
    assert.deepEqual(paints.at(-1).slice(0,2),[3,2]);
    assert.equal(_usageConsecutiveFails,0);
    assert.equal(errors.length,2);

    const fourth = fetchUsage();
    await tick();
    requests.shift().resolve({value:4});
    await tick();
    _usageData = {value:5};
    _quotaMapData = {id:5};
    requests.shift().resolve({id:4});
    await fourth;
    assert.equal(_quotaMapData.id,5);
    assert.equal(_usageData.value,5);
    assert.equal(_usageFetchPromise,null);

    const override = fetchUsage();
    await tick();
    requests.shift().resolve({value:6});
    await tick();
    _invalidateQuotaMap();
    requests.shift().resolve({id:'invalidated'});
    await tick();
    assert.equal(_quotaMapData.id,5);
    requests.shift().resolve({id:6});
    await override;
    assert.deepEqual(paints.at(-1).slice(0,2),[6,6]);
})().catch(err=>{process.stderr.write(String(err.stack));process.exitCode=1});
"""
    subprocess.run([node, "-"], text=True, input=source + "\n" + harness, check=True, timeout=10)
