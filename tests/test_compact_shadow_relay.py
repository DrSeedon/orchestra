"""Offline ACP and Linux sandbox coverage for compact shadow."""
import asyncio
import ctypes
import errno
import os
from pathlib import Path
import sys
import subprocess
import textwrap
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import compact_shadow_relay as relay


_FAKE_PEER = r"""
import json
import os
from pathlib import Path
import sys
import time

mode = sys.argv[2]
sid = "synthetic-session"
model = "gemini-helium-medium"
work = Path.cwd()

def send(**body):
    print(json.dumps({"jsonrpc": "2.0", **body}), flush=True)

def update(**body):
    send(method="session/update", params={"sessionId": sid, "update": body})

def selector(value):
    return {"configOptions": [{"id": "model", "category": "model",
            "currentValue": value, "options": [{"value": model}, {"value": "other"}]}]}

methods = iter(("initialize", "authenticate", "session/new",
                "session/set_config_option", "session/prompt"))
for raw in sys.stdin:
    frame = json.loads(raw)
    method, params = frame["method"], frame["params"]
    assert method == next(methods)
    if method != "session/prompt":
        assert list(work.iterdir()) == []
    if method == "initialize":
        assert params["clientCapabilities"] == {}
        assert "SYNTHETIC_SERVICE_VALUE" not in os.environ
        result = {"protocolVersion": 1, "authMethods": [{"id": "oauth-personal"}]}
    elif method == "authenticate":
        assert params == {"methodId": "oauth-personal"}
        result = {}
    elif method == "session/new":
        assert params["mcpServers"] == [] and params["cwd"] == str(work)
        disabled = params["_meta"]["antigravity"]["disabledTools"]
        assert "run_command" in disabled and "search_web" in disabled and "read_file" not in disabled
        result = {"sessionId": sid, **selector("other")}
    elif method == "session/set_config_option":
        assert params == {"sessionId": sid, "configId": "model", "value": model}
        result = selector("other" if mode == "wrong model" else model)
    else:
        assert params["sessionId"] == sid
        assert len(params["prompt"]) == 1
        prompt = params["prompt"][0]["text"]
        assert "synthetic evidence" not in prompt
        assert "20,000" in prompt
        update(sessionUpdate="config_option_update", **selector("other" if mode == "model drift" else model))
        if mode == "stall":
            child = os.fork()
            if child == 0:
                try:
                    os.setsid()
                except PermissionError:
                    time.sleep(30)
                sys.exit(0)
            (Path.home() / "prompted").write_text(str(child))
            time.sleep(30)
        for i, file in enumerate(sorted(work.iterdir())):
            assert file.name in prompt
            rows = file.read_text().removesuffix("\n").split("\n")
            numbered = "\n".join(f"{n}: {row}" for n, row in enumerate(rows, 1))
            proof = dict(toolCallId=str(i), status="completed", rawOutput=numbered)
            info = dict(kind="read", name="read_file", args={"Path": str(file)})
            if i == 0:
                if mode == "truncated":
                    proof["rawOutput"] = f"{len(rows)}: {rows[-1]}"
                if mode == "wrong tool":
                    info["name"] = "run_command"
                if mode == "outside file":
                    info["args"]["Path"] = "../" + file.name
                if mode == "reverse call":
                    send(id=123, method="fs/read_text_file", params={"path": "outside"})
                update(sessionUpdate="tool_call", **info, **proof)
            else:
                update(sessionUpdate="tool_call", **info, toolCallId=str(i), status="pending")
                update(sessionUpdate="tool_call_update", **proof)
        update(sessionUpdate="agent_thought_chunk", content={"type": "text", "text": "hide me"})
        update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Synthetic handoff."})
        result = {"stopReason": "end_turn"}
    send(id=frame["id"], result=result)
"""


@pytest.fixture(scope="module")
def linux_sandbox():
    if sys.platform != "linux" or not Path("/usr/bin/python3").is_file() or not Path("/dev/shm").is_dir():
        pytest.skip("Linux sandbox runtime unavailable")
    from app import compact_shadow_sandbox

    try:
        compact_shadow_sandbox._seccomp()
        if compact_shadow_sandbox._LIBC.syscall(444, 0, 0, 1) < 4:
            pytest.skip("Landlock ABI 4 unavailable")
    except (OSError, RuntimeError) as exc:
        pytest.skip(f"seccomp notification unavailable: {type(exc).__name__}")
    env = {"LANG": "C.UTF-8"}
    with subprocess.Popen(["/usr/bin/python3", "-IB", "-c", "input()"],
                          stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env=env) as peer:
        pidfd = os.pidfd_open(peer.pid)
        try:
            proof = compact_shadow_sandbox._LIBC.syscall(438, pidfd, 0, 0)
            if proof < 0:
                pytest.skip(f"sandbox pidfd_getfd unavailable: errno {ctypes.get_errno()}")
            os.close(proof)
        finally:
            os.close(pidfd)
            peer.communicate(b"offline\n", timeout=5)


@pytest.fixture
def offline_peer(tmp_path, monkeypatch, linux_sandbox):
    root = tmp_path / "runtime"
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "antigravity").touch(mode=0o700)
    harness = bin_dir / "localharness_external"
    harness.write_text(_FAKE_PEER)
    harness.chmod(0o700)
    monkeypatch.setenv("T3_VPS_ROOT", str(root))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("SYNTHETIC_SERVICE_VALUE", "omit-this")
    monkeypatch.setitem(sys.modules, "app.hub_pool", SimpleNamespace(
        hub_admission=AsyncMock(return_value=SimpleNamespace(state="available", provider="hub_antigravity")),
    ))
    launched = []
    real_launch = relay._launch

    def configure(mode):
        def launch(home, work):
            cmd, env = real_launch(home, work)
            launched.append(home)
            assert cmd[6] == str(bin_dir / "antigravity")
            assert cmd[-1] == "--cloud_code_endpoint=http://127.0.0.1:18180/p/antigravity"
            return [*cmd[:6], "/usr/bin/python3", "-IB", str(harness), "unused", mode], env

        monkeypatch.setattr(relay, "_launch", launch)
        return launched

    return configure


_FILES = {
    "chunk_001.md": "synthetic evidence",
    "USER_MESSAGES.md": "continue task DEMO-12",
    "EXTRACTED_CANDIDATES.md": "DEMO-12",
}


@pytest.mark.asyncio
async def test_one_sandboxed_acp_turn_and_both_completion_shapes(offline_peer):
    homes = offline_peer("success")
    thread = threading.get_ident()
    calls = []

    def authorize():
        calls.append(threading.get_ident())
        return True

    assert await relay.summarize(_FILES, authorize=authorize) == "Synthetic handoff."
    assert len(calls) == 2 and thread not in calls
    assert len(homes) == 1 and not homes[0].exists()
    sys.modules["app.hub_pool"].hub_admission.assert_awaited_once_with(
        "hub-gemini-4-helium", loopback_only=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [
    "truncated", "wrong tool", "outside file", "wrong model", "model drift", "reverse call",
])
async def test_protocol_rejects_missing_or_unauthorized_delivery(offline_peer, mode):
    homes = offline_peer(mode)
    with pytest.raises(relay.CompactShadowRelayError, match=r"^shadow relay failed closed$"):
        await relay.summarize(_FILES, authorize=lambda: True)
    assert len(homes) == 1 and not homes[0].exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(("state", "provider"), [
    ("unknown", "hub_antigravity"), ("blocked", "hub_antigravity"), ("available", "hub_codex"),
])
async def test_available_capacity_required(offline_peer, state, provider):
    homes = offline_peer("success")
    sys.modules["app.hub_pool"].hub_admission.return_value = SimpleNamespace(state=state, provider=provider)
    with pytest.raises(relay.CompactShadowRelayError, match="capacity unavailable"):
        await relay.summarize(_FILES, authorize=lambda: True)
    assert len(homes) == 1 and not homes[0].exists()


@pytest.mark.asyncio
async def test_late_policy_denial_precedes_materializing_any_journal(offline_peer):
    homes = offline_peer("success")
    decisions = iter((True, False))

    def authorize():
        allowed = next(decisions)
        if not allowed:
            assert list(homes[0].with_name("journal").iterdir()) == []
        return allowed

    with pytest.raises(relay.CompactShadowRelayError, match="authorization denied"):
        await relay.summarize(_FILES, authorize=authorize)
    assert len(homes) == 1 and not homes[0].exists()


@pytest.mark.asyncio
async def test_initial_policy_denial_precedes_launch(offline_peer):
    homes = offline_peer("success")
    with pytest.raises(relay.CompactShadowRelayError, match="authorization denied"):
        await relay.summarize(_FILES, authorize=lambda: False)
    assert homes == []


@pytest.mark.asyncio
async def test_nonloopback_relay_rejected_before_spawn(offline_peer, monkeypatch):
    homes = offline_peer("success")
    monkeypatch.setenv("ORCHESTRA_HUB_RELAY_BASE", "http://127.0.0.2:18180")
    with pytest.raises(relay.CompactShadowRelayError, match="failed closed"):
        await relay.summarize(_FILES, authorize=lambda: True)
    assert homes == []


@pytest.mark.asyncio
async def test_disabled_native_provider_rejected_before_spawn(offline_peer, monkeypatch):
    homes = offline_peer("success")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    with pytest.raises(relay.CompactShadowRelayError, match="failed closed"):
        await relay.summarize(_FILES, authorize=lambda: True)
    assert homes == []


@pytest.mark.asyncio
async def test_cancellation_kills_process_tree_and_erases_home(offline_peer):
    homes = offline_peer("stall")
    task = asyncio.create_task(relay.summarize(_FILES, authorize=lambda: True))
    try:
        async with asyncio.timeout(5):
            while not homes or not (homes[0] / "prompted").exists():
                if task.done():
                    await task
                await asyncio.sleep(0.01)
            child = int((homes[0] / "prompted").read_text())
    finally:
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not homes[0].exists()
    status = Path(f"/proc/{child}/stat")
    async with asyncio.timeout(2):
        while status.exists():
            try:
                if status.read_text().rpartition(") ")[2].startswith("Z "):
                    break
            except FileNotFoundError:
                break
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_deadline_kills_stalled_peer(offline_peer, monkeypatch):
    homes = offline_peer("stall")
    monkeypatch.setattr(relay, "_TIMEOUT_S", 0.4)
    with pytest.raises(relay.CompactShadowRelayError, match="timed out"):
        await relay.summarize(_FILES, authorize=lambda: True)
    assert len(homes) == 1 and not homes[0].exists()


def test_utf8_parts_reassemble_with_bounds_and_reject_invalid_names():
    source = "é🌙" * 20_001 + "\n" * 651 + "last line\n"
    parts = relay._parts({"chunk_001.md": source, "USER_MESSAGES.md": ""})
    body = [part.rsplit("\nEND_PART_", 1)[0] for part in parts.values()]
    assert "".join(body) == source
    assert all(len(part.encode()) < 36_000 and len(part.split("\n")) <= 653 for part in parts.values())
    with pytest.raises(ValueError):
        relay._parts({"../chunk_001.md": "fixture"})


@pytest.mark.asyncio
async def test_real_sandbox_filesystem_and_network_offline(tmp_path, linux_sandbox):
    """Use a synthetic listener port, with no route to the live relay."""
    from app import compact_shadow_sandbox

    outside = tmp_path / "outside.txt"
    outside.write_text("synthetic private file")
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    (work / "part.txt").write_text("sandbox input")
    (work / "escape.txt").symlink_to(outside)
    handled = asyncio.Event()

    async def accept(reader, writer):
        try:
            assert await reader.readexactly(4) == b"test"
            writer.write(b"ok")
            await writer.drain()
            handled.set()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(accept, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        helper = tmp_path / "launch.py"
        helper.write_text(textwrap.dedent(f"""
            import runpy
            script = runpy.run_path({compact_shadow_sandbox.__file__!r})
            main = script["_main"]
            main.__globals__["_PORT"] = {port}
            import sys
            main(*sys.argv[1:])
        """))
        payload = textwrap.dedent(f"""
            import errno, os, socket
            from pathlib import Path

            def denied(call):
                try:
                    call()
                except PermissionError as err:
                    assert err.errno in ({errno.EPERM}, {errno.EACCES})
                else:
                    raise AssertionError("sandbox did not deny operation")

            assert Path("part.txt").read_text() == "sandbox input"
            denied(lambda: Path("part.txt").write_text("replace"))
            denied(lambda: Path("escape.txt").read_text())
            denied(lambda: Path({str(outside)!r}).read_text())
            denied(lambda: Path("/proc/self/status").read_text())
            denied(lambda: socket.socket(socket.AF_UNIX))
            denied(lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            with socket.socket() as peer:
                denied(lambda: peer.connect(("127.0.0.2", {port})))
                denied(lambda: peer.connect(("127.0.0.1", 1)))
                denied(lambda: peer.bind(("0.0.0.0", 0)))
                denied(lambda: peer.listen())
            with socket.socket() as server:
                server.bind(("127.0.0.1", 0))
                server.listen()
                with socket.create_connection(server.getsockname(), 1) as client:
                    assert client.getpeername() == server.getsockname()
                inbound, _ = server.accept()
                inbound.close()
            with socket.create_connection(("127.0.0.1", {port}), 1) as peer:
                peer.sendall(b"test")
                assert peer.recv(2) == b"ok"
            print("sandbox verified", flush=True)
        """)
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/python3", "-IB", str(helper), str(home), str(work), "/usr/bin/python3",
            "/usr/bin/python3", "-IB", "-c", payload, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True,
            env={"HOME": str(home), "ORCHESTRA_SHADOW_PARENT": str(os.getpid())},
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), 5)
            assert stdout.strip() == b"sandbox verified", stderr.decode(errors="replace")
            assert handled.is_set()
        finally:
            relay._kill_group(process)
            await process.wait()


@pytest.mark.asyncio
async def test_sandbox_runtime_failure_never_executes_peer(tmp_path):
    from app import compact_shadow_sandbox

    if sys.platform != "linux" or not Path("/usr/bin/python3").is_file():
        pytest.skip("Linux launcher unavailable")
    helper = tmp_path / "unsupported.py"
    helper.write_text(textwrap.dedent(f"""
        import runpy
        import sys
        main = runpy.run_path({compact_shadow_sandbox.__file__!r})["_main"]
        def no_seccomp():
            raise RuntimeError("synthetic kernel restriction")
        main.__globals__["_seccomp"] = no_seccomp
        try:
            main(*sys.argv[1:])
        except RuntimeError:
            sys.exit(12)
    """))
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/python3", "-IB", str(helper), str(tmp_path), str(tmp_path), "/usr/bin/python3",
        "/usr/bin/python3", "-IB", "-c", "print('unexpected peer execution')",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True,
        env={"ORCHESTRA_SHADOW_PARENT": str(os.getpid())},
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 5)
        assert (process.returncode, stdout, stderr) == (12, b"", b"")
    finally:
        relay._kill_group(process)
        await process.wait()
