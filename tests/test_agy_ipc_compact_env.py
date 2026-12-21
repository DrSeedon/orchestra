"""Exercise the standalone IPC boundary without running the vendor or worker tools."""
import array
import json
import os
import socket
import struct
from unittest.mock import Mock

import pytest

from deploy.bin import orchestra_agy_ipc as ipc


OPERATOR = "ORCHESTRA_AGY_AUTO_COMPACT_OVERRIDE"
VENDOR = "AGY_CLI_AUTO_COMPACT_OVERRIDE"


@pytest.fixture
def child_env(tmp_path, monkeypatch):
    marker = tmp_path / "ready"
    marker.write_text(json.dumps({"agy_gid": os.getgid()}))
    monkeypatch.setattr(ipc, "KILLSWITCH_READY_PATH", marker)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(tmp_path / "disabled.json"))
    monkeypatch.setenv(VENDOR, "300K")  # Never inherit the daemon's own setting.
    (tmp_path / ".gemini").mkdir()
    verify_proxy = Mock()
    monkeypatch.setattr(ipc, "_verify_proxy_chain", verify_proxy)
    popen = Mock()
    popen.return_value.wait.return_value = 0
    monkeypatch.setattr(ipc, "subprocess", Mock(Popen=popen))
    monkeypatch.setattr(ipc, "threading", Mock())  # No disconnect watcher for a fake PID.

    def run(handler, argv, env):
        request = {"argv": argv, "cwd": str(tmp_path), "env": {"HOME": str(tmp_path), **env}}
        body = json.dumps(request).encode()
        client, server = socket.socketpair()
        with client, server, open(os.devnull, "rb+") as stdio:
            rights = array.array("i", [stdio.fileno()] * 3)
            client.sendmsg([struct.pack("!I", len(body))], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)])
            client.sendall(body)
            handler(server, os.getuid(), os.getgid())
            assert ipc._recv_response(client) == {"ok": True, "rc": 0}
        if handler is ipc._handle_spawner_conn:
            verify_proxy.assert_called_once_with("http://127.0.0.1:18080")
        return popen.call_args.kwargs["env"]

    return run


@pytest.mark.parametrize("value", ["80K", "99K", "100K", "512K", "750K"])
def test_acp_forwards_only_validated_vendor_option(child_env, value):
    env = child_env(ipc._handle_spawner_conn, ["agy", "acp", "--disable-telemetry"], {
        VENDOR: value, OPERATOR: "400K", "AGY_CLI_OTHER": "ignored", "AGY_ACP_FORCE_FILE_STORAGE": "1",
    })
    assert env[VENDOR] == value
    assert OPERATOR not in env and "AGY_CLI_OTHER" not in env
    assert env["AGY_ACP_FORCE_FILE_STORAGE"] == "1"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:18080"


@pytest.mark.parametrize("extra", [
    {}, {OPERATOR: "80K"},
    *({VENDOR: value} for value in (
        None, True, 80000, ["80K"], {"value": "80K"}, "", "79K", "751K", "080K",
        "80k", "80000", "80.0K", "+80K", "-80K", " 80K", "80K ", "8\uff10K", "80K\n",
        "80K\nPATH=/tmp", "80K\x00", "80K;echo injected", "9" * 5000 + "K",
    )),
])
def test_acp_ignores_missing_or_invalid_override(child_env, extra):
    env = child_env(ipc._handle_spawner_conn, ["agy", "acp"], extra)
    assert VENDOR not in env and OPERATOR not in env


@pytest.mark.parametrize("args", [[], ["--version"], ["agents"], ["chat", "acp"], ["acp-extra"]])
def test_non_acp_never_receives_override(child_env, args):
    env = child_env(ipc._handle_spawner_conn, ["agy", *args], {VENDOR: "80K", OPERATOR: "80K"})
    assert VENDOR not in env and OPERATOR not in env


def test_tool_exec_strips_both_settings(child_env):
    env = child_env(ipc._handle_tool_conn, ["tool"], {VENDOR: "80K", OPERATOR: "80K", "KEEP": "1"})
    assert VENDOR not in env and OPERATOR not in env
    assert env["KEEP"] == "1"


def test_same_gid_tool_client_strips_both_settings(monkeypatch):
    monkeypatch.setattr(ipc, "sys", Mock(argv=["agy-clean-exec", "tool"]))
    monkeypatch.setattr(ipc, "pwd", Mock())
    ipc.pwd.getpwnam.return_value.pw_gid = os.getgid()
    caller_env = {VENDOR: "80K", OPERATOR: "80K", "KEEP": "1"}
    monkeypatch.setattr(ipc, "os", Mock(path=os.path, environ=caller_env))
    ipc.os.getgid.return_value = ipc.os.getegid.return_value = os.getgid()
    ipc.os.execvpe.side_effect = SystemExit(0)
    with pytest.raises(SystemExit):
        ipc.main()
    env = ipc.os.execvpe.call_args.args[2]
    assert VENDOR not in env and OPERATOR not in env
    assert env["KEEP"] == "1"
