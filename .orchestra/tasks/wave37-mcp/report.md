# Wave 37 — Orchestra MCP

Scope and baseline

- VPS worktree `/home/kesha/orchestra-wave37`, base `a8655e6b6`.
- Verified Python import `/home/kesha/orchestra-wave37/app/mcp_stdio.py`, repository venv, MCP 1.27.1.
- Compact is the default. Set `ORCHESTRA_MCP_COMPACT=0` for the full native catalog. Both modes use the same role, access and project-binding checks. Direct calls to permitted deferred tools remain usable.
- Skill listings use scope, pipeline and user roots in priority order. Resource reads respect skill-read and ACP admission. The initial wave put MCP telemetry in a separate file. R1 unified the destination with the Claude hook.

## Measurements

Three fresh stdio processes per mode on the VPS. Times are medians. Catalog size is the UTF-8 byte count of the tools array serialized without whitespace, including descriptions and input/output schemas. Role is orchestrator, access is full, without an active Telegram project binding.

| Measure | Base | Wave 37 compact |
| --- | ---: | ---: |
| Advertised tools | 61 | 23 (21 eager native, 2 discovery tools) |
| tools/list catalog | 53,669 B | 16,379 B (−69.5%) |
| Process spawn through initialize and tools/list | 1,044.5 ms | 879.9 ms |
| tools/list after initialization | 26.6 ms | 22.9 ms |

Full fallback after the change returns 63 native tools and 54,315 B. With an active Telegram binding the compact list adds `publish_project_status` and still passes the 18,000 B budget. The stdio regression rejects imports of `aiogram`, `app.db` and `app.message_deliveries` and enforces 2.5 s total and 0.25 s for tools/list.

## Pandoc

A read-only query found four idle orchestrator sessions with `uvx mcp-pandoc` in `data/orchestra.db` at `sessions.mcp_servers_custom`. `app/manager.py` hydrates and merges these entries. The live uv child ran from the Antigravity auth home through the ACP tool daemon. The profile's `.gemini/config/mcp_config.json` was empty.

Cached offline `uvx mcp-pandoc` measured 1,868 / 935 / 1,072 ms through initialize and tools/list. The direct entry point under `~/.cache/uv/environments-v2` measured 1,008 / 872 / 819 ms. Both advertised the same one-tool, 6,028 B catalog. The median gain was 200 ms. `which mcp-pandoc` and `uv tool list` showed no permanent installation. Both cached entry-point locations are removable by uv, so the four session registrations still use uvx. The slower uvx run exceeded 1.5 s.

## Validation

- MCP, tool scoping, Telegram project channels and Wave 11 handoff. **296 passed, 1 failed.** The Haiku admission expectation in `test_mcp_quota_gate.py` also failed on the base.
- ACP via `scripts/run_antigravity_offline.sh`. **135 passed, 10 failed.** The same ten cases failed on the base, including retry/latch behavior, a stale usage signature and the expected ACP server-name rotation.
- `scripts/check_instruction_contract.py` passed. `scripts/secret_scan.py --staged` is the commit gate.
- Door is Two-way. Impact covers MCP discovery and dispatch, skill reads and local usage logging. No migration or external deployment.

## R1 corrections on top of `47816d898`

- Skill files are opened and read from descriptors. Resolution locates aliases inside the catalog roots, then every component is opened with `O_NOFOLLOW` from an anchored directory. File reads require a regular fd. Sidecar paths are enumerated and checked relative to directory fds. Tests cover symlinks within and between trusted roots, external links, and deterministic file and directory swaps after validation. External tools should apply their own open policy when following a returned sidecar path later.
- MCP and the Claude hook now share `~/.claude/skill-usage.jsonl`. `ORCHESTRA_SKILL_USAGE_LOG` selects a test or operator override.
- Reader and reviewer use the full native role catalog, gated by the same `role_tool_names` in Harness. Both retain `get_worker_info`, `get_worker_logs`, `read_log_result_page` and `task_get`. Worker and orchestrator keep compact discovery. Harness was the only client applying the shared role filter a second time. Codex derives its default allowlist from the MCP registry.
- `resources/list` includes the permitted concrete `skill://` entries. The catalog parses bounded frontmatter for metadata, and the resource read checks policy and ACP admission. Meta calls check ACP before classifying a target, with one admission request even for an unknown or forbidden target.

VPS stdio bench with the Orchestra scope, actual user skill roots and no active Telegram project binding. Five fresh processes for each compact orchestrator build. Size counts serialized UTF-8 bytes for the tools array.

| Measure | Before R1 | After R1 |
| --- | ---: | ---: |
| Orchestrator compact tools | 23 | 23 |
| Orchestrator compact catalog | 16,379 B | 16,379 B |
| Concrete resources | 0 | 30 |
| Median initialize + tools/list + resources/list | 984 ms | 1,070 ms |
| Median tools/list | 21 ms | 23 ms |
| Median resources/list | 4 ms | 67 ms |

The slowest fixed compact orchestrator probe was 1,104 ms. One full fallback probe returned 63 tools and 54,315 B. Reader and reviewer each advertised 11 native tools (7,325 B). Worker advertised 20 tools (13,268 B). All fresh probes finished within 2.5 s.

- MCP, Telegram channels, tool scoping and offline Harness selection. **330 passed, 1 failed.** `test_manifest_resolves_harness_by_runtime_and_model_id` also failed on `47816d898` (expected Codex medium effort, got high).
- Codex MCP/tool/role selection. **14 passed**, 102 deselected.
- Tests imported `/home/kesha/orchestra-wave37-r1/app/mcp_stdio.py`. Instruction contract and staged secret scan passed. Local commit for R2 review.
