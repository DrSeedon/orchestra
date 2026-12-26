"""Offline startup failures through AcpProfile.start and its normal cleanup."""
import asyncio
import errno
import json
import logging
from unittest.mock import AsyncMock

import pytest

from app import antigravity_acp as acp, antigravity_auth as auth, backend_antigravity as backend, db

pytestmark = pytest.mark.asyncio
_GENERIC = "ACP startup failed; operator recovery required"
_PRIVATE = '{"token":"fixture-token","proxy":"fixture-proxy","account":"fixture-account"}'
_BACKUP = "Unresolved legacy credential backup; operator action required"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(backend, "ANTIGRAVITY_AUTH_HOME", tmp_path / "unused")
    monkeypatch.setattr(backend, "cli_environment", lambda home: {})
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=pytest.fail))
    home = tmp_path / "fixture-home"
    store = home / ".gemini/antigravity-acp"
    store.mkdir(parents=True)
    (store / "settings.json").write_text('{"useG1Credits":false}')
    (store / "antigravity-oauth-token").write_text(_PRIVATE)
    config = home / ".gemini/config"
    config.mkdir()
    (config / "config.json").write_text('{"userSettings":{"useAiCredits":false}}')
    return home


def check_warnings(caplog, profile, expected=None):
    records = [r for r in caplog.records if r.name == acp.__name__ and r.levelno == logging.WARNING]
    assert records[-1].getMessage().startswith("ACP profile close ")
    assert [r.getMessage() for r in records[:-1]] == ([expected] if expected else [])
    assert all(r.exc_info is None and not r.stack_info for r in records)
    for marker in ("fixture-", str(profile.home), "Traceback"):
        assert marker not in caplog.text
        assert marker not in repr([r.args for r in records])
    assert profile._lock_fd is None
    assert profile._cleanup_task.done()


async def test_real_store_rejects_noncanonical_link(home, caplog):
    legacy = home / auth.TOKEN_RELATIVE_PATH
    legacy.parent.mkdir()
    legacy.symlink_to(home / "fixture-elsewhere")
    profile = acp.AcpProfile(home)
    with pytest.raises(acp.AcpError) as caught:
        await profile.start()
    assert str(caught.value) == profile.failure == _GENERIC
    check_warnings(caplog, profile, "ACP startup failed type=ValueError reason="
                   "CLI credential link points outside canonical ACP store")


@pytest.mark.parametrize("error, expected", [
    (ValueError(_BACKUP), _BACKUP),
    (ValueError("Invalid Antigravity credential evidence"), "Invalid Antigravity credential evidence"),
    (ValueError("Antigravity credential generations differ"), "Antigravity credential generations differ"),
    (ValueError(_BACKUP + "\n" + _PRIVATE), "token_store"),
    (ValueError(_BACKUP, _PRIVATE), "token_store"),
    (ValueError({"fixture-token": _PRIVATE}), "token_store"),
])
async def test_only_exact_store_errors_are_disclosed(home, monkeypatch, caplog, error, expected):
    def fail(_home):
        raise error

    monkeypatch.setattr(auth, "prepare_acp_token_store", fail)
    profile = acp.AcpProfile(home)
    with pytest.raises(acp.AcpError) as caught:
        await profile.start()
    assert str(caught.value) == profile.failure == _GENERIC
    check_warnings(caplog, profile, f"ACP startup failed type=ValueError reason={expected}")


async def test_spawn_errno_without_path_or_message(home, monkeypatch, caplog):
    error = PermissionError(errno.EACCES, _PRIVATE, str(home))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=error))
    profile = acp.AcpProfile(home)
    with pytest.raises(acp.AcpError) as caught:
        await profile.start()
    assert str(caught.value) == profile.failure == _GENERIC
    check_warnings(caplog, profile, f"ACP startup failed type=PermissionError reason=spawn errno={errno.EACCES} (EACCES)")


@pytest.mark.parametrize("error, kind", [
    (json.JSONDecodeError(_PRIVATE, _PRIVATE, 0), "JSONDecodeError"),
    (type("fixture-account", (RuntimeError,), {})(_PRIVATE), "RuntimeError"),
    (OSError("fixture-proxy", _PRIVATE), "OSError"),
])
async def test_unknown_failure_keeps_only_stage_and_safe_type(home, caplog, error, kind):
    profile = acp.AcpProfile(home)
    with pytest.raises(acp.AcpError) as caught:
        await profile.start(before_spawn=AsyncMock(side_effect=error))
    assert str(caught.value) == profile.failure == _GENERIC
    check_warnings(caplog, profile, f"ACP startup failed type={kind} reason=before_spawn")


async def test_cancellation_keeps_existing_cleanup_and_wrapper(home, caplog):
    profile = acp.AcpProfile(home)
    with pytest.raises(acp.AcpError) as caught:
        await profile.start(before_spawn=AsyncMock(side_effect=asyncio.CancelledError(_PRIVATE)))
    assert not isinstance(caught.value, acp.AcpShutdown)
    assert str(caught.value) == profile.failure == _GENERIC
    check_warnings(caplog, profile)


async def test_cancellation_during_shutdown_raises_acp_shutdown(home, caplog):
    profile = acp.AcpProfile(home)

    async def shutdown_and_cancel():
        profile._shutdown = True
        raise asyncio.CancelledError(_PRIVATE)

    with pytest.raises(acp.AcpShutdown) as caught:
        await profile.start(before_spawn=shutdown_and_cancel)
    assert isinstance(caught.value, acp.AcpError)
    assert str(caught.value) == profile.failure == _GENERIC
    check_warnings(caplog, profile)


async def test_relay_rejection_preserves_exception_and_cooldown(home, caplog, monkeypatch):
    monkeypatch.setattr(backend, "_ensure_relay_profile", lambda home: None)
    profile = acp.AcpProfile(home, relay_spec={})
    error = acp.AcpRelayOAuthError("fixture-generation")
    with pytest.raises(acp.AcpRelayOAuthError) as caught:
        await profile.start(before_spawn=AsyncMock(side_effect=error))
    assert caught.value is error
    assert profile._relay_restart_after > profile.loop.time()
    check_warnings(caplog, profile)
