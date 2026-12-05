# V-1349 · ACP mux v2

PR1 adds peer-role admission, protocol v2, a daemon entrypoint and an independent systemd unit. Existing Kesha framing remains on the v1 branch. The v2 branch requires the exact Orchestra cgroup v2 path and systemd MainPID. The shared listener counts both clients.

The daemon prepares a lease, validates the catalog and native model selection, and binds the app session to the native SID using the existing ownership helper. The lease owns its MCP grant. Only an authorized native write opens the grant. It is revoked at terminal or EOF, including when native cancellation is still pending. Native updates stream unchanged inside the v2 envelope. The daemon persists prompt intent before writing, rejects repeated step IDs and refuses to resume a SID with an unsettled intent in the same profile epoch.

## PR2 wire details

- `AGY_ACP_MUX_HOMES` accepts comma-separated absolute paths. The default comes from `canonical_profile()`.
- Model IDs use the native catalog. `effort` is optional and its default comes from the model suffix. `mcpServers` is a list of stdio objects with `name`, `command`, `args` and optional map `env`. The built-in MCP descriptor accepts `-m app.mcp_stdio` or the canonical absolute script path. The daemon adds its auth arguments and token itself. Custom MCP env overrides are refused. Prepare returns `mcpServerName` alongside `mcpGrantToken`.
- Client callback replies correlate by JSONL `id`. Pass `readyToWrite: true` in hello to enable `prompt/readyToWrite`, then acknowledge with `result.ready: true`. Permission replies carry `result.optionId` and can echo `result.epoch`. An empty result cancels. The daemon checks the offered options and current lease and uses a 120-second deadline.
- The current drain boundary is the admitted native step. A default 60-second drain continues active updates, client callbacks and cancel. A successor steer step is a separate admission, so it is refused once drain starts. Holding one native capacity reservation across a logical batch needs coordination with the adapter.

## Verification

- Required command with broker uv 0.11.28: `ORCHESTRA_ACP_OFFLINE=1 uv run --frozen python -m pytest tests/test_acp_mux_v2_daemon_v1349.py -q`. **Exit 2, collection blocked** by `ModuleNotFoundError: No module named 'app.events'` from the bundled backend. The test module and existing full-repository conftest could not run together in this copy.
- Supplemental command with the same broker: `PYTHONPATH=.orchestra/tasks/V-1349 ORCHESTRA_ACP_OFFLINE=1 uv run --frozen python -m pytest -p bundle_harness --noconftest tests/test_acp_mux_v2_daemon_v1349.py -q --basetemp=.orchestra/tasks/V-1349/pytest-tmp`. **11 passed, 0 skipped** through live local UDS I/O, SQLite and real AcpProfile state. The harness stubs omitted modules and the tests script vendor transport. This does not verify the production binding store, quota hydration or actual vendor permission exchange.
- `uv run --frozen python -m py_compile app/acp_mux.py app/agy_acp_mux_daemon.py tests/test_acp_mux_v2_daemon_v1349.py` passed. Imported mux in the supplemental run: `app/acp_mux.py` under the isolated Hub checkout.
- `systemd-analyze verify deploy/agy-acp-mux.service` exited 1 because the specified VPS interpreter `/home/kesha/orchestra/.venv/bin/python` is absent on the Hub. Unit installation, live cgroups and service activation remain unverified.

## Activation blockers

Quota hydration still depends on `app.routes.system`. The daemon does not explicitly import `app.main` or start an HTTP server, but the strict ban on importing FastAPI requires the daemon-neutral quota store extraction. The HTTP quota module is outside this PR's writable scope and absent from the task copy. Before cutover, run the full-checkout tests and verify the actual kernel/spawner peer permissions and MainPID. No production service or repository was changed from this task copy.
