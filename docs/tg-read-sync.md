# Dashboard and Telegram topic reads

Both directions are off by default. Configure each helper independently in private
service settings. Use `ORCHESTRA_TG_READ_SYNC_CMD` to mark Telegram reads from
the dashboard and `ORCHESTRA_TG_READ_POLL_CMD` to check Telegram reads for the
dashboard. Either setting enables local receipt collection. Polling alone gives
the dashboard no write capability.

Each command contains an executable and optional static arguments. Orchestra
splits the value with Python's `shlex.split` and runs it
directly. Keep credentials, chat IDs, topic IDs and message IDs out of the command.
The helper inherits only `PATH`, `LANG` and `LC_ALL` when those variables are set.

Set `ORCHESTRA_TG_READ_SYNC_TOPICS` to a comma-separated list of primary topic IDs
greater than 1 to limit synchronization. An empty list setting allows all eligible
primary topics. A malformed nonempty value disables synchronization. General,
ambiguous primary bindings, mirrors and parent-topic fallbacks are excluded.

The dashboard needs a configured login and owner mode (`OWNER_MODE=1`). The
browser uses its dashboard session and the existing CSRF flow. An installation with
dashboard authentication disabled keeps its local web read position. It cannot
send Telegram read acknowledgements. The dashboard exposes an enablement flag.
The external command and Telegram identifiers stay on the server.

## Dashboard to Telegram

Each invocation receives one UTF-8 JSON line on standard input and then EOF.
The three values are integers. The example uses synthetic IDs.

```json
{"chat_id":-123456,"topic_id":20,"read_max_id":42}
```

Exit zero and output a single JSON object with `"ok": true` only after the external
read operation has succeeded. Repeating an already applied read should succeed
idempotently, including after an ambiguous timeout. To signal a shared cooldown,
output `{"ok":false,"retry_after":12.5}`. The cooldown is honored even with a
nonzero exit code. The adapter allows up to 4 KiB of stdout and a 10-second
deadline, discards stderr, and serializes and spaces invocations. It persists
confirmed marks and explicit cooldowns. Ordinary failures use bounded in-memory
backoff and can be retried after a newer acknowledgement. Orchestra leaves the
helper implementation and account setup to the operator.

### Read scope and limits

A focused, visible dashboard tab needs two uninterrupted seconds at the bottom of
a confirmed chat before it sends its latest visible message log ID. The server
checks the current scoped session and primary topic. The delivery registry
determines the safe Telegram message prefix from recorded deliveries. Pending
dashboard acknowledgements stay in memory for up to five minutes and can be
rechecked when deliveries finish. A restart loses those pending acknowledgements.
The same prefix can be requested again after an ambiguous helper result or if the
database cannot persist a confirmation before restart.

The helper marks the entire topic prefix through `read_max_id`. Telegram content
in that prefix can include conversations outside Orchestra. A known unbound
delivery, an unknown delivery outcome or a mismatched source in a primary topic
can block the prefix and require manual reconciliation. The barrier survives
elapsed time and reading the topic on mobile. Neither helper should clear
mentions or reactions.

### Delivery recovery at restart

The managed bridge checks its existing primary streams once per process, after
loading the topic bindings and before starting stream workers. It records a
process identifier separately from the replay generation. Reconnecting a stream
cannot retire a live send. On shutdown the bridge gives the current row and
queued receipt observers a short, bounded chance to finish.

An interrupted text or user message, or a terminal notice linked to an answer,
retains its journal binding and all known message IDs. The first attachment of
an inherited stream also accounts for text skipped at the journal tail before
the send began. Recovery examines at most 4,096 journal entries per stream.
Overflow, unexplained gaps, recorded failures, unbound sends and ambiguous
bindings remain barriers. Durable file and ACP deliveries keep their own
recovery rules.

The registry leaves interrupted deliveries incomplete. It never sends a read
acknowledgement on startup. A dashboard read must cover the logical group of
every included message. An inbox read must reach the highest recorded ID of
each group. An interrupted answer alone cannot establish a read, even when
some of its parts arrived. A later complete answer can advance the cursor.
A replay reopens the barrier and retains message IDs from earlier attempts.

Older databases lack per-attempt failure information. For an otherwise valid
open stream row, a lost error and a process interruption can look identical.
The upgrade treats those rows as interrupted without claiming receipt.

## Telegram to dashboard

A visible, focused owner dashboard requests a check during its normal
`GET /api/orchestrators` refresh. The server requires the active dashboard signal,
a valid owner session cookie and no Authorization header. It returns the stored
`tg_read_log_id` per session immediately. A later refresh sees any advance.
Hidden tabs, internal clients and idle periods start no checks. There is no timer,
overnight backlog or automatic retry.

The read-only helper receives one UTF-8 JSON line and EOF. A batch groups eligible
primary topics with outstanding assistant activity and recorded deliveries.

```json
{"chat_id":-123456,"topic_ids":[20,21]}
```

Return exit code zero and a single complete JSON object. The example uses
synthetic topic and message IDs.

```json
{"ok":true,"topics":{"20":{"read_inbox_max_id":42,"top_message":45,"unread_count":2},"21":{"read_inbox_max_id":90,"top_message":90,"unread_count":0}}}
```

Use nonnegative integers for all three fields. Missing, extra or malformed
results invalidate the batch. The helper has 10 seconds and 256 KiB of stdout.
Checks start at most once per minute globally, including after errors and restarts.
Both helpers share serialization and the persisted `retry_after` cooldown, even
on nonzero exit. Busy periods defer checks until another active refresh.

Only `read_inbox_max_id` proves receipt. The server checks the current session
and primary binding again and advances through complete answers in journal order.
All recorded parts, including associated terminal notices, must fit under the
watermark. An earlier gap, incomplete delivery or unknown source can hold back
later answers. The first stream attachment excludes untracked history. Existing
receipts still count after a web mark. The dashboard clears an unread tab only
when the cursor covers its latest answer. Scroll anchors stay local, and the same
answer cannot generate a reverse acknowledgement.
