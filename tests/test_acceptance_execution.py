"""Offline execution and receipt contracts for registered acceptance checks."""

import json
import os
from pathlib import Path
import select
import shlex
import sys
import time
import tracemalloc

import pytest

from app import acceptance


def python_command(script):
    return shlex.join([sys.executable, "-c", script])


@pytest.mark.parametrize("wrapper", ["", "bash -lc", "/bin/sh -lc"])
def test_disposable_environment_and_no_startup_files(tmp_path, monkeypatch, wrapper):
    canary = "disposable-fixture-only"
    startup = tmp_path / "startup"
    startup.write_text("touch inherited")
    for name in ("PATH", "HOME", "PYTHONPATH", "UNLISTED", "NOTIFY_SOCKET",
                 "EXAMPLE_TOKEN", "ORCHESTRA_DB_PATH", "ORCHESTRA_RUNNER_SOCKET"):
        monkeypatch.setenv(name, canary)
    monkeypatch.setenv("BASH_ENV", str(startup))
    monkeypatch.setenv("ENV", str(startup))
    command = python_command("""
import os, sys
from pathlib import Path
assert not {'PYTHONPATH', 'BASH_ENV', 'ENV', 'UNLISTED', 'EXAMPLE_TOKEN', 'NOTIFY_SOCKET'} & os.environ.keys()
assert all('disposable-fixture-only' not in value for value in os.environ.values())
assert sys.stdin.read() == ''
home = Path.home()
for name in ('TMPDIR', 'ORCHESTRA_DB_PATH', 'ORCHESTRA_TASK_REPOSITORY', 'ORCHESTRA_RUNNER_SOCKET'):
    assert Path(os.environ[name]).is_relative_to(home)
(home / 'fresh').touch(exist_ok=False)
Path('home').write_text(str(home))
""")
    if wrapper:
        command = f"{wrapper} {shlex.quote(command)}"
    result = acceptance.run_command(command, str(tmp_path))
    assert result["check_status"] == "passed"
    assert not Path((tmp_path / "home").read_text()).exists()
    assert not (tmp_path / "inherited").exists()
    assert os.environ["HOME"] == canary


@pytest.mark.parametrize("shell", ["bash", "sh", "/bin/bash", "/usr/bin/sh"])
@pytest.mark.parametrize("mode", ["-c", "-lc"])
def test_explicit_shell_pipeline(shell, mode, tmp_path):
    prefix = f"{shell} {mode}"
    failed = acceptance.run_command(f"{prefix} 'false | tail -1'", str(tmp_path))
    assert failed["status"] == failed["check_status"] == "failed"
    ok = acceptance.run_command(f"{prefix} 'printf ok | cat'", str(tmp_path))
    assert ok["output"] == "ok" and ok["exit_code"] == 0


def test_assignments_are_only_arguments_and_no_implicit_shell(tmp_path):
    for command in ("KEY=value true", "'KEY=' true", "a_1=2", "true | cat"):
        result = acceptance.run_command(command, str(tmp_path))
        assert result["reason"] == "invalid_acceptance_command"
        assert result["check_status"] == "unverified"
    literal = acceptance.run_command("printf '%s' 'KEY=value | cat'", str(tmp_path))
    assert literal["output"] == "KEY=value | cat"
    assert acceptance.run_command("", str(tmp_path))["check_status"] == "unverified"


@pytest.mark.parametrize("fds", [(), (1,), (2,), (1, 2)])
def test_timeout_decodes_each_stream_independently(tmp_path, fds):
    command = python_command(
        f"import os,time\nfor fd in {fds!r}: os.write(fd, bytes([48+fd,255]))\ntime.sleep(3)"
    )
    result = acceptance.run_command(command, str(tmp_path), timeout=0.4)
    assert (result["status"], result["reason"], result["exit_code"]) == (
        "inconclusive", "timeout", None,
    )
    assert result["output"] == "".join(f"{fd}\ufffd" for fd in fds)


@pytest.mark.parametrize("operation", [
    "os.close(1); os.close(2); time.sleep(3)",
    "while True: os.write(2, b'x' * 65536)",
])
def test_deadline_applies_after_eof_and_under_continuous_output(tmp_path, operation):
    command = python_command("import os,time\n" + operation)
    started = time.monotonic()
    result = acceptance.run_command(command, str(tmp_path), timeout=0.3)
    assert result["reason"] == "timeout"
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("exit_leader", [False, True])
def test_timeout_kills_descendant_holding_pipes(tmp_path, exit_leader):
    command = python_command(f"""
import os, signal, time
from pathlib import Path
assert os.getpid() == os.getpgrp() == os.getsid(0)
if os.fork() == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path('child').write_text(str(os.getpid()))
elif {exit_leader}:
    os._exit(0)
time.sleep(4)
""")
    started = time.monotonic()
    result = acceptance.run_command(command, str(tmp_path), timeout=0.5)
    assert result["reason"] == "timeout"
    assert time.monotonic() - started < 2
    child = int((tmp_path / "child").read_text())
    try:
        fd = os.pidfd_open(child)
    except ProcessLookupError:
        return
    try:
        assert select.select([fd], [], [], 0.5)[0] == [fd]
    finally:
        os.close(fd)


def test_large_dual_streams_stay_bounded_during_execution(tmp_path):
    command = python_command("""
import os
for _ in range(256):
    for fd in (1, 2):
        os.write(fd, b'x' * 65536)
os.write(1, b'\\nprogress\\xff\\n')
os.write(2, b'\\nfinal diagnostic\\n')
""")
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        result = acceptance.run_command(command, str(tmp_path), timeout=10)
        if not tracing:
            assert tracemalloc.get_traced_memory()[1] < 4 * 1024 * 1024
    finally:
        if not tracing:
            tracemalloc.stop()
    assert result["status"] == "passed"
    assert len(result["output"]) <= 4000
    assert "progress\ufffd" in result["output"] and "final diagnostic" in result["output"]


@pytest.mark.parametrize("mode", ["timeout", "failed", "passed", "mutated", "error"])
def test_redaction_before_tail_and_on_pinned_diagnostics(tmp_path, monkeypatch, mode):
    literal = "synthetic-echo-value"
    monkeypatch.setenv("CHECK_TOKEN", literal)
    secret = "named-value-1234"
    payload = f"password={secret}\nBearer {secret}\n{literal}\n"
    command = python_command(
        f"import sys,time; print({payload!r}, flush=True); "
        f"print('token={secret}', file=sys.stderr); "
        + {"failed": "sys.exit(1)", "timeout": "time.sleep(3)"}.get(mode, "pass")
    )

    def verify(*args):
        if mode == "error":
            raise ValueError(payload)
        return [f"tests/token={secret}"] if mode == "mutated" else []

    monkeypatch.setattr(acceptance, "_verify_pinned_inputs", verify)
    result = acceptance.evaluate_pinned_oracle({"command": command}, str(tmp_path), timeout=0.5)
    assert result["check_status"] == (mode if mode in {"passed", "failed"} else "unverified")
    assert literal not in json.dumps(result) and secret not in json.dumps(result)
    assert secret not in acceptance.redact_diagnostic("token=" + secret + " " * 3999)
    assert secret not in acceptance.redact_diagnostic("tool --password " + secret)


def test_redaction_on_launch_errors_and_split_output(tmp_path, monkeypatch):
    literal = "synthetic-only-value"
    monkeypatch.setenv("EXAMPLE_TOKEN", literal)
    for command in (f"./missing-{literal}", f"KEY={literal} true", f"tool\0{literal}"):
        monkeypatch.setattr(acceptance, "command_for_session", lambda _: command)
        result = acceptance.evaluate_for_merge(session_id="test", worktree_path=str(tmp_path))
        assert result["check_status"] == "unverified"
        assert literal not in json.dumps(result)
    cmd = python_command(f"import os; os.write(1, b'{literal[:8]}'); os.write(2, b'{literal[8:]}')")
    assert literal not in acceptance.run_command(cmd, str(tmp_path))["output"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["legacy_task", "legacy_dynamic", "none", "timeout"])
async def test_receipt_replay_and_compact_status(tmp_path, monkeypatch, source):
    from app import db, merge_operations as operations, merge_test_gate
    from app.mcp_stdio import _compact_merge_result

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "operations.db")
    db.init_db()
    secret = "synthetic-only-value"
    command = python_command(f"print('token={secret}'); raise SystemExit(2)")
    if source == "timeout":
        monkeypatch.setattr(acceptance, "DEFAULT_TIMEOUT_SECONDS", 0.4)
        command = python_command(f"import time; print('token={secret}', flush=True); time.sleep(3)")
    monkeypatch.setattr(acceptance, "command_for_session", lambda _: command)
    snapshot = {
        "session_id": "session", "name": "worker", "scope": str(tmp_path),
        "worker_branch": "candidate", "worker_head": "a" * 40, "base_branch": "main",
        "task_id": "", "needs_switch": False, "worktree_path": str(tmp_path),
    }
    if source != "legacy_dynamic":
        snapshot["admission"] = {
            "target": {"branch": "main", "sha": "b" * 40},
            "oracle": {
                "source": "legacy_task" if source == "timeout" else source,
                "command": command if source != "none" else "",
            },
        }
    monkeypatch.setattr(operations, "_session_snapshot", lambda _: snapshot)
    monkeypatch.setattr(operations, "_current_session_status", lambda _: "idle")
    monkeypatch.setattr(merge_test_gate, "evaluate_test_gate", lambda *a, **k: {
        "status": "inconclusive", "reason": "timeout",
    })
    request = operations.normalize_request(name="worker", scope=str(tmp_path), target="main")
    operations.accept_operation_snapshot(operation_id="operation", request=request, accepted=snapshot)
    await operations._run_operation("operation")
    result = operations.get_operation_result("operation")
    assert result["operation_state"] == "FAILED"
    replay, created, _ = operations.accept_operation_snapshot(
        operation_id="operation", request=request, accepted=snapshot,
    )
    assert not created and replay == result
    assert secret not in json.dumps(result)
    compact = _compact_merge_result(result)
    check = {"none": "not_required", "timeout": "unverified"}.get(source, "failed")
    assert compact["acceptance"]["check_status"] == result["acceptance"]["check_status"] == check
    if source == "timeout":
        assert result["next_action"]["code"] == "INSPECT_ACCEPTANCE_TIMEOUT"
        assert result["error"]["code"] == "ACCEPTANCE_INCONCLUSIVE"
    elif source != "none":
        assert result["next_action"]["code"] == "INSPECT_ACCEPTANCE_FAILURE"
        assert result["acceptance"]["exit_code"] == 2
