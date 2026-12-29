from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from app import db, tm
from app.task_store import SCHEMA_VERSION, TaskConflict, TaskStore
from tests.test_task_runtime import runtime


def _projection_head(runtime):
    with db._conn(runtime.database) as conn:
        return conn.execute('SELECT git_head FROM task_projection_meta WHERE singleton=1').fetchone()[0]


def _check_reads(title):
    assert tm.api_get_task('1', 'local-project')['title'] == title
    assert [t['title'] for t in tm.api_list_tasks('local-project')['tasks']] == [title]


def test_fresh_projection_runs_no_subprocesses(runtime, monkeypatch):
    tm.api_create_task('local-project', 'Before')
    tm.api_update_task('1', title='After', project='local-project')
    assert _projection_head(runtime) == runtime.store.head

    def unexpected_git(*args, **kwargs):
        pytest.fail('git must not run on fresh read')

    monkeypatch.setattr('subprocess.run', unexpected_git)
    _check_reads('After')


def test_readers_finish_while_another_thread_holds_writer_lock(runtime):
    tm.api_create_task('local-project', 'Ready')
    with ThreadPoolExecutor(max_workers=1) as pool:
        with runtime.store._lock():
            pool.submit(_check_reads, 'Ready').result(timeout=3)


@pytest.mark.parametrize('first', ['get', 'list'])
def test_external_commit_refreshes_on_first_read(runtime, first):
    tm.api_create_task('local-project', 'Before')
    external = TaskStore(runtime.store.root, origin='')
    revision = external.get('project', '1')['revision']
    external.update('project', '1', expected_revision=revision, title='After')
    head = external.head
    assert runtime.store.read_head_fast() == head != _projection_head(runtime)
    with patch.object(runtime, 'refresh', wraps=runtime.refresh) as refresh:
        if first == 'get':
            assert tm.api_get_task('1', 'local-project')['title'] == 'After'
        else:
            assert tm.api_list_tasks('local-project')['tasks'][0]['title'] == 'After'
        assert _projection_head(runtime) == head
        _check_reads('After')
        refresh.assert_called_once_with()


def test_missing_projection_metadata_forces_refresh(runtime):
    tm.api_create_task('local-project', 'Ready')
    with db._conn(runtime.database) as conn:
        conn.execute('DELETE FROM task_projection_meta')
    _check_reads('Ready')
    assert _projection_head(runtime) == runtime.store.head


def test_nested_reads_skip_validation_inside_operation(runtime):
    tm.api_create_task('local-project', 'Ready')
    with runtime.operation(), patch.object(runtime.store, '_lock', side_effect=AssertionError), \
            patch.object(runtime.store, 'read_head_fast', side_effect=AssertionError):
        _check_reads('Ready')


def test_packed_loose_override_and_detached_head(runtime):
    store = runtime.store
    store._git('pack-refs', '--all', '--prune')
    assert not (store.root / '.git/refs/heads/main').exists()
    assert store.read_head_fast() == store.head
    store.create('project', 'Next', request_key='next')
    assert store.read_head_fast() == store.head
    store._git('checkout', '--detach', 'HEAD~1')
    assert store.read_head_fast() == store.head


def test_linked_worktree_uses_relative_gitdir_and_common_refs(runtime, tmp_path):
    root = tmp_path / 'linked'
    runtime.store._git('worktree', 'add', '-b', 'topic', str(root))
    store = TaskStore(root, origin='')
    assert store.read_head_fast() == store.head
    (root / '.git').write_text('gitdir: ../tasks/.git/worktrees/linked\n')
    assert store.read_head_fast() == store.head
    runtime.store._git('pack-refs', '--all', '--prune')
    assert store.read_head_fast() == store.head


def test_invalid_head_retries_under_operation(runtime):
    tm.api_create_task('local-project', 'Ready')
    head = runtime.store.root / '.git/HEAD'
    original = head.read_bytes()
    head.write_text('invalid\n')
    assert runtime.store.read_head_fast() is None

    # Simulate the writer restoring HEAD before the locked Git check.
    refresh = runtime.refresh

    def recover():
        head.write_bytes(original)
        refresh()

    with patch.object(runtime, 'refresh', side_effect=recover) as retry:
        _check_reads('Ready')
        retry.assert_called_once_with()


@pytest.mark.parametrize('marker', ['missing', 'symlink', 'unsupported'])
def test_schema_guard_still_applies_to_fresh_reads(runtime, marker):
    tm.api_create_task('local-project', 'Ready')
    path = runtime.store.root / 'task-store.json'
    if marker == 'unsupported':
        path.write_text('{"schema_version": %d}' % (SCHEMA_VERSION + 1))
    else:
        path.rename(path.with_suffix('.backup'))
        if marker == 'symlink':
            path.symlink_to(path.with_suffix('.backup'))
    with pytest.raises(TaskConflict) as expected:
        runtime.store._ready()
    with pytest.raises(TaskConflict) as actual:
        tm.api_get_task('1', 'local-project')
    assert str(actual.value) == str(expected.value)


def test_lock_path_is_cached_and_missing_parent_is_rechecked(runtime, tmp_path):
    store = TaskStore(runtime.store.root, origin='')
    with patch.object(store, '_git', wraps=store._git) as git:
        for _ in range(3):
            with store._lock():
                pass
        git.assert_called_once_with('rev-parse', '--git-path', 'orchestra-tasks.lock')
        store._lock_path = tmp_path / 'missing' / 'orchestra-tasks.lock'
        with store._lock():
            assert store._lock_path.parent.is_dir()
        assert git.call_count == 2


def test_dirty_project_blocks_writes_but_reads_use_last_commit(runtime):
    tm.api_create_task('local-project', 'Committed')
    (runtime.store.root / 'projects/untracked').write_text('dirty')
    with pytest.raises(TaskConflict, match='uncommitted task changes'):
        tm.api_update_task('1', project='local-project', title='Rejected')
    _check_reads('Committed')


@pytest.fixture
def gitdir(tmp_path):
    path = tmp_path / '.git'
    (path / 'refs/heads').mkdir(parents=True)
    (path / 'HEAD').write_text('ref: refs/heads/main\n')
    return path


def test_exact_packed_ref_and_sha256(gitdir):
    store = TaskStore(gitdir.parent, origin='')
    sha = 'a' * 64
    other = 'b' * 64
    (gitdir / 'packed-refs').write_text(
        f'# pack-refs with: peeled\n{other} refs/heads/main-old\n^{other}\n{sha} refs/heads/main\n')
    assert store.read_head_fast() == sha
    (gitdir / 'HEAD').write_text(sha + '\n')
    assert store.read_head_fast() == sha


@pytest.mark.parametrize('ref', ['../outside', '/absolute', 'refs/heads/../other',
                                 'refs//heads/main', 'refs/heads/main.lock', 'refs/heads/main\x00'])
def test_unsafe_ref_never_uses_packed_entry(gitdir, ref):
    (gitdir / 'HEAD').write_text(f'ref: {ref}\n')
    (gitdir / 'packed-refs').write_text(f'{"a" * 40} {ref}\n')
    assert TaskStore(gitdir.parent, origin='').read_head_fast() is None


@pytest.mark.parametrize('case', ['chain', 'symlink', 'symlink_parent', 'nonhex', 'reftable'])
def test_unsupported_layout_never_uses_stale_packed_ref(gitdir, case):
    main = gitdir / 'refs/heads/main'
    (gitdir / 'packed-refs').write_text(f'{"a" * 40} refs/heads/main\n')
    if case == 'chain':
        main.write_text('ref: refs/heads/other\n')
    elif case == 'symlink':
        main.symlink_to('missing')
    elif case == 'symlink_parent':
        main.parent.rename(gitdir / 'other')
        main.parent.symlink_to(gitdir / 'other')
    elif case == 'nonhex':
        main.write_text('Z' * 40)
    else:
        (gitdir / 'reftable').mkdir()
    assert TaskStore(gitdir.parent, origin='').read_head_fast() is None
