# V-1338 · ACP failure diagnostics

The ACP reducer emits bounded collector metadata for failed revisions. It retains structured codes, exit status, target and available diagnostic text, or emits FAILED_NO_DIAGNOSTIC with source, tool and revision. The event bridge redacts collector text before delivery. Display history keeps its existing rendering. SQLite enriches an empty or marked row in the insert transaction, retaining its ID, timestamp and replay return value. The first ACP prompt includes the resolved session cwd and native absolute-path guidance. Managed sessions name their registered Orchestra messaging tool and distinguish the native subagent recipient namespace.

Offline checks in the isolated worker copy, with broker uv 0.11.28 and frozen dependencies:

- Required command: ORCHESTRA_ACP_OFFLINE=1 .venv/bin/pytest tests/test_v1338_acp_diagnostics.py tests/test_antigravity_acp_steer.py tests/test_v1334_antigravity_steer_hang.py -q. 28 passed, 1 failed. The steer test at tests/test_antigravity_acp_steer.py:179 expects 250 input tokens and receives 150. The isolated test produced the same failure with all V-1338 source edits removed.
- Additional frozen pytest run: 18 passed across the new test file and existing SQLite replay, command display, blank result, patch reduction and terminal metadata contracts. No skips.
- Imported app: <worker-copy>/app/__init__.py. The worker copy has no Git metadata. Orchestra assigns the commit SHA after import. No production service was accessed.
