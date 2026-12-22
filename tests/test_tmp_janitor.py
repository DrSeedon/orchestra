from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts import tmp_janitor as janitor

DAY = 86400


def _args(root: Path, *, apply: bool = False, log: Path | None = None) -> argparse.Namespace:
    return argparse.Namespace(
        root=[str(root)], min_age_days=3.0, apply=apply,
        log=str(log) if log else None, report_mb=0,
    )


def _tree(root: Path, name: str, size: int = 4096) -> Path:
    tree = root / name
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "data.bin").write_bytes(b"x" * size)
    return tree


@pytest.fixture
def root(tmp_path: Path) -> Path:
    # conftest's autouse isolation writes its own files into tmp_path itself.
    scan = tmp_path.resolve() / "scan"
    scan.mkdir()
    return scan


def _no_refs():
    return []


def _later(days: float = 4) -> float:
    # ctime cannot be set back, so the clock moves forward instead.
    return time.time() + days * DAY


def _paths(items):
    return [Path(item["path"]).name for item in items]


def test_dry_run_lists_but_deletes_nothing(root):
    tree = _tree(root, "worker-scratch")
    report = janitor.run(_args(root), now=_later(), refs_source=_no_refs)
    assert _paths(report["deleted"]) == ["worker-scratch"]
    assert report["deleted"][0]["dry_run"] is True
    assert tree.exists()


def test_apply_deletes_only_stale_unused_trees_and_logs_them(tmp_path):
    root = tmp_path / "tmp"
    root.mkdir()
    stale = _tree(root, "stale")
    loose = root / "codex_review_x.jsonl"
    loose.write_text("{}\n")
    log = tmp_path / "janitor.jsonl"
    report = janitor.run(_args(root, apply=True, log=log), now=_later(), refs_source=_no_refs)
    assert sorted(_paths(report["deleted"])) == ["codex_review_x.jsonl", "stale"]
    assert not stale.exists() and not loose.exists()
    assert len(log.read_text().splitlines()) == 2


def test_recent_tree_is_kept(root):
    tree = _tree(root, "fresh")
    report = janitor.run(_args(root, apply=True), now=_later(2.5), refs_source=_no_refs)
    assert report["deleted"] == [] and tree.exists()
    assert "меньше срока" in report["kept"][0]["reason"]


def test_one_recent_file_deep_inside_keeps_the_whole_tree(root):
    tree = _tree(root, "mixed")
    now = _later()
    deep = tree / "sub" / "new.log"
    deep.write_text("still writing\n")
    os.utime(deep, (now - 3600, now - 3600))  # mtime "an hour ago" relative to the fake clock
    old = now - 10 * DAY
    for path in (tree, tree / "sub", tree / "sub" / "data.bin"):
        os.utime(path, (old, old))
    report = janitor.run(_args(root, apply=True), now=now, refs_source=_no_refs)
    assert report["deleted"] == [] and deep.exists()


@pytest.mark.parametrize("ref", [
    "{path}", "{path}/sub/data.bin", "--basetemp={path}/sub", "TMPDIR={path}",
])
def test_tree_used_by_a_process_is_kept(root, ref):
    tree = _tree(root, "busy")
    refs = lambda: [(4242, ref.format(path=tree))]  # noqa: E731
    report = janitor.run(_args(root, apply=True), now=_later(), refs_source=refs)
    assert report["deleted"] == [] and tree.exists()
    assert "4242" in report["kept"][0]["reason"]


@pytest.mark.parametrize("ref", ["{path}-other/file", "/var{path}", "{path}2"])
def test_similar_paths_are_not_holders(root, ref):
    tree = _tree(root, "busy")
    refs = lambda: [(4242, ref.format(path=tree))]  # noqa: E731
    report = janitor.run(_args(root, apply=True), now=_later(), refs_source=refs)
    assert _paths(report["deleted"]) == ["busy"] and not tree.exists()


def test_real_process_cwd_is_detected(root):
    tree = _tree(root, "cwd-held")
    proc = subprocess.Popen(["sleep", "30"], cwd=tree)
    try:
        report = janitor.run(_args(root, apply=True), now=_later())
    finally:
        proc.kill()
        proc.wait()
    assert tree.exists()
    assert str(proc.pid) in report["kept"][0]["reason"]


def test_git_repository_or_worktree_goes_to_the_owner(root):
    repo = _tree(root, "clone")
    (repo / ".git").mkdir()
    worktree = _tree(root, "linked")
    (worktree / ".git").write_text("gitdir: /somewhere/.git/worktrees/linked\n")
    report = janitor.run(_args(root, apply=True), now=_later(), refs_source=_no_refs)
    assert sorted(_paths(report["owner"])) == ["clone", "linked"]
    assert repo.exists() and worktree.exists()
    lines = janitor.render(report, True, 0)
    assert lines[0].startswith("TMP_JANITOR: ")
    assert "нужно решение владельца: 2 шт." in lines[0]


def _bind(directory: Path, name: str) -> socket.socket:
    """Bind by a relative name: CI tmp paths exceed the 108-byte AF_UNIX limit."""
    server = socket.socket(socket.AF_UNIX)
    here = os.getcwd()
    os.chdir(directory)
    try:
        server.bind(name)
    finally:
        os.chdir(here)
    return server


def test_keep_marker_socket_symlink_and_system_names_are_kept(root):
    marked = _tree(root, "marked")
    (marked / janitor.KEEP_MARKER).write_text("")
    sock_dir = _tree(root, "with-socket")
    server = _bind(sock_dir, "s")
    target = _tree(root / "elsewhere", "target")
    (root / "link").symlink_to(target)
    system = _tree(root, "systemd-private-abc")
    try:
        report = janitor.run(_args(root, apply=True), now=_later(), refs_source=_no_refs)
    finally:
        server.close()
    assert _paths(report["deleted"]) == ["elsewhere"]  # the real dir is fine, the link is not
    assert marked.exists() and sock_dir.exists() and system.exists()
    assert (root / "link").is_symlink()
    assert not target.exists()
    kept = {Path(item["path"]).name: item["reason"] for item in report["kept"]}
    owner = {Path(item["path"]).name: item["reason"] for item in report["owner"]}
    # A marker is a decision already taken; a stale socket tree is reported to the owner.
    assert "метка" in kept["marked"] and "сокет" in owner["with-socket"]
    assert {"link", "systemd-private-abc"}.isdisjoint(kept | owner)


def test_recheck_before_delete_keeps_a_tree_that_became_busy(root):
    tree = _tree(root, "race")
    calls = iter([[], [(7, str(tree))]])
    report = janitor.run(_args(root, apply=True), now=_later(), refs_source=lambda: next(calls))
    assert tree.exists()
    assert "изменилось" in report["kept"][0]["reason"]


def test_quiet_summary_below_report_threshold(root):
    _tree(root, "tiny", size=10)
    report = janitor.run(_args(root, apply=True), now=_later(), refs_source=_no_refs)
    assert janitor.render(report, True, 100)[0].startswith("tmp-janitor: удалено 1 шт.")
    assert janitor.render(report, True, 0)[0].startswith("TMP_JANITOR: удалено 1 шт.")


def test_main_refuses_relative_root_and_tiny_age(tmp_path):
    with pytest.raises(ValueError):
        janitor.candidates(["relative"])
    with pytest.raises(SystemExit):
        janitor.main(["--root", str(tmp_path), "--min-age-days", "0.5"])


def test_process_refs_include_own_children(tmp_path):
    tmp_path = tmp_path.resolve()
    proc = subprocess.Popen(["sleep", "30"], cwd=tmp_path)
    try:
        refs = janitor._process_refs()
    finally:
        proc.kill()
        proc.wait()
    assert (proc.pid, str(tmp_path)) in refs


def test_mount_point_or_other_filesystem_is_never_walked_into_deletion(root, monkeypatch):
    tree = _tree(root, "mounted")
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        if os.fspath(path) == str(root):
            values = list(info)
            values[2] = info.st_dev + 1  # st_dev: the scan root sits on another device
            return os.stat_result(values)
        return info

    monkeypatch.setattr(janitor.os, "lstat", lstat)
    report = janitor.run(_args(root, apply=True), now=_later(), refs_source=_no_refs)
    assert tree.exists() and report["deleted"] == []
    reasons = [item["reason"] for item in report["kept"] + report["owner"]]
    assert any("другая файловая система" in reason for reason in reasons)


def test_ctime_counts_as_touched_even_when_mtimes_are_old(root):
    """`cp -a` of an old tree keeps old mtimes; only ctime shows it is a fresh copy."""
    tree = _tree(root, "fresh-copy")
    old = time.time() - 10 * DAY
    for path in (tree / "sub" / "data.bin", tree / "sub", tree):
        os.utime(path, (old, old))
    report = janitor.run(_args(root, apply=True), now=time.time(), refs_source=_no_refs)
    assert tree.exists() and report["deleted"] == []
    report = janitor.run(_args(root), now=_later(4), refs_source=_no_refs)
    assert _paths(report["deleted"]) == ["fresh-copy"]


@pytest.mark.parametrize("layout", ["nested", "bare", "linked-deep"])
def test_repository_anywhere_inside_goes_to_the_owner(root, layout):
    tree = _tree(root, "scratch")
    inner = tree / "sub" / "deeper"
    inner.mkdir()
    if layout == "nested":
        (inner / ".git").mkdir()
    elif layout == "bare":
        for name in ("objects", "refs"):
            (inner / name).mkdir()
        (inner / "HEAD").write_text("ref: refs/heads/main\n")
    else:
        (inner / ".git").write_text("gitdir: /elsewhere/.git/worktrees/deeper\n")
    report = janitor.run(_args(root, apply=True), now=_later(), refs_source=_no_refs)
    assert tree.exists() and _paths(report["owner"]) == ["scratch"]
    assert str(inner) in report["owner"][0]["reason"]


def test_pytest_fixture_repositories_do_not_block_cleanup(root):
    tree = _tree(root, "orchestra-v9999")
    fixture = tree / "full" / "pytest-base" / "popen-gw0" / "test_merge0" / "repo"
    fixture.mkdir(parents=True)
    (fixture / ".git").mkdir()
    report = janitor.run(_args(root, apply=True), now=_later(), refs_source=_no_refs)
    assert _paths(report["deleted"]) == ["orchestra-v9999"] and not tree.exists()


def test_symlinked_root_is_refused(root, tmp_path):
    link = tmp_path / "linkroot"
    link.symlink_to(root)
    held = _tree(root, "held")
    with pytest.raises(ValueError):
        janitor.run(_args(link, apply=True), now=_later(), refs_source=_no_refs)
    assert held.exists()
    with pytest.raises(SystemExit):
        janitor.main(["--root", str(link)])


def test_relative_argument_from_a_parent_cwd_is_a_holder(root):
    tree = _tree(root, "served")
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "served/sub/data.bin"], cwd=root,
    )
    cmdline = Path(f"/proc/{proc.pid}/cmdline")
    deadline = time.monotonic() + 5
    while b"served" not in cmdline.read_bytes() and time.monotonic() < deadline:
        time.sleep(0.01)  # until exec replaced the forked parent's argv
    try:
        report = janitor.run(_args(root, apply=True), now=_later())
    finally:
        proc.kill()
        proc.wait()
    assert tree.exists()
    assert str(proc.pid) in report["kept"][0]["reason"]


def test_dead_socket_is_a_file_only_with_the_owner_switch(root):
    tree = _tree(root, "pytest-scratch")
    server = _bind(tree, f"dead-{os.getpid()}.sock")
    server.close()  # nobody listens any more, the file stays
    args = _args(root, apply=True)
    report = janitor.run(args, now=_later(), refs_source=_no_refs)
    assert tree.exists() and "сокет" in report["owner"][0]["reason"]
    args.dead_sockets = True
    report = janitor.run(args, now=_later(), refs_source=_no_refs)
    assert _paths(report["deleted"]) == ["pytest-scratch"] and not tree.exists()


def test_live_socket_keeps_the_tree_even_with_the_owner_switch(root):
    tree = _tree(root, "service")
    server = _bind(tree, "live.sock")
    server.listen()
    try:
        args = _args(root, apply=True)
        args.dead_sockets = True
        report = janitor.run(args, now=_later(), refs_source=_no_refs)
    finally:
        server.close()
    assert tree.exists() and report["deleted"] == []


def test_fifo_keeps_the_tree(root):
    tree = _tree(root, "pipe")
    os.mkfifo(tree / "fifo")
    args = _args(root, apply=True)
    args.dead_sockets = True
    report = janitor.run(args, now=_later(), refs_source=_no_refs)
    assert tree.exists() and "канал" in report["owner"][0]["reason"]


def test_future_timestamp_goes_to_the_owner(root):
    tree = _tree(root, "future")
    ahead = time.time() + 400 * DAY
    os.utime(tree / "sub" / "data.bin", (ahead, ahead))
    report = janitor.run(_args(root, apply=True), now=time.time(), refs_source=_no_refs)
    assert tree.exists() and "будущем" in report["owner"][0]["reason"]


def test_mount_point_inside_keeps_the_tree(root):
    tree = _tree(root, "mounted-inside")
    host = janitor.Host(bound_sockets=set(), mount_points={str(tree / "sub")})
    report = janitor.run(_args(root, apply=True), now=_later(), refs_source=_no_refs, host=host)
    assert tree.exists() and "монтирования" in report["owner"][0]["reason"]


def test_leftover_trash_of_an_interrupted_run_is_finished(root):
    leftover = root / f"{janitor.TRASH_PREFIX}123-old"
    leftover.mkdir()
    (leftover / "f").write_text("x")
    janitor.run(_args(root, apply=True), now=_later(), refs_source=_no_refs)
    assert not leftover.exists()
    dry = root / f"{janitor.TRASH_PREFIX}124-old"
    dry.mkdir()
    janitor.run(_args(root), now=_later(), refs_source=_no_refs)
    assert dry.exists()  # a dry run deletes nothing at all


def test_holder_seen_only_after_rename_restores_the_tree(root):
    tree = _tree(root, "late")
    trash = root / f"{janitor.TRASH_PREFIX}{os.getpid()}-late"
    calls = iter([[], [], [(9, str(trash))]])
    report = janitor.run(_args(root, apply=True), now=_later(), refs_source=lambda: next(calls))
    assert tree.exists() and not trash.exists()
    assert "переименования" in report["kept"][0]["reason"]


def test_owner_items_are_announced_once_a_week(tmp_path):
    state = str(tmp_path / "janitor-state.json")
    report = {"deleted": [], "kept": [], "errors": [],
              "owner": [{"path": "/tmp/a", "bytes": 1, "newest": 0, "reason": "git"}]}
    assert janitor.remember_owner(report, state, now=1000) == 1
    assert janitor.render(report, True, 100, 1)[0].startswith("TMP_JANITOR: ")
    assert janitor.remember_owner(report, state, now=1000 + DAY) == 0
    assert janitor.render(report, True, 100, 0)[0].startswith("tmp-janitor: ")
    assert janitor.remember_owner(report, state, now=1000 + 8 * DAY) == 1
    report["owner"] = []
    assert janitor.remember_owner(report, state, now=1000 + 9 * DAY) == 0
    report["owner"] = [{"path": "/tmp/a", "bytes": 1, "newest": 0, "reason": "git"}]
    assert janitor.remember_owner(report, state, now=1000 + 9 * DAY) == 1  # forgotten once gone
    assert janitor.remember_owner(report, None, now=0) is None


def test_unreadable_socket_table_keeps_every_socket_tree(root):
    tree = _tree(root, "unknown")
    server = _bind(tree, f"gone-{os.getpid()}.sock")
    server.close()
    host = janitor.Host(set(), set(), unknown_sockets=True)
    args = _args(root, apply=True)
    args.dead_sockets = True
    report = janitor.run(args, now=_later(), refs_source=_no_refs, host=host)
    assert tree.exists() and report["deleted"] == []


def test_many_chromium_dirs_use_constant_proc_scans_not_quadratic(root):
    """P2 regression: thousands of Chromium temp dirs must not trigger O(N) /proc scans."""
    count = 1_000
    for i in range(count):
        (root / f"org.chromium.Chromium.{i:06d}").mkdir()
    noise_refs = [(1000 + (i % 50), f"/usr/lib/x86_64-linux-gnu/libfake_{i}.so") for i in range(5_000)]
    scan_calls = 0

    def refs_source():
        nonlocal scan_calls
        scan_calls += 1
        return noise_refs

    t0 = time.monotonic()
    report = janitor.run(_args(root, apply=True), now=_later(), refs_source=refs_source)
    elapsed = time.monotonic() - t0
    assert len(report["deleted"]) == count
    assert scan_calls == 3, f"expected 3 batched /proc scans, got {scan_calls}"
    assert elapsed < 3.0, f"batched cleanup too slow: {elapsed:.2f}s"


def test_batch_delete_preserves_late_holder_while_deleting_siblings(root):
    a = _tree(root, "alpha")
    b = _tree(root, "beta")
    c = _tree(root, "gamma")
    d = _tree(root, "delta")
    trash_c = root / f"{janitor.TRASH_PREFIX}{os.getpid()}-gamma"
    calls = iter([
        [],
        [(77, str(b))],
        [(88, str(trash_c))],
    ])
    scan_calls = 0

    def refs_source():
        nonlocal scan_calls
        scan_calls += 1
        return next(calls)

    report = janitor.run(_args(root, apply=True), now=_later(), refs_source=refs_source)
    assert scan_calls == 3
    assert sorted(_paths(report["deleted"])) == ["alpha", "delta"]
    assert not a.exists() and not d.exists()
    assert b.exists() and c.exists() and not trash_c.exists()
    kept = {Path(item["path"]).name: item["reason"] for item in report["kept"]}
    assert "изменилось" in kept["beta"]
    assert "переименования" in kept["gamma"]


def test_holder_index_handles_spaces_and_multiple_refs_in_single_string(root):
    spaced = _tree(root, "my scratch dir")
    first = _tree(root, "first")
    second = _tree(root, "second")
    free = _tree(root, "free")
    refs = [
        (11, f"PATH={first}:{second}/bin"),
        (22, f"{spaced}/sub/data.bin"),
        (33, f"/var{free}/sub"),
        (44, f"{free}2"),
    ]
    index = janitor._HolderIndex(refs, [str(root)])
    assert index.holders(str(first)) == [11]
    assert index.holders(str(second)) == [11]
    assert index.holders(str(spaced)) == [22]
    assert index.holders(str(free)) == []


def test_process_refs_with_roots_filters_noise_and_keeps_matching_child(root):
    tree = _tree(root, "active-cwd")
    proc = subprocess.Popen(["sleep", "30"], cwd=tree)
    try:
        all_refs = janitor._process_refs()
        filtered = janitor._process_refs(roots=[str(root)])
    finally:
        proc.kill()
        proc.wait()
    assert (proc.pid, str(tree)) in filtered
    assert len(filtered) < len(all_refs)


@pytest.fixture
def offline_cli(root, monkeypatch):
    monkeypatch.setattr(janitor.Host, "read", lambda: janitor.Host(set(), set()))
    monkeypatch.setattr(janitor, "_process_refs", lambda **kwargs: [])
    return ["--root", str(root), "--min-age-days", "3", "--dead-sockets"]


@pytest.mark.parametrize("age", ["1", "2.999", "nan", "inf"])
def test_unsafe_age_is_rejected_before_apply(root, age, capsys):
    with pytest.raises(SystemExit) as exc:
        janitor.main(["--apply", "--root", str(root), "--min-age-days", age])
    assert exc.value.code == 2
    assert "TMP_JANITOR:" in capsys.readouterr().err


def test_exact_age_boundary_is_kept(root):
    path = root / "boundary"
    path.touch()
    now = max(path.stat().st_ctime, path.stat().st_mtime, path.stat().st_atime) + 3 * DAY
    args = _args(root, apply=True)
    host = janitor.Host(set(), set())
    assert janitor.run(args, now, _no_refs, host)["deleted"] == []
    assert path.exists()
    assert len(janitor.run(args, now + 1, _no_refs, host)["deleted"]) == 1


def test_state_only_changes_on_successful_apply(offline_cli, tmp_path, root, monkeypatch):
    state = tmp_path / "state.json"
    log = tmp_path / "deleted.jsonl"
    options = [*offline_cli, "--state", str(state), "--log", str(log), "--report-mb", "0"]
    assert janitor.main(options) == 0
    assert not state.exists()
    with pytest.raises(SystemExit):
        janitor.main([*options, "--apply", "--dry-run"])
    tree = _tree(root, "old")
    repo = _tree(root, "repo")
    (repo / ".git").mkdir()
    now = _later()
    monkeypatch.setattr(janitor.time, "time", lambda: now)
    prior = {"owner_reported": {str(repo): now - DAY}}
    state.write_text(json.dumps(prior))
    inode = state.stat().st_ino
    assert janitor.main([*options, "--dry-run"]) == 0
    assert state.stat().st_ino == inode and json.loads(state.read_text()) == prior
    assert tree.exists() and not log.exists()
    assert janitor.main([*options, "--apply"]) == 0
    assert state.stat().st_ino != inode
    assert json.loads(state.read_text()) == {**prior, "last_success_at": now}
    assert not tree.exists() and len(log.read_text().splitlines()) == 1
    now += DAY
    assert janitor.main([*options, "--apply"]) == 0
    assert json.loads(state.read_text()) == {**prior, "last_success_at": now}


@pytest.mark.parametrize("failure", ["missing-root", "replace", "delete", "post-scan"])
def test_failed_job_preserves_previous_state(offline_cli, root, tmp_path, monkeypatch, capsys, failure):
    state = tmp_path / "state.json"
    prior = '{"owner_reported": {}, "last_success_at": 1}'
    state.write_text(prior)
    options = [*offline_cli, "--apply", "--state", str(state)]
    tree = _tree(root, "scratch")
    now = _later()
    monkeypatch.setattr(janitor.time, "time", lambda: now)

    def fail(*args, **kwargs):
        raise OSError("fixture failure")

    if failure == "missing-root":
        options += ["--root", str(root / "absent")]
    elif failure == "replace":
        monkeypatch.setattr(janitor.os, "replace", fail)
    elif failure == "delete":
        monkeypatch.setattr(janitor, "_remove", fail)
    else:
        snapshots = iter([_no_refs, _no_refs, fail])
        monkeypatch.setattr(janitor, "_process_refs", lambda **kwargs: next(snapshots)())
    assert janitor.main(options) == 1
    captured = capsys.readouterr()
    assert "TMP_JANITOR:" in captured.out + captured.err
    assert state.read_text() == prior and not list(tmp_path.glob(".tmp_janitor-*.tmp"))
    if failure in ("post-scan", "missing-root"):
        assert tree.exists()


def test_leftovers_keep_age_original_holders_and_socket_protections(root):
    prefix = f"{janitor.TRASH_PREFIX}101-"
    active = _tree(root, prefix + "active")
    held = _tree(root, prefix + "held")
    busy = _tree(root, prefix + "busy")
    _bind(busy, "listener").close()
    fresh = _tree(root, prefix + "fresh")
    now = _later()
    os.utime(fresh, (now, now))
    _tree(root, prefix + "old")
    args = _args(root, apply=True)
    args.dead_sockets = True
    host = janitor.Host({str(root / "busy/listener")}, set())
    refs = [(1, str(active)), (2, str(root / "held"))]
    report = janitor.run(args, now, lambda: refs, host)
    assert _paths(report["deleted"]) == [prefix + "old"]
    assert all(path.exists() for path in (active, held, busy, fresh))


@pytest.mark.parametrize("late", ["original", "renamed", "relative", "unknown", "argv"])
def test_late_bind_or_original_argument_restores_tree(root, monkeypatch, late):
    tree = _tree(root, "worker@1")
    _bind(tree, "listener").close()
    args = _args(root, apply=True)
    args.dead_sockets = True
    trash = root / f"{janitor.TRASH_PREFIX}{os.getpid()}-{tree.name}"
    bindings = {"original": str(tree / "listener"), "renamed": str(trash / "listener"),
                "relative": "listener"}
    final = janitor.Host({bindings[late]} if late in bindings else set(), set(),
                         unknown_sockets=late == "unknown")
    snapshots = iter([janitor.Host(set(), set()), janitor.Host(set(), set()), final])
    monkeypatch.setattr(janitor.Host, "read", lambda: next(snapshots))
    refs = iter([[], [], [(7, str(tree))] if late == "argv" else []])
    report = janitor.run(args, _later(), lambda: next(refs))
    assert tree.exists() and not trash.exists()
    assert not report["deleted"] and not report["errors"]


def test_large_dead_socket_batches_index_unusual_names_once(root, monkeypatch):
    count = 1200
    for i in range(count):
        _bind(root, f"worker@{i}").close()
    args = _args(root, apply=True)
    args.dead_sockets = True
    monkeypatch.setattr(janitor, "DELETE_BATCH_SIZE", 500)
    scans = searches = 0

    class Reference(str):
        def find(self, *args):
            nonlocal searches
            searches += 1
            return super().find(*args)

    refs = [(i, Reference(f"{root}/worker@other{i}/cache")) for i in range(1500)]
    refs.append((9001, Reference(f"{root}/worker@50")))

    def snapshot():
        nonlocal scans
        scans += 1
        return refs

    host = janitor.Host({"worker@100"}, set())
    report = janitor.run(args, _later(), snapshot, host)
    assert scans == 7  # initial plus two checks per batch
    assert searches <= 4 * len(refs) * scans
    assert len(report["deleted"]) == count - 2
    assert sorted(p.name for p in root.iterdir()) == ["worker@100", "worker@50"]


def test_index_matches_reference_boundaries_for_punctuation(root):
    names = ["a", "a b", "a b2", "a-b", "a@b", "a:b", "a+b", "é", "x=y"]
    refs = [(i, f"--arg={root}/{name}:{root}/a b/file") for i, name in enumerate(names)]
    refs += [(42, f"prefix{root}/a@b"), (43, f"{root}/a-b2"), (44, f"{root}/a b!")]
    index = janitor._HolderIndex(refs, [str(root)])
    for name in names:
        path = str(root / name)
        assert index.holders(path) == janitor.holders(path, refs)


def test_new_relative_socket_created_after_first_inspection_is_protected(root):
    tree = _tree(root, "late-bind")
    args = _args(root, apply=True)
    args.dead_sockets = True
    host = janitor.Host(set(), set())
    trash = root / f"{janitor.TRASH_PREFIX}{os.getpid()}-{tree.name}"

    def snapshot():
        if trash.exists():
            _bind(trash, "late").close()
            host.bound_sockets.add("late")
        return []

    report = janitor.run(args, _later(), snapshot, host)
    assert (tree / "late").is_socket()
    assert not report["deleted"] and not report["errors"]


def test_synthetic_proc_cwd_fd_maps_and_relative_args(root, tmp_path):
    proc = tmp_path / "processes"
    pid = os.getpid() + 1
    entry = proc / str(pid)
    (entry / "fd").mkdir(parents=True)
    (entry / "cwd").symlink_to(root)
    (entry / "fd/4").symlink_to(root / "held@fd/data")
    (entry / "cmdline").write_bytes(b"python\0--path=relative name/file\0")
    (entry / "maps").write_text(f"0-1 r-xp 0 00:00 1 {root}/mapped/file\n")
    (entry / "environ").write_bytes(os.fsencode(f"WORK={root}/environment\0"))
    refs = janitor._process_refs(proc=proc, roots=[str(root)])
    index = janitor._HolderIndex(refs, [str(root)])
    for name in ("relative name", "held@fd", "mapped", "environment"):
        assert index.holders(str(root / name)) == [pid]


@pytest.mark.parametrize("mode", ["--dry-run", "--apply"])
def test_repeatable_exclusions_match_immediate_and_recovered_names(
        offline_cli, root, monkeypatch, capsys, mode):
    prefix = janitor.TRASH_PREFIX
    protected = [
        _tree(root, "keep-one"),
        _tree(root, "archive7"),
        _tree(root, f"{prefix}101-keep-two"),
        _tree(root, f"{prefix}102-direct"),
    ]
    eligible = [
        _tree(root, "Keep-three"),
        _tree(root, "archiveX"),
        _tree(root, f"{prefix}103-scratch"),
    ]
    _tree(eligible[0], "keep-nested")
    now = _later()
    monkeypatch.setattr(janitor.time, "time", lambda: now)
    options = [
        *offline_cli, mode, "--exclude-name", "keep-*",
        "--exclude-name", "archive[0-9]", "--exclude-name", f"{prefix}102-*",
    ]
    assert janitor.main(options) == 0
    output = capsys.readouterr().out
    for path in protected:
        assert path.exists() and str(path) not in output
    for path in eligible:
        assert str(path) in output
        assert path.exists() == (mode == "--dry-run")


def test_no_exclusion_by_default(offline_cli, root, monkeypatch):
    ordinary = _tree(root, "keep-one")
    leftover = _tree(root, f"{janitor.TRASH_PREFIX}101-keep-two")
    now = _later()
    monkeypatch.setattr(janitor.time, "time", lambda: now)
    assert janitor.main([*offline_cli, "--apply"]) == 0
    assert not ordinary.exists() and not leftover.exists()
