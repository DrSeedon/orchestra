"""Offline regression tests for quota refreshes and the shared ACP token store."""
import asyncio
import fcntl
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app import antigravity_acp, antigravity_auth, backend_antigravity, provider_accounts, provider_safety


CANONICAL = Path(".gemini/antigravity-acp/antigravity-oauth-token")
LEGACY = antigravity_auth.TOKEN_RELATIVE_PATH
WRITER_LOCK = Path(".gemini/.orchestra-vendor-writer.lock")
ACP_LOCK = Path(".orchestra-acp.lock")


def _make_home(home, identity):
    token = {
        "auth_method": "synthetic",
        "id_token_email": f"{identity}@example.invalid",
        "token": {
            "refresh_token": f"synthetic-{identity}",
            "access_token": "synthetic-initial",
            "expiry": "2030-01-01T00:00:00Z",
        },
    }
    antigravity_auth.atomic_private_write(home / CANONICAL, json.dumps(token).encode())
    antigravity_auth.ensure_credits_disabled(home)
    antigravity_auth.atomic_private_write(
        (home / CANONICAL).with_name("settings.json"), b'{"useG1Credits":false}',
    )
    antigravity_auth.prepare_acp_token_store(home)
    return home


@pytest.fixture
def quota_cli(tmp_path, monkeypatch):
    home = _make_home(tmp_path / "personal", "personal")
    cli = tmp_path / "fake-quota"
    cli.write_text(f"#!{sys.executable}\n" + """\
import fcntl
import json
import os
import sys
import time
from pathlib import Path

legacy = Path(".gemini/antigravity-cli/antigravity-oauth-token")
mode = Path("mode")
mode = mode.read_text() if mode.exists() else "success"
with Path(".gemini/.orchestra-vendor-writer.lock").open("a") as writer:
    fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if sys.argv[1] == "acp":
        assert legacy.is_symlink()
        assert json.loads(legacy.read_text())["token"]["access_token"] == "synthetic-refreshed"
        for line in sys.stdin:
            request = json.loads(line)
            if "id" in request:
                print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                                  "result": {"protocolVersion": 1}}), flush=True)
        sys.exit(0)
    assert sys.argv[1:] == ["--print", "/quota", "--output-format", "json"]
    if Path(".orchestra-acp.lock").exists():
        with Path(".orchestra-acp.lock").open("a") as acp:
            try:
                fcntl.flock(acp, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("ACP lifetime lock was released")
    assert legacy.is_symlink()
    token = json.loads(legacy.read_text())
    token["token"].update(access_token="synthetic-refreshed", expiry="2030-01-02T00:00:00Z")
    if mode == "mismatch":
        token["token"]["refresh_token"] = "synthetic-other-account"
    staged = legacy.with_name("fake-refresh")
    staged.write_text(json.dumps(token))
    os.replace(staged, legacy)
    if mode == "wait":
        time.sleep(30)
    if mode == "error":
        sys.exit(2)
    print(json.dumps({"status": "SUCCESS", "command": {"data": {"groups": [
        {"buckets": [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.6}]}
    ]}}}))
""")
    cli.chmod(0o700)
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_BIN", str(cli))
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", home)
    egress = AsyncMock()
    monkeypatch.setattr(provider_safety, "verify_provider_egress", egress)
    return home, cli, egress


def _assert_refreshed(home):
    assert (home / LEGACY).is_symlink()
    assert (home / LEGACY).resolve() == home / CANONICAL
    assert json.loads((home / CANONICAL).read_text())["token"]["access_token"] == "synthetic-refreshed"


@pytest.mark.asyncio
async def test_shared_quota_repairs_each_atomic_refresh_and_next_acp_starts(quota_cli):
    home, cli, egress = quota_cli
    # Also exercise a detached token left behind before the probe begins.
    detached = home / LEGACY.with_name("before-quota")
    token = json.loads((home / CANONICAL).read_text())
    token["token"].update(access_token="synthetic-prior", expiry="2030-01-01T01:00:00Z")
    detached.write_text(json.dumps(token))
    os.replace(detached, home / LEGACY)

    weekly, _ = await backend_antigravity.probe_antigravity_quota(allow_external=True)
    assert weekly["gemini-weekly"]["remaining_fraction"] == 0.6
    _assert_refreshed(home)
    egress.assert_awaited_once()
    owner = antigravity_acp.get_profile(home)
    try:
        await owner.start(executable=str(cli))
        assert owner.process.returncode is None
    finally:
        await owner.close("synthetic ACP check complete")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["error", "cancel", "timeout"])
async def test_shared_quota_repairs_after_unsuccessful_command(quota_cli, monkeypatch, mode):
    home, _, _ = quota_cli
    (home / "mode").write_text("error" if mode == "error" else "wait")
    if mode == "error":
        with pytest.raises(RuntimeError, match="returned no report"):
            await backend_antigravity.probe_antigravity_quota()
    elif mode == "timeout":
        monkeypatch.setattr(backend_antigravity, "_QUOTA_COMMAND_TIMEOUT", 0.5)
        with pytest.raises(TimeoutError):
            await backend_antigravity.probe_antigravity_quota()
    else:
        task = asyncio.create_task(backend_antigravity.probe_antigravity_quota())
        async with asyncio.timeout(3):
            while (home / LEGACY).is_symlink():
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    _assert_refreshed(home)


@pytest.mark.asyncio
async def test_shared_quota_mismatch_stops_publication_and_next_launch(quota_cli, caplog):
    home, _, egress = quota_cli
    original = (home / CANONICAL).read_bytes()
    (home / "mode").write_text("mismatch")
    for _ in range(2):
        with pytest.raises(ValueError) as error:
            await backend_antigravity.probe_antigravity_quota()
        assert "synthetic-other-account" not in str(error.value)
    assert "synthetic-other-account" not in caplog.text
    assert (home / CANONICAL).read_bytes() == original
    assert not (home / LEGACY).is_symlink()
    egress.assert_awaited_once()  # The second attempt failed before launching.


@pytest.mark.asyncio
async def test_temporary_probes_discard_their_refresh_and_leave_sources_read_only(
    quota_cli, tmp_path, monkeypatch,
):
    home, _, egress = quota_cli
    isolated = _make_home(tmp_path / "isolated", "isolated")
    registry = tmp_path / "provider_accounts.json"
    registry.write_text(json.dumps({"accounts": {"synthetic-account": {
        "provider": "antigravity",
        "display_name": "Synthetic",
        "auth_home": str(isolated),
        "proxy_url": "http://127.0.0.1:8080",
    }}}))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(registry))
    account = provider_accounts.get_provider_account("synthetic-account")
    assert account is not None
    snapshots = {root: (root / CANONICAL).read_bytes() for root in (home, isolated)}
    with (home / ACP_LOCK).open("a") as active_profile:
        fcntl.flock(active_profile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        weekly, _ = await backend_antigravity.probe_antigravity_quota()
        assert weekly["gemini-weekly"]["remaining_fraction"] == 0.6
    result = await backend_antigravity.probe_isolated_antigravity_quota(account)
    assert result["seven_day"]["utilization"] == 40
    for root, snapshot in snapshots.items():
        assert (root / CANONICAL).read_bytes() == snapshot
        assert (root / LEGACY).resolve() == root / CANONICAL
    assert not (isolated / ACP_LOCK).exists()
    assert egress.await_args.kwargs["proxy_url"] == account.proxy_url
    assert egress.await_args.kwargs["require_residential_proxy"] is True
    assert all(not Path(call.kwargs["env"]["HOME"]).exists() for call in egress.await_args_list)


@pytest.mark.asyncio
async def test_direct_personal_and_isolated_probe_helpers_repair_their_own_home(quota_cli, tmp_path):
    home, _, _ = quota_cli
    await backend_antigravity._run_antigravity_quota_probe(home)
    _assert_refreshed(home)

    source = _make_home(tmp_path / "source", "isolated")
    snapshot = (source / CANONICAL).read_bytes()
    copy_home = tmp_path / "disposable"
    copy_home.mkdir()
    backend_antigravity._prepare_isolated_quota_home(source, copy_home)
    account = provider_accounts.ProviderAccount(
        "synthetic-account", "antigravity", "Synthetic", str(source),
        proxy_url="http://127.0.0.1:8080",
    )
    await backend_antigravity._run_isolated_antigravity_quota_probe(account, copy_home)
    _assert_refreshed(copy_home)
    with pytest.raises(RuntimeError, match="separate temporary profile"):
        await backend_antigravity._run_isolated_antigravity_quota_probe(account, source)
    assert (source / CANONICAL).read_bytes() == snapshot


@pytest.mark.asyncio
async def test_busy_vendor_writer_prevents_shared_launch(quota_cli):
    home, _, egress = quota_cli
    with (home / WRITER_LOCK).open("a") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            await backend_antigravity.probe_antigravity_quota()
    egress.assert_not_awaited()
    assert (home / LEGACY).is_symlink()
