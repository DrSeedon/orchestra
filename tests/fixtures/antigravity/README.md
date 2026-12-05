# Antigravity offline replay library

Names: `<cli-version>-<incident-slug>.jsonl`. The initial `v1` is the
ACP protocol version used by the bundled Orchestra adapter, not a claimed
observed CLI build. These are **synthetic reconstructions** of failure modes
from the current handler contracts, not captured production conversations.
For a real capture, use its verified CLI version (e.g. `v1.2.3`).

Each line is a JSON object with one field:
- `case`: starts an independent replay (fresh initialized transport).
- `frame`: exact inbound ACP JSON-RPC envelope, delivered as a UTF-8 line.
  A synthetic `session/new` response is supplied by the test transport
  first (RPC id 1); the first prompt is id 2.
- `raw`: literal malformed wire line, kept escaped in the outer JSONL.
- `oversized_text_chars`: generate a valid notification exceeding the
  real 1 MiB subprocess reader limit without committing megabytes of filler.
- `action`: `steer` sends a second explicit user input during an active
  prompt and waits for the outgoing cancel; absence of a terminal models
  unconfirmed cancellation. `explicit_retry` waits for the previous turn
  to end and sends a fresh owner input on the same native session.
  This is **not** an automatic adapter retry.

Keep direction, order, correlation IDs, notification shapes, terminal
stopReason, and relevant status/diagnostic data. Replace all names, IDs,
paths, hosts, emails, account identifiers, customer text and credential
values with invented equivalents; never keep actual token tails or copy
raw live logs into the repository. Review all decoded values manually;
the tests also apply Orchestra's `mask_secrets` and shape/PII tripwires.
A clean scan alone is not sufficient evidence of anonymization.

Add a new version/incident instead of silently rewriting the old trace.
Add an explicit expected outcome in `tests/test_antigravity_replay_v1346.py`
for every new case (including transport state, terminal and error class).
Unknown case names fail rather than silently passing. Fatal wire failures
must be independent cases: the real ACP reader fails closed, not by
discarding a corrupted line and continuing a possibly ambiguous prompt.

Run from the full checkout:
```sh
ORCHESTRA_ACP_OFFLINE=1 .venv/bin/python -m pytest tests/test_antigravity_replay_v1346.py -q
```
The replay uses in-memory subprocess pipes and runs the real adapter, RPC
reader, tool reducer and quota parser. It never starts agy or calls a provider.
