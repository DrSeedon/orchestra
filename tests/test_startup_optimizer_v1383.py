from pathlib import Path
import subprocess
import sys
import threading

import pytest

from app import db, merge_operations


@pytest.mark.asyncio
async def test_restore_skips_terminal_history_and_uses_index(monkeypatch):
    db.init_db()
    with db._conn() as c:
        for i, state in enumerate(("SUCCEEDED", "FAILED", "PARTIAL", "UNKNOWN", "PENDING", "RUNNING")):
            # Invalid historical JSON must remain untouched, including unresolved
            # PARTIAL/UNKNOWN rows which block merges but aren't runnable.
            result = "not-json" if state not in ("PENDING", "RUNNING") else '{"operation_state":"RUNNING","git":{}}'
            c.execute("""INSERT INTO merge_operations
                (operation_id,session_id,scope,worker_name,request_json,request_hash,dedupe_fingerprint,
                 accepted_worker_branch,accepted_worker_head,state,result_json,result_hash,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (str(i), str(i), "/fixture", "fixture", "{}", "hash", "fingerprint",
                 "branch", "head", state, result, "hash", "", ""))
        # Verify old-v3 database upgrade, not only fresh schema.
        c.execute("DROP INDEX idx_merge_operations_recovery")
    db.init_db()
    with db._conn() as c:
        for state in ("RUNNING", "PENDING"):
            query = "SELECT * FROM merge_operations WHERE state IN ('PENDING','RUNNING') AND state=?"
            # SQLite's plan is tested with the literal same predicate as production.
            plan = c.execute("EXPLAIN QUERY PLAN " + query, (state,)).fetchall()
            assert any("idx_merge_operations_recovery" in row[3] for row in plan)
    scheduled = []
    main_thread = threading.get_ident()
    real = merge_operations.recover_orphan_operations

    def recovery():
        assert threading.get_ident() != main_thread
        return real()

    monkeypatch.setattr(merge_operations, "recover_orphan_operations", recovery)
    monkeypatch.setattr(merge_operations, "ensure_operation_runner", scheduled.append)
    await merge_operations.restore_merge_operations()
    assert scheduled == ["4"]
    with db._conn() as c:
        assert [tuple(r) for r in c.execute("SELECT state,result_json FROM merge_operations WHERE operation_id < '4' ORDER BY operation_id")] == [
            (state, "not-json") for state in ("SUCCEEDED", "FAILED", "PARTIAL", "UNKNOWN")
        ]
        assert c.execute("SELECT state FROM merge_operations WHERE operation_id='5'").fetchone()[0] == "UNKNOWN"


def test_main_import_does_not_load_optional_renderer_or_codex_backend():
    root = Path(__file__).resolve().parents[1]
    code = """
import sys
from app.main import app
assert 'app.backend_codex' not in sys.modules
assert 'PIL.Image' not in sys.modules
assert 'jinja2' not in sys.modules
assert 'aiogram' not in sys.modules
assert any(r.path == '/api/sessions/{name}/send' for r in app.routes)
from app.backend_codex import CodexWriterConflictError
from app.routes.sessions import CodexWriterConflictError as RouteError
assert RouteError is CodexWriterConflictError
from app.deps import templates
assert callable(templates.env.globals["static_url"])
assert callable(templates.env.globals["build_id"])
"""
    result = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_telegram_startup_imports_are_off_event_loop(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app import main

    owner_thread = threading.get_ident()
    bridge = SimpleNamespace(start_bridge=AsyncMock(), bot=None)
    deliveries = SimpleNamespace(recover_file_delivery_failure_notices=AsyncMock())
    imports = []

    def lazy_import(name):
        assert threading.get_ident() != owner_thread
        imports.append(name)
        return {"app.tg_bridge": bridge, "app.tg_file_deliveries": deliveries}[name]

    # Patch the app's importer, not the process-wide importlib module.
    monkeypatch.setattr(main, "importlib", SimpleNamespace(import_module=lazy_import))
    monkeypatch.setattr(main, "_file_failure_notice_recovery", None)
    main.schedule_file_failure_notice_recovery()
    assert not imports, "scheduling notices must not import Telegram on the startup stack"
    await main._start_bridge_background(main.manager)
    await main._file_failure_notice_recovery
    assert sorted(imports) == ["app.tg_bridge", "app.tg_file_deliveries"]
    bridge.start_bridge.assert_awaited_once_with(main.manager)
    deliveries.recover_file_delivery_failure_notices.assert_awaited_once_with(main.manager)
