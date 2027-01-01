"""Regression tests for SkillCache PR 3 sunset: default removal, MCP gating, and origin counters."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app import db, gemini_schema, mcp_stdio as m, pipeline, prompting
from app.mcp_proof import issue_mcp_proof
from app.routes import skillcache as skillcache_route
from app.session import AgentStatus
from app.skillcache.pilots import MANIFESTS, catalog
from app.skillcache.qualifier import qualify
from app.skillcache.registry import Registry, SkillSource


REPO = Path(__file__).resolve().parents[1]
CLI = REPO / "scripts" / "orch-capsule-run"


def _root_mcp(monkeypatch):
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "WORKER_NAME", m.ORCHESTRA_ORCHESTRATOR)
    monkeypatch.setattr(m, "SCOPE", m.ORCHESTRA_SCOPE)
    monkeypatch.setattr(m, "PARENT_NAME", "")
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")


@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator", "worker", "full-cycle"])
def test_default_prompts_have_no_skillcache_advertising(role, monkeypatch):
    monkeypatch.delenv("ORCHESTRA_OVERLAY_DIR", raising=False)
    monkeypatch.delenv("ORCHESTRA_SKILLCACHE_CONFIG", raising=False)
    assembled = pipeline.build_system_prompt("default", role)
    lowered = assembled.lower()
    assert "<skillcache>" not in lowered, role
    assert "orch-capsule-run" not in lowered, role
    assert "capsule_run" not in lowered, role


def test_skillcache_docs_and_default_wiring_removed():
    assert not (REPO / ".orchestra" / "kb" / "skillcache.md").exists()
    assert not (REPO / ".orchestra" / "pipelines" / "default" / "prompts" / "skills" / "skillcache.md").exists()
    kb_readme = (REPO / ".orchestra" / "kb" / "README.md").read_text(encoding="utf-8")
    assert "skillcache" not in kb_readme.lower()
    pipeline_yaml = (REPO / ".orchestra" / "pipelines" / "default" / "pipeline.yaml").read_text(encoding="utf-8")
    assert "skillcache" not in pipeline_yaml.lower()
    agents_md = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    assert "orch-capsule-run" not in agents_md
    assert "capsule_run" not in agents_md
    assert "skillcache" not in agents_md.lower()
    assert (REPO / "CLAUDE.md").is_symlink()
    assert len(agents_md.encode("utf-8")) < 16384


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_cfg", [None, "", "   "])
async def test_capsule_run_hidden_from_mcp_catalog_when_config_unset_or_blank(monkeypatch, tmp_path, raw_cfg):
    _root_mcp(monkeypatch)
    if raw_cfg is None:
        monkeypatch.delenv("ORCHESTRA_SKILLCACHE_CONFIG", raising=False)
    else:
        monkeypatch.setenv("ORCHESTRA_SKILLCACHE_CONFIG", raw_cfg)

    compact_tools = await m.mcp.list_tools()
    wire = [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in compact_tools]
    gemini_schema.validate_tools(wire)
    size = len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert size < 15_432, f"expected compact root < 15432 B, got {size}"
    call_desc = next(t.description for t in compact_tools if t.name == "orchestra_tool_call")
    assert "capsule_run" not in call_desc

    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "0")
    full_names = {t.name for t in await m.mcp.list_tools()}
    assert "capsule_run" not in full_names

    monkeypatch.chdir(tmp_path)
    assert await gemini_schema._check_catalogs()


@pytest.mark.asyncio
async def test_capsule_run_exposed_in_mcp_catalog_when_config_set(monkeypatch, tmp_path):
    _root_mcp(monkeypatch)
    cfg = tmp_path / "skillcache.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("ORCHESTRA_SKILLCACHE_CONFIG", str(cfg))

    compact_tools = await m.mcp.list_tools()
    wire = [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in compact_tools]
    gemini_schema.validate_tools(wire)
    call_desc = next(t.description for t in compact_tools if t.name == "orchestra_tool_call")
    assert "capsule_run" in call_desc

    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "0")
    full_names = {t.name for t in await m.mcp.list_tools()}
    assert "capsule_run" in full_names

    monkeypatch.chdir(tmp_path)
    assert await gemini_schema._check_catalogs()


def test_usage_summary_window_and_corruption_tolerance(tmp_path):
    from app.skillcache import usage

    log_path = tmp_path / "skillcache-usage.jsonl"
    now = 1_800_000_000.0
    old_ts = now - 15 * 86400
    fresh_ts = now - 2 * 86400

    assert usage.record_invocation("cli", "list", origin="cli", ts=old_ts, path=log_path) is True
    assert usage.record_invocation("mcp", "run", origin="mcp", skill="edo-1c-status", status="complete", ts=fresh_ts, path=log_path) is True
    assert usage.record_invocation("http", "run", origin="kesha", status="revoked", ts=fresh_ts + 10, path=log_path) is True
    assert usage.record_invocation("hints", "emit", origin="hints", ts=fresh_ts + 20, path=log_path) is True
    assert usage.record_invocation("unknown_surface", "run", path=log_path) is False

    # Inject corrupt line to prove summary stays resilient
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write("{not-json\n")

    summary = usage.summarize_invocations(window_days=14, now=now, path=log_path)
    assert summary["total"] == 3
    assert summary["by_surface"] == {"cli": 0, "hints": 1, "http": 1, "mcp": 1}
    assert summary["by_origin"] == {"hints": 1, "kesha": 1, "mcp": 1}
    assert summary["invalid_lines"] == 1
    assert summary["last_ts"] == fresh_ts + 20

    # Unwritable path must never raise
    ro_dir = tmp_path / "readonly"
    ro_dir.mkdir()
    ro_dir.chmod(0o555)
    try:
        assert usage.record_invocation("cli", "list", path=ro_dir / "nested" / "usage.jsonl") is False
    finally:
        ro_dir.chmod(0o755)


@pytest.mark.asyncio
async def test_origin_counters_across_mcp_http_cli_and_hints(monkeypatch, tmp_path):
    from app.skillcache import usage

    log_path = tmp_path / "usage.jsonl"
    monkeypatch.setenv("ORCHESTRA_SKILLCACHE_USAGE_LOG", str(log_path))
    monkeypatch.setenv("INTERNAL_TOKEN", "fixture")

    # 1. MCP surface
    monkeypatch.setattr(m, "_api", AsyncMock(return_value={"status": "unavailable"}))
    mcp_res = await m.capsule_run({"action": "run", "skill": "edo-1c-status"})
    assert mcp_res == {"status": "unavailable"}

    # 2. HTTP surface (scoped monkeypatch so real service is intact for hints below)
    with monkeypatch.context() as mp:
        sid = "sess-counter"
        session = SimpleNamespace(
            status=AgentStatus.RUNNING,
            role="worker",
            scope="fixture",
            disabled_tools=[],
            _skillcache_invocation_id="inv-counter",
            _skillcache_exclusion=None,
        )
        mp.setitem(skillcache_route.manager.sessions, sid, session)
        mp.setattr(skillcache_route.service, "settings", lambda: {})
        mp.setattr(skillcache_route.service, "access", lambda _, **access: access)
        mp.setattr(skillcache_route.service, "execute", lambda request, authorize: {"status": "complete"})
        api_app = FastAPI()
        api_app.include_router(skillcache_route.router)
        headers = {"X-Orchestra-Session-Id": sid, "X-Orchestra-Mcp-Proof": issue_mcp_proof(sid)}
        with TestClient(api_app) as client:
            assert client.post(skillcache_route.ENDPOINT, json={"action": "run", "skill": "edo-1c-status"}, headers=headers).json() == {"status": "complete"}
            assert client.post(skillcache_route.ENDPOINT, json={"action": "run"}, headers={"X-Orchestra-Session-Id": sid}).status_code == 403

    # 3. CLI surface
    db_path = tmp_path / "orch.sqlite"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    skill_md = tmp_path / "SKILL.md"
    skill_md.write_text("fixture", encoding="utf-8")
    priv = tmp_path / "priv"
    priv.mkdir(mode=0o700)
    cfg = {
        "private_dir": str(priv),
        "scopes": {"vps": {name: {"skill_path": str(skill_md), "scripts": []} for name in MANIFESTS}},
        "grants": {
            "cli:operator": {
                "scope": "vps",
                "skills": ["edo-1c-status"],
                "bindings": {},
                "sources": {"edo_db_dir": str(tmp_path)},
            }
        },
    }
    cfg_path = tmp_path / "skillcache.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    cfg_path.chmod(0o600)
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(db_path))
    monkeypatch.setenv("ORCHESTRA_SKILLCACHE_CONFIG", str(cfg_path))
    abi = catalog({("vps", name): SkillSource(skill_md, ()) for name in MANIFESTS})
    reg = Registry(lambda: db._conn(db_path), abi)
    qualify(reg, "vps", MANIFESTS["edo-1c-status"])

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "ORCHESTRA_DB_PATH": str(db_path),
        "ORCHESTRA_SKILLCACHE_CONFIG": str(cfg_path),
        "ORCHESTRA_SKILLCACHE_USAGE_LOG": str(log_path),
    }
    proc = subprocess.run(
        [sys.executable, str(CLI), "list", "--scope", "vps"],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert json.loads(proc.stdout)["active_count"] == 1

    # 4. Hints surface
    cfg["grants"]["orchestra:sess-hints"] = cfg["grants"]["cli:operator"]
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    hint_text = prompting.skillcache_hints("vps", "sess-hints", "worker", "codex", [])
    assert "## SkillCache" in hint_text

    summary = usage.summarize_invocations(window_days=14, path=log_path)
    assert summary["by_surface"]["mcp"] == 1
    assert summary["by_surface"]["http"] == 2
    assert summary["by_surface"]["cli"] == 1
    assert summary["by_surface"]["hints"] == 1
    assert summary["total"] == 5
    # Verify raw lines contain zero sensitive fields
    raw = log_path.read_text(encoding="utf-8")
    assert "sess-counter" not in raw
    assert "sess-hints" not in raw
    assert str(tmp_path) not in raw
