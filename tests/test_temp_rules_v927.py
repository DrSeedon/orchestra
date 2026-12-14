"""V-927/V-934 — временные правила: файл в git, промпт, срок, права, разовое уведомление, живая сессия."""

import asyncio
import subprocess
import sys
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import temp_rules
from tests.test_hot_apply import _run_one_turn, _worker
from tests.test_session import _MockBackend

ORCH_SCOPE = ROOT = B_SCOPE = ""  # real tmp git repos, set by the `env` fixture


def iso(delta_hours: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=delta_hours)).isoformat()


def session_row(name, *, scope=None, role="orchestrator", orch=True):
    scope = scope or ORCH_SCOPE
    return {
        "id": f"id-{name}", "name": name, "scope": scope, "cwd": scope, "model": "test",
        "system_prompt": "", "status": "idle", "session_id": None, "cost_usd": 0.0,
        "worktree_path": "", "branch": "", "base_branch": "main", "needs_switch": 0,
        "is_orchestrator": orch, "color": "", "role": role, "parent_id": "", "parent_name": "",
        "created_at": datetime.now(timezone.utc).isoformat(), "finished_at": None,
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    from app import db

    isolated = tmp_path / "rules.sqlite"
    real_connect = sqlite3.connect
    production = db._DEFAULT_DB_PATH.resolve()

    def guarded(database, *a, **k):
        if Path(str(database)).resolve() == production:
            raise AssertionError("temp rules test touched the production DB")
        return real_connect(database, *a, **k)

    monkeypatch.setattr(db, "DB_PATH", isolated)
    monkeypatch.setattr(sqlite3, "connect", guarded)
    this = sys.modules[__name__]
    for name in ("ORCH_SCOPE", "B_SCOPE", "ROOT"):
        repo = tmp_path / name.lower()
        repo.mkdir()
        for cmd in (["init", "-q", "-b", "main"], ["config", "user.name", "t"],
                    ["config", "user.email", "t@example.com"]):
            subprocess.run(["git", "-C", str(repo), *cmd], check=True)
        if name != "B_SCOPE":
            (repo / ".orchestra").mkdir()
            (repo / ".orchestra" / "layout.json").write_text("{}")
        (repo / "README").write_text("x")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
        monkeypatch.setattr(this, name, str(repo))
    monkeypatch.setattr(temp_rules, "ORCHESTRA_SCOPE", ROOT)
    monkeypatch.setattr(temp_rules, "RULES_FILE", Path(".orchestra") / "temp-rules.yaml")
    monkeypatch.setattr(temp_rules, "_migrated", False)
    temp_rules._warned.clear()
    db.init_db()
    actors = {
        "orch": session_row("orch-a"),
        "other": session_row("orch-b", scope=B_SCOPE),
        "root": session_row("Orchestra-orchestrator", scope=ROOT),
        "worker": session_row("w1", role="worker", orch=False),
    }
    for row in actors.values():
        db.save_session(row)
    return actors


def block(role="worker", is_orch=False, scope=None, name="w1"):
    return temp_rules.active_block(role=role, is_orch=is_orch, scope=scope or ORCH_SCOPE, name=name)


def test_rule_reaches_target_role_only(env):
    temp_rules.add_rule(env["orch"], "USE-SONNET", "why", ["workers"], "expires", iso(1))
    assert "USE-SONNET" in block("worker", False)
    assert "USE-SONNET" not in block("orchestrator", True, name="orch-a")
    assert "USE-SONNET" not in block("worker", False, scope=B_SCOPE)


def test_agent_and_role_targets(env):
    temp_rules.add_rule(env["orch"], "ONLY-W1", "why", ["agent:w1"], "expires", iso(1))
    temp_rules.add_rule(env["orch"], "ONLY-REVIEWER", "why", ["reviewer"], "expires", iso(1))
    assert "ONLY-W1" in block(name="w1") and "ONLY-W1" not in block(name="w2")
    assert "ONLY-REVIEWER" in block(role="reviewer") and "ONLY-REVIEWER" not in block()


def _legacy(actor, text, *, mode="permanent", deadline=None, project="this", targets=None):
    """Seed old storage without using the new admission API."""
    scope = actor["scope"]
    row = {"id": f"legacy-{text.lower()}", "mode": mode, "text": text, "reason": "legacy audit reason",
           "created_at": iso(-12), "author": actor["name"], "project": project,
           "targets": targets or ["all"], "expires_at": deadline}
    path = rules_file(scope)
    path.write_text(temp_rules._dump([*temp_rules._read(scope), row]))
    git(scope, "add", ".orchestra/temp-rules.yaml")
    git(scope, "commit", "-qm", "seed legacy rules")
    return row


def test_all_dated_rules_drop_at_deadline_without_cleanup(env, monkeypatch):
    end = iso(1)
    temp_rules.add_rule(env["orch"], "DATED", "why", ["all"], expires_at=end)
    legacy = _legacy(env["orch"], "LEGACY-REVIEW", mode="review", deadline=end)
    assert "DATED" in block() and "LEGACY-REVIEW" in block()
    monkeypatch.setattr(temp_rules, "_now", lambda: datetime.fromisoformat(end))
    assert block() == ""
    assert temp_rules.list_rules(env["orch"]) == []
    listed = temp_rules.list_rules(env["orch"], include_inactive=True)
    assert len(listed) == 2 and all(r["status"] == "expired" for r in listed)
    assert legacy["id"] in rules_file(ORCH_SCOPE).read_text()


def test_invalid_rules_rejected(env):
    with pytest.raises(temp_rules.RuleError, match="past"):
        temp_rules.add_rule(env["orch"], "x", "why", ["all"], "expires", iso(-1))
    with pytest.raises(temp_rules.RuleError, match="text"):
        temp_rules.add_rule(env["orch"], "   ", "why", ["all"], "expires", iso(1))
    with pytest.raises(temp_rules.RuleError, match="timezone"):
        temp_rules.add_rule(env["orch"], "x", "why", ["all"], "expires", "2099-01-01T00:00:00")
    with pytest.raises(temp_rules.RuleError, match="targets"):
        temp_rules.add_rule(env["orch"], "x", "why", [], "expires", iso(1))


def test_permissions(env):
    def refused(call):
        with pytest.raises(temp_rules.RuleError) as caught:
            call()
        assert caught.value.status_code in (403, 404)  # a foreign project's rule is not even visible

    refused(lambda: temp_rules.add_rule(env["worker"], "x", "why", ["all"], "expires", iso(1)))
    refused(lambda: temp_rules.add_rule(env["orch"], "x", "why", ["all"], "expires", iso(1), project=B_SCOPE))
    refused(lambda: temp_rules.add_rule(env["orch"], "x", "why", ["all"], "expires", iso(1), project="*"))
    own = temp_rules.add_rule(env["orch"], "mine", "why", ["all"], "expires", iso(1))
    assert own["project"] == ORCH_SCOPE
    refused(lambda: temp_rules.remove_rule(env["other"], own["id"]))
    refused(lambda: temp_rules.update_rule(env["other"], own["id"], ttl="1d"))
    everywhere = temp_rules.add_rule(env["root"], "global", "why", ["orchestrators"], "expires", iso(1), project="*")
    refused(lambda: temp_rules.remove_rule(env["orch"], everywhere["id"]))
    assert "global" in block("orchestrator", True, scope="/proj/b", name="orch-b")
    assert [r["id"] for r in temp_rules.list_rules(env["other"])] == [everywhere["id"]]
    temp_rules.remove_rule(env["orch"], own["id"])
    assert "mine" not in block()


def test_block_is_last_and_order_is_stable(env):
    a = temp_rules.add_rule(env["orch"], "FIRST", "why", ["all"], "expires", iso(1))
    temp_rules.add_rule(env["orch"], "SECOND", "why", ["all"], "expires", iso(2))
    agent = dict(role="worker", is_orch=False, scope=ORCH_SCOPE, name="w1")
    prompt = temp_rules.with_block("BASE\n\n<worker-memory>\nM\n</worker-memory>", **agent)
    assert prompt.rstrip().endswith("</temporary-rules>")
    assert prompt.index("FIRST") < prompt.index("SECOND")
    assert temp_rules.with_block(prompt, **agent) == prompt
    assert temp_rules.fingerprint(**agent) == temp_rules.block_fingerprint(prompt)
    temp_rules.remove_rule(env["orch"], a["id"])
    assert "FIRST" not in temp_rules.with_block(prompt, **agent)


def test_legacy_review_notice_sent_once_and_renewal_switches_to_ttl(env, monkeypatch):
    rule = _legacy(env["orch"], "R", mode="review", deadline=iso(1))
    sender = MagicMock(send=AsyncMock())
    assert asyncio.run(temp_rules.notify_due(sender)) == 0
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    monkeypatch.setattr(temp_rules, "_now", lambda: later)
    assert asyncio.run(temp_rules.notify_due(sender)) == 1
    assert sender.send.await_args.args[0] == env["orch"]["id"]
    assert rule["id"] in sender.send.await_args.args[1]
    # a fresh process reads the same DB mark → no second notice
    assert asyncio.run(temp_rules.notify_due(MagicMock(send=AsyncMock()))) == 0
    assert "no longer in force" in sender.send.await_args.args[1]
    renewed = temp_rules.update_rule(env["orch"], rule["id"], ttl="1h")
    assert renewed["mode"] == "expires" and renewed["active"]
    monkeypatch.setattr(temp_rules, "_now", lambda: later + timedelta(hours=2))
    assert asyncio.run(temp_rules.notify_due(sender)) == 0


def test_failed_delivery_backs_off_and_quarantines_after_three_failures(env, monkeypatch):
    from app import db
    rule = _legacy(env["orch"], "R", mode="review", deadline=iso(1))
    now = datetime.now(timezone.utc) + timedelta(hours=2)
    monkeypatch.setattr(temp_rules, "_now", lambda: now)
    sender = MagicMock(send=AsyncMock(side_effect=RuntimeError("down")))
    for attempt, seconds in enumerate((60, 300, 1800), 1):
        assert asyncio.run(temp_rules.notify_due(sender)) == 0
        assert sender.send.await_count == attempt
        with db._conn() as conn:
            row = dict(conn.execute(
                "SELECT * FROM temp_rule_notice_retries WHERE rule_id=?", (rule["id"],)
            ).fetchone())
        assert row["attempts"] == attempt
        assert row["quarantined"] == int(attempt == 3)
        retry_at = datetime.fromisoformat(row["retry_at"])
        assert (retry_at - now).total_seconds() == seconds
        assert asyncio.run(temp_rules.notify_due(sender)) == 0
        assert sender.send.await_count == attempt
        now = retry_at + timedelta(seconds=1)
    assert asyncio.run(temp_rules.notify_due(MagicMock(send=AsyncMock()))) == 0
    assert sender.send.await_count == 3

@pytest.mark.asyncio
async def test_live_session_gets_and_loses_rule(env, monkeypatch):
    import app.manager as manager
    monkeypatch.setattr("app.session.save_session", MagicMock())
    monkeypatch.setattr("app.session.add_log", MagicMock(return_value=1))
    monkeypatch.setattr("app.bg_jobs.bg_manager", None)
    monkeypatch.setattr(manager, "ROLE_SYSTEM_PROMPT", lambda *a, **k: "BASE")

    def live():
        s = _worker(prompt_overlay="")
        s.scope = ORCH_SCOPE
        s._current_prompt = "BASE"
        s._prompt_injected = True
        return s

    s = live()
    assert "RULE-LIVE" not in await _run_one_turn(s, _MockBackend())
    rule = temp_rules.add_rule(env["orch"], "RULE-LIVE", "why", ["workers"], "expires", iso(1))
    sent = await _run_one_turn(s, _MockBackend())
    assert "RULE-LIVE" in sent and "role instructions were updated" in sent
    assert s._current_prompt.rstrip().endswith("</temporary-rules>")

    temp_rules.remove_rule(env["orch"], rule["id"])
    sent = await _run_one_turn(s, _MockBackend())
    assert "RULE-LIVE" not in sent and "role instructions were updated" in sent
    again = await _run_one_turn(s, _MockBackend())
    assert "role instructions were updated" not in again


@pytest.mark.asyncio
async def test_first_native_turn_after_expiry_starts_with_a_clean_system_prompt(env, monkeypatch):
    from app.temp_rules import with_block

    monkeypatch.setattr("app.session.save_session", MagicMock())
    monkeypatch.setattr("app.session.add_log", MagicMock(return_value=1))
    monkeypatch.setattr("app.bg_jobs.bg_manager", None)
    rule = temp_rules.add_rule(env["orch"], "EXPIRES-BEFORE-FIRST-TURN", "audit", ["workers"], ttl="1h")
    session = _worker(prompt_overlay=None)
    session.scope = ORCH_SCOPE
    session.session_id = None
    session._current_prompt = session.system_prompt = with_block(
        "BASE", role="worker", is_orch=False, scope=ORCH_SCOPE, name="w1",
    )
    assert rule["text"] in session.system_prompt
    monkeypatch.setattr(temp_rules, "_now", lambda: datetime.fromisoformat(rule["expires_at"]))
    backend = _MockBackend()

    async def connect():
        assert rule["text"] not in session.system_prompt

    backend.connect = connect
    assert await _run_one_turn(session, backend) == "do the thing"
    assert rule["text"] not in session._current_prompt


def test_http_route_enforces_proof_and_scope(env, monkeypatch):
    from app.mcp_proof import issue_mcp_proof
    from app.routes.temp_rules import router

    monkeypatch.setenv("INTERNAL_TOKEN", "tok-927")
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    body = {"text": "HTTP-RULE", "reason": "why", "targets": ["all"], "mode": "expires", "expires_at": iso(1)}

    def headers(actor, proof=None):
        return {"x-orchestra-session-id": actor["id"],
                "x-orchestra-mcp-proof": proof or issue_mcp_proof(actor["id"])}

    assert client.post("/api/temp-rules", json=body).status_code == 403
    assert client.post("/api/temp-rules", json=body, headers=headers(env["orch"], "forged")).status_code == 403
    assert client.post("/api/temp-rules", json={**body, "project": "*"}, headers=headers(env["orch"])).status_code == 403
    assert client.post("/api/temp-rules", json={**body, "project": "*"}, headers=headers(env["root"])).status_code == 200
    assert client.post("/api/temp-rules", json={**body, "expires_at": iso(-1)}, headers=headers(env["orch"])).status_code == 422
    listed = client.get("/api/temp-rules", headers=headers(env["other"])).json()
    assert [r["text"] for r in listed] == ["HTTP-RULE"]
    assert client.get("/api/temp-rules?all_projects=true", headers=headers(env["orch"])).status_code == 403
    assert client.get("/api/temp-rules?all_projects=true", headers=headers(env["root"])).status_code == 200


def test_reason_is_mandatory(env):
    with pytest.raises(temp_rules.RuleError, match="reason"):
        temp_rules.add_rule(env["orch"], "x", "  ", ["all"])


@pytest.mark.parametrize("mode", ["permanent", "review", "forever"])
def test_only_expiring_mode_can_be_created(env, mode):
    with pytest.raises(temp_rules.RuleError, match="only mode=expires"):
        temp_rules.add_rule(env["orch"], "x", "why", ["all"], mode)
    assert not rules_file(ORCH_SCOPE).exists()


def test_legacy_permanent_is_delivered_flagged_and_not_collected(env, monkeypatch):
    rule = _legacy(env["orch"], "FOREVER")
    before = rules_file(ORCH_SCOPE).read_bytes()
    monkeypatch.setattr(temp_rules, "_now", lambda: datetime.now(timezone.utc) + timedelta(days=900))
    [entry] = temp_rules.list_rules(env["orch"])
    assert entry["id"] == rule["id"] and entry["expires_at"] is None
    assert entry["active"] and entry["legacy_permanent"] and entry["overdue"]
    assert entry["status"] == "legacy_permanent"
    assert "FOREVER" in block() and "overdue" in block()
    assert temp_rules.gc_expired() == 0
    assert rules_file(ORCH_SCOPE).read_bytes() == before
    assert asyncio.run(temp_rules.notify_due(MagicMock(send=AsyncMock()))) == 0


def test_prompt_only_gets_text_id_deadline_but_list_retains_audit_reason(env):
    rule = temp_rules.add_rule(env["orch"], "SHORT-RULE", "REASON-ONE", ["all"], ttl="14d")
    prompt = block()
    assert rule["id"] in prompt and rule["expires_at"][:10] in prompt
    assert "SHORT-RULE" in prompt
    assert "REASON-ONE" not in prompt and "orch-a" not in prompt
    assert temp_rules.list_rules(env["orch"])[0]["reason"] == "REASON-ONE"


def test_orchestrator_module_reaches_orchestrators_not_workers():
    from app.pipeline import build_system_prompt

    assert "temp_rule_set" not in build_system_prompt("default", "worker")
    for role in ("orchestrator", "sub-orchestrator"):
        prompt = build_system_prompt("default", role)
        assert "temp_rule_set" in prompt, role
        # the static text must never contain the runtime block tag, or strip_block would eat it
        assert "<temporary-rules>" not in prompt, role


def _due_review_rule(env, monkeypatch, **kw):
    rule = _legacy(env["orch"], "R", mode="review", deadline=iso(1), **kw)
    monkeypatch.setattr(temp_rules, "_now", lambda: datetime.now(timezone.utc) + timedelta(hours=2))
    return rule


def _archive(db, row):
    db.save_session({**row, "status": "archived"})


def test_archived_author_notice_goes_to_live_project_orchestrator(env, monkeypatch):
    from app import db
    rule = _due_review_rule(env, monkeypatch)
    db.save_session(session_row("orch-a2", role="sub-orchestrator"))
    _archive(db, env["orch"])
    sender = MagicMock(send=AsyncMock())
    assert asyncio.run(temp_rules.notify_due(sender)) == 1
    assert sender.send.await_args.args[0] == "id-orch-a2"
    assert rule["id"] in sender.send.await_args.args[1]
    assert asyncio.run(temp_rules.notify_due(sender)) == 0


def test_global_rule_notice_of_gone_author_goes_to_orchestra_project_orchestrator(env, monkeypatch):
    from app import db
    _legacy(env["root"], "G", mode="review", deadline=iso(1), project="*")
    db.save_session(session_row("root-successor", scope=ROOT))
    monkeypatch.setattr(temp_rules, "_now", lambda: datetime.now(timezone.utc) + timedelta(hours=2))
    _archive(db, env["root"])
    sender = MagicMock(send=AsyncMock())
    assert asyncio.run(temp_rules.notify_due(sender)) == 1
    assert sender.send.await_args.args[0] == "id-root-successor"


def test_no_live_recipient_keeps_notice_pending_and_warns_once(env, monkeypatch, caplog):
    from app import db
    rule = _due_review_rule(env, monkeypatch)
    _archive(db, env["orch"])
    temp_rules._warned_no_recipient.clear()
    sender = MagicMock(send=AsyncMock())
    with caplog.at_level("WARNING", logger="app.temp_rules"):
        for _ in range(3):
            assert asyncio.run(temp_rules.notify_due(sender)) == 0
    assert sum(rule["id"] in r.getMessage() for r in caplog.records) == 1
    assert not sender.send.await_args_list
    # an orchestrator appears later → the same notice is delivered, not lost
    db.save_session(session_row("orch-new"))
    assert asyncio.run(temp_rules.notify_due(sender)) == 1


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout


def rules_file(repo):
    return Path(repo) / ".orchestra" / "temp-rules.yaml"


def test_rule_is_written_to_the_project_file_and_committed_alone(env):
    (Path(ORCH_SCOPE) / "someone-elses.txt").write_text("dirty tree")
    (Path(ORCH_SCOPE) / "README").write_text("edited by someone")
    rule = temp_rules.add_rule(env["orch"], "IN-GIT", "because", ["all"], "expires", iso(1))
    assert "IN-GIT" in rules_file(ORCH_SCOPE).read_text() and rule["id"] in rules_file(ORCH_SCOPE).read_text()
    assert git(ORCH_SCOPE, "show", "--name-only", "--format=%s", "HEAD").split() [-1] == ".orchestra/temp-rules.yaml"
    assert rule["id"] in git(ORCH_SCOPE, "log", "-1", "--format=%s")
    status = git(ORCH_SCOPE, "status", "--porcelain")
    assert "someone-elses.txt" in status and "README" in status and "temp-rules" not in status
    assert not rules_file(B_SCOPE).exists()


def test_global_rule_lives_in_the_orchestra_repository(env):
    rule = temp_rules.add_rule(env["root"], "EVERYWHERE", "why", ["all"], "expires", iso(1), project="*")
    assert rule["id"] in rules_file(ROOT).read_text() and not rules_file(ORCH_SCOPE).exists()
    assert "EVERYWHERE" in block(scope=B_SCOPE)


def test_concurrent_calls_admit_at_most_five_without_lost_writes(env):
    errors = []

    def put(n):
        try:
            temp_rules.add_rule(env["orch"], f"RACE-{n}", "why", ["all"], "expires", iso(1))
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=put, args=(n,)) for n in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(errors) == 1 and isinstance(errors[0], temp_rules.RuleError) and errors[0].status_code == 409
    listed = temp_rules.list_rules(env["orch"])
    assert len(listed) == 5 and len({r["id"] for r in listed}) == 5
    assert all(r["text"] in block() for r in listed)
    assert git(ORCH_SCOPE, "log", "--format=%s").count("temp-rules: set") == 5


def test_hand_edit_is_honoured_and_bad_entries_are_skipped_once(env, caplog):
    temp_rules.add_rule(env["orch"], "GOOD", "why", ["all"], "expires", iso(1))
    path = rules_file(ORCH_SCOPE)
    path.write_text(path.read_text() + (
        "- id: rule-noreason\n  mode: permanent\n  targets: [all]\n  author: x\n  created_at: '2026-10-17'\n  text: NO-REASON\n"
        "- id: rule-nodate\n  mode: review\n  targets: [all]\n  author: x\n  created_at: '2026-10-17'\n  text: NO-DATE\n  reason: r\n"
        "- id: rule-hand\n  mode: permanent\n  targets: [all]\n  author: me\n  created_at: '2026-10-17'\n  text: HAND-ADDED\n  reason: r\n"))
    with caplog.at_level("WARNING", logger="app.temp_rules"):
        for _ in range(3):
            text = block()
    assert "GOOD" in text and "HAND-ADDED" in text and "NO-REASON" not in text and "NO-DATE" not in text
    warned = [r.getMessage() for r in caplog.records]
    assert sum("rule-noreason" in m for m in warned) == 1 and sum("rule-nodate" in m for m in warned) == 1


def test_broken_file_never_breaks_prompt_building(env):
    path = rules_file(ORCH_SCOPE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("rules: [unclosed")
    assert block() == ""
    with pytest.raises(temp_rules.RuleError) as caught:
        temp_rules.add_rule(env["orch"], "x", "why", ["all"], "expires", iso(1))
    assert caught.value.status_code == 409


def test_global_entry_in_a_foreign_repository_is_ignored(env):
    path = rules_file(B_SCOPE)
    path.parent.mkdir(parents=True)
    path.write_text(
        "rules:\n- id: rule-evil\n  project: '*'\n  mode: permanent\n  targets: [all]\n  author: x\n"
        "  created_at: '2026-10-17'\n  text: FOREIGN-GLOBAL\n  reason: r\n")
    assert "FOREIGN-GLOBAL" not in block(scope=B_SCOPE) and "FOREIGN-GLOBAL" not in block()


def test_commit_is_refused_off_mainline_and_nothing_is_left_behind(env):
    git(ORCH_SCOPE, "checkout", "-q", "-b", "side")
    with pytest.raises(temp_rules.RuleError, match="mainline"):
        temp_rules.add_rule(env["orch"], "x", "why", ["all"], "expires", iso(1))
    assert not rules_file(ORCH_SCOPE).exists()


def test_failed_commit_restores_the_file(env):
    hook = Path(ORCH_SCOPE) / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(temp_rules.RuleError, match="commit"):
        temp_rules.add_rule(env["orch"], "x", "why", ["all"], "expires", iso(1))
    assert not rules_file(ORCH_SCOPE).exists() and "temp-rules" not in git(ORCH_SCOPE, "status", "--porcelain")


def test_update_and_remove_are_committed_and_take_effect(env):
    rule = temp_rules.add_rule(env["orch"], "LIVE", "why", ["all"], expires_at=iso(1))
    updated = temp_rules.update_rule(env["orch"], rule["id"], ttl="7d")
    assert updated["expires_at"] > rule["expires_at"] and updated["expires_at"] in rules_file(ORCH_SCOPE).read_text()
    assert updated["expires_at"][:10] in block()
    temp_rules.remove_rule(env["orch"], rule["id"])
    assert "LIVE" not in block() and "remove" in git(ORCH_SCOPE, "log", "-1", "--format=%s")


def test_database_table_is_moved_into_files_without_a_gap(env):
    from app import db
    with db._conn() as conn:
        conn.execute(
            """CREATE TABLE temp_rules (id TEXT PRIMARY KEY, text TEXT NOT NULL, project TEXT NOT NULL,
            targets TEXT NOT NULL, expires_at TEXT, on_expire TEXT NOT NULL, author_session_id TEXT NOT NULL,
            author_name TEXT NOT NULL, created_at TEXT NOT NULL, removed_at TEXT, notified_at TEXT,
            reason TEXT NOT NULL DEFAULT '')""")
        ins = "INSERT INTO temp_rules VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
        conn.execute(ins, ("rule-old-global", "OLD-GLOBAL", "*", '["orchestrators"]', iso(24), "remove",
                           "id-x", "Orchestra-orchestrator", iso(-1), None, None, "old reason"))
        conn.execute(ins, ("rule-old-local", "OLD-LOCAL", ORCH_SCOPE, '["all"]', None, "notify",
                           "id-x", "orch-a", iso(-1), None, None, ""))
        conn.execute(ins, ("rule-old-gone", "OLD-REMOVED", ORCH_SCOPE, '["all"]', iso(5), "remove",
                           "id-x", "orch-a", iso(-1), iso(-1), None, "r"))
        conn.execute(ins, ("rule-old-over", "OLD-EXPIRED", ORCH_SCOPE, '["all"]', iso(-5), "remove",
                           "id-x", "orch-a", iso(-9), None, None, "r"))
    first = block("orchestrator", True, name="orch-a")
    assert "OLD-GLOBAL" in first and "OLD-LOCAL" in first
    assert "OLD-REMOVED" not in first and "OLD-EXPIRED" not in first
    assert "old reason" not in first and "OLD-GLOBAL" in rules_file(ROOT).read_text()
    assert "old reason" in rules_file(ROOT).read_text()
    assert "move rules from the database" in git(ROOT, "log", "-1", "--format=%s")
    with db._conn() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "temp_rules" not in tables and "temp_rules_moved_to_git" in tables
    temp_rules._migrated = False  # another process: nothing left to move, nothing duplicated
    assert block("orchestrator", True, name="orch-a") == first
    assert rules_file(ROOT).read_text().count("rule-old-global") == 1


def test_project_without_orchestra_layout_is_refused_not_broken(env):
    other = session_row("orch-b2", scope=B_SCOPE)
    with pytest.raises(temp_rules.RuleError, match="layout"):
        temp_rules.add_rule(other, "x", "why", ["all"], "expires", iso(1))
    assert not (Path(B_SCOPE) / ".orchestra").exists()


def test_update_text_preserves_identity_and_refreshes_next_assembly(env):
    rule = temp_rules.add_rule(env["orch"], "BEFORE-EDIT", "original reason", ["all"], expires_at=iso(1))
    agent = dict(role="worker", is_orch=False, scope=ORCH_SCOPE, name="w1")
    before = temp_rules.with_block("BASE", **agent)
    old_fingerprint = temp_rules.block_fingerprint(before)
    updated = temp_rules.update_rule(env["orch"], rule["id"], text="  AFTER-EDIT  ")
    assert updated == {**rule, "text": "AFTER-EDIT"}
    after = temp_rules.with_block(before, **agent)
    assert "AFTER-EDIT" in after and "BEFORE-EDIT" not in after
    assert temp_rules.block_fingerprint(after) != old_fingerprint
    assert [r["id"] for r in temp_rules.list_rules(env["orch"])] == [rule["id"]]


@pytest.mark.parametrize("changes, message", [
    ({"reason": ""}, "reason"),
    ({"reason": " \n "}, "reason"),
    ({"text": " "}, "text"),
    ({"text": "</temporary-rules>"}, "tag"),
    ({"text": "<temporary-rules>"}, "tag"),
    ({"targets": []}, "targets"),
    ({"targets": [" "]}, "targets"),
    ({"mode": "unknown"}, "mode"),
    ({"mode": ""}, "mode"),
    ({"mode": "permanent", "expires_at": iso(1)}, "only mode=expires"),
    ({"mode": "review"}, "only mode=expires"),
    ({"ttl": "15d"}, "14 days"),
    ({"ttl": "1d", "expires_at": iso(1)}, "not both"),
    ({"text": "x" * 351}, "350"),
    ({"expires_at": iso(-1)}, "past"),
    ({"expires_at": "2099-01-01T00:00:00"}, "timezone"),
    ({"expires_at": "bad-date"}, "ISO"),
    ({}, "pass"),
])
def test_invalid_update_is_atomic(env, changes, message):
    rule = temp_rules.add_rule(env["orch"], "ORIGINAL", "why", ["all"], expires_at=iso(1))
    original = rules_file(ORCH_SCOPE).read_bytes()
    head = git(ORCH_SCOPE, "rev-parse", "HEAD")
    with pytest.raises(temp_rules.RuleError, match=message) as caught:
        temp_rules.update_rule(env["orch"], rule["id"], **changes)
    assert caught.value.status_code == 422
    assert rules_file(ORCH_SCOPE).read_bytes() == original
    assert git(ORCH_SCOPE, "rev-parse", "HEAD") == head


def test_edit_targets_and_reason_does_not_renew_an_expired_rule(env, monkeypatch):
    rule = temp_rules.add_rule(env["orch"], "EDITABLE", "why", ["all"], expires_at=iso(1))
    updated = temp_rules.update_rule(env["orch"], rule["id"], reason="  revised  ", targets=[" agent:w2 "])
    assert updated["reason"] == "revised" and updated["targets"] == ["agent:w2"]
    assert "EDITABLE" not in block(name="w1")
    assert "EDITABLE" in block(name="w2") and "revised" not in block(name="w2")
    later = datetime.fromisoformat(rule["expires_at"]) + timedelta(seconds=1)
    monkeypatch.setattr(temp_rules, "_now", lambda: later)
    assert block(name="w2") == ""
    edited = temp_rules.update_rule(env["orch"], rule["id"], text="EXPIRED-EDIT")
    assert edited["expires_at"] == rule["expires_at"] and not edited["active"]
    assert block(name="w2") == ""
    renewed = temp_rules.update_rule(env["orch"], rule["id"], ttl="14d")
    assert renewed["expires_at"] == (later + timedelta(days=14)).isoformat()
    assert "EXPIRED-EDIT" in block(name="w2")


def test_legacy_permanent_can_be_replaced_in_place_without_retaining_permanence(env):
    rule = _legacy(env["orch"], "OLD")
    with pytest.raises(temp_rules.RuleError, match="convert a legacy rule"):
        temp_rules.update_rule(env["orch"], rule["id"], text="NEW")
    updated = temp_rules.update_rule(env["orch"], rule["id"], text="NEW", ttl="72h")
    assert updated["id"] == rule["id"] and updated["mode"] == "expires"
    assert not updated["legacy_permanent"] and not updated["overdue"]
    assert "NEW" in block() and "OLD" not in block()


def test_update_permissions_and_global_authority(env):
    local = temp_rules.add_rule(env["orch"], "LOCAL", "why", ["all"])
    global_rule = temp_rules.add_rule(env["root"], "GLOBAL", "why", ["all"], project="*")
    for actor, rule in ((env["other"], local), (env["root"], local),
                        (env["worker"], local), (env["orch"], global_rule),
                        (env["other"], global_rule)):
        with pytest.raises(temp_rules.RuleError) as caught:
            temp_rules.update_rule(actor, rule["id"], text="FORBIDDEN")
        assert caught.value.status_code in (403, 404)
    assert "FORBIDDEN" not in rules_file(ORCH_SCOPE).read_text()
    assert "FORBIDDEN" not in rules_file(ROOT).read_text()
    updated = temp_rules.update_rule(env["root"], global_rule["id"], text="GLOBAL-EDIT")
    assert updated["id"] == global_rule["id"] and updated["project"] == "*"
    assert "GLOBAL-EDIT" in block(scope=B_SCOPE)


def test_update_commits_only_rules_and_failed_commit_restores_bytes(env):
    rule = temp_rules.add_rule(env["orch"], "ORIGINAL", "why", ["all"])
    (Path(ORCH_SCOPE) / "README").write_text("foreign staged change")
    git(ORCH_SCOPE, "add", "README")
    count = int(git(ORCH_SCOPE, "rev-list", "--count", "HEAD"))
    temp_rules.update_rule(env["orch"], rule["id"], text="COMMITTED")
    assert int(git(ORCH_SCOPE, "rev-list", "--count", "HEAD")) == count + 1
    assert git(ORCH_SCOPE, "show", "--format=", "--name-only", "HEAD").strip() == ".orchestra/temp-rules.yaml"
    assert git(ORCH_SCOPE, "log", "-1", "--format=%s").startswith("temp-rules: update")
    assert "M  README" in git(ORCH_SCOPE, "status", "--porcelain")
    original = rules_file(ORCH_SCOPE).read_bytes()
    head = git(ORCH_SCOPE, "rev-parse", "HEAD")
    hook = Path(ORCH_SCOPE) / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(temp_rules.RuleError, match="commit"):
        temp_rules.update_rule(env["orch"], rule["id"], text="FAILED")
    assert rules_file(ORCH_SCOPE).read_bytes() == original
    assert git(ORCH_SCOPE, "rev-parse", "HEAD") == head
    assert "M  README" in git(ORCH_SCOPE, "status", "--porcelain")


def test_concurrent_partial_updates_preserve_both_fields(env):
    rule = temp_rules.add_rule(env["orch"], "ORIGINAL", "why", ["all"])
    errors = []

    def update(**fields):
        try:
            temp_rules.update_rule(env["orch"], rule["id"], **fields)
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=update, kwargs={"text": "CONCURRENT"}),
               threading.Thread(target=update, kwargs={"reason": "concurrent reason"})]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors and not any(t.is_alive() for t in threads)
    [updated] = temp_rules.list_rules(env["orch"])
    assert updated["text"] == "CONCURRENT" and updated["reason"] == "concurrent reason"


def test_http_update_forwards_new_fields_and_enforces_scope(env, monkeypatch):
    from app.mcp_proof import issue_mcp_proof
    from app.routes.temp_rules import router

    monkeypatch.setenv("INTERNAL_TOKEN", "tok-927")
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    rule = temp_rules.add_rule(env["orch"], "HTTP-BEFORE", "why", ["all"])
    url = f"/api/temp-rules/{rule['id']}"

    def headers(actor):
        return {"x-orchestra-session-id": actor["id"],
                "x-orchestra-mcp-proof": issue_mcp_proof(actor["id"])}

    fields = {"text": "HTTP-AFTER", "reason": "revised", "targets": ["workers"],
              "mode": "expires", "expires_at": iso(1)}
    assert client.put(url, json=fields).status_code == 403
    assert client.put(url, json=fields, headers=headers(env["other"])).status_code == 404
    response = client.put(url, json=fields, headers=headers(env["orch"]))
    assert response.status_code == 200
    assert response.json()["id"] == rule["id"]
    for key, value in fields.items():
        assert response.json()[key] == value
    assert "HTTP-AFTER" in block() and "HTTP-BEFORE" not in block()
    assert client.put(url, json={"reason": ""}, headers=headers(env["orch"])).status_code == 422
    assert client.put(url, json={"targets": []}, headers=headers(env["orch"])).status_code == 422

    assert client.put(url, json={"keep": True, "text": "IGNORE-ME"}, headers=headers(env["orch"])).status_code == 422
    assert "IGNORE-ME" not in block()


def test_ttl_defaults_limits_and_no_implicit_renewal(env, monkeypatch):
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(temp_rules, "_now", lambda: now)
    rule = temp_rules.add_rule(env["orch"], "x" * 350, "why", ["workers"])
    assert rule["expires_at"] == (now + timedelta(hours=72)).isoformat()
    edited = temp_rules.update_rule(env["orch"], rule["id"], text="edited")
    assert edited["id"] == rule["id"] and edited["expires_at"] == rule["expires_at"]
    head = git(ORCH_SCOPE, "rev-parse", "HEAD")
    assert temp_rules.update_rule(env["orch"], rule["id"], text="edited") == edited
    assert git(ORCH_SCOPE, "rev-parse", "HEAD") == head
    boundary = temp_rules.add_rule(env["orch"], "exact boundary", "why", ["workers"], ttl="336h")
    assert boundary["expires_at"] == (now + timedelta(days=14)).isoformat()
    for fields, pattern in [
        ({"ttl": "337h"}, "14 days"),
        ({"expires_at": (now + timedelta(days=14, microseconds=1)).isoformat()}, "14 days"),
        ({"ttl": "0h"}, "positive"),
        ({"ttl": "tomorrow"}, "positive number"),
        ({"expires_at": now.isoformat(), "ttl": "1d"}, "not both"),
    ]:
        with pytest.raises(temp_rules.RuleError, match=pattern) as error:
            temp_rules.add_rule(env["orch"], "invalid TTL", "why", ["all"], **fields)
        assert error.value.status_code == 422
    with pytest.raises(temp_rules.RuleError, match="350"):
        temp_rules.add_rule(env["orch"], "x" * 351, "why", ["all"])


def test_global_count_capped_and_expired_rule_frees_slot(env, monkeypatch):
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(temp_rules, "_now", lambda: now)
    for index in range(3):
        temp_rules.add_rule(env["root"], f"global-{index}", "why", ["all"], project="*", ttl=f"{index + 1}h")
    with pytest.raises(temp_rules.RuleError, match="3 active global"):
        temp_rules.add_rule(env["root"], "fourth", "why", ["all"], project="*")
    now += timedelta(hours=1)
    temp_rules.add_rule(env["root"], "new third", "why", ["all"], project="*")
    assert len(temp_rules.list_rules(env["root"])) == 3
    assert len(temp_rules.list_rules(env["root"], include_inactive=True)) == 4


def test_combined_budget_applies_in_both_write_directions_by_recipient(env):
    def add(actor, marker, targets, **kwargs):
        return temp_rules.add_rule(actor, marker.ljust(350, marker[-1]), "audit", targets, **kwargs)

    add(env["root"], "GLOBAL-A", ["workers"], project="*")
    add(env["root"], "GLOBAL-B", ["workers"], project="*")
    add(env["orch"], "LOCAL-W1", ["agent:w1"])
    disjoint = add(env["orch"], "LOCAL-ORCH", ["orchestrators"])
    assert "LOCAL-ORCH" in block(role="orchestrator", is_orch=True, name="orch-a")
    with pytest.raises(temp_rules.RuleError, match="1500") as local_rejected:
        add(env["orch"], "LOCAL-D", ["agent:w1"])
    assert local_rejected.value.status_code == 409
    with pytest.raises(temp_rules.RuleError, match="1500") as global_rejected:
        add(env["root"], "GLOBAL-C", ["workers"], project="*")
    assert global_rejected.value.status_code == 409
    with pytest.raises(temp_rules.RuleError, match="1500"):
        temp_rules.update_rule(env["orch"], disjoint["id"], targets=["all"])
    assert "LOCAL-ORCH" not in block() and len(block()) <= 1500


def test_runtime_budget_keeps_whole_rules_after_manual_edit(env, caplog):
    for marker in ("FIRST", "SECOND", "THIRD"):
        _legacy(env["orch"], marker)
    rows = temp_rules._read(ORCH_SCOPE)
    for row in rows:
        row["text"] = row["text"] + "x" * 640
    rules_file(ORCH_SCOPE).write_text(temp_rules._dump(rows))
    with caplog.at_level("WARNING", logger="app.temp_rules"):
        prompt = block()
        assert prompt == block()
    assert len(prompt) <= 1500 and len(prompt.splitlines()) == 4
    for row in rows:
        assert row["text"] in prompt or row["id"] not in prompt
    assert sum("does not fit" in record.message for record in caplog.records) == 1


def test_all_projects_includes_catalog_only_and_archived_scopes_without_duplication(env, tmp_path):
    from app import db, project_catalog

    sessionless = tmp_path / "sessionless"
    (sessionless / ".orchestra").mkdir(parents=True)
    catalog = project_catalog.own_catalog_path(ROOT)
    catalog.parent.mkdir(parents=True)
    catalog.write_text(
        f"version: 1\ninclude_scopes: [{sessionless}, {ORCH_SCOPE}]\nprojects: []\n")
    rules_file(sessionless).write_text(temp_rules._dump([{
        "id": "catalog-only", "mode": "permanent", "text": "only-catalog", "reason": "audit",
        "author": "catalog-orch", "targets": ["all"],
    }]))
    (Path(B_SCOPE) / ".orchestra").mkdir()
    known = _legacy(env["other"], "ARCHIVED")
    _archive(db, env["other"])
    local = temp_rules.add_rule(env["orch"], "local", "audit", ["all"])
    everywhere = temp_rules.add_rule(env["root"], "global", "audit", ["all"], project="*")
    assert [r["id"] for r in temp_rules.list_rules(env["root"])] == [everywhere["id"]]
    with pytest.raises(temp_rules.RuleError) as error:
        temp_rules.list_rules(env["orch"], all_projects=True)
    assert error.value.status_code == 403
    rows = temp_rules.list_rules(env["root"], all_projects=True)
    assert {r["id"]: r["project"] for r in rows} == {
        "catalog-only": str(sessionless), local["id"]: ORCH_SCOPE, known["id"]: B_SCOPE, everywhere["id"]: "*",
    }
    assert len(rows) == 4
    with pytest.raises(temp_rules.RuleError) as denied:
        temp_rules.remove_rule(env["root"], local["id"])
    assert denied.value.status_code == 404


def test_gc_commits_exactly_old_rules_after_grace_and_is_idempotent(env, monkeypatch):
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(temp_rules, "_now", lambda: now)
    old = temp_rules.add_rule(env["orch"], "DATED", "why", ["all"], ttl="1h")
    _legacy(env["orch"], "LEGACY-REVIEW", mode="review", deadline=old["expires_at"])
    _legacy(env["orch"], "LEGACY-PERMANENT")
    recent = temp_rules.add_rule(env["orch"], "RECENT", "why", ["all"], ttl="2h")
    live = temp_rules.add_rule(env["orch"], "LIVE", "why", ["all"], ttl="14d")
    now += timedelta(days=7, hours=1) - timedelta(microseconds=1)
    assert temp_rules.gc_expired() == 0
    now += timedelta(microseconds=1)
    assert temp_rules.gc_expired() == 2 and temp_rules.gc_expired() == 0
    assert {r["id"] for r in temp_rules.list_rules(env["orch"], include_inactive=True)} == {
        recent["id"], live["id"], "legacy-legacy-permanent",
    }
    assert git(ORCH_SCOPE, "show", "--format=", "--name-only", "HEAD").strip() == ".orchestra/temp-rules.yaml"
    assert old["id"] in git(ORCH_SCOPE, "log", "-1", "--format=%s")
    assert not git(ORCH_SCOPE, "status", "--porcelain")


@pytest.mark.parametrize("blocker", ["dirty", "side-branch", "invalid-entry", "hook"])
def test_gc_does_not_destroy_rules_when_git_or_file_is_unsafe(env, monkeypatch, blocker):
    deadline = datetime.now(timezone.utc) - timedelta(days=8)
    _legacy(env["orch"], "OLD", mode="expires", deadline=deadline)
    if blocker == "dirty":
        (Path(ORCH_SCOPE) / "README").write_text("leave this change untouched")
    elif blocker == "side-branch":
        git(ORCH_SCOPE, "checkout", "-qb", "side")
    elif blocker == "invalid-entry":
        path = rules_file(ORCH_SCOPE)
        path.write_text(path.read_text() + "- id: missing-required-fields\n")
        git(ORCH_SCOPE, "commit", "-qam", "manual malformed entry")
    elif blocker == "hook":
        hook = Path(ORCH_SCOPE) / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
    prior = rules_file(ORCH_SCOPE).read_bytes()
    head = git(ORCH_SCOPE, "rev-parse", "HEAD")
    assert temp_rules.gc_expired() == 0
    assert rules_file(ORCH_SCOPE).read_bytes() == prior and git(ORCH_SCOPE, "rev-parse", "HEAD") == head


@pytest.mark.asyncio
async def test_hub_initial_resume_expiry_and_replacement_use_matching_rules_only(env, tmp_path, monkeypatch):
    from app import backend_hub as hub, hub_workspace as hw
    from app.hub_outbox import HubBridge, Identity
    from app.hub_client import HubError

    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "hub-state")
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(temp_rules, "_now", lambda: now)
    temp_rules.add_rule(env["orch"], "FOR-THIS-HUB", "ONLY-IN-AUDIT", ["agent:w1"], ttl="1h")
    temp_rules.add_rule(env["orch"], "NOT-FOR-THIS-HUB", "audit", ["agent:w2"])
    who = Identity(session_id="test", name="w1", scope=ORCH_SCOPE, role="worker")
    bridge = HubBridge(lambda: who)
    backend = hub.HubBackend("hub-gpt-6.2-sol", ORCH_SCOPE, bridge=bridge)
    state = hw.WorkspaceState(hw.WorkspaceState.new_id(), ORCH_SCOPE, "/synthetic", project_id="p")
    api = AsyncMock(return_value={"runId": "r", "threadId": "t"})
    mc = SimpleNamespace(tool_call=api)
    await backend._start(mc, state, backend._prompt("task", first=True))
    launch = api.await_args.args[1]["message"]
    assert "FOR-THIS-HUB" in launch and "NOT-FOR-THIS-HUB" not in launch and "ONLY-IN-AUDIT" not in launch
    assert launch.count("<temporary-rules>") == 1
    new = temp_rules.add_rule(env["root"], "GLOBAL-NEXT", "audit", ["workers"], ttl="1h", project="*")
    await backend._start(mc, state, backend._prompt("next", first=False))
    assert "GLOBAL-NEXT" in api.await_args.args[1]["message"]
    now += timedelta(hours=1)
    # A completely reconstructed backend does not need the previous snapshot to revoke it.
    backend = hub.HubBackend("hub-gpt-6.2-sol", ORCH_SCOPE, bridge=bridge)
    state = hw.WorkspaceState.load(state.ws_id)
    await backend._start(mc, state, backend._prompt("continue", first=False))
    withdrawn = api.await_args.args[1]["message"]
    assert "replaces all earlier" in withdrawn and "(no active temporary rules)" in withdrawn
    assert "FOR-THIS-HUB" not in withdrawn and new["id"] not in withdrawn
    temp_rules.add_rule(env["orch"], "FOR-REPLACEMENT", "audit", ["workers"])
    api.side_effect = [HubError("thread not found"), {"runId": "r2", "threadId": "t2"}]
    await backend._start(mc, state, backend._prompt("replace", first=False))
    replacement = api.await_args.args[1]["message"]
    assert "FOR-REPLACEMENT" in replacement and replacement.count("<temporary-rules>") == 1
    assert state.thread_id == "t2"


@pytest.mark.asyncio
async def test_hub_checks_temp_rule_secrets_before_launch_or_resume(env, monkeypatch):
    from app import backend_hub as hub, hub_workspace as hw
    from app.hub_outbox import HubBridge, Identity

    credential = "synthetic-entry-that-is-treated-as-a-secret"
    temp_rules.add_rule(env["orch"], "Do not repeat " + credential, "audit", ["workers"])
    monkeypatch.setattr(hw, "known_secret_values", lambda extra=None: [credential])
    who = Identity(session_id="test", name="w1", scope=ORCH_SCOPE, role="worker")
    backend = hub.HubBackend("hub-gpt-6.2-sol", ORCH_SCOPE, bridge=HubBridge(lambda: who))
    api = AsyncMock()
    for thread_id in ("", "existing"):
        state = SimpleNamespace(thread_id=thread_id)
        with pytest.raises(hw.HubWorkspaceError, match="refusing to send"):
            await backend._start(SimpleNamespace(tool_call=api), state,
                                 backend._prompt("task", first=not thread_id))
    api.assert_not_awaited()


def test_empty_rules_yaml_renders_zero_byte_block(env):
    """Empty `rules: []` with header comments parses cleanly and injects 0 bytes."""
    content = (
        "# Temporary agent rules, managed by the temp_rule_* tools; hand edits and git pulls are honoured.\n"
        "# An entry without a reason, or without a date in mode expires/review, is skipped with a warning.\n"
        "rules: []\n"
    )
    for scope in (ROOT, ORCH_SCOPE):
        path = Path(scope) / ".orchestra" / "temp-rules.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        assert temp_rules._read(scope, strict=True) == []
    assert temp_rules.active_block(role="worker", is_orch=False, scope=ORCH_SCOPE, name="w1") == ""
    assert temp_rules.active_block(role="orchestrator", is_orch=True, scope=ROOT, name="Orchestra-orchestrator") == ""
    assert temp_rules.with_block("base prompt", role="worker", is_orch=False, scope=ORCH_SCOPE, name="w1") == "base prompt"
    assert temp_rules.with_block("base prompt", role="orchestrator", is_orch=True, scope=ROOT, name="Orchestra-orchestrator") == "base prompt"


def test_repo_temp_rules_yaml_has_no_legacy_permanent_entries(tmp_path):
    """Public repo must not track operator `.orchestra/temp-rules.yaml`; if present locally, parse cleanly."""
    import yaml

    repo_root = Path(__file__).resolve().parents[1]
    rules_path = repo_root / ".orchestra" / "temp-rules.yaml"
    if rules_path.is_file():
        data = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        assert isinstance(data.get("rules"), list)
        permanent = [r for r in data["rules"] if isinstance(r, dict) and r.get("mode") == "permanent"]
        assert permanent == [], f"Unexpected legacy permanent rules in {rules_path}: {permanent}"
    else:
        sample = tmp_path / "temp-rules.yaml"
        sample.write_text("version: 1\nrules: []\n", encoding="utf-8")
        data = yaml.safe_load(sample.read_text(encoding="utf-8"))
        assert data == {"version": 1, "rules": []}
