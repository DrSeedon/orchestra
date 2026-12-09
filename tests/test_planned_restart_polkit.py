"""PR-1D tests: planned restart polkit rule + systemctl --no-block fast path with SIGINT fallback."""

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
from unittest.mock import AsyncMock, MagicMock

import pytest

# Restart tests walk the full restart path; disable the real exit guard helper.
pytestmark = pytest.mark.usefixtures("no_real_exit_guard")

REPO_ROOT = Path(__file__).resolve().parent.parent
POLKIT_RULE_PATH = REPO_ROOT / "deploy" / "polkit" / "60-orchestra-restart.rules"


@pytest.fixture(autouse=True)
def _restore_drain_gate(monkeypatch):
    """Keep singleton drain/admission gates and module restart globals clean after each test."""
    from app.routes import system

    monkeypatch.setattr(system, "_pending_restart_wake_id", None)
    monkeypatch.setattr(system, "_restart_tasks", set())
    monkeypatch.setattr(system, "_restart_attempt", 0)
    monkeypatch.setattr(system, "_last_restart_abort", None)
    yield
    from app import main as app_main
    from app.deps import manager

    manager.end_drain()
    app_main.open_mutating_admission()


def _strip_js_comments(source: str) -> str:
    without_block = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"//[^\n]*", "", without_block)


class _FakeProcess:
    """Minimal asyncio.subprocess.Process stub for deterministic unit tests."""

    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
        hang: bool = False,
        ignore_terminate: bool = False,
    ) -> None:
        self.returncode: int | None = None if hang else returncode
        self._final_rc = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._hang = hang
        self._ignore_terminate = ignore_terminate
        self.terminated = False
        self.killed = False
        self.waited = False
        self._done = asyncio.Event()
        if not hang:
            self._done.set()

    async def communicate(self) -> tuple[bytes, bytes]:
        if self._hang:
            await self._done.wait()
        self.returncode = self._final_rc
        return self._stdout, self._stderr

    def terminate(self) -> None:
        self.terminated = True
        if not self._ignore_terminate:
            self._final_rc = -signal.SIGTERM
            self.returncode = self._final_rc
            self._done.set()

    def kill(self) -> None:
        self.killed = True
        self._final_rc = -signal.SIGKILL
        self.returncode = self._final_rc
        self._done.set()

    async def wait(self) -> int:
        self.waited = True
        await self._done.wait()
        assert self.returncode is not None
        return self.returncode


# ── Polkit rule contract tests ──


def test_polkit_rule_static_contract():
    assert POLKIT_RULE_PATH.is_file(), f"missing polkit rule: {POLKIT_RULE_PATH}"
    raw = POLKIT_RULE_PATH.read_text(encoding="utf-8")
    assert "sudo install" in raw and "/etc/polkit-1/rules.d/60-orchestra-restart.rules" in raw

    code = _strip_js_comments(raw)
    assert code.count("polkit.addRule(") == 1
    assert "polkit.addAdminRule(" not in code
    assert re.search(r'action\.id\s*===?\s*"org\.freedesktop\.systemd1\.manage-units"', code)
    assert re.search(r'action\.lookup\(\s*"unit"\s*\)\s*===?\s*"orchestra\.service"', code)
    assert re.search(r'action\.lookup\(\s*"verb"\s*\)\s*===?\s*"restart"', code)
    assert re.search(r'subject\.user\s*===?\s*"kesha"', code)
    assert "return polkit.Result.YES;" in code

    # Strictly no wildcards, regexes, substring helpers, or other units/verbs in rule logic.
    for forbidden in (
        "*",
        "RegExp",
        "indexOf",
        "startsWith",
        "endsWith",
        "includes",
        ".match(",
        ".test(",
        "telegram-bot-api",
        "kesha-bot-vps",
        "agy-acp-mux",
        "daemon-reload",
        '"stop"',
        '"start"',
        '"reload"',
    ):
        assert forbidden not in code, f"forbidden token {forbidden!r} found in polkit rule body"


def test_polkit_rule_dynamic_js_evaluation():
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary unavailable for dynamic JS evaluation")

    cases = [
        # Exact allowed tuple:
        ("org.freedesktop.systemd1.manage-units", "orchestra.service", "restart", "kesha", "yes"),
        # Wrong units:
        ("org.freedesktop.systemd1.manage-units", "telegram-bot-api.service", "restart", "kesha", None),
        ("org.freedesktop.systemd1.manage-units", "kesha-bot-vps.service", "restart", "kesha", None),
        ("org.freedesktop.systemd1.manage-units", "agy-acp-mux.service", "restart", "kesha", None),
        ("org.freedesktop.systemd1.manage-units", "agy-hub-mux.service", "restart", "kesha", None),
        ("org.freedesktop.systemd1.manage-units", "orchestra.socket", "restart", "kesha", None),
        ("org.freedesktop.systemd1.manage-units", "orchestra.service ", "restart", "kesha", None),
        ("org.freedesktop.systemd1.manage-units", "*", "restart", "kesha", None),
        # Wrong verbs:
        ("org.freedesktop.systemd1.manage-units", "orchestra.service", "stop", "kesha", None),
        ("org.freedesktop.systemd1.manage-units", "orchestra.service", "start", "kesha", None),
        ("org.freedesktop.systemd1.manage-units", "orchestra.service", "reload", "kesha", None),
        ("org.freedesktop.systemd1.manage-units", "orchestra.service", "reload-or-restart", "kesha", None),
        ("org.freedesktop.systemd1.manage-units", "orchestra.service", "try-restart", "kesha", None),
        # Wrong actions:
        ("org.freedesktop.systemd1.reload-daemon", "orchestra.service", "restart", "kesha", None),
        ("org.freedesktop.systemd1.manage-unit-files", "orchestra.service", "restart", "kesha", None),
        # Wrong users:
        ("org.freedesktop.systemd1.manage-units", "orchestra.service", "restart", "root", None),
        ("org.freedesktop.systemd1.manage-units", "orchestra.service", "restart", "www-data", None),
        ("org.freedesktop.systemd1.manage-units", "orchestra.service", "restart", "", None),
    ]

    harness = r"""
const fs = require("fs");
const vm = require("vm");
const rulePath = process.argv[1];
const cases = JSON.parse(process.argv[2]);
const rules = [];
const sandbox = {
  polkit: {
    Result: { YES: "yes", NO: "no", AUTH_ADMIN: "auth_admin", NOT_HANDLED: null },
    addRule(fn) { rules.push(fn); },
    addAdminRule() { throw new Error("addAdminRule forbidden"); },
  },
};
vm.runInNewContext(fs.readFileSync(rulePath, "utf8"), sandbox, { filename: rulePath });
if (rules.length !== 1) throw new Error("expected exactly 1 rule, got " + rules.length);
const results = cases.map(([id, unit, verb, user]) => {
  const action = { id, lookup(k) { return k === "unit" ? unit : k === "verb" ? verb : undefined; } };
  const subject = { user };
  const r = rules[0](action, subject);
  return r === undefined ? null : r;
});
process.stdout.write(JSON.stringify(results));
"""
    proc = subprocess.run(
        [node, "-e", harness, str(POLKIT_RULE_PATH), json.dumps(cases)],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    actual = json.loads(proc.stdout)
    expected = [case[4] for case in cases]
    assert actual == expected


# ── Async unit tests for planned restart fast path & fallback ──


def _enable_systemd_env(monkeypatch, *, unit: str | None = None, toggle: str | None = "1"):
    monkeypatch.setenv("INVOCATION_ID", "0123456789abcdef0123456789abcdef")
    monkeypatch.delenv("SYSTEMD_EXEC_PID", raising=False)
    monkeypatch.delenv("LISTEN_PID", raising=False)
    if toggle is None:
        monkeypatch.delenv("ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL", raising=False)
    else:
        monkeypatch.setenv("ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL", toggle)
    if unit is None:
        monkeypatch.delenv("ORCHESTRA_SYSTEMD_UNIT", raising=False)
    else:
        monkeypatch.setenv("ORCHESTRA_SYSTEMD_UNIT", unit)


@pytest.mark.asyncio
async def test_systemctl_success_dispatches_no_block_and_skips_sigint(monkeypatch, caplog):
    from app.routes import system

    _enable_systemd_env(monkeypatch)
    fake_proc = _FakeProcess(returncode=0)
    captured = {}

    async def fake_exec(*argv, **kwargs):
        captured["argv"] = list(argv)
        captured["kwargs"] = kwargs
        return fake_proc

    kill = MagicMock()
    monkeypatch.setattr(system.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(system.os, "kill", kill)
    monkeypatch.setattr(system, "_RESPONSE_FLUSH_PAUSE_S", 0)
    monkeypatch.setattr("app.live_broker.broker.close_subscribers", MagicMock())

    with caplog.at_level(logging.INFO, logger="orchestra.system"):
        result = await system._signal_restart_after_response()

    assert result == {"ok": True, "method": "systemctl"}
    assert captured["argv"] == [
        "systemctl",
        "--no-ask-password",
        "restart",
        "--no-block",
        "orchestra.service",
    ]
    assert captured["kwargs"]["stdin"] == asyncio.subprocess.DEVNULL
    assert captured["kwargs"]["stdout"] == asyncio.subprocess.PIPE
    assert captured["kwargs"]["stderr"] == asyncio.subprocess.PIPE
    kill.assert_not_called()
    assert any("planned restart dispatched via systemctl restart --no-block" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_systemctl_failure_falls_back_to_sigint(monkeypatch, caplog):
    from app.routes import system

    _enable_systemd_env(monkeypatch)
    fake_proc = _FakeProcess(
        returncode=1,
        stderr=b"Failed to restart orchestra.service: Interactive authentication required.\n",
    )
    exec_mock = AsyncMock(return_value=fake_proc)
    kill = MagicMock()
    monkeypatch.setattr(system.asyncio, "create_subprocess_exec", exec_mock)
    monkeypatch.setattr(system.os, "kill", kill)
    monkeypatch.setattr(system, "_RESPONSE_FLUSH_PAUSE_S", 0)
    monkeypatch.setattr("app.live_broker.broker.close_subscribers", MagicMock())

    with caplog.at_level(logging.WARNING, logger="orchestra.system"):
        result = await system._signal_restart_after_response()

    assert result == {"ok": True, "method": "sigint"}
    exec_mock.assert_awaited_once()
    kill.assert_called_once_with(os.getpid(), signal.SIGINT)
    warn_text = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    assert "rc=1" in warn_text
    assert "Interactive authentication required" in warn_text


@pytest.mark.asyncio
@pytest.mark.parametrize("ignore_terminate", [False, True])
async def test_systemctl_timeout_cleans_up_subprocess_and_falls_back_to_sigint(
    monkeypatch, caplog, ignore_terminate
):
    from app.routes import system

    _enable_systemd_env(monkeypatch)
    fake_proc = _FakeProcess(hang=True, ignore_terminate=ignore_terminate)
    exec_mock = AsyncMock(return_value=fake_proc)
    kill = MagicMock()
    monkeypatch.setattr(system.asyncio, "create_subprocess_exec", exec_mock)
    monkeypatch.setattr(system.os, "kill", kill)
    monkeypatch.setattr(system, "PLANNED_RESTART_SYSTEMCTL_TIMEOUT_S", 0.02)
    monkeypatch.setattr(system, "_SYSTEMCTL_TERMINATE_GRACE_S", 0.02)
    monkeypatch.setattr(system, "_RESPONSE_FLUSH_PAUSE_S", 0)
    monkeypatch.setattr("app.live_broker.broker.close_subscribers", MagicMock())

    with caplog.at_level(logging.WARNING, logger="orchestra.system"):
        result = await system._signal_restart_after_response()

    assert result == {"ok": True, "method": "sigint"}
    assert fake_proc.terminated is True
    assert fake_proc.killed is ignore_terminate
    assert fake_proc.waited is True
    kill.assert_called_once_with(os.getpid(), signal.SIGINT)
    assert any("timed out" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


@pytest.mark.asyncio
async def test_systemctl_missing_binary_falls_back_to_sigint(monkeypatch, caplog):
    from app.routes import system

    _enable_systemd_env(monkeypatch)
    exec_mock = AsyncMock(side_effect=FileNotFoundError("systemctl"))
    kill = MagicMock()
    monkeypatch.setattr(system.asyncio, "create_subprocess_exec", exec_mock)
    monkeypatch.setattr(system.os, "kill", kill)
    monkeypatch.setattr(system, "_RESPONSE_FLUSH_PAUSE_S", 0)
    monkeypatch.setattr("app.live_broker.broker.close_subscribers", MagicMock())

    with caplog.at_level(logging.WARNING, logger="orchestra.system"):
        result = await system._signal_restart_after_response()

    assert result == {"ok": True, "method": "sigint"}
    kill.assert_called_once_with(os.getpid(), signal.SIGINT)
    assert any("systemctl not found" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "toggle,invocation_id,expected_reason",
    [
        ("0", "0123456789abcdef", "ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL"),
        ("false", "0123456789abcdef", "ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL"),
        ("1", None, "INVOCATION_ID unset"),
        (None, None, "INVOCATION_ID unset"),
    ],
)
async def test_env_toggle_zero_or_missing_invocation_id_skips_systemctl(
    monkeypatch, caplog, toggle, invocation_id, expected_reason
):
    from app.routes import system

    monkeypatch.delenv("SYSTEMD_EXEC_PID", raising=False)
    monkeypatch.delenv("LISTEN_PID", raising=False)
    if toggle is None:
        monkeypatch.delenv("ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL", raising=False)
    else:
        monkeypatch.setenv("ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL", toggle)
    if invocation_id is None:
        monkeypatch.delenv("INVOCATION_ID", raising=False)
    else:
        monkeypatch.setenv("INVOCATION_ID", invocation_id)

    exec_mock = AsyncMock()
    kill = MagicMock()
    monkeypatch.setattr(system.asyncio, "create_subprocess_exec", exec_mock)
    monkeypatch.setattr(system.os, "kill", kill)
    monkeypatch.setattr(system, "_RESPONSE_FLUSH_PAUSE_S", 0)
    monkeypatch.setattr("app.live_broker.broker.close_subscribers", MagicMock())

    with caplog.at_level(logging.WARNING, logger="orchestra.system"):
        result = await system._signal_restart_after_response()

    assert result == {"ok": True, "method": "sigint"}
    exec_mock.assert_not_awaited()
    kill.assert_called_once_with(os.getpid(), signal.SIGINT)
    assert any(expected_reason in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


@pytest.mark.asyncio
async def test_default_enabled_under_live_systemd_without_explicit_toggle(monkeypatch):
    from app.routes import system

    # Simulate production systemd process (no PYTEST_CURRENT_TEST, toggle unset, INVOCATION_ID set).
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    _enable_systemd_env(monkeypatch, toggle=None)
    monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
    monkeypatch.setenv("LISTEN_PID", str(os.getpid()))

    exec_mock = AsyncMock(return_value=_FakeProcess(returncode=0))
    kill = MagicMock()
    monkeypatch.setattr(system.asyncio, "create_subprocess_exec", exec_mock)
    monkeypatch.setattr(system.os, "kill", kill)
    monkeypatch.setattr(system, "_RESPONSE_FLUSH_PAUSE_S", 0)
    monkeypatch.setattr("app.live_broker.broker.close_subscribers", MagicMock())

    result = await system._signal_restart_after_response()

    assert result == {"ok": True, "method": "systemctl"}
    exec_mock.assert_awaited_once()
    kill.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra_env",
    [
        # merge_test_gate leaks INVOCATION_ID into pytest without opt-in:
        {"INVOCATION_ID": "leaked-inv-id", "PYTEST_CURRENT_TEST": "tests/test_system_restart.py::x"},
        # Inherited SYSTEMD_EXEC_PID from parent orchestra.service:
        {"INVOCATION_ID": "parent-inv", "SYSTEMD_EXEC_PID": "1", "ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL": "1"},
        # Inherited LISTEN_PID from parent orchestra.service:
        {"INVOCATION_ID": "parent-inv", "LISTEN_PID": "1", "ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL": "1"},
    ],
)
async def test_inherited_systemd_env_never_restarts_parent_service(monkeypatch, extra_env):
    from app.routes import system

    for key in ("INVOCATION_ID", "SYSTEMD_EXEC_PID", "LISTEN_PID", "ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in extra_env.items():
        monkeypatch.setenv(key, value)

    exec_mock = AsyncMock()
    kill = MagicMock()
    monkeypatch.setattr(system.asyncio, "create_subprocess_exec", exec_mock)
    monkeypatch.setattr(system.os, "kill", kill)
    monkeypatch.setattr(system, "_RESPONSE_FLUSH_PAUSE_S", 0)
    monkeypatch.setattr("app.live_broker.broker.close_subscribers", MagicMock())

    result = await system._signal_restart_after_response()

    assert result == {"ok": True, "method": "sigint"}
    exec_mock.assert_not_awaited()
    kill.assert_called_once_with(os.getpid(), signal.SIGINT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_unit",
    [
        "orchestra.socket",
        "../orchestra.service",
        "-flag.service",
        "orchestra.service; id",
        "*.service",
        "orchestra.service\nfoo.service",
        "bad unit.service",
        ".service",
    ],
)
async def test_invalid_unit_name_rejected_and_falls_back_to_sigint(monkeypatch, caplog, bad_unit):
    from app.routes import system

    _enable_systemd_env(monkeypatch, unit=bad_unit)
    exec_mock = AsyncMock()
    kill = MagicMock()
    monkeypatch.setattr(system.asyncio, "create_subprocess_exec", exec_mock)
    monkeypatch.setattr(system.os, "kill", kill)
    monkeypatch.setattr(system, "_RESPONSE_FLUSH_PAUSE_S", 0)
    monkeypatch.setattr("app.live_broker.broker.close_subscribers", MagicMock())

    with caplog.at_level(logging.WARNING, logger="orchestra.system"):
        result = await system._signal_restart_after_response()

    assert result == {"ok": True, "method": "sigint"}
    exec_mock.assert_not_awaited()
    kill.assert_called_once_with(os.getpid(), signal.SIGINT)
    assert any("invalid ORCHESTRA_SYSTEMD_UNIT" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_custom_valid_unit_name_passed_to_systemctl(monkeypatch):
    from app.routes import system

    _enable_systemd_env(monkeypatch, unit="orchestra_canary@1.service")
    captured = {}

    async def fake_exec(*argv, **_kwargs):
        captured["argv"] = list(argv)
        return _FakeProcess(returncode=0)

    kill = MagicMock()
    monkeypatch.setattr(system.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(system.os, "kill", kill)
    monkeypatch.setattr(system, "_RESPONSE_FLUSH_PAUSE_S", 0)
    monkeypatch.setattr("app.live_broker.broker.close_subscribers", MagicMock())

    result = await system._signal_restart_after_response()

    assert result == {"ok": True, "method": "systemctl"}
    assert captured["argv"] == [
        "systemctl",
        "--no-ask-password",
        "restart",
        "--no-block",
        "orchestra_canary@1.service",
    ]
    kill.assert_not_called()


# ── End-to-end commit barrier & ordering tests ──


@pytest.mark.asyncio
async def test_restart_commit_barriers_complete_before_systemctl_dispatch(monkeypatch):
    """_do_restart_service() barriers and broker close must all complete before systemctl runs."""
    from fastapi import BackgroundTasks
    from app import db, main as app_main
    from app.routes import system

    _enable_systemd_env(monkeypatch)
    order: list[str] = []

    async def fake_durable():
        order.append("durable_state")
        return {"ok": True}

    async def fake_record(_outcome):
        order.append("record")
        return None

    def fake_guard():
        order.append("guard")

    def fake_wake(payload):
        order.append("wake")
        return payload

    def fake_broker_close():
        order.append("broker")

    async def fake_exec(*argv, **_kwargs):
        order.append(f"systemctl:{argv[-1]}")
        return _FakeProcess(returncode=0)

    kill = MagicMock(side_effect=lambda *_a: order.append("sigint"))

    monkeypatch.setattr(system, "_RESPONSE_FLUSH_PAUSE_S", 0)
    monkeypatch.setattr(system, "_drain_sessions", lambda: [])
    monkeypatch.setattr(app_main, "drain_mutating_requests", AsyncMock(return_value=True))
    monkeypatch.setattr(app_main, "inflight_mutating_count", lambda: 0)
    monkeypatch.setattr(system, "_drain_restart_durable_state", fake_durable)
    monkeypatch.setattr(system, "_record_restart_outcome_bounded", fake_record)
    monkeypatch.setattr(system, "_arm_supervisor_exit_guard", fake_guard)
    monkeypatch.setattr(system, "_reopen_admission_if_still_alive", AsyncMock())
    monkeypatch.setattr(db, "save_restart_orchestra_wake", fake_wake)
    monkeypatch.setattr("app.live_broker.broker.close_subscribers", fake_broker_close)
    monkeypatch.setattr(system.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(system.os, "kill", kill)

    background = BackgroundTasks()
    response = await system.restart_server(
        background,
        wake_request={"session_id": "root", "session_name": "Orchestra-orchestrator", "scope": "/repo", "reason": "pr1d"},
    )

    # HTTP response returns after preparation + wake marker, BEFORE systemctl runs.
    assert response["ok"] is True and response["scheduled"] is True and response["wake_scheduled"] is True
    assert order == ["durable_state", "record", "guard", "wake"]

    # After HTTP response flushes, BackgroundTasks closes subscribers and dispatches systemctl.
    await background()
    assert order == [
        "durable_state",
        "record",
        "guard",
        "wake",
        "broker",
        "systemctl:orchestra.service",
    ]
    kill.assert_not_called()


def test_startup_rollback_guard_ignores_planned_restart_after_ready(tmp_path):
    """V-1383 compatibility: planned restart happens after phase='ready', so failed() is a no-op."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "startup_rollback_under_test", REPO_ROOT / "scripts" / "startup_rollback.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    marker_path = tmp_path / "attempt.json"
    mod.save_marker(
        marker_path,
        {
            "invocation": "inv-planned-1",
            "phase": "ready",
            "head": "deadbeef",
            "branch": "refs/heads/main",
            "clean": True,
            "tag_oid": "deadbeef",
            "known_good": "deadbeef",
        },
    )
    # Even if systemd ever reported a failure result on a post-ready planned stop,
    # startup_rollback.failed() returns early without touching git or raising.
    mod.failed(tmp_path, marker_path, "inv-planned-1", "success")
    mod.failed(tmp_path, marker_path, "inv-planned-1", "signal")
