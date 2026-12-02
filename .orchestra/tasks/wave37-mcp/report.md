# Wave 37 — Orchestra MCP

Scope and baseline

- VPS worktree `/home/kesha/orchestra-wave37`, base `a8655e6b6`.
- Verified Python import `/home/kesha/orchestra-wave37/app/mcp_stdio.py`, repository venv, MCP 1.27.1.
- Compact is the default. Set `ORCHESTRA_MCP_COMPACT=0` for the full native catalog. Both modes use the same role, access and project-binding checks. Direct calls to permitted deferred tools remain usable.
- Skill listings use scope, pipeline and user roots in priority order. Resource reads respect skill-read and ACP admission. Successful `skill_get` appends to `~/.claude/hooks/skill-usage.jsonl`. The existing Claude hook has its own file at `~/.claude/skill-usage.jsonl`.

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
