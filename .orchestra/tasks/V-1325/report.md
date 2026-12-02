# V-1325 — Low→High dynamic effort escalation for Orchestra coding workers

## Verdict: DO NOT ADOPT (not proven) — CONDITIONAL follow-up experiment specified below

The decision bar (pass_rate(Low→High) ≥ pass_rate(Control) AND ≥25% output/cost saving) could **not be measured empirically**
in this environment, so ADOPT cannot be claimed.

## Why no live A/B (measured constraints, 2026-12-02)
- Nested `agy` is blocked in the worker shell: `agy --help` works but `agy models` and `agy --print ... --effort low` both fail
  immediately with `orchestra-agy-spawner: [Errno 11] Resource temporarily unavailable` (2 attempts). I did not try to bypass the spawner.
- `data/orchestra.db` `turn_usage` has **no effort column**; Sonnet 5.5 rows are by model only (e.g. `claude-sonnet-5-5[1m]` 3280 turns, avg 8.9K out tokens,
  $0.87/turn; `antigravity/claude-sonnet-5-5-medium` only 8 turns). Low vs high cannot be split from telemetry.
- Therefore no new pass-rate / token / wall-clock numbers were produced. Nothing below is presented as a new measurement.

## Existing measured evidence (KB `models-and-quotas-history.md` §V-656…V-671, headless `claude -p`, isolated clones, N=1–2 per cell)
- Bounded tasks: quality plateau already at **low**; cost low $0.95 / medium $1.20 / high $2.35 (low/high = 0.40); thinking share 15%→58%, turns 41→331.
- Hard tasks (V-670, 12 runs): Sonnet low 4.0 vs medium/high 3.7–3.9 (score 0–5), output 10.6K vs 15–56K; V-671: Sonnet 4/5/5 and 4/4/3 for low/med/high.
  Score noise between identical runs −1…+3, so differences are within noise.
- Caveat from V-656: hidden reference tests tied to internal names are unsuitable as a sole oracle.
- External (AA, not ours): Sonnet 5.5 low/high cost per task 0.51/1.64 (0.31), quality 25→41 index, TB4 21%→44% — conflicts with our small-sample plateau.

## Break-even model (`breakeven.py` → `breakeven.json`; derived from the ratios above, NOT a run)
Savings = 1 − (c_low + p_fail·c_escalation), high cost normalised to 1. For ≥25% savings, max tolerated low-failure rate p:

| basis (low/high) | escalate from scratch | escalate resuming session (0.6) |
|---|---|---|
| V-656 cost 0.40 | p ≤ 0.35 | p ≤ 0.58 |
| AA cost 0.31 | p ≤ 0.44 | p ≤ 0.73 |
| V-670 output tokens 0.71 | p ≤ 0.04 | p ≤ 0.07 |

Reading: it pays only if low's failure rate on the oracle is under ~35% AND low really costs ≤~40% of high. Output-token ratios from V-670 (10.6K vs 15K for the
cheapest high cell) make the bar nearly unreachable; the gain is uncertain and depends on which ratio is real. Pass-rate parity is plausible
(final attempt is high, and low plateau evidence) but unmeasured; wall-clock gets worse on failures (two attempts).

## Architecture if built (minimal)
1. **Hook**: `AgentSession._apply_manifest_effort` (`app/session.py` ~L2211) already changes effort at a turn boundary via disconnect + `resume`, keeping session context.
   Escalation = a one-shot override of `self.effort` there (low→high) triggered by a failed oracle result, so escalation resumes the session (cost frac ≈0.6 case).
2. **Policy/config**: `app/pipeline.py` `EffortSpec` / `resolve_effort` — add optional `escalate_to` for a role (validated like existing effort keys). Default off.
3. **Oracle signal**: the only deterministic oracle in production is `app/merge_test_gate.py` (post-completion, bounded test subset). A failing gate result for a worker
   would produce the escalation turn; workers without a gate/oracle never escalate. `wf_run` can use the same flag per-step on a failing script check.
4. Must record effort in `turn_usage` (new column) first — without it the saving can never be audited.

## Follow-up experiment required before any ADOPT
- Unblock a runner (spawner EAGAIN) or use `claude -p` per V-656 stand: 8–10 historical Orchestra 1–2-file fixes, reset to parent in `/tmp` clones (not linked worktrees,
  so `git log` can't leak the answer), pytest oracle written from behavior not internal names, ≥2 repeats per cell, cells: high control / low→high.
- Log effort per turn; report pass rate, output tokens, API-USD, wall-clock; apply the bar above. Mind weekly-quota burn (V-661 lesson).

## Git / checks
Only `.orchestra/tasks/V-1325/` touched; `app/` and `tests/` untouched. Ran `breakeven.py` (ok).
