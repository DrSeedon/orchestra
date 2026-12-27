"""Linux frees a descriptor before reporting delayed errors from close()."""

import asyncio
import errno
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture
def failed_close(monkeypatch):
    def instrument(module, target=None):
        calls = []

        def close(fd):
            if fd in calls:
                calls.append(fd)
                return  # Do not close an unrelated file in the test process.
            calls.append(fd)
            os.close(fd)
            if fd == target or (target is None and len(calls) == 1):
                raise OSError(errno.EIO, "delayed close failure")

        monkeypatch.setattr(module, "os", SimpleNamespace(**{**vars(os), "close": close}))
        return calls
    return instrument


@pytest.mark.parametrize("walk", ["workspace", "subdirectory", "skill", "private", "shadow", "artifact"])
def test_failed_directory_close_never_retried(walk, failed_close, tmp_path, monkeypatch):
    from app import artifacts, compact_shadow_store, db, mcp_skills, worktree_dirs
    from app.routes import system

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    child = tmp_path / "a" / "b"
    child.mkdir(parents=True)
    root = os.open(tmp_path, os.O_DIRECTORY)
    try:
        module, enter = {
            "workspace": (worktree_dirs, lambda: worktree_dirs.workspace_directory(child).__enter__()),
            "subdirectory": (worktree_dirs, lambda: worktree_dirs.workspace_subdirectory(
                root, child.relative_to(tmp_path)).__enter__()),
            "skill": (mcp_skills, lambda: mcp_skills._open_directory(("a",), root).__enter__()),
            "private": (system, lambda: system._open_private_path(child)),
            "shadow": (compact_shadow_store, lambda: compact_shadow_store._directory().__enter__()),
            "artifact": (artifacts, lambda: artifacts._authorized_source(
                str(child / "file"), (str(tmp_path),))),
        }[walk]
        calls = failed_close(module)
        with pytest.raises(OSError, match="delayed close failure"):
            enter()
        assert len(set(calls)) == len(calls)
        assert len(calls) == (3 if walk == "artifact" else 2)
    finally:
        os.close(root)


@pytest.mark.asyncio
async def test_failed_child_pipe_close_never_retried(failed_close, tmp_path, monkeypatch):
    from app import backend_codex

    backend = backend_codex.CodexBackend("test", str(tmp_path))
    backend._verify_access = backend._verify_history_version = AsyncMock()
    backend._build_env = Mock(return_value={})
    backend._codex_command = Mock(return_value=["offline"])
    backend._use_runner = Mock(return_value=False)
    backend.disconnect = AsyncMock()
    monkeypatch.setattr(backend_codex.RuntimeProcessGroup, "create", lambda **kw: (None, "offline"))
    monkeypatch.setattr("app.agent_cgroups.agent_process_options", lambda *args: {})
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock())
    pipes = backend.new_child_pipes()
    backend.new_child_pipes = lambda: pipes
    calls = failed_close(backend_codex, pipes[1])
    try:
        with pytest.raises(OSError, match="delayed close failure"):
            await backend._connect_unlocked()
        assert calls == list(pipes[:2])
    finally:
        await backend.teardown_owned_pipes()


def test_guard_ready_pipe_close_never_retried(failed_close, monkeypatch):
    from app import restart_guard

    read_fd, ready = os.pipe()
    progress, writer = os.pipe()
    args = SimpleNamespace(pid=os.getpid(), start_ticks=0, event_log=None,
                           ready_fd=ready, progress_fd=progress)
    monkeypatch.setattr(restart_guard, "open_verified_pidfd", lambda *_: os.dup(read_fd))
    calls = failed_close(restart_guard, ready)
    try:
        with pytest.raises(OSError, match="delayed close failure"):
            restart_guard._helper_main(args)
        assert calls.count(ready) == 1
    finally:
        os.close(writer)
        os.close(read_fd)
