# V-1346 — offline ACP fixture library

**VERDICT: implementation ready for VPS validation; full suite NOT validated on Hub.**
No production source, frozen tests or service configuration changed; no provider
process/network, Git, merge or restart invoked.

## Scope and evidence

- `tests/fixtures/antigravity/README.md`: versioning, synthetic provenance,
  JSONL format, sanitization and extension instructions.
- Six `v1-*.jsonl` fixtures cover ten independent cases:
  - normal thought → tool lifecycle → two text chunks → terminal, usage/context;
  - empty max_tokens terminal, then explicit owner retry on same session;
    separate empty end_turn case documents current adapter semantics;
  - active steer, cancel notification, no terminal confirmation: no second
    prompt, failed steer receipt, uncertain session and reserved slot;
  - quota RPC error: typed cooldown, 4500 s reset, expected 90 s safety buffer,
    raw diagnostic and a refused subsequent submission;
  - late tool failure revision after assistant text, then RPC rejection:
    error detail on tool result, RPC code preserved by typed error, generic
    safe protocol failure in turn metadata (raw RPC body deliberately not shown);
  - unknown update and non-string text ignored, malformed JSON / non-object
    update / >1 MiB frame fail closed in separate transports.
- `tests/test_antigravity_replay_v1346.py`: dynamic fixture collection,
  23 pytest items (inventory + 6 shape/PII + 6 canonical secret-mask +
  10 replay). Each replay creates an isolated profile/database and uses
  in-memory stdin/stdout with actual asyncio.StreamReader limit. Real
  `AntigravityBackend.send/_run/_update/_end` and
  `AcpProfile.request/_read/close` are used; an observer records exceptions
  while forwarding the real request unchanged. Only transport and external
  egress/activity/availability seams are substituted (same egress approach
  as existing ACP stand). Network/DNS and async subprocess creation are
  guarded. CLI initialization/auth is not exercised: the replay attaches
  to an initialized synthetic transport and performs session/new through RPC.

All fixture content was invented rather than captured from a customer or
account. Manual review + decoded pattern scan were clean; canonical
`mask_secrets` scan is still unrun because its imports are absent.
PII tripwires are not a general proof of anonymization.

## Checks on the Hub

All Python commands used the provisioned uv 0.11.28 via
`export PATH="$HOME/.local/share/orchestra/tools/uv/0.11.28/bin:$PATH"`.
Frozen lock installed 76 packages in the default .venv (CPython 3.12.3).
No alternate runner or dependency substitution.

1. `ORCHESTRA_ACP_OFFLINE=1 UV_OFFLINE=1 uv run --frozen python -m pytest tests/test_antigravity_replay_v1346.py -q`
   — **23 setup errors**, exit 1. All blocked by the pre-existing session
   autouse fixture `tests/conftest.py:665`:
   `ModuleNotFoundError: No module named 'app.routes'`.
2. `ORCHESTRA_ACP_OFFLINE=1 uv run --frozen python -m pytest --noconftest tests/test_antigravity_replay_v1346.py -q -k 'fixture_format_and_pii or required_fixture_inventory'`
   — **7 passed, 16 deselected**, 0.07 s on final isolated run.
   All six JSONL parses, decoded PII checks, frame sizes and inventory pass.
3. `ORCHESTRA_ACP_OFFLINE=1 uv run --frozen python -m pytest --noconftest tests/test_antigravity_replay_v1346.py -q --tb=short -k 'test_replay or fixture_secret_mask'`
   — **16 import failures, 7 deselected**, exit 1:
   six `app.runtime_history` missing (in app.secret_mask), ten `app.events`
   missing (in app.backend_antigravity). No runtime assertions reached.
4. Supplemental inline `ORCHESTRA_ACP_OFFLINE=1 uv run --frozen python -`
   probe of real `AcpProfile._read` and `close`: **7/7 passed**.
   Constructed minimal reader state with `AcpProfile.__new__` because
   `app.native_requests` isn't bundled, real StreamReader + replay bytes,
   fake process/killpg, pending Future and notification collector. Asserted
   normal (7 updates, end_turn), empty (max_tokens), empty_success (end_turn),
   unknown_update (3 updates, end_turn), malformed_json, invalid_notification
   and oversized (all exact `ACP stream ended/invalid; operator recovery required`).
   Not a substitute for the real backend, tool reducer, quota, or steer tests.
   Imported module:
   `/home/<hub-user>/orchestra-ws/vmi3407579/hub-648e6277d14a491f/app/antigravity_acp.py`.
5. AST parse of new test via frozen uv Python — PASS.

## Remaining validation / risks

Run on VPS in imported full checkout, with isolated test DB and no CLI:
```sh
ORCHESTRA_ACP_OFFLINE=1 .venv/bin/pytest tests/test_antigravity_replay_v1346.py -q
```
The precise ToolReducer output/revision assertions, real cooldown parser
including the documented +90s reset buffer, actual steer timeout cleanup,
and canonical secret masking remain unverified until that run. Do not
interpret the isolated reader/format checks as full acceptance.
No Git metadata in this Hub copy: Orchestra must import and commit
the eight implementation files (six traces, README, test) plus this report
to `task-V-1346/acp-replay-fixtures-v1346-r2`.
