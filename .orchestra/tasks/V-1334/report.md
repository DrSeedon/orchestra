# V-1334 Antigravity steering stall

The provider retried HTTP 503 `UNAVAILABLE` after both steer continuations. Orchestra waited for each replacement prompt under the normal 600-second idle watchdog. Both steer-cancel transitions finished in under 100 ms. The two voice messages appeared as text prompt items with `media=0` in the native trace.

| UTC, 2026-12-03 | Observed event |
|---|---|
| 16:44:47.504–47.575 | SQLite records the initial voice message. ACP receives `session/prompt`. |
| 16:44:59.371–59.452 | SQLite records the second voice message. ACP receives `session/cancel` at .376 and the replacement `session/prompt` at .441. SQLite records the steer write confirmation at .440. |
| 16:45:26.564 and 16:46:20.404 | The first replacement's provider task logs HTTP 503 on attempts 1 and 2 and retries. |
| 16:46:44.284–44.379 | SQLite records the text follow-up. ACP receives `session/cancel` at .289 and the next `session/prompt` at .375. SQLite records the steer write confirmation at .375. |
| 16:47:25.448 | The second replacement's provider task logs HTTP 503 and retries. |
| 16:47:33.736–33.853 | Stop triggers `session/cancel` at .737. SQLite records the interrupted turn at .852. |
| 16:47:36.332 | ACP receives a new prompt. SQLite has tool activity for the new turn at 16:48:35–36. |

Sources were the service journal (397 records in the five-minute window), a read-only query of `orchestra.db` (14 matching session rows), and native `acp-server-20261203_163920-410080.log` lines 934–1031. The native timestamps use UTC+1. The service journal has no `session/prompt` or `session/cancel` frames in the window. Terminal replies for the steer cancellations are inferred from the backend's requirement to await the old prompt before writing its replacement.

Steer continuations now allow up to 45 seconds for the first provider response or meaningful update, bounded by the existing watchdogs. Thought, text, tool, or permission activity restores the normal idle timeout. Echoes and bookkeeping updates leave the first-response deadline in place. On expiry, the existing bounded cancel path ends the turn and quarantines unconfirmed native sessions. The next admitted input can recover without automatically replaying a submitted prompt. `ORCHESTRA_ACP_STEER_FIRST_RESPONSE_TIMEOUT_S` configures the new deadline.

## Verification

The stdio regression reproduces voice → voice steer → text steer with delayed cancel replies and a silent final prompt that ignores cancellation. It times out against the original backend and transport. With the fix, the turn ends on its own and the next input succeeds without replay. Other cases cover two queued inputs during an unconfirmed cancel and a healthy continuation that outlasts the first-response deadline.

There are no tracked `tests/test_v1324*.py` files at baseline `df9054e10`. The offline steer run passed all 21 cases, including the V-1324 steer and slow-cancel audit cases. The broader run passed 33 cases and reproduced two baseline failures, with no skips. `test_restart_orchestra_mcp_scoping_and_invocation` observes 10 mocked API calls where it expects zero. `test_managed_timeout_revokes_only_its_mcp_grant` expects the MCP server name to change, while the implementation keeps it stable.

The imported module was `/home/kesha/orchestra/worktrees/home-kesha-orchestra/agy-steer-hang-v1334/app/__init__.py`. Transcripts are in [pytest-steer.txt](pytest-steer.txt), [pytest-focused.txt](pytest-focused.txt) and [pytest-baseline.txt](pytest-baseline.txt).

The running service was left in place.
