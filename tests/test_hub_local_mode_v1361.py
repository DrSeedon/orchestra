"""Unit tests for V-1361 local t3-vps mode (HubSsh local transport & HTTP relay pool)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app import hub_pool
from app import hub_workspace as hw

_REAL_FETCH_RELAY_LIMITS = hub_pool._fetch_relay_limits


@pytest.fixture(autouse=True)
def _stable_worker_quota(monkeypatch):
    monkeypatch.setattr(hub_pool, "_fetch_relay_limits", _REAL_FETCH_RELAY_LIMITS)


class _FakeResponse:
    def __init__(self, status_code: int, payload: object = None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def test_hub_pool_http_relay_base_success_and_redaction(monkeypatch):
    seen: dict = {}

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            seen["client_kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, url: str):
            seen["url"] = url
            return _FakeResponse(
                200,
                {
                    "providers": {
                        "codex": {
                            "active_id": "acct-secret-1",
                            "ids": [
                                {
                                    "id": "acct-secret-1",
                                    "email": "hidden@example.invalid",
                                    "creds_loaded": True,
                                    "rejected": False,
                                    "windows": [
                                        {"kind": "five_hour", "label": "5h", "used_pct": 12.5, "window_minutes": 300}
                                    ],
                                }
                            ],
                        }
                    }
                },
            )

    monkeypatch.setenv("ORCHESTRA_HUB_RELAY_BASE", "http://127.0.0.1:18180/")
    monkeypatch.setattr(hub_pool.httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(
        hub_pool.HubSsh,
        "from_env",
        classmethod(lambda cls: (_ for _ in ()).throw(AssertionError("SSH must not be called"))),
    )
    hub_pool._cache.update(payload=None, ts=0.0, ttl=0.0)

    pool = asyncio.run(hub_pool._fetch_relay_limits())
    assert seen["client_kwargs"]["trust_env"] is False
    assert seen["url"] == "http://127.0.0.1:18180/relay/limits"
    assert pool["available"] is True
    assert pool["providers"]["codex"]["usable"] == 1
    dumped = json.dumps(pool)
    assert "acct-secret-1" not in dumped and "hidden@example.invalid" not in dumped


@pytest.mark.parametrize(
    "outcome,expected_reason",
    [
        (httpx.ConnectError("refused"), "unreachable"),
        (_FakeResponse(502, {}), "bad_response"),
        (_FakeResponse(200, ValueError("bad json")), "bad_response"),
        (_FakeResponse(200, {"unexpected": True}), "bad_response"),
    ],
)
def test_hub_pool_http_relay_base_error_states(monkeypatch, outcome, expected_reason):
    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, url: str):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    monkeypatch.setenv("ORCHESTRA_HUB_RELAY_BASE", "http://127.0.0.1:18180")
    monkeypatch.setattr(hub_pool.httpx, "AsyncClient", _FakeAsyncClient)

    pool = asyncio.run(hub_pool._fetch_relay_limits())
    assert pool["available"] is False
    assert pool["reason"] == expected_reason


def test_hub_ssh_from_env_local_flag_and_target(monkeypatch, tmp_path):
    monkeypatch.delenv("ORCHESTRA_HUB_SSH", raising=False)
    monkeypatch.delenv("ORCHESTRA_HUB_SSH_KEY", raising=False)
    monkeypatch.delenv("ORCHESTRA_HUB_WORKSPACE_ROOT", raising=False)
    monkeypatch.setenv("ORCHESTRA_HUB_LOCAL", "1")
    monkeypatch.setenv("ORCHESTRA_HUB_BASE_DIR", str(tmp_path / "workspaces"))

    hub = hw.HubSsh.from_env()
    assert hub is not None
    assert hub.is_local is True
    assert hub.workspace_root == str(tmp_path / "workspaces")
    assert hub._argv("echo hi") == ["/bin/sh", "-c", "echo hi"]

    monkeypatch.delenv("ORCHESTRA_HUB_LOCAL", raising=False)
    monkeypatch.setenv("ORCHESTRA_HUB_SSH", "local")
    monkeypatch.setenv("ORCHESTRA_HUB_WORKSPACE_ROOT", str(tmp_path / "ws-root"))
    hub2 = hw.HubSsh.from_env()
    assert hub2 is not None
    assert hub2.is_local is True
    assert hub2.workspace_root == str(tmp_path / "ws-root")


def test_hub_ssh_local_roundtrip_put_prompt_get_remove(tmp_path):
    ws_root = tmp_path / "t3-vps-ws" / "orchestra-ws" / "vps"
    src_repo = tmp_path / "src"
    src_repo.mkdir(parents=True)
    (src_repo / "hello.txt").write_text("hello world\n", encoding="utf-8")
    (src_repo / ".env").write_text("API_KEY=supersecretvalue123456\n", encoding="utf-8")

    hub = hw.HubSsh("local", "", str(ws_root))
    ws_id = "hub-0123456789abcdef"

    async def scenario():
        remote_dir = await hub.dir_for(ws_id)
        assert remote_dir == f"{ws_root}/{ws_id}"
        await hub.assert_fresh_target(remote_dir)

        plan = hw.plan_upload(src_repo, known=["supersecretvalue123456"])
        assert "hello.txt" in plan.manifest
        assert ".env" not in plan.manifest

        tar_up = tmp_path / "up.tar"
        hw.write_tar(src_repo, sorted(plan.manifest), tar_up, known=["supersecretvalue123456"])
        await hub.put(remote_dir, tar_up)
        assert (Path(remote_dir) / "hello.txt").read_text(encoding="utf-8") == "hello world\n"
        assert not (Path(remote_dir) / ".env").exists()

        prompt_rel = await hub.put_prompt(remote_dir, b"Solve the task", tmp_path)
        assert (Path(remote_dir) / prompt_rel).read_bytes() == b"Solve the task"

        # Simulate worker edit
        (Path(remote_dir) / "hello.txt").write_text("edited by worker\n", encoding="utf-8")
        tar_down = tmp_path / "down.tar"
        await hub.get(remote_dir, tar_down)
        assert tar_down.stat().st_size > 0

        listed = await hub.list_workspaces()
        assert [item[0] for item in listed] == [ws_id]

        await hub.remove(remote_dir)
        assert not Path(remote_dir).exists()

    asyncio.run(scenario())
