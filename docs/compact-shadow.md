# Agentic compact shadow comparison

Set `ORCHESTRA_COMPACT_SHADOW_ENABLED=1` in the Orchestra process environment
to opt in. The default is off. Only the exact value `1` enables the experiment.
The loopback Hub relay also needs both providers enabled through
`ORCHESTRA_HUB_DIRECT_PROVIDERS=antigravity,codex` and available pool capacity.

After a successful agentic compact, Orchestra may start one low-priority shadow
job to write a second summary from sanitized journal files. The job drops the
sample if the single slot is busy. It rechecks project and provider-account
admission and skips when policy cannot be verified. The shadow summary is tried
within the first 95 seconds. Optional Astra judging shares the same budget and
has a cumulative deadline of 115 seconds. The whole job has a best-effort
120-second limit. The real summary is committed independently and the shadow
job never edits it or fills in omissions.

Astra sees a pair in randomized order with the source labels concealed. Orchestra
maps the two scores back before saving them with the observation. The judging
step can be absent, including when it times out. Both the deterministic warnings
and Astra scores are experimental measures. They do not trigger promotion or
affect subsequent compaction.

## Read the comparison offline

Run this in the same checkout with the same `ORCHESTRA_DB_PATH` as the instance,
or point that variable at a synthetic path for a local test.

```sh
.venv/bin/python -IB scripts/compact_shadow_report.py
.venv/bin/python -IB scripts/compact_shadow_report.py --hours 24
```

The report reads the local observation directory without opening SQLite or
contacting the relay. The default lookback is 72 hours. Its JSON output contains
counts, timings, and checker totals without including the stored summaries,
session identifiers, or scopes. The attempt-level count covers recorded shadow
attempts, including failures. Skipped and dropped jobs are outside that
denominator. Successful-pair medians and checker totals compare the two
summaries over the same subset. Astra coverage is the fraction of successful
pairs with two valid cached scores. Astra win counts and mean scores use only
those scored pairs.

The checker compares exact task IDs, user prohibitions, codes, paths, and task
status phrases against the sanitized files. It counts missing transitions and
missing or conflicting latest statuses separately. Warnings can include
historical details, and the deterministic checker can miss paraphrases or
changes it cannot associate with a task.

## Local retention

The service writes atomic JSON observations to `compact_shadow/` beside the
configured database path, using directory mode `0700` and file mode `0600`.
An observation contains the two credential-masked summaries when both are
available, character counts, durations, warning counts, and a fixed error
category on failure. Journal files and warning excerpts are kept out of the
observation. Treat the directory as private operational data because even masked
summaries contain session content.

Rotation on writes keeps at most 256 records and removes records older than
seven days. A busy instance can reach the count limit within the 72-hour report
window. The report itself never rotates files.
