# V-1335 — VPS retention and laptop backup replication

Run on 2026-12-03 on the VPS. GB below are decimal. The `df -h` figures use
the units displayed by the command.

## Immediate home Trash purge

Ran `trash-empty -f --trash-dir /home/kesha/.local/share/Trash` and got exit
code 0.

```text
Before
Filesystem      Size  Used Avail Use% Mounted on
/dev/sda1       581G  503G   78G  87% /
After
Filesystem      Size  Used Avail Use% Mounted on
/dev/sda1       581G  501G   80G  87% /
```

| Measurement | Before | After | Change |
| --- | ---: | ---: | ---: |
| `du -sh` home Trash | 1.8G | 68K | |
| Allocated bytes in home Trash | 1,841,516,544 | 69,632 | −1,841,446,912 |
| Free bytes on `/` | 83,736,944,640 | 85,590,876,160 | +1,853,931,520 |

The nested profile Trash measured 587M (614,744,064 allocated bytes). Its sole
entry was `v1326base` from `/tmp`, trashed on December 2 at 15:08:57 local.
It is still within the three-day retention window.

## Scheduled maintenance

| Job | UTC cron | Job ID |
| --- | --- | --- |
| Home Trash over three days | `15 20 * * *` | `bg-709cb192e0` |
| VPS retention | `47 3 * * *` | `bg-ab84a57796` |
| Auxiliary laptop replication | `25 * * * *` | `bg-8250eeb4b7` |

All three jobs target `orchestra-cron`, verified as `gpt-6-luna`. The
replacement Trash wrapper captures `PIPESTATUS[0]` and returns it. A synthetic
failure produced `TRASH_EMPTY_FAILURE rc=42` and process exit 42. The previous
job `bg-d8c0aff388` is cancelled. The retention and replication jobs call the
canonical checkout and require branch integration there before their first
scheduled execution.

## Tests

```sh
.venv/bin/pytest tests/test_v1335_retention_and_backups.py tests/test_orchestra_backup*.py tests/test_tmp_janitor*.py -q
```

89 passed, 0 failed, 0 skipped. An earlier run exposed two failures in
existing SQLite manifest recovery tests. Restoring the original remote rename
command fixed both. The worktree used the VPS project virtual
environment through a temporary local symlink. Python resolved `app` to
`/home/kesha/orchestra/worktrees/home-kesha-orchestra/vps-backup-retention-v1335/app/__init__.py`.

## Live retention

The initial dry run measured one duplicate archive. The first apply waited on an
active `uv` cache lock and was cancelled. A second dry run and apply
(`bg-33e5e80750`) completed successfully after bounding the native `uv` lock
wait to five seconds.

```text
Before retention, after the home Trash purge
Filesystem      Size  Used Avail Use% Mounted on
/dev/sda1       581G  501G   80G  87% /
After the successful apply
Filesystem      Size  Used Avail Use% Mounted on
/dev/sda1       581G  499G   82G  86% /
```

- Private deduplication reclaimed 2,322,505,728 allocated bytes (2.32 GB).
  The backups directory went from 11,183,038,464 to 8,860,532,736 allocated
  bytes. The latest archive and its SHA-256 manifest remain on the VPS.
- The two cleanup operations directly reclaimed 4,163,952,640 allocated
  bytes (4.16 GB). Across the full measurement window, root filesystem
  availability rose from 83,736,944,640 to 87,965,917,184 bytes (+4.23 GB),
  including concurrent VPS activity.
- ACP inventory found 56 groups. The 22 groups referenced by live session IDs
  were protected, and all 34 other groups had a member under seven days old.
  No ACP logs met the seven-day cutoff. The read-only before/after check found
  41 non-archived sessions, the same protected ID set, and all 56 protected
  ACP paths.
- The nested profile Trash had no entries over three days old. The `uv`
  cache prune was deferred because the existing profile process still held
  the cache lock. The scheduled job will retry without `--force`.
- `orchestra.service` stayed active with PID 409382 and its original start time.

## Laptop restore copies

Live sync (`bg-9662aa1bed`) and independent laptop verification
(`bg-66dd5f7b91`) both completed with exit 0. Archive bytes on
`pc-home:2222` matched the VPS SHA-256 and their adjacent manifests. The
laptop passed `zstd -t` or `gzip -t` on all three files.

| Path under `/mnt/data/orchestra-backups/` | Bytes | SHA-256 |
| --- | ---: | --- |
| `private/orchestra-private-2026-12-03.tar.zst` | 2,322,499,829 | `26f41ec4644f28d7ab291f967d9b5c4ad37be6bb55e2c701c7e06f2d1273f8a8` |
| `seedon/tender-collector-20261203-003454.sqlite.gz` | 217,799,815 | `024a32ee6861646fde3e895b4d0aed35e3a0b5b5c8ba1897de581b5bf7cecedc` |
| `seedon/tender-model-shadow-20261203-003454.sqlite.gz` | 354,900,234 | `0f5cb96903193290843355d507ab24435bced206742f76a0caf8d0ee5cfe7ecc` |

The replication job selects Seedon's latest archive from each observed backup
family. Laptop retention keeps the seven newest Seedon archives in total and
the two newest distinct private archives. The first sync populated one private
generation and two Seedon archives. Pruning beyond the limits was verified in tests.

Background job output is preserved in [verification.txt](verification.txt).
