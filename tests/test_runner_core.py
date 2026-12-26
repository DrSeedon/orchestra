"""Comprehensive tests for Zero-Downtime Step 3 PR-3A pure-stdlib runner core."""

from __future__ import annotations

import ast
import asyncio
import base64
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys
import time
from typing import Any

import pytest

from app.runner.cgroups import CgroupManager, normalize_leaf
from app.runner.daemon import RunnerDaemon, verify_peer_credentials
from app.runner.protocol import (
    CAPABILITIES,
    ERR_CONFLICT,
    ERR_DIGEST_MISMATCH,
    ERR_HELLO_REQUIRED,
    ERR_PROTOCOL_VERSION,
    ERR_STALE_CONTROLLER,
    PROTOCOL_VERSION,
    b64_decode,
    b64_encode,
    sha256_hex,
)
from app.runner.spool import SpoolStore

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_DIR = REPO_ROOT / "app" / "runner"


class _JsonRpcClient:
    """Minimal pure-stdlib Unix-socket JSON-RPC 2.0 test client."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self._next_id = 0
        self.notifications: list[dict[str, Any]] = []

    @classmethod
    async def connect(cls, sock_path: Path) -> "_JsonRpcClient":
        reader, writer = await asyncio.open_unix_connection(str(sock_path))
        return cls(reader, writer)

    async def call_raw(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        req = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
        self.writer.write((json.dumps(req) + "\n").encode("utf-8"))
        await self.writer.drain()
        while True:
            line = await asyncio.wait_for(self.reader.readline(), timeout=10.0)
            assert line, "unexpected EOF waiting for JSON-RPC response"
            msg = json.loads(line.decode("utf-8"))
            if "method" in msg and "id" not in msg:
                self.notifications.append(msg)
                continue
            assert msg.get("id") == req_id
            return msg

    async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        resp = await self.call_raw(method, params)
        assert "result" in resp, f"expected result, got error: {resp}"
        return resp["result"]

    async def next_notification(self, timeout: float = 5.0) -> dict[str, Any]:
        if self.notifications:
            return self.notifications.pop(0)
        line = await asyncio.wait_for(self.reader.readline(), timeout=timeout)
        assert line, "unexpected EOF waiting for notification"
        msg = json.loads(line.decode("utf-8"))
        assert "method" in msg and "id" not in msg
        return msg

    async def close(self) -> None:
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except Exception:
            pass


def _short_sock(tmp_path: Path, name: str = "r.sock") -> Path:
    # Keep Unix socket paths safely under 104 bytes on Linux.
    return tmp_path / name


# ---------------------------------------------------------------------------
# 1. Hard Architectural Gates: Pure-Stdlib AST Gate + LOC Budget
# ---------------------------------------------------------------------------


def test_runner_pure_stdlib_ast_gate() -> None:
    py_files = sorted(RUNNER_DIR.glob("*.py"))
    assert py_files, "app/runner/*.py must exist"

    stdlib_names = set(sys.stdlib_module_names)
    violations: list[str] = []
    total_lines = 0

    for path in py_files:
        source = path.read_text(encoding="utf-8")
        total_lines += len(source.splitlines())
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top not in stdlib_names:
                        violations.append(f"{path.name}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    # Relative import: forbid escaping app/runner (level > 1).
                    if node.level > 1:
                        violations.append(f"{path.name}:{node.lineno} relative level={node.level}")
                    continue
                mod = node.module or ""
                top = mod.split(".")[0]
                if mod == "app.runner" or mod.startswith("app.runner."):
                    continue
                if top not in stdlib_names:
                    violations.append(f"{path.name}:{node.lineno} from {mod} import ...")

    assert not violations, f"Non-stdlib or forbidden app.* imports found: {violations}"
    assert total_lines <= 1200, f"app/runner/** exceeds 1,200 LOC budget: {total_lines}"


# ---------------------------------------------------------------------------
# 2. Zero orchestra.db Access Fixture (0555 read-only dir + audit hook)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zero_orchestra_db_access_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ro_data_dir = tmp_path / "data"
    ro_data_dir.mkdir(mode=0o755)
    sentinel_db = ro_data_dir / "orchestra.db"
    sentinel_wal = ro_data_dir / "orchestra.db-wal"
    sentinel_db.write_bytes(b"SENTINEL-DB")
    sentinel_wal.write_bytes(b"SENTINEL-WAL")
    os.chmod(sentinel_db, 0o444)
    os.chmod(sentinel_wal, 0o444)
    os.chmod(ro_data_dir, 0o555)
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(sentinel_db))

    db_opens: list[str] = []
    monitoring = True

    def _audit(event: str, args: tuple[Any, ...]) -> None:
        if monitoring and event == "open" and args:
            target = str(args[0])
            if "orchestra.db" in target:
                db_opens.append(target)

    sys.addaudithook(_audit)
    daemon = RunnerDaemon(socket_path=_short_sock(tmp_path), state_dir=tmp_path / "runner-state", gc_interval_s=0)
    client: _JsonRpcClient | None = None
    try:
        await daemon.start()
        client = await _JsonRpcClient.connect(daemon.socket_path)
        hello = await client.call("hello", {"protocol_version": PROTOCOL_VERSION})
        gen = hello["controller_generation"]

        await client.call("proc/spawn", {
            "proc_id": "p-audit",
            "cmd": [sys.executable, "-u", "-c", "import sys; sys.stdin.readline(); print('ok', flush=True)"],
        })
        await client.call("turn/start", {
            "turn_id": "t-audit",
            "proc_id": "p-audit",
            "command_id": "cmd-audit-go",
            "stdin_frame_b64": b64_encode(b"go\n"),
        })
        await client.call("turn/attach", {"turn_id": "t-audit", "after_seq": 0, "controller_generation": gen})
        term = None
        while term is None:
            ev = await client.next_notification()
            if ev["params"]["stream"] == "terminal":
                term = ev["params"]
        await client.call("turn/ack", {
            "turn_id": "t-audit",
            "through_seq": term["seq"],
            "terminal_digest": term["terminal_digest"],
        })
        out_p, rc_p = tmp_path / "bg.out", tmp_path / "bg.rc"
        await client.call("bg/spawn", {
            "job_id": "j-audit",
            "cmd": [sys.executable, "-c", "print('bg-ok')"],
            "stdout_path": str(out_p),
            "rc_path": str(rc_p),
        })
        for _ in range(50):
            if rc_p.exists():
                break
            await asyncio.sleep(0.05)
        await client.call("spool/gc")
    finally:
        monitoring = False
        if client is not None:
            await client.close()
        await asyncio.wait_for(daemon.stop(), timeout=5.0)
        os.chmod(ro_data_dir, 0o755)

    assert db_opens == [], f"runner touched orchestra.db*: {db_opens}"
    assert sentinel_db.read_bytes() == b"SENTINEL-DB"


# ---------------------------------------------------------------------------
# 3. Socket Permissions, SO_PEERCRED & Hello Handshake
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_socket_mode_peercred_and_hello_handshake(tmp_path: Path) -> None:
    daemon = RunnerDaemon(socket_path=_short_sock(tmp_path), state_dir=tmp_path / "state", gc_interval_s=0)
    await daemon.start()
    try:
        mode = stat.S_IMODE(daemon.socket_path.stat().st_mode)
        assert mode == 0o600

        # Test SO_PEERCRED rejects mismatched UID.
        class _FakeSock:
            def getsockopt(self, level: int, opt: int, size: int) -> bytes:
                return struct.pack("3i", os.getpid(), os.getuid() + 1, os.getgid())

        class _FakeWriter:
            def get_extra_info(self, key: str) -> Any:
                return _FakeSock() if key == "socket" else None

        with pytest.raises(PermissionError):
            verify_peer_credentials(_FakeWriter())  # type: ignore[arg-type]

        client = await _JsonRpcClient.connect(daemon.socket_path)
        # Must reject RPC before hello.
        err_pre = await client.call_raw("proc/list")
        assert err_pre["error"]["code"] == ERR_HELLO_REQUIRED

        # Must reject wrong protocol version.
        err_ver = await client.call_raw("hello", {"protocol_version": 99})
        assert err_ver["error"]["code"] == ERR_PROTOCOL_VERSION

        # Valid hello succeeds with full metadata.
        res = await client.call("hello", {"protocol_version": PROTOCOL_VERSION})
        assert res["protocol_version"] == PROTOCOL_VERSION
        assert res["instance_id"] == daemon.instance_id
        assert res["capabilities"] == list(CAPABILITIES)
        assert res["controller_generation"] == 1
        await client.close()
    finally:
        await daemon.stop()


# ---------------------------------------------------------------------------
# 4. Detached Survival & turn/attach(after_seq=15) Replay + Digest-Verified Ack
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_detached_survival_and_after_seq_replay_ack(tmp_path: Path) -> None:
    daemon = RunnerDaemon(socket_path=_short_sock(tmp_path), state_dir=tmp_path / "state", gc_interval_s=0)
    await daemon.start()
    script = (
        "import sys, time\n"
        "sys.stdin.readline()\n"
        "for i in range(1, 51):\n"
        "    print(f'line-{i}', flush=True)\n"
        "    if i == 15:\n"
        "        time.sleep(0.25)\n"
    )
    try:
        c1 = await _JsonRpcClient.connect(daemon.socket_path)
        h1 = await c1.call("hello", {"protocol_version": 1})
        g1 = h1["controller_generation"]

        await c1.call("proc/spawn", {"proc_id": "p-50", "cmd": [sys.executable, "-u", "-c", script]})
        await c1.call("turn/start", {
            "turn_id": "t-50",
            "proc_id": "p-50",
            "command_id": "cmd-go",
            "stdin_frame_b64": b64_encode(b"go\n"),
        })
        attach1 = await c1.call("turn/attach", {"turn_id": "t-50", "after_seq": 0, "controller_generation": g1})
        assert attach1["state"] == "active"

        seen_before_drop: list[tuple[int, str]] = []
        while len(seen_before_drop) < 15:
            ev = await c1.next_notification()
            p = ev["params"]
            assert p["stream"] == "stdout"
            raw = b64_decode(p["data_b64"])
            assert sha256_hex(raw) == p["sha256"]
            seen_before_drop.append((p["seq"], raw.decode().strip()))

        assert [s for s, _ in seen_before_drop] == list(range(1, 16))
        assert [txt for _, txt in seen_before_drop] == [f"line-{i}" for i in range(1, 16)]

        # Simulate orchestra-web SIGKILL at seq=15: close socket abruptly without killing child!
        await c1.close()

        # Wait while completely detached until child finishes lines 16..50 and exits.
        for _ in range(100):
            active = daemon.procs.list_active_turns()
            if active and active[0]["state"] == "terminal_unacked":
                break
            await asyncio.sleep(0.05)

        # Reconnect new controller (simulating restarted orchestra-web).
        c2 = await _JsonRpcClient.connect(daemon.socket_path)
        h2 = await c2.call("hello", {"protocol_version": 1})
        g2 = h2["controller_generation"]
        assert g2 == g1 + 1

        listed = await c2.call("turn/list_active")
        assert len(listed["turns"]) == 1
        t_entry = listed["turns"][0]
        assert t_entry["turn_id"] == "t-50"
        assert t_entry["state"] == "terminal_unacked"
        assert t_entry["last_seq"] == 51
        expected_digest = t_entry["terminal_digest"]
        assert expected_digest

        attach2 = await c2.call("turn/attach", {"turn_id": "t-50", "after_seq": 15, "controller_generation": g2})
        assert attach2["state"] == "terminal_unacked"
        assert attach2["spool_gap"] is False
        assert attach2["terminal_digest"] == expected_digest

        replayed: list[dict[str, Any]] = []
        for _ in range(36):  # seq 16..50 (35 lines) + seq 51 (terminal)
            ev = await c2.next_notification()
            replayed.append(ev["params"])

        assert [r["seq"] for r in replayed] == list(range(16, 52))
        stdout_lines = [b64_decode(r["data_b64"]).decode().strip() for r in replayed[:-1]]
        assert stdout_lines == [f"line-{i}" for i in range(16, 51)]
        term_frame = replayed[-1]
        assert term_frame["stream"] == "terminal"
        assert term_frame["terminal_digest"] == expected_digest
        assert json.loads(b64_decode(term_frame["data_b64"]).decode())["exit_code"] == 0

        # Wrong terminal_digest MUST be rejected and spool MUST remain in turns/active/.
        bad_ack = await c2.call_raw("turn/ack", {
            "turn_id": "t-50",
            "through_seq": 51,
            "terminal_digest": "0" * 64,
        })
        assert bad_ack["error"]["code"] == ERR_DIGEST_MISMATCH
        assert (daemon.state_dir / "turns" / "active" / "t-50.jsonl").exists()
        assert not (daemon.state_dir / "turns" / "done" / "t-50.jsonl").exists()

        # Matching digest archives spool atomically to turns/done/.
        ack_res = await c2.call("turn/ack", {
            "turn_id": "t-50",
            "through_seq": 51,
            "terminal_digest": expected_digest,
        })
        assert ack_res["released"] is True
        assert ack_res["state"] == "done"
        assert not (daemon.state_dir / "turns" / "active" / "t-50.jsonl").exists()
        assert (daemon.state_dir / "turns" / "done" / "t-50.jsonl").exists()
        assert (await c2.call("turn/list_active"))["turns"] == []
        await c2.close()
    finally:
        await daemon.stop()


# ---------------------------------------------------------------------------
# 5. Double-Disconnect / Controller Preemption Test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_controller_preemption_rejects_stale_commands(tmp_path: Path) -> None:
    daemon = RunnerDaemon(socket_path=_short_sock(tmp_path), state_dir=tmp_path / "state", gc_interval_s=0)
    await daemon.start()
    try:
        c1 = await _JsonRpcClient.connect(daemon.socket_path)
        g1 = (await c1.call("hello", {"protocol_version": 1}))["controller_generation"]
        await c1.call("proc/spawn", {"proc_id": "p-preempt", "cmd": [sys.executable, "-c", "import time; time.sleep(30)"]})
        await c1.call("turn/start", {"turn_id": "t-preempt", "proc_id": "p-preempt"})

        # Controller #2 connects BEFORE c1 closes (simulating delayed EOF from old web).
        c2 = await _JsonRpcClient.connect(daemon.socket_path)
        g2 = (await c2.call("hello", {"protocol_version": 1}))["controller_generation"]
        assert g2 == g1 + 1

        # Stale controller #1 commands are immediately rejected.
        stale_list = await c1.call_raw("proc/list")
        assert stale_list["error"]["code"] == ERR_STALE_CONTROLLER
        stale_write = await c1.call_raw("proc/write", {
            "proc_id": "p-preempt", "command_id": "cmd-stale", "data_b64": b64_encode(b"x\n"),
        })
        assert stale_write["error"]["code"] == ERR_STALE_CONTROLLER

        # Passing stale controller_generation in params on active connection is also rejected.
        stale_param = await c2.call_raw("turn/attach", {
            "turn_id": "t-preempt", "after_seq": 0, "controller_generation": g1,
        })
        assert stale_param["error"]["code"] == ERR_STALE_CONTROLLER

        # Controller #3 preempts #2 (double-disconnect scenario).
        c3 = await _JsonRpcClient.connect(daemon.socket_path)
        g3 = (await c3.call("hello", {"protocol_version": 1}))["controller_generation"]
        assert g3 == g2 + 1
        assert (await c2.call_raw("proc/list"))["error"]["code"] == ERR_STALE_CONTROLLER

        # Controller #3 cleanly owns and kills the process.
        killed = await c3.call("proc/kill", {"proc_id": "p-preempt", "signal": "SIGKILL", "grace_s": 1.0})
        assert killed["state"] == "exited"
        await c1.close()
        await c2.close()
        await c3.close()
    finally:
        await daemon.stop()


# ---------------------------------------------------------------------------
# 6. Keyed Idempotency (proc/spawn, turn/start, proc/write, bg/spawn)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_keyed_idempotency_proc_turn_write_bg(tmp_path: Path) -> None:
    daemon = RunnerDaemon(socket_path=_short_sock(tmp_path), state_dir=tmp_path / "state", gc_interval_s=0)
    await daemon.start()
    spawn_marker = tmp_path / "spawn_count.txt"
    stdin_log = tmp_path / "stdin_lines.txt"
    bg_marker = tmp_path / "bg_count.txt"
    proc_script = (
        f"import sys\n"
        f"open({str(spawn_marker)!r}, 'a').write('1\\n')\n"
        f"for line in sys.stdin:\n"
        f"    open({str(stdin_log)!r}, 'a').write(line)\n"
        f"    print('ack:' + line.strip(), flush=True)\n"
        f"    if line.strip() == 'quit': break\n"
    )
    try:
        c = await _JsonRpcClient.connect(daemon.socket_path)
        await c.call("hello", {"protocol_version": 1})

        # 1. proc/spawn idempotency
        p1 = await c.call("proc/spawn", {"proc_id": "p-idem", "cmd": [sys.executable, "-u", "-c", proc_script]})
        p2 = await c.call("proc/spawn", {"proc_id": "p-idem", "cmd": [sys.executable, "-u", "-c", proc_script]})
        assert p1["idempotent"] is False and p2["idempotent"] is True
        assert p1["pid"] == p2["pid"]
        assert len((await c.call("proc/list"))["procs"]) == 1
        # Conflicting params for same proc_id must fail.
        bad_p = await c.call_raw("proc/spawn", {"proc_id": "p-idem", "cmd": [sys.executable, "-c", "pass"]})
        assert bad_p["error"]["code"] == ERR_CONFLICT

        # 2. turn/start idempotency (never double-writes stdin_frame_b64)
        t1 = await c.call("turn/start", {
            "turn_id": "t-idem", "proc_id": "p-idem",
            "command_id": "cmd-start-1", "stdin_frame_b64": b64_encode(b"hello\n"),
        })
        t2 = await c.call("turn/start", {
            "turn_id": "t-idem", "proc_id": "p-idem",
            "command_id": "cmd-start-1", "stdin_frame_b64": b64_encode(b"hello\n"),
        })
        assert t1["idempotent"] is False and t2["idempotent"] is True

        # 3. proc/write command_id deduplication + conflict rejection
        w1 = await c.call("proc/write", {"proc_id": "p-idem", "command_id": "cmd-w1", "data_b64": b64_encode(b"steer1\n")})
        w2 = await c.call("proc/write", {"proc_id": "p-idem", "command_id": "cmd-w1", "data_b64": b64_encode(b"steer1\n")})
        assert w1["deduped"] is False and w1["status"] == "written"
        assert w2["deduped"] is True and w2["status"] == "written"
        bad_w = await c.call_raw("proc/write", {"proc_id": "p-idem", "command_id": "cmd-w1", "data_b64": b64_encode(b"different\n")})
        assert bad_w["error"]["code"] == ERR_CONFLICT

        await c.call("proc/write", {"proc_id": "p-idem", "command_id": "cmd-quit", "data_b64": b64_encode(b"quit\n")})
        for _ in range(50):
            if (await c.call("proc/list"))["procs"][0]["state"] == "exited":
                break
            await asyncio.sleep(0.05)

        assert spawn_marker.read_text().splitlines() == ["1"]
        assert stdin_log.read_text().splitlines() == ["hello", "steer1", "quit"]

        # 4. bg/spawn idempotency
        out_p, rc_p = tmp_path / "bg_idem.out", tmp_path / "bg_idem.rc"
        bg_cmd = [sys.executable, "-c", f"open({str(bg_marker)!r}, 'a').write('1\\n')"]
        b1 = await c.call("bg/spawn", {"job_id": "j-idem", "cmd": bg_cmd, "stdout_path": str(out_p), "rc_path": str(rc_p)})
        b2 = await c.call("bg/spawn", {"job_id": "j-idem", "cmd": bg_cmd, "stdout_path": str(out_p), "rc_path": str(rc_p)})
        assert b1["idempotent"] is False and b2["idempotent"] is True
        assert b1["pid"] == b2["pid"]
        for _ in range(50):
            if rc_p.exists():
                break
            await asyncio.sleep(0.05)
        assert bg_marker.read_text().splitlines() == ["1"]
        await c.close()
    finally:
        await daemon.stop()


# ---------------------------------------------------------------------------
# 7. Autonomous Wall-Clock deadline_at Enforcement While Detached
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_autonomous_deadline_enforcement_while_detached(tmp_path: Path) -> None:
    daemon = RunnerDaemon(
        socket_path=_short_sock(tmp_path),
        state_dir=tmp_path / "state",
        gc_interval_s=0,
        deadline_int_grace_s=0.15,
        deadline_term_grace_s=0.15,
    )
    await daemon.start()
    hung_script = (
        "import signal, time\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print('started', flush=True)\n"
        "while True:\n"
        "    time.sleep(1)\n"
    )
    try:
        c1 = await _JsonRpcClient.connect(daemon.socket_path)
        await c1.call("hello", {"protocol_version": 1})
        await c1.call("proc/spawn", {"proc_id": "p-hung", "cmd": [sys.executable, "-u", "-c", hung_script]})
        await c1.call("turn/start", {
            "turn_id": "t-hung",
            "proc_id": "p-hung",
            "deadline_at": time.time() + 0.25,
        })
        # Disconnect controller immediately so daemon MUST enforce deadline autonomously.
        await c1.close()

        for _ in range(80):
            turns = daemon.procs.list_active_turns()
            if turns and turns[0]["state"] == "terminal_unacked":
                break
            await asyncio.sleep(0.05)

        c2 = await _JsonRpcClient.connect(daemon.socket_path)
        g2 = (await c2.call("hello", {"protocol_version": 1}))["controller_generation"]
        active = (await c2.call("turn/list_active"))["turns"]
        assert len(active) == 1 and active[0]["state"] == "terminal_unacked"

        info = await c2.call("turn/attach", {"turn_id": "t-hung", "after_seq": 0, "controller_generation": g2})
        frames = [await c2.next_notification() for _ in range(info["last_seq"])]
        meta_signals = [
            json.loads(b64_decode(f["params"]["data_b64"]).decode())["signal"]
            for f in frames
            if f["params"]["stream"] == "meta"
        ]
        assert meta_signals == ["SIGINT", "SIGTERM", "SIGKILL"]
        term_payload = json.loads(b64_decode(frames[-1]["params"]["data_b64"]).decode())
        assert frames[-1]["params"]["stream"] == "terminal"
        assert term_payload["reason"] == "deadline_exceeded"
        assert term_payload["exit_code"] == -9
        await c2.close()
    finally:
        await daemon.stop()


# ---------------------------------------------------------------------------
# 8. Torn-Tail JSONL Recovery, Interior Gap Detection & Bounded GC Cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_torn_tail_recovery_interior_gap_and_gc_cap(tmp_path: Path) -> None:
    store = SpoolStore(
        tmp_path / "spool-state",
        done_retention_s=24 * 3600.0,
        unacked_retention_s=72 * 3600.0,
        max_total_bytes=600,  # Tight cap for testing eviction
    )
    store.ensure_dirs()

    # A. Torn trailing line recovery (preserves valid 1..5, truncates & quarantines torn tail).
    for i in range(1, 6):
        store.append("t-torn", "stdout", f"row-{i}\n".encode())
    torn_path = store.active_path("t-torn")
    with open(torn_path, "ab") as fh:
        fh.write(b'{"seq":6,"ts":123.0,"stream":"stdout","data_b64":"PARTIAL')  # no newline, truncated JSON

    store2 = SpoolStore(tmp_path / "spool-state", max_total_bytes=600)
    store2.ensure_dirs()
    st_torn = store2.recover_turn("t-torn")
    assert st_torn.first_seq == 1
    assert st_torn.last_seq == 5
    assert st_torn.spool_gap is False
    assert st_torn.torn_tail_bytes > 0
    assert len(list(store2.quarantine_dir.glob("t-torn.*.torn"))) == 1
    assert [r["seq"] for r in store2.read_after("t-torn", 0)] == [1, 2, 3, 4, 5]
    # Can cleanly append seq=6 after recovery!
    rec6 = store2.append("t-torn", "stdout", b"row-6\n")
    assert rec6["seq"] == 6

    # B. Interior seq gap surfaces explicit spool_gap via daemon reload + turn/list_active + turn/attach.
    gap_path = store2.active_path("t-gap")
    lines = []
    for seq in (1, 2, 4, 5):  # missing seq=3!
        raw = f"item-{seq}\n".encode()
        lines.append(json.dumps({
            "seq": seq, "ts": time.time(), "stream": "stdout",
            "data_b64": base64.b64encode(raw).decode(), "sha256": sha256_hex(raw),
        }) + "\n")
    gap_path.write_text("".join(lines), encoding="utf-8")

    daemon = RunnerDaemon(socket_path=_short_sock(tmp_path, "g.sock"), state_dir=tmp_path / "spool-state", gc_interval_s=0)
    await daemon.start()
    try:
        c = await _JsonRpcClient.connect(daemon.socket_path)
        g = (await c.call("hello", {"protocol_version": 1}))["controller_generation"]
        turns = {t["turn_id"]: t for t in (await c.call("turn/list_active"))["turns"]}
        assert turns["t-gap"]["spool_gap"] is True
        assert "seq_gap:2->4" in (turns["t-gap"]["gap_reason"] or "")
        att = await c.call("turn/attach", {"turn_id": "t-gap", "after_seq": 0, "controller_generation": g})
        assert att["spool_gap"] is True
        await c.close()
    finally:
        await daemon.stop()

    # C. Bounded GC: prunes oldest done/ first, respects 72h unacked expiry, NEVER prunes active unacked turns under cap.
    gc_store = SpoolStore(tmp_path / "gc-state", done_retention_s=3600, unacked_retention_s=7200, max_total_bytes=400)
    gc_store.ensure_dirs()
    now = time.time()

    # Active unacked turn (~300 bytes) — MUST survive cap enforcement!
    for i in range(3):
        gc_store.append("t-active-keep", "stdout", b"A" * 60)

    # Expired terminal-unacked turn (>7200s old) — SHOULD be expired.
    gc_store.append("t-unacked-old", "terminal", b'{"exit_code":0}')
    gc_store._spools["t-unacked-old"].terminal_ts = now - 8000

    # Three done/ files (~250 bytes each) with distinct mtimes (oldest -> newest).
    for idx, name in enumerate(("d-oldest", "d-middle", "d-newest")):
        p = gc_store.done_path(name)
        p.write_bytes(b"X" * 250)
        os.utime(p, (now - 300 + idx * 50, now - 300 + idx * 50))

    stats = gc_store.run_gc(now=now, running_turn_ids={"t-active-keep"})
    assert stats["deleted_unacked_expired"] == 1
    assert not gc_store.active_path("t-unacked-old").exists()
    assert gc_store.active_path("t-active-keep").exists(), "GC must NEVER prune active unacked turn"
    assert not gc_store.done_path("d-oldest").exists(), "oldest done/ file must be pruned first"
    assert stats["deleted_done"] >= 2


# ---------------------------------------------------------------------------
# 9. bg/spawn V-919 stdout_path + Atomic rc_path Survival Across Disconnect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bg_spawn_v919_survival_across_disconnect(tmp_path: Path) -> None:
    daemon = RunnerDaemon(socket_path=_short_sock(tmp_path), state_dir=tmp_path / "state", gc_interval_s=0)
    await daemon.start()
    out_path = tmp_path / "bg_runs" / "job-v919.out"
    rc_path = tmp_path / "bg_runs" / "job-v919.rc"
    try:
        c1 = await _JsonRpcClient.connect(daemon.socket_path)
        await c1.call("hello", {"protocol_version": 1})
        res = await c1.call("bg/spawn", {
            "job_id": "job-v919",
            "cmd": [sys.executable, "-u", "-c", "import time, sys; print('step1'); time.sleep(0.25); print('step2'); sys.exit(7)"],
            "stdout_path": str(out_path),
            "rc_path": str(rc_path),
            "timeout_s": 10.0,
        })
        assert res["state"] == "running"
        assert res["cgroup_leaf"] == "agents/jobs"

        # Disconnect controller immediately while bg job is still running!
        await c1.close()

        for _ in range(80):
            if rc_path.exists():
                break
            await asyncio.sleep(0.05)

        c2 = await _JsonRpcClient.connect(daemon.socket_path)
        await c2.call("hello", {"protocol_version": 1})
        st = await c2.call("bg/status", {"job_id": "job-v919"})
        assert st["state"] == "exited"
        assert st["exit_code"] == 7
        assert len((await c2.call("bg/list"))["jobs"]) == 1
        assert rc_path.read_text(encoding="ascii") == "7\n"
        assert not rc_path.with_name(f"{rc_path.name}.tmp").exists()
        assert out_path.read_text(encoding="utf-8").splitlines() == ["step1", "step2"]
        await c2.close()
    finally:
        await daemon.stop()


# ---------------------------------------------------------------------------
# 10. Delegated Cgroups & Systemd Unit Contract
# ---------------------------------------------------------------------------


def test_cgroups_and_systemd_unit_contract(tmp_path: Path) -> None:
    assert normalize_leaf("orchestrators") == "orchestrators"
    assert normalize_leaf("workers") == "agents/workers"
    assert normalize_leaf("agents/workers") == "agents/workers"
    assert normalize_leaf("jobs") == "agents/jobs"
    assert normalize_leaf("agents/jobs") == "agents/jobs"
    with pytest.raises(ValueError):
        normalize_leaf("../escape")

    # Mock delegated cgroup v2 directory verifies leaf layout & OOM scores.
    fake_cg = tmp_path / "orchestra-runner.service"
    fake_cg.mkdir()
    (fake_cg / "cgroup.controllers").write_text("cpu io memory\n")
    (fake_cg / "cgroup.subtree_control").write_text("")
    mgr = CgroupManager(service_cgroup=fake_cg)
    assert mgr.setup() is True
    assert (fake_cg / "orchestrators").is_dir()
    assert (fake_cg / "agents" / "workers").is_dir()
    assert (fake_cg / "agents" / "jobs").is_dir()

    p_orch = mgr.allocate_process_group("orchestrators", "o1")
    p_work = mgr.allocate_process_group("workers", "w1")
    assert p_orch.oom_score_adj == 800 and p_orch.cgroup_path == fake_cg / "orchestrators" / "o1"
    assert p_work.oom_score_adj == 1000 and p_work.cgroup_path == fake_cg / "agents" / "workers" / "w1"
    mgr.cleanup_group(p_orch)
    mgr.cleanup_group(p_work)

    # Graceful fallback when delegated cgroupfs is absent/unwritable.
    fallback_mgr = CgroupManager(service_cgroup=tmp_path / "nonexistent")
    assert fallback_mgr.setup() is False
    p_fb = fallback_mgr.allocate_process_group("jobs", "j1")
    assert p_fb.cgroup_path is None and p_fb.leaf == "agents/jobs" and p_fb.oom_score_adj == 1000

    # Verify deploy/orchestra-runner.service contract.
    unit_text = (REPO_ROOT / "deploy" / "orchestra-runner.service").read_text(encoding="utf-8")
    for required in (
        "StateDirectory=orchestra-runner",
        "RuntimeDirectory=orchestra-runner",
        "Delegate=yes",
        "DelegateSubgroup=runner",
        "OOMScoreAdjust=800",
        "MemoryHigh=10G",
        "MemoryMax=12G",
        "Restart=on-failure",
        "-m app.runner",
        "60-runtime-isolation.conf",
    ):
        assert required in unit_text, f"missing directive in deploy/orchestra-runner.service: {required}"
    assert "\nPartOf=orchestra.service" not in unit_text


# ---------------------------------------------------------------------------
# 11. Seamless Replay-to-Live Handoff, Stderr & Mid-Line EOF Framing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seamless_replay_to_live_handoff_stderr_and_partial_eof(tmp_path: Path) -> None:
    daemon = RunnerDaemon(socket_path=_short_sock(tmp_path), state_dir=tmp_path / "state", gc_interval_s=0)
    await daemon.start()
    script = (
        "import sys, time\n"
        "sys.stdin.readline()\n"
        "for i in range(1, 21):\n"
        "    print(f'out-{i}', flush=True)\n"
        "print('err-mid', file=sys.stderr, flush=True)\n"
        "time.sleep(0.3)\n"
        "for i in range(21, 36):\n"
        "    print(f'out-{i}', flush=True)\n"
        "sys.stdout.write('trailing-no-newline')\n"
        "sys.stdout.flush()\n"
    )
    try:
        c = await _JsonRpcClient.connect(daemon.socket_path)
        g = (await c.call("hello", {"protocol_version": 1}))["controller_generation"]
        await c.call("proc/spawn", {"proc_id": "p-live", "cmd": [sys.executable, "-u", "-c", script]})
        await c.call("turn/start", {
            "turn_id": "t-live",
            "proc_id": "p-live",
            "command_id": "cmd-live-go",
            "stdin_frame_b64": b64_encode(b"go\n"),
        })

        # Wait until at least 15 lines are spooled while unattached, then attach mid-turn at after_seq=5!
        for _ in range(60):
            turns = (await c.call("turn/list_active"))["turns"]
            if turns and turns[0]["last_seq"] >= 15:
                break
            await asyncio.sleep(0.02)

        info = await c.call("turn/attach", {"turn_id": "t-live", "after_seq": 5, "controller_generation": g})
        assert info["spool_gap"] is False

        frames: list[dict[str, Any]] = []
        while True:
            ev = await c.next_notification(timeout=5.0)
            frames.append(ev["params"])
            if ev["params"]["stream"] == "terminal":
                break

        seqs = [f["seq"] for f in frames]
        assert seqs == list(range(6, seqs[-1] + 1)), f"gap or duplicate across replay->live boundary: {seqs}"
        streams = {f["stream"] for f in frames}
        assert {"stdout", "stderr", "terminal"}.issubset(streams)
        decoded = [b64_decode(f["data_b64"]).decode() for f in frames if f["stream"] == "stdout"]
        assert "trailing-no-newline" in decoded
        assert "out-35\n" in decoded
        await c.close()
    finally:
        await daemon.stop()


# ---------------------------------------------------------------------------
# 12. bg/kill & bg/spawn Autonomous Timeout Atomic rc_path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bg_kill_and_timeout_write_atomic_rc(tmp_path: Path) -> None:
    daemon = RunnerDaemon(socket_path=_short_sock(tmp_path), state_dir=tmp_path / "state", gc_interval_s=0)
    await daemon.start()
    try:
        c = await _JsonRpcClient.connect(daemon.socket_path)
        await c.call("hello", {"protocol_version": 1})

        # A. Autonomous timeout
        out_t, rc_t = tmp_path / "t.out", tmp_path / "t.rc"
        await c.call("bg/spawn", {
            "job_id": "j-timeout",
            "cmd": [sys.executable, "-c", "import time; time.sleep(30)"],
            "stdout_path": str(out_t),
            "rc_path": str(rc_t),
            "timeout_s": 0.2,
        })
        for _ in range(80):
            if rc_t.exists():
                break
            await asyncio.sleep(0.05)
        st_t = await c.call("bg/status", {"job_id": "j-timeout"})
        assert st_t["state"] == "timed_out"
        assert int(rc_t.read_text().strip()) < 0

        # B. Explicit bg/kill
        out_k, rc_k = tmp_path / "k.out", tmp_path / "k.rc"
        await c.call("bg/spawn", {
            "job_id": "j-kill",
            "cmd": [sys.executable, "-c", "import time; time.sleep(30)"],
            "stdout_path": str(out_k),
            "rc_path": str(rc_k),
        })
        killed = await c.call("bg/kill", {"job_id": "j-kill", "signal": "SIGTERM", "grace_s": 1.0})
        assert killed["state"] == "killed"
        assert rc_k.exists() and int(rc_k.read_text().strip()) < 0
        await c.close()
    finally:
        await daemon.stop()


# ---------------------------------------------------------------------------
# 13. Partial turn/ack Never Releases Active or Unacked Terminal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_partial_ack_never_releases_active_or_unacked_terminal(tmp_path: Path) -> None:
    store = SpoolStore(tmp_path / "state")
    store.ensure_dirs()
    store.append("t-part", "stdout", b"one\n")
    store.append("t-part", "stdout", b"two\n")
    # Partial ack while active -> stays in active/
    r1 = store.ack_turn("t-part", through_seq=1)
    assert r1["released"] is False and r1["acked_seq"] == 1 and r1["state"] == "active"
    assert store.active_path("t-part").exists()

    # Terminal arrives at seq=3; acking only through_seq=2 MUST NOT release!
    store.append("t-part", "terminal", b'{"exit_code":0}')
    st = store.open_turn("t-part")
    r2 = store.ack_turn("t-part", through_seq=2, terminal_digest=st.terminal_digest)
    assert r2["released"] is False and r2["state"] == "terminal_unacked"
    assert store.active_path("t-part").exists()


# ---------------------------------------------------------------------------
# 14. Subprocess Entrypoint (`python -m app.runner`) & sd_notify READY/STOPPING
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cli_module_entrypoint_and_sd_notify(tmp_path: Path) -> None:
    notify_sock_path = tmp_path / "notify.sock"
    runner_sock_path = tmp_path / "cli.sock"
    state_dir = tmp_path / "cli-state"

    notify_sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    notify_sock.bind(str(notify_sock_path))
    notify_sock.setblocking(False)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(Path.home())),
        "PYTHONPATH": str(REPO_ROOT),
        "ORCHESTRA_RUNNER_SOCKET": str(runner_sock_path),
        "ORCHESTRA_RUNNER_STATE_DIR": str(state_dir),
        "NOTIFY_SOCKET": str(notify_sock_path),
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "app.runner",
        cwd=str(REPO_ROOT),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    loop = asyncio.get_running_loop()
    try:
        ready_msg = await asyncio.wait_for(loop.sock_recv(notify_sock, 1024), timeout=5.0)
        assert ready_msg == b"READY=1"
        c = await _JsonRpcClient.connect(runner_sock_path)
        hello = await c.call("hello", {"protocol_version": 1})
        assert hello["protocol_version"] == 1
        await c.close()

        proc.terminate()
        stopping_msg = await asyncio.wait_for(loop.sock_recv(notify_sock, 1024), timeout=5.0)
        assert stopping_msg == b"STOPPING=1"
        rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
        assert rc == 0
    finally:
        notify_sock.close()
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


# ---------------------------------------------------------------------------
# 15. Regression Test: daemon.stop() With Open Clients Never Deadlocks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daemon_stop_with_open_clients_does_not_deadlock(tmp_path: Path) -> None:
    daemon = RunnerDaemon(socket_path=_short_sock(tmp_path), state_dir=tmp_path / "state", gc_interval_s=0)
    await daemon.start()
    c1 = await _JsonRpcClient.connect(daemon.socket_path)
    c2 = await _JsonRpcClient.connect(daemon.socket_path)
    try:
        await c1.call("hello", {"protocol_version": 1})
        g2 = (await c2.call("hello", {"protocol_version": 1}))["controller_generation"]
        await c2.call("proc/spawn", {"proc_id": "p-open", "cmd": [sys.executable, "-c", "import time; time.sleep(30)"]})
        await c2.call("turn/start", {"turn_id": "t-open", "proc_id": "p-open"})
        await c2.call("turn/attach", {"turn_id": "t-open", "after_seq": 0, "controller_generation": g2})
        # Deliberately keep c1 and c2 open when stopping the daemon (Python 3.12 wait_closed deadlock guard).
        await asyncio.wait_for(daemon.stop(), timeout=3.0)
    finally:
        await c1.close()
        await c2.close()


# ---------------------------------------------------------------------------
# 16. Cgroup Positive Protection, Whole-Disk io.max Resolver & Child Nice=10
# ---------------------------------------------------------------------------


def test_resolve_block_device_and_opt_in_io_max(tmp_path: Path) -> None:
    from app.runner.cgroups import (
        DEFAULT_AGENTS_IO_SPEC,
        format_agents_io_max,
        parse_cgroup_bytes,
        resolve_block_device,
    )

    # Synthetic sysfs layout: /sys/devices/.../block/sda/sda1 with partition -> whole disk 8:0.
    dev_sda = tmp_path / "sys_devices" / "block" / "sda"
    dev_sda1 = dev_sda / "sda1"
    dev_sda1.mkdir(parents=True)
    (dev_sda / "dev").write_text("8:0\n", encoding="utf-8")
    (dev_sda1 / "dev").write_text("8:1\n", encoding="utf-8")
    (dev_sda1 / "partition").write_text("1\n", encoding="utf-8")

    # Whole-disk dm device without partition file (253:0).
    dev_dm0 = tmp_path / "sys_devices" / "virtual" / "block" / "dm-0"
    dev_dm0.mkdir(parents=True)
    (dev_dm0 / "dev").write_text("253:0\n", encoding="utf-8")

    sys_dev_block = tmp_path / "sys_dev_block"
    sys_dev_block.mkdir()
    (sys_dev_block / "8:1").symlink_to(dev_sda1)
    (sys_dev_block / "253:0").symlink_to(dev_dm0)

    assert resolve_block_device(sys_dev_block=sys_dev_block, dev_override=(8, 1)) == "8:0"
    assert resolve_block_device(sys_dev_block=sys_dev_block, dev_override=(253, 0)) == "253:0"
    assert resolve_block_device(sys_dev_block=sys_dev_block, dev_override=(0, 42)) is None

    # Disabled by default (positive-protection mode: workers breathe freely unless opted in).
    assert format_agents_io_max(sys_dev_block=sys_dev_block, dev_override=(8, 1), env={}) is None
    assert format_agents_io_max(sys_dev_block=sys_dev_block, dev_override=(8, 1), env={"ORCHESTRA_RUNNER_AGENTS_IO_MAX": "0"}) is None

    # Opt-in default profile resolves partition 8:1 -> whole disk 8:0.
    assert (
        format_agents_io_max(
            sys_dev_block=sys_dev_block,
            dev_override=(8, 1),
            env={"ORCHESTRA_RUNNER_AGENTS_IO_MAX": "1"},
        )
        == f"8:0 {DEFAULT_AGENTS_IO_SPEC}"
    )
    # Opt-in individual knobs + explicit device override.
    assert (
        format_agents_io_max(
            sys_dev_block=sys_dev_block,
            dev_override=(8, 1),
            env={
                "ORCHESTRA_RUNNER_AGENTS_IO_RBPS": "125829120",
                "ORCHESTRA_RUNNER_AGENTS_IO_WBPS": "62914560",
                "ORCHESTRA_RUNNER_AGENTS_IO_DEV": "259:0",
            },
        )
        == "259:0 rbps=125829120 wbps=62914560"
    )

    assert parse_cgroup_bytes("128M") == str(128 * 1024 * 1024)
    assert parse_cgroup_bytes("8G") == str(8 * 1024 ** 3)
    assert parse_cgroup_bytes("0") == "0"
    assert parse_cgroup_bytes("max") == "max"
    assert parse_cgroup_bytes("none") is None


def test_cgroup_subgroup_policies_defaults_opt_in_and_failsafe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _make_fake_cg(base: Path, *, with_io: bool = True) -> Path:
        base.mkdir(parents=True)
        ctrls = "cpu io memory\n" if with_io else "cpu memory\n"
        (base / "cgroup.controllers").write_text(ctrls, encoding="utf-8")
        (base / "cgroup.subtree_control").write_text("", encoding="utf-8")
        runner_dir = base / "runner"
        runner_dir.mkdir()
        for f, init in (("memory.min", "0"), ("memory.swap.max", "max"), ("cpu.weight", "100")):
            (runner_dir / f).write_text(f"{init}\n", encoding="utf-8")
        orch_dir = base / "orchestrators"
        orch_dir.mkdir()
        (orch_dir / "cpu.weight").write_text("100\n", encoding="utf-8")
        agents_dir = base / "agents"
        agents_dir.mkdir()
        (agents_dir / "cgroup.controllers").write_text(ctrls, encoding="utf-8")
        (agents_dir / "cgroup.subtree_control").write_text("", encoding="utf-8")
        for f, init in (
            ("cpu.weight", "100"),
            ("memory.high", "max"),
            ("memory.max", "max"),
            ("memory.swap.max", "max"),
            ("io.max", ""),
        ):
            (agents_dir / f).write_text(f"{init}\n", encoding="utf-8")
        return base

    # Clear opt-in env vars.
    for key in (
        "ORCHESTRA_RUNNER_DAEMON_MEMORY_MIN",
        "ORCHESTRA_RUNNER_DAEMON_MEMORY_SWAP_MAX",
        "ORCHESTRA_RUNNER_DAEMON_CPU_WEIGHT",
        "ORCHESTRA_RUNNER_ORCHESTRATORS_CPU_WEIGHT",
        "ORCHESTRA_RUNNER_AGENTS_CPU_WEIGHT",
        "ORCHESTRA_RUNNER_AGENTS_MEMORY_HIGH",
        "ORCHESTRA_RUNNER_AGENTS_MEMORY_MAX",
        "ORCHESTRA_RUNNER_AGENTS_MEMORY_SWAP_MAX",
        "ORCHESTRA_RUNNER_AGENTS_IO_MAX",
        "ORCHESTRA_RUNNER_AGENTS_IO_DEV",
    ):
        monkeypatch.delenv(key, raising=False)

    # 1. Default positive-protection mode: runner protected, agents relative priority only (NO hard caps / io.max).
    cg1 = _make_fake_cg(tmp_path / "cg-default", with_io=True)
    mgr1 = CgroupManager(service_cgroup=cg1)
    assert mgr1.setup() is True
    assert (cg1 / "runner" / "memory.min").read_text().strip() == str(128 * 1024 * 1024)
    assert (cg1 / "runner" / "memory.swap.max").read_text().strip() == "0"
    assert (cg1 / "runner" / "cpu.weight").read_text().strip() == "400"
    assert (cg1 / "orchestrators" / "cpu.weight").read_text().strip() == "200"
    assert (cg1 / "agents" / "cpu.weight").read_text().strip() == "50"
    # Workers breathe freely by default: memory.high/max/swap.max and io.max untouched!
    assert (cg1 / "agents" / "memory.high").read_text().strip() == "max"
    assert (cg1 / "agents" / "memory.max").read_text().strip() == "max"
    assert (cg1 / "agents" / "memory.swap.max").read_text().strip() == "max"
    assert (cg1 / "agents" / "io.max").read_text().strip() == ""

    # 2. Opt-in caps + io.max applied cleanly when env vars are set.
    monkeypatch.setenv("ORCHESTRA_RUNNER_AGENTS_MEMORY_HIGH", "8G")
    monkeypatch.setenv("ORCHESTRA_RUNNER_AGENTS_MEMORY_MAX", "10G")
    monkeypatch.setenv("ORCHESTRA_RUNNER_AGENTS_MEMORY_SWAP_MAX", "1G")
    monkeypatch.setenv("ORCHESTRA_RUNNER_AGENTS_IO_MAX", "1")
    monkeypatch.setenv("ORCHESTRA_RUNNER_AGENTS_IO_DEV", "8:0")
    cg2 = _make_fake_cg(tmp_path / "cg-optin", with_io=True)
    mgr2 = CgroupManager(service_cgroup=cg2)
    assert mgr2.setup() is True
    assert (cg2 / "agents" / "memory.high").read_text().strip() == str(8 * 1024 ** 3)
    assert (cg2 / "agents" / "memory.max").read_text().strip() == str(10 * 1024 ** 3)
    assert (cg2 / "agents" / "memory.swap.max").read_text().strip() == str(1024 ** 3)
    assert (cg2 / "agents" / "io.max").read_text().strip() == "8:0 rbps=125829120 wbps=62914560 riops=1500 wiops=800"

    # 3. Fail-safe fallback when `io` controller is absent (e.g. containers/CI) & EACCES on runner/memory.min.
    cg3 = _make_fake_cg(tmp_path / "cg-no-io", with_io=False)
    (cg3 / "runner" / "memory.min").chmod(0o444)
    try:
        with caplog.at_level("WARNING"):
            mgr3 = CgroupManager(service_cgroup=cg3)
            assert mgr3.setup() is True
        assert (cg3 / "agents" / "io.max").read_text().strip() == ""
        assert any("io controller unavailable" in rec.message for rec in caplog.records)
        assert any("runner/memory.min" in rec.message for rec in caplog.records)
    finally:
        (cg3 / "runner" / "memory.min").chmod(0o644)


@pytest.mark.asyncio
async def test_runner_child_nice_only_for_agents_never_daemon_or_orchestrators(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORCHESTRA_RUNNER_AGENTS_NICE", "10")
    parent_nice_before = os.nice(0)

    daemon = RunnerDaemon(socket_path=_short_sock(tmp_path, "nice.sock"), state_dir=tmp_path / "state", gc_interval_s=0)
    await daemon.start()
    try:
        c = await _JsonRpcClient.connect(daemon.socket_path)
        await c.call("hello", {"protocol_version": 1})

        # 1. agents/workers child receives nice >= 10.
        worker_out = tmp_path / "worker_nice.txt"
        await c.call("proc/spawn", {
            "proc_id": "p-worker-nice",
            "cgroup_leaf": "workers",
            "cmd": [sys.executable, "-c", f"import os; open({str(worker_out)!r}, 'w').write(str(os.nice(0)))"],
        })
        for _ in range(80):
            if worker_out.exists() and worker_out.read_text().strip():
                break
            await asyncio.sleep(0.05)

        # 2. orchestrators child keeps daemon/parent nice (not reniced to 10).
        orch_out = tmp_path / "orch_nice.txt"
        await c.call("proc/spawn", {
            "proc_id": "p-orch-nice",
            "cgroup_leaf": "orchestrators",
            "cmd": [sys.executable, "-c", f"import os; open({str(orch_out)!r}, 'w').write(str(os.nice(0)))"],
        })
        for _ in range(80):
            if orch_out.exists() and orch_out.read_text().strip():
                break
            await asyncio.sleep(0.05)

        # 3. agents/jobs bg job receives nice >= 10.
        bg_out, bg_rc = tmp_path / "bg_nice.out", tmp_path / "bg_nice.rc"
        await c.call("bg/spawn", {
            "job_id": "j-bg-nice",
            "cmd": [sys.executable, "-c", "import os; print(os.nice(0))"],
            "stdout_path": str(bg_out),
            "rc_path": str(bg_rc),
        })
        for _ in range(80):
            if bg_rc.exists():
                break
            await asyncio.sleep(0.05)

        assert int(worker_out.read_text().strip()) == max(parent_nice_before, 10)
        assert int(orch_out.read_text().strip()) == parent_nice_before
        assert int(bg_out.read_text().strip()) == max(parent_nice_before, 10)
        # Daemon/parent process nice itself is NEVER altered.
        assert os.nice(0) == parent_nice_before
        await c.close()
    finally:
        await daemon.stop()
