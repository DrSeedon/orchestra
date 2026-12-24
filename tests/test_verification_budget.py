"""Verification receipts on isolated SQLite projections, without a provider or task writer."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import db
from app.work_review import ReviewBudgetError, contract_digest


CONTRACT = {
    "version": 2, "revision": 1, "command": "check", "manifest_paths": [], "required": False,
    "criterion": "Return a valid result", "base_sha": "b" * 40, "absent_at_base": [], "pinned_inputs": {},
}


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    path = tmp_path_factory.mktemp("template") / "fresh.sqlite"
    db.init_db(path)
    return path


@pytest.fixture
def database(tmp_path, monkeypatch, template):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "reviews.sqlite")
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(db.DB_PATH))
    with db._conn(template) as source, db._conn() as target:
        source.backup(target)
    return db.DB_PATH


def open_run():
    return db.task_run_receipt_open(
        session_id="s", worker_name="worker", scope="project", task_id="V-7",
        task_stable_id="stable", task_snapshot_ref="snapshot",
    )["receipt_id"]


@pytest.fixture
def run(database):
    oracle = {k: v for k, v in CONTRACT.items() if k != "command"}
    with db._conn() as c:
        c.execute("INSERT INTO tm_projects(id,name,scope,created_at) VALUES ('p','example','project','now')")
        c.execute("INSERT INTO sessions(id,name,scope,cwd,model,created_at,task_id) "
                  "VALUES ('s','worker','project','.','synthetic','now','V-7')")
        c.execute("INSERT INTO tm_tasks(project_id,par_number,ref_prefix,stable_id,task_revision,title,status,"
                  "worker_session_id,created_at,updated_at,acceptance_command,acceptance_oracle_json) "
                  "VALUES ('p',7,'V','stable','r1','example','in_progress','s','now','now',?,?)",
                  (CONTRACT["command"], json.dumps(oracle)))
    return open_run()


def request(run, candidate=1, kind="gate_verify", **overrides):
    identity = str(uuid4())
    values = dict(
        receipt_id=identity, runtime="oracle", reviewer_model="", model_source="unknown",
        session_id="s", worker_name="worker", scope="project", task_id="V-7", task_source="session",
        artifact_path=f"verification/{identity}", job_id="", usage_event_id="", mode=kind,
        verification_kind=kind, subject_kind="implementation", task_stable_id="stable",
        task_run_id=run, task_revision="r1", contract_revision=1, contract_digest=contract_digest(CONTRACT),
        candidate_digest=sha256(str(candidate).encode()).hexdigest(), worker_head=f"{candidate:040x}",
    )
    return {**values, **overrides}


def finish(receipt, signature=""):
    result = {"status": "completed", "verdict_value": "failed" if signature else "passed",
              "failure_signature": signature}
    assert db.review_receipt_finish(receipt["receipt_id"], result)
    return result


def test_additive_migration_keeps_legacy_import_replayable(database, tmp_path, monkeypatch):
    from scripts.migrate_review_receipts import _apply_receipts, _receipt

    old = tmp_path / "old.sqlite"
    monkeypatch.setattr(db, "DB_PATH", old)
    schema = Path(db.__file__).with_name("schema.sql").read_text()
    start = schema.index(",\n", schema.index("terminal_operation_id TEXT"))
    end = schema.index("\n            );", start)
    schema = schema[:start] + schema[end:]
    index = schema.index("CREATE INDEX idx_review_verification_budget")
    schema = schema[:index] + schema[schema.index(";", index) + 1:]
    legacy = _receipt({"path": "legacy", "mode": "review", "round": 1})
    keys = db._REVIEW_RECEIPT_COLUMNS
    with db._conn() as c:
        c.executescript(schema)
        c.execute(f"PRAGMA user_version={db.SCHEMA_VERSION}")
        c.execute(f"INSERT INTO review_receipts ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
                  tuple(legacy.get(key) for key in keys))
        original = dict(c.execute("SELECT * FROM review_receipts").fetchone())
    db.init_db()
    _apply_receipts(old, tmp_path / "backup", [legacy])
    with db._conn() as c, db._conn(database) as fresh:
        [row] = c.execute("SELECT * FROM review_receipts").fetchall()
        assert {k: row[k] for k in original} == original
        assert row["verification_kind"] == row["failure_signature"] == ""
        assert c.execute("PRAGMA table_info(review_receipts)").fetchall() == fresh.execute(
            "PRAGMA table_info(review_receipts)").fetchall()


def test_advisory_cap_and_cached_failures_leave_both_review_budgets_intact(run):
    for candidate in range(10):
        row = db.review_receipt_reserve(request(run, candidate, "advisory_check"))
        finish(row, "same")
    assert db.review_receipt_reserve(request(run, 9, "advisory_check"))["replayed"]
    with pytest.raises(ReviewBudgetError) as error:
        db.review_receipt_reserve(request(run, 10, "advisory_check"))
    assert error.value.code == "advisory_budget_exhausted"

    for i, kind in enumerate(("implementation", "exec", "review")):
        legacy = request(run, i, kind)
        for key in ("verification_kind", "contract_revision", "contract_digest",
                    "candidate_digest", "task_run_id", "task_revision"):
            legacy.pop(key)
        finish(db.review_receipt_reserve(legacy))
    with pytest.raises(ReviewBudgetError) as error:
        db.review_receipt_reserve({**legacy, "receipt_id": "extra"})
    assert error.value.code == "review_budget_exhausted"
    for i, kind in enumerate(("gate_verify", "critic_review", "gate_verify")):
        row = db.review_receipt_reserve(request(run, i, kind))
        assert not row["replayed"]
        finish(row, f"failure-{i}")
    assert db.review_receipt_reserve(request(run, 1, "critic_review"))["replayed"]
    with pytest.raises(ReviewBudgetError) as error:
        db.review_receipt_reserve(request(run, 3, "critic_review"))
    assert error.value.code == "review_budget_exhausted"


def test_repeated_failure_stops_submissions_across_runs_but_not_advisory(run):
    first = db.review_receipt_reserve(request(run))
    result = finish(first, "failure")
    assert db.review_receipt_finish(first["receipt_id"], result)
    db.task_run_receipt_finish(session_id="s", task_id="V-7", status="interrupted", prompt_template_end="")
    new_run = open_run()
    second = db.review_receipt_reserve(request(new_run, 2, "critic_review", subject_kind="deliverable"))
    finish(second, "failure")
    with pytest.raises(ReviewBudgetError) as error:
        db.review_receipt_reserve(request(new_run, 3))
    assert error.value.code == "repeated_failure"
    assert not db.review_receipt_reserve(request(new_run, 3, "advisory_check"))["replayed"]


def test_failure_status_counts_but_interrupted_execution_cannot_record_a_verdict(run):
    for candidate in (1, 2):
        row = db.review_receipt_reserve(request(run, candidate))
        with pytest.raises(ValueError, match="verdict"):
            db.review_receipt_finish(row["receipt_id"], {"status": "interrupted", "verdict_value": "failed",
                                                         "failure_signature": "error"})
        db.review_receipt_finish(row["receipt_id"], {"status": "failed", "failure_signature": "error"})
    with pytest.raises(ReviewBudgetError) as error:
        db.review_receipt_reserve(request(run, 3))
    assert error.value.code == "repeated_failure"


def test_unidentified_failures_consume_submissions_without_matching_each_other(run):
    outcome = {"status": "completed", "verdict_value": "failed", "return_code": 1,
               "failure_code": "exit_nonzero", "failure_signature": ""}
    for candidate in (1, 2, 3):
        row = db.review_receipt_reserve(request(run, candidate))
        assert db.review_receipt_finish(row["receipt_id"], outcome)
        replay = db.review_receipt_reserve(request(run, candidate))
        assert replay["replayed"] and replay["verdict_value"] == "failed"
        assert replay["failure_signature"] == ""
    with pytest.raises(ReviewBudgetError) as error:
        db.review_receipt_reserve(request(run, 4))
    assert error.value.code == "review_budget_exhausted"


@pytest.mark.parametrize("changes", [
    {"session_id": "other"}, {"task_id": "7"}, {"scope": "other"}, {"task_run_id": "other"},
    {"task_stable_id": ""}, {"task_stable_id": "other"}, {"task_revision": "r2"},
    {"contract_revision": True}, {"contract_revision": 2}, {"contract_digest": "other"},
    {"subject_kind": "unknown"}, {"verification_kind": "advisory_check"}, {"candidate_digest": ""},
    {"status": "completed"}, {"failure_signature": "premature"},
])
def test_verification_fails_closed_before_inserting(run, changes):
    receipt = request(run, **changes)
    with pytest.raises(ReviewBudgetError):
        db.review_receipt_reserve(receipt)
    assert db.review_receipt_get(receipt["receipt_id"]) is None


def test_deliverables_require_an_open_assignment_even_for_legacy_review(run):
    db.task_run_receipt_finish(session_id="s", task_id="V-7", status="completed", prompt_template_end="")
    with pytest.raises(ReviewBudgetError):
        db.review_receipt_reserve(request(run, subject_kind="deliverable"))
    legacy = request(run, kind="review", subject_kind="deliverable")
    for key in db._VERIFICATION_COLUMNS:
        legacy.pop(key, None)
    with pytest.raises(ValueError, match="exactly one open"):
        db.review_receipt_reserve(legacy)


@pytest.mark.parametrize("change", [
    "UPDATE sessions SET status='archived'",
    "UPDATE tm_tasks SET stable_id='different'",
    "UPDATE tm_tasks SET worker_session_id='other'",
    "UPDATE tm_tasks SET task_revision='r2'",
    "UPDATE tm_tasks SET acceptance_command='changed'",
    "UPDATE tm_tasks SET acceptance_oracle_json='null'",
    "UPDATE tm_tasks SET acceptance_oracle_json=json_set(acceptance_oracle_json,'$.revision',2)",
])
def test_drift_prevents_cached_admission_and_success_but_allows_interruption(run, change):
    receipt = db.review_receipt_reserve(request(run))
    with db._conn() as c:
        c.execute(change)
    with pytest.raises(ReviewBudgetError):
        db.review_receipt_reserve(request(run))
    with pytest.raises(ReviewBudgetError):
        finish(receipt)
    assert db.review_receipt_finish(receipt["receipt_id"], {"status": "interrupted"})


def test_contract_replacement_has_its_own_budget_and_cannot_replay_old_id(run):
    for i in range(2):
        finish(db.review_receipt_reserve(request(run, i)), "same")
    updated = {**CONTRACT, "revision": 2, "criterion": "Check the replacement"}
    with db._conn() as c:
        c.execute("UPDATE tm_tasks SET acceptance_oracle_json=?",
                  (json.dumps({k: v for k, v in updated.items() if k != "command"}),))
    replacement = request(run, 1, contract_revision=2, contract_digest=contract_digest(updated))
    assert not db.review_receipt_reserve(replacement)["replayed"]
    with pytest.raises(ReviewBudgetError) as error:
        db.review_receipt_reserve({**replacement, "worker_head": "f" * 40})
    assert error.value.code == "verification_id_conflict"


def test_borrowed_transaction_rolls_back_both_reservation_and_result(run):
    receipt = request(run)
    with db._conn() as c:
        with pytest.raises(ValueError, match="transaction"):
            db.review_receipt_reserve(receipt, connection=c)
        c.execute("BEGIN IMMEDIATE")
        db.review_receipt_reserve(receipt, connection=c)
        db.review_receipt_finish(receipt["receipt_id"], {"status": "completed", "verdict_value": "passed"},
                                 connection=c)
        assert db.review_receipt_get(receipt["receipt_id"]) is None
        c.rollback()
    assert db.review_receipt_get(receipt["receipt_id"]) is None


def test_interrupted_retry_reuses_submission_slot_and_cannot_overwrite_provenance(run):
    start = request(run)
    with pytest.raises(ValueError, match="reserve"):
        db.review_receipt_create({**start, "status": "requested"})
    db.review_receipt_reserve(start)
    with pytest.raises(ValueError, match="signature"):
        db.review_receipt_finish(start["receipt_id"], {"status": "completed", "verdict_value": "failed"})
    with pytest.raises(ValueError, match="not allowed"):
        db.review_receipt_finish(start["receipt_id"], {"verification_kind": "advisory_check"})
    assert db.review_receipt_finish(start["receipt_id"], {"status": "interrupted"})
    assert db.review_receipt_reserve(start)["status"] == "interrupted"
    for i in range(1, 4):
        row = db.review_receipt_reserve(request(run, i))
        assert not row["replayed"]
        finish(row)
    with pytest.raises(ReviewBudgetError):
        db.review_receipt_reserve(request(run, 4))


def parallel(function, *values):
    barrier = Barrier(len(values), timeout=10)

    def invoke(value):
        barrier.wait()
        try:
            return function(value)
        except ReviewBudgetError as exc:
            return exc.code
        except ValueError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=len(values)) as pool:
        return list(pool.map(invoke, values))


def test_concurrent_retries_share_one_receipt_and_one_immutable_outcome(run):
    rows = parallel(db.review_receipt_reserve, request(run), request(run))
    assert sum(row["replayed"] for row in rows) == 1
    assert rows[0]["receipt_id"] == rows[1]["receipt_id"]
    results = parallel(lambda signature: finish(rows[0], signature), "one", "two")
    assert results.count("conflict") == 1
    replay = db.review_receipt_reserve(request(run))
    assert replay["replayed"]
    assert replay["failure_signature"] in {"one", "two"}


def test_concurrent_distinct_submissions_share_the_final_slot(run):
    for i in range(2):
        finish(db.review_receipt_reserve(request(run, i)))
    rows = parallel(db.review_receipt_reserve, request(run, 2), request(run, 3, "critic_review"))
    assert rows.count("review_in_progress") == 1
    finish(next(row for row in rows if isinstance(row, dict)))
    with pytest.raises(ReviewBudgetError) as error:
        db.review_receipt_reserve(request(run, 4))
    assert error.value.code == "review_budget_exhausted"


def test_concurrent_advisory_candidates_cannot_exceed_ten_and_cache_inconclusive(run):
    for i in range(9):
        finish(db.review_receipt_reserve(request(run, i, "advisory_check")))

    def reserve_and_finish(candidate):
        row = db.review_receipt_reserve(request(run, candidate, "advisory_check"))
        db.review_receipt_finish(row["receipt_id"], {"status": "timed_out", "verdict_value": "inconclusive"})
        return candidate

    results = parallel(reserve_and_finish, 9, 10)
    [winner] = [result for result in results if isinstance(result, int)]
    assert set(results) - {winner} <= {"review_in_progress", "advisory_budget_exhausted"}
    replay = db.review_receipt_reserve(request(run, winner, "advisory_check"))
    assert replay["replayed"] and replay["verdict_value"] == "inconclusive"
    with pytest.raises(ReviewBudgetError) as error:
        db.review_receipt_reserve(request(run, 11, "advisory_check"))
    assert error.value.code == "advisory_budget_exhausted"


def test_same_tree_at_new_head_requires_fresh_evidence_and_respects_submission_cap(run):
    for head in range(3):
        row = db.review_receipt_reserve(request(run, worker_head=f"{head:040x}"))
        assert not row["replayed"]
        finish(row)
    with pytest.raises(ReviewBudgetError) as error:
        db.review_receipt_reserve(request(run, worker_head="f" * 40))
    assert error.value.code == "review_budget_exhausted"


@pytest.mark.asyncio
async def test_verification_cannot_start_a_legacy_review_job(run, monkeypatch):
    from app.bg_jobs import bg_manager
    from app.mcp_proof import PROOF_HEADER, issue_mcp_proof
    from app.routes import bg

    receipt = db.review_receipt_reserve(request(run))
    monkeypatch.setenv("INTERNAL_TOKEN", uuid4().hex)
    monkeypatch.setattr(bg.manager, "get_by_name", lambda *_: SimpleNamespace(id="s"))
    monkeypatch.setattr(bg_manager, "create", lambda **_: pytest.fail("unexpected job dispatch"))
    caller = SimpleNamespace(headers={"x-orchestra-session-id": "s", PROOF_HEADER: issue_mcp_proof("s")})
    job = bg.BgJobCreateRequest(type="run", target_scope="project", target_name="worker",
                                receipt_id=receipt["receipt_id"], config={"success_file": receipt["artifact_path"]})
    response = await bg.bg_job_create(job, caller)
    assert response.status_code == 409
