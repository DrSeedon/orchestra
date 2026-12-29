"""Task state in Git. Local operations never contact a remote.

Each task has one file. Git owns history and merge conflicts; SQLite is only a
projection, refreshed by the runtime after a successful local write or sync.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import copy
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import threading
import uuid

from app import goal_writer
from app.task_refs import TaskRef, parse_task_ref


class TaskConflict(RuntimeError):
    """A concurrent edit, duplicate identity or native Git conflict needs resolution."""


class TaskCreateConflict(TaskConflict):
    """An accepted creation request belongs to a different payload."""


SCHEMA_VERSION = 2

_DEFAULTS = {
    'description': '', 'status': 'new', 'priority': 2, 'assignee': '', 'price_rub': 0,
    'acceptance': {'command': '', 'manifest_paths': [], 'required': False},
    'git_commits': [], 'evidence_refs': [], 'completed_at': None, 'tags': [],
}
_MUTABLE = frozenset({'title', *_DEFAULTS})
_STATUSES = frozenset({'backlog', 'new', 'in_progress', 'done', 'cancelled', 'paid'})
_ORACLE_FIELDS = {'manifest_paths', 'required', 'version', 'revision', 'updated_at', 'updated_by'}
GOAL_FIELDS = frozenset({'criterion', 'env', 'base_sha', 'absent_at_base', 'pinned_inputs'})


def _bytes(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + '\n').encode()


def _project(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[a-z0-9][a-z0-9._-]*', value):
        raise ValueError('project identity must be a path-safe stable identifier')
    return value


def _view(record: dict) -> dict:
    ref = TaskRef(record['origin'], record['number'])
    return {**copy.deepcopy(record), 'ref': ref.key, 'display_ref': ref.display,
            'revision': hashlib.sha256(_bytes(record)).hexdigest()}


def _validate_goal_paths(paths: list) -> None:
    for path in paths:
        if (not isinstance(path, str) or not path or path != path.strip()
                or re.search(r'[\\:*?\[\x00-\x1f\x7f]', path)
                or any(part.lower() in {'', '.', '..', '.git'} for part in path.split('/'))):
            raise ValueError('invalid acceptance path')
    if len(set(paths)) != len(paths):
        raise ValueError('duplicate acceptance path')


def _validate_git_id(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', value) or not value.strip('0'):
        raise ValueError('invalid acceptance Git object ID')


def validate_acceptance_oracle(oracle: dict) -> None:
    """Validate the projected metadata without resolving profiles or reading a repository."""
    version = oracle.get('version', 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError('unsupported acceptance version')
    allowed = _ORACLE_FIELDS | GOAL_FIELDS if version == 2 else _ORACLE_FIELDS
    if set(oracle) - allowed:
        raise ValueError('invalid acceptance shape')
    if version == 1:
        return
    if type(oracle.get('required')) is not bool or not isinstance(oracle.get('manifest_paths'), list):
        raise ValueError('invalid acceptance values')
    if 'revision' in oracle and (type(oracle['revision']) is not int or oracle['revision'] < 1):
        raise ValueError('invalid acceptance revision')
    if not isinstance(oracle.get('updated_by', {}), dict) or not isinstance(oracle.get('updated_at', ''), str):
        raise ValueError('invalid acceptance audit metadata')
    if not isinstance(oracle.get('criterion', ''), str):
        raise ValueError('invalid acceptance criterion')
    # A name may be round-tripped by an older reader. Execution needs its own allowlist.
    if 'env' in oracle and (not isinstance(oracle['env'], str)
                            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', oracle['env'])):
        raise ValueError('invalid acceptance profile name')
    if 'base_sha' in oracle:
        _validate_git_id(oracle['base_sha'])
    absent = oracle.get('absent_at_base', [])
    pinned = oracle.get('pinned_inputs', {})
    if not isinstance(absent, list) or not isinstance(pinned, dict):
        raise ValueError('invalid acceptance inputs')
    _validate_goal_paths(oracle['manifest_paths'])
    _validate_goal_paths(absent)
    _validate_goal_paths(list(pinned))
    if set(absent).intersection(pinned):
        raise ValueError('acceptance input cannot be both pinned and absent')
    for blob in pinned.values():
        _validate_git_id(blob)


def validate_acceptance(acceptance: dict) -> None:
    if not isinstance(acceptance, dict) or not {'command', 'manifest_paths', 'required'} <= set(acceptance):
        raise ValueError('invalid acceptance shape')
    if (not isinstance(acceptance['command'], str) or type(acceptance['required']) is not bool
            or not isinstance(acceptance['manifest_paths'], list)
            or not all(isinstance(p, str) for p in acceptance['manifest_paths'])):
        raise ValueError('invalid acceptance values')
    validate_acceptance_oracle({k: v for k, v in acceptance.items() if k != 'command'})
    if acceptance.get('version') == 2 and acceptance['required'] and not acceptance['command'].strip():
        raise ValueError('required acceptance oracle has no command')


def _validate(record: dict, *, allow_v2: bool = False) -> None:
    required = {'schema_version', 'id', 'project_id', 'origin', 'number', 'created_at',
                'updated_at', 'creation_key', 'creation_fingerprint', *_MUTABLE}
    if set(record) != required or record['schema_version'] != SCHEMA_VERSION:
        raise ValueError('invalid task record shape/version')
    if str(uuid.UUID(record['id'])) != record['id']:
        raise ValueError('task ID must be a canonical UUID')
    _project(record['project_id'])
    TaskRef(record['origin'], record['number'])
    if not isinstance(record['title'], str) or not record['title'].strip():
        raise ValueError('task title is required')
    for field in ('description', 'assignee', 'created_at', 'updated_at', 'creation_key', 'creation_fingerprint'):
        if not isinstance(record[field], str):
            raise ValueError(f'{field} must be a string')
    if record['completed_at'] is not None and not isinstance(record['completed_at'], str):
        raise ValueError('completion time must be a string or null')
    if record['status'] not in _STATUSES:
        raise ValueError('invalid task status')
    if type(record['priority']) is not int or not 0 <= record['priority'] <= 3:
        raise ValueError('priority must be between 0 and 3')
    if type(record['price_rub']) is not int or record['price_rub'] < 0:
        raise ValueError('task price must be a nonnegative integer')
    acceptance = record['acceptance']
    validate_acceptance(acceptance)
    if not allow_v2 and acceptance.get('version') == 2:
        raise ValueError('acceptance v2 is read-only')
    if not isinstance(record['git_commits'], list) or not isinstance(record['evidence_refs'], list):
        raise ValueError('task references must be lists')
    tags = record['tags']
    if not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags):
        raise ValueError('task tags must be a list of non-empty strings')
    if len(set(tags)) != len(tags):
        raise ValueError('task tags must be unique')
    _bytes(record)


def _git_path_mode(path: Path) -> int:
    """Distinguish absent metadata from unreadable files and unsupported links."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return 0
    if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
        raise ValueError('unsupported Git metadata')
    return mode


def _git_directory(base: Path, value: str) -> Path:
    if not value or '\n' in value:
        raise ValueError('invalid Git directory')
    path = base
    for part in Path(value).parts:
        path = path / part
        if not stat.S_ISDIR(_git_path_mode(path)):
            raise ValueError('invalid Git directory')
    return path


def _head_oid(value: str) -> str | None:
    return value if re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', value) else None


class TaskStore:
    def __init__(self, root: Path, *, origin: str):
        self.root = Path(root).resolve()
        TaskRef(origin, 1)
        self.origin = origin
        self._mutex = threading.RLock()
        self._lock_depth = 0
        self._lock_path: Path | None = None

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        result = subprocess.run(['git', '-C', str(self.root), *args],
                                capture_output=True, text=True, timeout=60)
        if check and result.returncode:
            raise TaskConflict(result.stderr.strip() or result.stdout.strip() or 'Git operation failed')
        return result

    @contextmanager
    def _lock(self):
        with self._mutex:
            if self._lock_depth:
                yield
                return
            if self._lock_path is None or not self._lock_path.parent.is_dir():
                path = self._git('rev-parse', '--git-path', 'orchestra-tasks.lock').stdout.strip()
                self._lock_path = self.root / path
            with self._lock_path.open('a+b') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                self._lock_depth = 1
                try:
                    yield
                finally:
                    self._lock_depth = 0
                    fcntl.flock(stream, fcntl.LOCK_UN)

    def _check_schema_version(self):
        marker = self.root / 'task-store.json'
        if marker.is_symlink() or not marker.is_file():
            raise TaskConflict('task repository is not initialized')
        version = json.loads(marker.read_text())
        if version != {'schema_version': SCHEMA_VERSION}:
            # Явный отказ вместо тихого чтения чужой формы: запись версии N+1 старым
            # кодом потеряла бы поля, которых он не знает, и сделала бы это молча.
            raise TaskConflict(
                f'task repository schema {version} is not supported; this build reads '
                f'schema_version {SCHEMA_VERSION} — migrate the store or update the code')

    def _ready(self):
        self._check_schema_version()
        if self._git('ls-files', '-u').stdout:
            raise TaskConflict('task repository has unresolved Git conflicts')
        if self._git('status', '--porcelain', '--untracked-files=all', '--', 'projects').stdout:
            raise TaskConflict('task repository has uncommitted task changes')

    def initialize(self):
        with self._lock():
            path = self.root / 'task-store.json'
            if path.exists():
                self._ready()
                return
            self._commit_files({path: _bytes({'schema_version': SCHEMA_VERSION})}, 'Initialize task store')

    @property
    def head(self) -> str:
        return self._git('rev-parse', 'HEAD').stdout.strip()

    def read_head_fast(self) -> str | None:
        """Read a files-backend HEAD, deferring unfamiliar layouts to Git."""
        try:
            gitdir = self.root / '.git'
            if stat.S_ISREG(_git_path_mode(gitdir)):
                marker = gitdir.read_text().removesuffix('\n')
                if not marker.startswith('gitdir: '):
                    return None
                gitdir = _git_directory(self.root, marker[len('gitdir: '):])
            common = gitdir
            pointer = gitdir / 'commondir'
            if _git_path_mode(pointer):
                common = _git_directory(gitdir, pointer.read_text().removesuffix('\n'))
            if _git_path_mode(common / 'reftable'):
                return None

            head = gitdir / 'HEAD'
            if not stat.S_ISREG(_git_path_mode(head)):
                return None
            value = head.read_text().removesuffix('\n')
            if not value.startswith('ref:'):
                return _head_oid(value)
            ref = value[4:].lstrip(' \t')
            parts = ref.split('/')
            if (not ref.startswith('refs/') or '..' in ref or '@{' in ref or ref.endswith('.')
                    or re.search(r'[\x00-\x20\x7f~^:?*\[\\]', ref)
                    or any(not part or part.startswith('.') or part.endswith('.lock') for part in parts)):
                return None

            for base in (gitdir, common) if common != gitdir else (gitdir,):
                path = base
                for part in parts:
                    path = path / part
                    if not _git_path_mode(path):
                        break
                else:
                    # A malformed loose ref must never expose an older packed value.
                    return _head_oid(path.read_text().removesuffix('\n'))

            packed = common / 'packed-refs'
            if stat.S_ISREG(_git_path_mode(packed)):
                with packed.open() as stream:
                    for line in stream:
                        if line.startswith(('#', '^')):
                            continue
                        oid, _, name = line.removesuffix('\n').partition(' ')
                        if name == ref:
                            return _head_oid(oid)
        except (OSError, ValueError):
            return None
        return None

    def _path(self, record: dict) -> Path:
        return self.root / 'projects' / _project(record['project_id']) / 'tasks' / (record['id'] + '.json')

    def _tree_records(self, tree: str) -> list[dict]:
        entries = self._git('ls-tree', '-r', '-z', tree, '--', 'projects').stdout.split('\0')
        paths, hashes = [], []
        for entry in filter(None, entries):
            meta, path = entry.split('\t', 1)
            mode, kind, oid = meta.split()
            if mode != '100644' or kind != 'blob':
                raise TaskConflict('project data must be regular files, without symlinks or submodules')
            if not re.fullmatch(r'projects/[^/]+/tasks/[^/]+\.json', path):
                continue
            paths.append(self.root / path)
            hashes.append(oid)
        result = subprocess.run(['git', '-C', str(self.root), 'cat-file', '--batch'],
            input=('\n'.join(hashes) + '\n' if hashes else '').encode(),
            capture_output=True, timeout=60, check=True)
        data, offset, records = result.stdout, 0, []
        for path in paths:
            end = data.index(b'\n', offset)
            size = int(data[offset:end].split()[2])
            records.append((path, json.loads(data[end+1:end+1+size])))
            offset = end + 1 + size + 1
        return self._validate_records(records)

    def _validate_records(self, entries) -> list[dict]:
        records = []
        identities, refs, requests = set(), set(), set()
        for path, record in entries:
            _validate(record, allow_v2=True)
            if path != self._path(record):
                raise TaskConflict('task identity does not match its file')
            ref = (record['project_id'], record['origin'], record['number'])
            request = (record['project_id'], record['creation_key'])
            if record['id'] in identities or ref in refs or request in requests:
                raise TaskConflict('task repository contains a duplicate identity/reference/request')
            identities.add(record['id']); refs.add(ref); requests.add(request)
            records.append(record)
        return records

    def _records(self, project: str = '') -> list[dict]:
        base = self.root / 'projects'
        paths = (base / _project(project) / 'tasks').glob('*.json') if project else base.glob('*/tasks/*.json')
        entries = []
        for path in sorted(paths):
            if path.resolve() != path:
                raise TaskConflict('task records cannot follow symlinks')
            entries.append((path, json.loads(path.read_text())))
        return self._validate_records(entries)

    def _find(self, project: str, ref: str) -> dict:
        parsed = parse_task_ref(ref)
        for record in self._records(project):
            if (record['origin'], record['number']) == (parsed.origin, parsed.number):
                return record
        raise ValueError(f'{parsed.display} not found')

    def list(self, project: str = '') -> list[dict]:
        with self._lock():
            self._ready()
            return [_view(r) for r in self._records(project)]

    def get(self, project: str, ref: str) -> dict:
        with self._lock():
            self._ready()
            return _view(self._find(project, ref))

    def create(self, project: str, title: str, *, request_key: str,
               reserved_numbers: set[int] | None = None, goal_source: goal_writer.Source | None = None,
               **fields: Any) -> dict:
        _project(project)
        if not isinstance(request_key, str) or not request_key.strip():
            raise ValueError('a caller-held creation request key is required')
        if set(fields) - (_MUTABLE - {'title'}):
            raise ValueError('unsupported task fields')
        body = {**copy.deepcopy(_DEFAULTS), **copy.deepcopy(fields), 'title': title}
        validate_acceptance(body['acceptance'])
        if goal_source is not None and body['acceptance'].get('version') != 2:
            raise ValueError('goal source requires acceptance v2')
        request_body = copy.deepcopy(body)
        request_body['acceptance'] = {k: body['acceptance'][k] for k in ('command', 'manifest_paths', 'required')}
        if body['acceptance'].get('version') == 2:
            goal_writer.require_enabled()
            if goal_source is None:
                raise ValueError('acceptance v2 requires a trusted source')
            # Hash caller intent only. The inferred branch, Git identities and
            # actor metadata can change between delivery attempts.
            request_body['acceptance'].update(
                version=2, criterion=body['acceptance']['criterion'], env=goal_source.requested_env,
                base_branch=goal_source.requested_branch, repo=goal_source.requested_repo,
            )
        fingerprint = hashlib.sha256(_bytes(request_body)).hexdigest()
        with self._lock():
            self._ready()
            records = self._records(project)
            existing = next((r for r in records if r['creation_key'] == request_key), None)
            if existing:
                # Only a deliberate clear may replay a v2 creation key on
                # a v1 record. Keep refusing silent downgrades.
                current = existing['acceptance']
                cleared = (current.get('version') == 1 and not current['command']
                           and isinstance(current.get('updated_by'), dict)
                           and current['updated_by'].get('action') == 'clear')
                if (existing['creation_fingerprint'] != fingerprint
                        or (goal_source is not None and current.get('version') != 2 and not cleared)):
                    raise TaskCreateConflict('creation key belongs to another task payload')
                return _view(existing)
            if goal_source is not None:
                body['acceptance'] = goal_writer.resolve(body['acceptance'], goal_source)
            goal_writer.check_acceptance_write(None, body['acceptance'])
            number = max((r['number'] for r in records if r['origin'] == self.origin), default=0) + 1
            while number in (reserved_numbers or set()):
                number += 1
            now = datetime.now(timezone.utc).isoformat()
            record = {**body, 'schema_version': SCHEMA_VERSION, 'project_id': project, 'origin': self.origin,
                      'number': number, 'id': str(uuid.uuid5(uuid.NAMESPACE_URL,
                          f'orchestra-task:{project}:{self.origin}:{request_key}')),
                      'created_at': now, 'updated_at': now, 'creation_key': request_key,
                      'creation_fingerprint': fingerprint}
            if record['status'] in {'done', 'paid'}:
                record['completed_at'] = record['completed_at'] or now
            _validate(record, allow_v2=True)
            self._commit_files({self._path(record): _bytes(record)}, f'Create task {TaskRef(self.origin, number).display}')
            return _view(record)

    def update(self, project: str, ref: str, *, expected_revision: str,
               goal_edit: goal_writer.Edit | None = None, **fields: Any) -> dict:
        if set(fields) - _MUTABLE:
            raise ValueError('task identity and creation metadata are immutable')
        with self._lock():
            self._ready()
            old = self._find(project, ref)
            if _view(old)['revision'] != expected_revision:
                raise TaskConflict('task changed since it was read')
            if 'acceptance' in fields:
                validate_acceptance(fields['acceptance'])
                goal_writer.check_acceptance_write(old['acceptance'], fields['acceptance'], goal_edit)
            if all(old[k] == v for k, v in fields.items()):
                return _view(old)
            record = {**old, **copy.deepcopy(fields), 'updated_at': datetime.now(timezone.utc).isoformat()}
            if 'status' in fields and 'completed_at' not in fields:
                record['completed_at'] = (old['completed_at'] or record['updated_at']) if record['status'] in {'done', 'paid'} else None
            _validate(record, allow_v2=True)
            self._commit_files({self._path(record): _bytes(record)}, f'Update task {TaskRef(record["origin"], record["number"]).display}')
            return _view(record)

    def _commit_files(self, files: dict[Path, bytes], message: str):
        if any(path.resolve() != path for path in files):
            raise TaskConflict('task writes cannot follow symlinks')
        before_head = self._git('rev-parse', '--verify', 'HEAD', check=False).stdout.strip()
        previous = {p: p.read_bytes() if p.exists() else None for p in files}
        relative = [str(p.relative_to(self.root)) for p in files]
        try:
            for path, content in files.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex)
                try:
                    with temporary.open('wb') as stream:
                        stream.write(content); stream.flush(); os.fsync(stream.fileno())
                    os.replace(temporary, path)
                finally:
                    temporary.unlink(missing_ok=True)
            self._git('add', '--', *relative)
            self._git('commit', '--only', '-m', message, '--', *relative)
        except BaseException:
            after_head = self._git('rev-parse', '--verify', 'HEAD', check=False).stdout.strip()
            if after_head and after_head != before_head and all(
                self._git('show', f'HEAD:{path.relative_to(self.root)}', check=False).stdout.encode() == content
                for path, content in files.items()
            ):
                # A committed operation survives a lost local acknowledgement.
                raise
            # A failed commit leaves no accepted operation. Restore only our exact bytes.
            for path, content in files.items():
                if path.exists() and path.read_bytes() == content:
                    if previous[path] is None:
                        path.unlink()
                    else:
                        path.write_bytes(previous[path])
            self._git('reset', '-q', 'HEAD', '--', *relative, check=False)
            raise

    def sync(self, *, remote: str = 'origin') -> dict:
        # Network waits must not hold up unrelated local task writes.
        self._git('fetch', remote)
        with self._lock():
            self._ready()
            branch = self._git('symbolic-ref', '--short', 'HEAD').stdout.strip()
            remote_head = self._git('rev-parse', f'{remote}/{branch}').stdout.strip()
            candidate = self._git('merge-tree', '--write-tree', self.head, remote_head, check=False)
            if candidate.returncode:
                raise TaskConflict(candidate.stderr.strip() or candidate.stdout.strip())
            tree = candidate.stdout.splitlines()[0]
            if not self._git('ls-tree', tree, '--', 'task-store.json').stdout.startswith('100644 blob '):
                raise TaskConflict('task-store marker must be a regular file')
            if json.loads(self._git('show', f'{tree}:task-store.json').stdout) != {'schema_version': SCHEMA_VERSION}:
                raise TaskConflict('incoming task store version is unsupported')
            merged = {r['id']: r for r in self._tree_records(tree)}
            immutable = {'id', 'project_id', 'origin', 'number', 'creation_key', 'creation_fingerprint', 'created_at'}
            for old in self._records() + self._tree_records(remote_head):
                new = merged.get(old['id'])
                if new is None or any(old[k] != new[k] for k in immutable):
                    raise TaskConflict('sync cannot remove or rename existing task identities')
                if old['acceptance'].get('version') == 2 and new['acceptance'].get('version') != 2:
                    raise TaskConflict('sync cannot downgrade acceptance v2')
            # Only a validated native merge may advance the branch/worktree.
            self._git('merge', '--no-edit', remote_head)
            head = self.head
        self._git('push', remote, branch)
        return {'head': head}
