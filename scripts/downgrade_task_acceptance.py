"""Export a separate rollback copy of a clean, offline Git task store.

Run python -m scripts.downgrade_task_acceptance --source COPY --dry-run.
To export, replace --dry-run with --apply --backup NEW.bundle --output NEW_DIR.
The bundle preserves the original branch and its history. The new checkout
loses v2 checks and pins at its tip. Keep it offline until reviewed. Never
sync a rollback checkout with an active store. No database or service is used.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess

from app.task_store import GOAL_FIELDS, TaskConflict, TaskStore, _bytes, _validate


def downgrade(source: Path, *, apply: bool = False, backup: Path | None = None,
              output: Path | None = None) -> dict:
    if any(key in os.environ for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR')):
        raise ValueError('use a standalone Git environment')
    store = TaskStore(source, origin='')
    if not (store.root / '.git').is_dir() or store.root != Path(store._git('rev-parse', '--show-toplevel').stdout.strip()):
        raise ValueError('a standalone task repository is required')
    store._ready()
    if store._git('status', '--porcelain', '--untracked-files=all').stdout:
        raise ValueError('source must be clean')
    head = store.head
    records = store._tree_records(head)
    changes = {}
    for record in records:
        acceptance = record['acceptance']
        if acceptance.get('version') == 2:
            legacy = {key: value for key, value in acceptance.items() if key not in GOAL_FIELDS}
            record['acceptance'] = {**legacy, 'version': 1}
            _validate(record)
            changes[store._path(record).relative_to(store.root)] = _bytes(record)

    summary = {'dry_run': not apply, 'tasks': len(records), 'contracts': len(changes)}
    if not apply:
        return summary
    if not backup or not output:
        raise ValueError('apply requires both a new backup bundle and a new output directory')
    for path in (backup, output):
        if path.exists() or path.is_symlink() or path.resolve().is_relative_to(store.root):
            raise ValueError('destinations must be new and outside the source')
    if backup.resolve() == output.resolve():
        raise ValueError('backup and output must be separate')

    branch = store._git('symbolic-ref', 'HEAD').stdout.strip()
    # Export exclusively and restore from the backup itself before changing any records.
    with open(backup, 'xb', opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
        subprocess.run(['git', '-C', str(store.root), 'bundle', 'create', '-', 'HEAD', branch],
                       stdout=stream, stderr=subprocess.PIPE, check=True, timeout=300)
        os.fsync(stream.fileno())
    store._git('bundle', 'verify', str(backup.resolve()))
    output.mkdir(mode=0o700)
    subprocess.run(['git', 'clone', '--single-branch', '--', str(backup.resolve()), str(output.resolve())],
                   check=True, capture_output=True, timeout=300)
    target = TaskStore(output, origin='')
    target._git('remote', 'remove', 'origin')
    if target.head != head or store.head != head:
        raise TaskConflict('source changed during export')
    if changes:
        target._git('config', 'user.name', 'Task rollback')
        target._git('config', 'user.email', 'rollback@example.invalid')
        target._commit_files({target.root / path: data for path, data in changes.items()},
                             'Export version 1 acceptance contracts')
    if target._tree_records(target.head) != records:
        raise TaskConflict('rollback verification failed')
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='only report counts (default)')
    mode.add_argument('--apply', action='store_true', help='export to a separate checkout')
    parser.add_argument('--backup', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    os.environ['GIT_OPTIONAL_LOCKS'] = '0'
    try:
        summary = downgrade(args.source, apply=args.apply, backup=args.backup, output=args.output)
    except (OSError, ValueError, TaskConflict, subprocess.SubprocessError) as exc:
        # Git diagnostics and invalid records may contain private data.
        parser.error(f'{type(exc).__name__}: check source, backup and output before retrying')
    print(json.dumps(summary))


if __name__ == '__main__':
    main()
