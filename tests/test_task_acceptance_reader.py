"""Offline compatibility of Git task contracts and the SQLite projection."""
import json
import subprocess
import uuid

import pytest

from app import acceptance, db, tm
from app.task_runtime import TaskRuntime, task_runtime_mode
from app.task_store import TaskConflict, TaskStore, _bytes, _DEFAULTS, validate_acceptance
from scripts.downgrade_task_acceptance import downgrade


ACTOR = {'session_id': 'parent', 'name': 'parent', 'role': 'orchestrator', 'scope': 'sample'}
V1 = {
    'command': 'python -m pytest', 'manifest_paths': ['pytest.ini', 'tests'], 'required': True,
    'version': 1, 'revision': 4, 'updated_at': '2026-01-01T00:00:00Z', 'updated_by': ACTOR,
}
V2 = {
    **V1, 'version': 2, 'criterion': 'Preserve labels ✓', 'env': 'default', 'base_sha': 'a' * 40,
    'absent_at_base': ['tests/test_new.py'], 'pinned_inputs': {'tests/test_existing.py': 'b' * 40},
}


@pytest.fixture
def store(tmp_path):
    root = tmp_path / 'source'
    subprocess.run(['git', 'init', '-b', 'main', str(root)], check=True, capture_output=True)
    store = TaskStore(root, origin='')
    store._git('config', 'user.name', 'Task Test')
    store._git('config', 'user.email', 'tasks@example.invalid')
    store.initialize()
    return store


def seed(store, *contracts):
    """Simulate an incoming Git snapshot without relying on a v2 writer."""
    files = {}
    for number, contract in enumerate(contracts, 1):
        record = {
            **_DEFAULTS, 'schema_version': 2, 'id': str(uuid.UUID(int=number)),
            'project_id': 'sample', 'origin': '', 'number': number, 'title': 'Task',
            'created_at': 'now', 'updated_at': 'now', 'creation_key': str(number),
            'creation_fingerprint': str(number), 'acceptance': contract,
        }
        files[store._path(record)] = _bytes(record)
    store._commit_files(files, 'Import synthetic tasks')


@pytest.mark.parametrize('contract', [
    V2, {**V2, 'env': 'future-2.0'}, {**_DEFAULTS['acceptance'], 'version': 2},
])
def test_projection_and_unrelated_edits_round_trip(store, tmp_path, monkeypatch, contract):
    seed(store, V1, contract)
    catalog = tmp_path / 'catalog.yaml'
    catalog.write_text('version: 1\nprojects: []\n')
    monkeypatch.setenv('ORCHESTRA_PROJECT_CATALOG', str(catalog))
    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'projection.db')
    db.init_db()
    with task_runtime_mode(TaskRuntime(store, db.DB_PATH)) as runtime:
        with db._conn() as conn:
            row = tm.resolve_task_ref(conn, '2', 'git:sample')
            oracle = tm.parse_acceptance_oracle(row['acceptance_oracle_json'])
            assert {'command': row['acceptance_command'], **oracle} == contract
        tm.api_update_task('2', project='git:sample', title='Renamed', priority=3)
        current = store.get('sample', '2')
        assert current['acceptance'] == contract and current['title'] == 'Renamed'
        head = store.head
        for changes in ({'acceptance_command': 'other'}, {'acceptance_manifest': []},
                        {'acceptance_required': False, 'acceptance_actor': ACTOR}):
            with pytest.raises(ValueError, match='read-only'):
                tm.api_update_task('2', project='git:sample', **changes)
        with pytest.raises(ValueError, match='read-only'), runtime.operation(), db._conn() as conn:
            conn.execute("UPDATE tm_tasks SET acceptance_oracle_json='{}' WHERE id=?", (row['id'],))
            runtime.publish(conn, row['id'])
        assert store.head == head
        tm.api_update_task('1', project='git:sample', acceptance_command='pytest', acceptance_actor=ACTOR)
        updated = store.get('sample', '1')['acceptance']
        assert updated['version'] == 1 and updated['revision'] == 5
        assert updated['command'] == 'pytest'


def test_store_cannot_create_upgrade_rewrite_or_downgrade(store):
    seed(store, V1, V2)
    head = store.head
    for key in ('new', '1'):
        with pytest.raises(ValueError, match='read-only'):
            store.create('sample', 'Task', request_key=key, acceptance=V2)
    for ref, replacement in [('1', V2), ('2', V1), ('2', _DEFAULTS['acceptance']),
                             ('2', {**V2, 'criterion': 'Different'})]:
        task = store.get('sample', ref)
        with pytest.raises(ValueError, match='read-only'):
            store.update('sample', ref, expected_revision=task['revision'], acceptance=replacement)
    assert store.head == head


def test_sync_refuses_incoming_downgrade_before_advancing_head(store, tmp_path):
    seed(store, V2)
    peer = TaskStore(tmp_path / 'peer', origin='V')
    store._git('clone', '--no-hardlinks', str(store.root), str(peer.root))
    before = peer.head
    seed(store, V1)
    with pytest.raises(TaskConflict, match='downgrade'):
        peer.sync()
    assert peer.head == before and peer.get('sample', '1')['acceptance'] == V2


def test_future_contract_prevents_export(store, tmp_path):
    seed(store, V2, {**V1, 'version': 3})
    backup, output = tmp_path / 'backup.bundle', tmp_path / 'output'
    with pytest.raises(ValueError, match='unsupported acceptance version'):
        downgrade(store.root, apply=True, backup=backup, output=output)
    assert not output.exists() and not backup.exists()


@pytest.mark.parametrize('version', [None, 0, 3, '2', True, 2.0])
def test_unknown_versions_cannot_fall_back_to_legacy(version):
    contract = {**V1, 'version': version}
    with pytest.raises(ValueError):
        validate_acceptance(contract)
    with pytest.raises(ValueError):
        tm.parse_acceptance_oracle(json.dumps({k: v for k, v in contract.items() if k != 'command'}))


@pytest.mark.parametrize('bad', [
    {'criterion': []}, {'env': {'X': 'Y'}}, {'env': 'K=V'}, {'env': '../profile'}, {'env': ''},
    {'revision': True}, {'revision': 0}, {'updated_at': 7}, {'updated_by': []},
    {'base_sha': 'a' * 8}, {'base_sha': None}, {'base_sha': 'z' * 40},
    {'absent_at_base': 'a'}, {'absent_at_base': ['a', 'a']}, {'absent_at_base': [1]},
    {'pinned_inputs': ['a']}, {'pinned_inputs': {'a': None}}, {'pinned_inputs': {'a': '0' * 40}},
    {'pinned_inputs': {'tests/test_new.py': 'a' * 40}}, {'command': ''}, {'extra': 'field'},
])
def test_invalid_v2_fields_fail_closed(bad):
    with pytest.raises(ValueError):
        validate_acceptance({**V2, **bad})


@pytest.mark.parametrize('path', ['', '.', '../file', '/file', 'a//b', 'a/./b', '.git/config',
                                  'a\\b', 'a\nb', 'a\0b', ':!tests', 'tests/*', 'a/../b', 'C:/file'])
def test_all_v2_path_sets_reject_unsafe_paths(path):
    for change in ({'manifest_paths': [path]}, {'absent_at_base': [path]},
                   {'pinned_inputs': {path: 'c' * 40}}):
        with pytest.raises(ValueError):
            validate_acceptance({**V2, **change})


@pytest.mark.parametrize('profile', ['default', 'future'])
def test_v2_cannot_run_as_legacy(monkeypatch, tmp_path, profile):
    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'empty.db')
    monkeypatch.setattr(acceptance, 'get_session', lambda _: {'scope': 'sample', 'task_id': '1'})
    monkeypatch.setattr(tm, 'resolve_scoped_task_identity', lambda *_: {'id': 1})
    oracle = {k: v for k, v in V2.items() if k != 'command'}
    monkeypatch.setattr(tm, 'get_task_by_id', lambda *_: {
        'acceptance_command': V2['command'], 'acceptance_oracle_json': json.dumps({**oracle, 'env': profile}),
    })
    with pytest.raises(acceptance.AcceptanceCommandError, match='compatible verifier'):
        acceptance.command_for_session('worker')


def test_export_requires_new_backup_and_clean_source(store, tmp_path):
    seed(store, V2)
    backup, output = tmp_path / 'backup.bundle', tmp_path / 'output'
    head = store.head
    assert downgrade(store.root, backup=backup, output=output) == {'dry_run': True, 'tasks': 1, 'contracts': 1}
    assert not output.exists() and not backup.exists()
    with pytest.raises(ValueError):
        downgrade(store.root, apply=True, output=output)
    with pytest.raises(ValueError):
        downgrade(store.root, apply=True, backup=backup, output=store.root / 'out')
    backup.write_bytes(b'preserve')
    with pytest.raises(ValueError):
        downgrade(store.root, apply=True, backup=backup, output=output)
    assert backup.read_bytes() == b'preserve'
    (store.root / 'untracked').touch()
    with pytest.raises(ValueError):
        downgrade(store.root, apply=True, backup=tmp_path / 'new.bundle', output=output)
    assert store.head == head and not output.exists()


def test_export_preserves_original_history_and_legacy_tasks(store, tmp_path):
    seed(store, V1, V2, _DEFAULTS['acceptance'])
    backup, output = tmp_path / 'backup.bundle', tmp_path / 'output'
    head = store.head
    assert downgrade(store.root, apply=True, backup=backup, output=output) == {
        'dry_run': False, 'tasks': 3, 'contracts': 1,
    }
    assert store.head == head and store.get('sample', '2')['acceptance'] == V2
    assert store._git('bundle', 'list-heads', str(backup), 'HEAD').stdout.split() == [head, 'HEAD']
    target = TaskStore(output, origin='')
    assert target._git('rev-parse', 'HEAD^').stdout.strip() == head
    assert not target._git('remote').stdout
    for ref, expected in [('1', V1), ('2', V1), ('3', _DEFAULTS['acceptance'])]:
        before = store.get('sample', ref)
        after = target.get('sample', ref)
        assert after == {**before, 'acceptance': expected, 'revision': after['revision']}
    assert downgrade(output) == {'dry_run': True, 'tasks': 3, 'contracts': 0}
