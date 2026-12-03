# V-1337 — MCP and worker lifecycle

All six changes are present in the worker copy. The import belongs to Orchestra. This bundle has no Git metadata or HEAD. Suggested commit title is `V-1337: clarify MCP inputs, archive recovery and worker preflights`.

- Both ownership tools advertise arrays first and validate native arrays and legacy JSON strings. An empty array clears ownership. Omitting ownership on an update leaves it unchanged.
- Rule removal and update accept the id alias and reject conflicting arguments before HTTP. Ordinary sends may omit the UUID. Legacy acknowledgments and ambiguous receipts include the UUID used for delivery.
- Archive DELETE uses a 90-second client timeout. The route logs preflight and removal durations. Ambiguous results direct the caller to inspect the named worker in scope before retrying. The archive gates remain in place.
- WIP Git runs off the event loop. Workspace Git commands have a five-second limit and a shared 20-second budget; the route waits at most 25 seconds for inspection. Review comparison retains its own 15-second command deadline. The readiness snapshot includes both HEADs, dirty flags, worker status and recovery actions regardless of review assignment. Failed inspection reports unknown values. Merge admission still needs a fresh check.
- Spawn reports scoped owner/status and reuse or task creation guidance. Task occupancy is checked before worktree preparation and the publication-time CAS is retained. Name collisions still go through delivery-intent reconciliation.

## Verification

Provisioned uv 0.11.28, frozen lock, default .venv. The resolved imported package matched the task copy's `app/__init__.py`. Tests used isolated state and local mocks. No live archive latency was measured.

| `uv run --frozen python -m pytest … -q` selections | Outcome |
|---|---|
| `tests/test_v1337_mcp_hardening.py tests/test_message_delivery_receipts_380.py tests/test_audit0901_mcp.py tests/test_temp_rules*.py` | 108 passed, 1 failed, 0 skipped. The bundle lacks `.orchestra/pipelines/default/pipeline.yaml` required by `test_orchestrator_module_reaches_orchestrators_not_workers`. |
| V-1337 module plus `tests/test_mcp_stdio.py::test_protocol_failure_is_typed_and_success_uses_same_shape` | 21 passed. This existing test intentionally checks the revised success and ambiguous-response contracts. |
| Above protocol test, MCP generated-ID timeout test, `tests/test_lifecycle_quarantine_499.py`, compact catalog test, API persisted WIP base and archive guard tests | 16 passed. |
| `tests/test_spawn_resume_695.py tests/test_lifecycle_quarantine_499.py tests/test_mcp_wave37.py::test_compact_catalog_and_full_fallback tests/test_api.py::test_wip_uses_persisted_base tests/test_api.py::test_kill_guard_compares_against_persisted_base` | 19 passed, 3 failed. The V-695 FakeSession lacks the model attribute read by the existing initial-deliveries route. Affected cases cover creation after cutoff, lost delivery replay and name collision. Their end-to-end outcomes remain unverified. |

The first run also caught two invalid cwd values in the new test fixture. Both now use an existing temporary directory. Recheck the missing pipeline test in the full checkout and verify replay with a complete session fixture. No push, deployment or service restart.
