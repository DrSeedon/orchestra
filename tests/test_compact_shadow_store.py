import fcntl
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app import compact_shadow_store as store, db


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "synthetic.sqlite")
    return tmp_path / "compact_shadow"


def save(**overrides):
    options = {
        "session_id": "sample-session",
        "scope": "sample-scope",
        "repo_path": "/workspace/sample-project",
        "prod_model": "sample-model",
        "prod_duration_s": 2.0,
        "prod_summary": "Production summary.",
        "shadow_duration_s": 4.0,
        "shadow_summary": "Shadow summary.",
        "shadow_error": None,
        "files": {},
    }
    options.update(overrides)
    store.record(**options)


def read(state):
    return [json.loads(path.read_text()) for path in sorted(state.glob("*.json"))]


def test_atomic_private_records_contain_only_redacted_summaries_and_metrics(state):
    secret = "synthetic-value-for-redaction-Q9xZ"
    shaped = "ghp_" + "Z" * 36
    save(
        prod_summary=f"Keep the decision.\nAPI_KEY={secret}",
        shadow_summary=f"Keep the outcome. {shaped} https://demo:{secret}@example.org",
        files={"USER_MESSAGES.md": "SOURCE-ONLY SYNTHETIC TRANSCRIPT"},
        astra={"prod": 0, "shadow": 100},
    )
    path, = state.iterdir()
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    payload = path.read_text()
    assert all(value not in payload for value in (secret, secret[-4:], shaped, "SOURCE-ONLY", "demo:"))
    row, = read(state)
    assert row["ts"] <= time.time()
    assert row["session_id"] == "sample-session"
    assert row["scope"] == "sample-scope"
    assert row["prod_model"] == "sample-model"
    assert "repo_path" not in row
    assert row["prod_summary"] == "Keep the decision.\nAPI_KEY=[redacted]"
    assert row["prod_chars"] == len(f"Keep the decision.\nAPI_KEY={secret}")
    assert row["shadow_summary"].startswith("Keep the outcome. [redacted]")
    assert row["shadow_ok"] is True
    assert row["shadow_error"] is None
    assert row["astra"] == {"prod": 0, "shadow": 100}
    assert not db.DB_PATH.exists()


def test_short_credentials_and_long_opaque_fields_are_redacted(state):
    line = "-" * 2048
    save(prod_summary=f"API_KEY=Q9xZ\nBearer abCdEfGhIjKlMnOp\n{line}")
    row, = read(state)
    assert row["prod_summary"] == "API_KEY=[redacted]\nBearer [redacted]\n[redacted]"


def test_checker_preserves_exact_tokens_and_latest_states_as_warnings_only(state):
    files = {
        "EXTRACTED_CANDIDATES.md": (
            "## TASK IDS\n- V-1234  (#1..#3 ×2)\n- V-88  (#1..#1 ×1)\n"
            "## COMMITS (hex ids)\n- 1af239b  (#1..#1 ×1)\n"
            "## PATHS\n- app/sample.py  (#1..#1 ×1)\n"
            "## BANS AND INVARIANTS (speech rows)\n"
            "- [#1 USER [origin=user, from=owner]] Never delete the sample.\n"
            "- [#2 USER [origin=agent, from=worker]] Do not publish the sample.\n"
            "- [#3 ASSISTANT] Never include this as a user prohibition.\n"
        ),
        "USER_MESSAGES.md": (
            "# USER MESSAGES\n"
            "## [#1 2026-01-01T10:00:00 user]\nNever delete the sample.\n"
            "## [#2 2026-01-01 10:00:00 agent worker]\nDo not publish the sample.\n"
            "Only expose aggregate figures.\nV-1234 WAITING\n"
        ),
        "chunk_002.md": (
            "[#4 2026-01-01T10:01] ASSISTANT:\nV-1234 WAITING -> DONE\nV-777 BLOCKED\n"
            "[#5 2026-01-01T10:02] TOOL_RESULT (error): HTTP 413\n"
        ),
        "chunk_001.md": (
            "[#2 2026-01-01T10:00] USER [origin=agent, from=worker]:\n"
            "V-1234 WAITING\n\n"
            "[#3 2026-01-01T10:01] ASSISTANT:\nV-777 WAITING\n"
        ),
    }
    save(
        files=files,
        prod_summary=(
            "V-1234 WAITING -> DONE\nV-777 BLOCKED\nV-88\n"
            "Never delete the sample.\nDo not publish the sample.\nOnly expose aggregate figures.\n"
            "HTTP 413. Commit 1af239b, file app/sample.py."
        ),
        shadow_summary="V-1234 WAITING. V-880. HTTP 4130. 1af239ba, app/sample.py.bak.",
    )
    row, = read(state)
    assert not any(row["checker_warnings_prod"].values())
    assert row["checker_warnings_shadow"] == {
        "task_ids": 2,
        "prohibitions": 3,
        "codes": 2,
        "file_paths": 1,
        "status_transitions": 1,
        "missing_last_status": 1,
        "conflicting_last_status": 1,
    }
    assert row["shadow_ok"] is True


def test_status_facts_score_latest_matches_contradictions_and_omissions(state):
    files = {
        "chunk_002.md": (
            "[#3 2026-01-01T10:01] ASSISTANT:\n"
            "V-101 WAITING -> DONE\nV-102: cancelled\nV-103: blocked\nV-104: done\n"
        ),
        "chunk_001.md": (
            "[#1 2026-01-01T10:00] ASSISTANT:\nV-101 WAITING\nV-102 IN PROGRESS\n"
            "[#2 2026-01-01T10:01] TOOL_RESULT:\nV-105 DONE\n"
        ),
    }
    save(
        files=files,
        prod_summary="**V-101: completed**\n- Canceled #V-102\nV-103: waiting",
        shadow_summary="V-101: waiting\nV-102: done\nV-103: blocked\nV-104: not done",
        astra={"prod": 10, "shadow": 90},
    )
    row, = read(state)
    expected = {
        "prod": {"denominator": 4, "sum": 1, "mean": 0.25, "false_facts": 1},
        "shadow": {"denominator": 4, "sum": -1, "mean": -0.25, "false_facts": 2},
    }
    assert row["status_facts"] == expected
    assert row["astra"] == {"prod": 10, "shadow": 90}
    assert row["checker_warnings_shadow"]["missing_last_status"] == 1
    assert store.report()["successful_pairs"]["status_facts"] == expected


def test_ambiguous_and_negated_journal_statuses_leave_no_reference_facts(state):
    files = {"USER_MESSAGES.md": (
        "## [#1 2026-01-01T10:00 user]\n"
        "V-201, V-202: DONE\nV-203 DONE and V-204 BLOCKED\n"
        "V-205: not done\nNot done V-206\nV-207: DONE?\n"
        "Please mark V-208 done\nV-209: DONE or WAITING\nFor example, e.g. V-210 DONE.\n"
    )}
    save(files=files, prod_summary="V-201: DONE\nV-205: DONE")
    row, = read(state)
    no_facts = {"denominator": 0, "sum": 0, "mean": None, "false_facts": 0}
    assert row["status_facts"] == {"prod": no_facts, "shadow": no_facts}
    assert all(f"V-{task}" not in json.dumps(row) for task in (202, 203, 204, 206, 207, 208, 209, 210))
    assert store.report()["successful_pairs"]["status_facts"] == row["status_facts"]


def test_all_omissions_score_zero_with_reference_facts(state):
    save(files={"USER_MESSAGES.md": "## [#1 2026-01-01T10:00 user]\nV-301: done\n"})
    row, = read(state)
    omissions = {"denominator": 1, "sum": 0, "mean": 0, "false_facts": 0}
    assert row["status_facts"] == {"prod": omissions, "shadow": omissions}
    assert "V-301" not in json.dumps(row)


@pytest.mark.parametrize("astra", [
    {"prod": True, "shadow": 75}, {"prod": 55.0, "shadow": 75},
    {"prod": -1, "shadow": 75}, {"prod": 55, "shadow": 101},
    {"prod": 55, "shadow": 75, "metadata": "extra"}, {"A": 1, "B": 2},
])
def test_invalid_astra_results_are_omitted(state, astra):
    save(astra=astra)
    row, = read(state)
    assert "astra" not in row
    assert row["shadow_ok"] is True


@pytest.mark.parametrize(("summary", "error", "category"), [
    (None, "timeout", "timeout"),
    ("partial answer", "synthetic upstream diagnostic", "failed"),
    ("  ", None, "failed"),
])
def test_failures_have_safe_categories_and_no_shadow_text(state, summary, error, category):
    save(shadow_summary=summary, shadow_error=error, astra={"prod": 34, "shadow": 72})
    row, = read(state)
    assert row["shadow_error"] == category
    assert row["shadow_summary"] is None
    assert row["checker_warnings_shadow"] is None
    assert row["shadow_chars"] == 0
    assert row["status_facts"] is None
    assert "astra" not in row


def test_legacy_and_invalid_status_facts_keep_other_pair_metrics(state):
    files = {"USER_MESSAGES.md": "## [#1 2026-01-01T10:00 user]\nV-401: done\n"}
    save(files=files, astra={"prod": 40, "shadow": 80})
    save(files=files)
    legacy, invalid = sorted(state.glob("*.json"))
    row = json.loads(legacy.read_text())
    del row["status_facts"]
    legacy.write_text(json.dumps(row))
    row = json.loads(invalid.read_text())
    row["status_facts"]["prod"]["denominator"] = 2
    invalid.write_text(json.dumps(row))

    result = store.report()
    assert result["unreadable_records"] == 0
    assert result["astra"]["pairs"] == 1
    assert result["successful_pairs"]["count"] == 2
    no_facts = {"denominator": 0, "sum": 0, "mean": None, "false_facts": 0}
    assert result["successful_pairs"]["status_facts"] == {"prod": no_facts, "shadow": no_facts}


def test_offline_cli_separates_attempts_successful_pairs_and_cached_judgments(state, monkeypatch):
    real_now = time.time_ns()
    with monkeypatch.context() as clock:
        clock.setattr(store.time, "time_ns", lambda: real_now - 73 * 3600 * 10**9)
        save(prod_duration_s=1000)
    files = {"EXTRACTED_CANDIDATES.md": "- V-123  (#1..#1 ×1)\n"}
    status_files = {"USER_MESSAGES.md": "## [#1 2026-01-01T10:00 user]\nV-123: cancelled\n"}
    save(files=status_files, prod_duration_s=1, shadow_duration_s=4, astra={"prod": 30, "shadow": 90},
         prod_summary="V-123 cancelled", shadow_summary="V-123 waiting")
    save(files=files, prod_duration_s=5, shadow_duration_s=8, astra={"prod": 50, "shadow": 50})
    save(files=files, prod_duration_s=9, shadow_duration_s=2, astra={"prod": 90, "shadow": 30})
    save(files=status_files, prod_duration_s=7, shadow_duration_s=6, shadow_summary="V-123 DONE")
    save(files=status_files, prod_duration_s=3, shadow_duration_s=5, prod_summary="V-123 failed",
         shadow_summary=None, shadow_error="timeout")

    script = Path(__file__).resolve().parents[1] / "scripts" / "compact_shadow_report.py"
    completed = subprocess.run(
        [sys.executable, "-IB", str(script)],
        env={"ORCHESTRA_DB_PATH": str(db.DB_PATH)},
        capture_output=True, text=True, check=True,
    )
    assert all(marker not in completed.stdout for marker in ("sample-scope", "sample-session", "V-123"))
    result = json.loads(completed.stdout)
    assert result["hours"] == 72
    assert result["records"] == 5
    assert result["shadow_successes"] == 4
    assert result["shadow_success_rate"] == pytest.approx(0.8)
    assert result["shadow_errors"] == {"timeout": 1}
    assert result["prod_mean_duration_s"] == 5
    assert result["shadow_mean_duration_s"] == 5
    assert result["checker_warnings_prod"]["task_ids"] == 3
    pairs = result["successful_pairs"]
    assert pairs["count"] == 4
    assert pairs["prod_median_duration_s"] == 6
    assert pairs["shadow_median_duration_s"] == 5
    assert pairs["checker_warnings_prod"]["task_ids"] == 3
    assert pairs["checker_warnings_shadow"]["task_ids"] == 2
    assert pairs["status_facts"] == {
        "prod": {"denominator": 2, "sum": 1, "mean": 0.5, "false_facts": 0},
        "shadow": {"denominator": 2, "sum": -2, "mean": -1, "false_facts": 2},
    }
    assert sum(row["status_facts"]["shadow"]["sum"] == -1 for row in read(state) if row["status_facts"]) == 2
    assert result["astra"] == {
        "pairs": 3, "eligible": 4, "coverage": 0.75,
        "prod_wins": 1, "shadow_wins": 1, "ties": 1,
        "prod_mean": 170 / 3, "shadow_mean": 170 / 3,
    }
    assert store.report(hours=74)["records"] == 6
    assert len(read(state)) == 6


def test_missing_store_report_is_read_only(state):
    result = store.report()
    assert result["records"] == 0
    no_facts = {"denominator": 0, "sum": 0, "mean": None, "false_facts": 0}
    assert result["successful_pairs"]["status_facts"] == {"prod": no_facts, "shadow": no_facts}
    assert not state.exists()


def test_rotation_keeps_recent_records_and_removes_abandoned_temps(state, monkeypatch):
    monkeypatch.setattr(store, "_MAX_RECORDS", 2)
    recent = time.time_ns()
    with monkeypatch.context() as clock:
        clock.setattr(store.time, "time_ns", lambda: recent - 8 * 24 * 3600 * 10**9)
        save(session_id="expired")
    pending = state / (".pending-" + "0" * 32)
    pending.write_text("abandoned synthetic payload")
    pending.chmod(0o600)
    unrelated = state / "unrelated.txt"
    unrelated.write_text("retain")
    save(session_id="first")
    save(session_id="second")
    save(session_id="third")
    assert [row["session_id"] for row in read(state)] == ["second", "third"]
    assert unrelated.exists()
    assert not pending.exists()


def test_wrong_directory_permissions_and_symlinks_are_refused(state, monkeypatch):
    outside = state.with_name("unrelated")
    outside.mkdir(mode=0o700)
    state.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        save()
    with pytest.raises(OSError):
        store.report()
    assert list(outside.iterdir()) == []
    state.unlink()
    state.mkdir(mode=0o755)
    state.chmod(0o755)
    with pytest.raises(ValueError, match="unsafe shadow store directory"):
        save()
    assert stat.S_IMODE(state.stat().st_mode) == 0o755

    alias = state.with_name("alias")
    alias.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(db, "DB_PATH", alias / "synthetic.sqlite")
    with pytest.raises(OSError):
        save()
    assert list(outside.iterdir()) == []


def test_unsafe_oversize_and_malformed_records_are_skipped(state):
    save()
    outside = state.with_name("unrelated.json")
    outside.write_text("keep")
    outside.chmod(0o600)
    now = time.time_ns()
    paths = [state / f"{now - index:019d}-{index:032x}.json" for index in range(6)]
    paths[0].symlink_to(outside)
    os.link(outside, paths[1])
    os.mkfifo(paths[2], 0o600)
    paths[3].write_text("{" * (store._MAX_RECORD_BYTES + 1))
    paths[4].write_text("invalid json with a synthetic private detail")
    paths[5].write_text("[" * 2000 + "]" * 2000)
    for path in paths[3:]:
        path.chmod(0o600)
    result = store.report()
    assert result["records"] == 1
    assert result["unreadable_records"] == 6
    assert outside.read_text() == "keep"


def test_invalid_write_and_contended_lock_preserve_existing_records(state, monkeypatch):
    save()
    before = read(state)
    with pytest.raises(ValueError, match="oversized shadow text"):
        save(prod_summary="x" * (store._MAX_SUMMARY_BYTES + 1))
    with pytest.raises(ValueError, match="shadow inputs exceed size limit"):
        save(files={"USER_MESSAGES.md": "я" * store._MAX_INPUT_BYTES})
    with pytest.raises(ValueError, match="invalid shadow measurement"):
        save(prod_duration_s=float("inf"))
    directory = os.open(state, os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            save()
    finally:
        os.close(directory)

    def interrupted(*args, **kwargs):
        raise OSError("synthetic rename failure")

    monkeypatch.setattr(store.os, "replace", interrupted)
    with pytest.raises(OSError, match="synthetic rename failure"):
        save()
    assert read(state) == before
    assert not list(state.glob(".pending-*"))
