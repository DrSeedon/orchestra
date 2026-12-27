---
name: orchestra-workflow
description: "Use when running Triplet/Quartet councils (blind, cross-critique, red team), parallel review or pipelines. Триггеры: квартет, триплет, консилиум, слепое ревью, 2 или 3 раунда."
---

# Native workflows

Orchestrators and full-cycle sessions run every council via deferred `workflow_run`.

```python
orchestra_tool_call(tool="workflow_run", arguments={
    "description": "Council review of the proposed change",
    "script_path": "review.py", "args": {"question": "Which contract could break?"},
    "max_workers": 8, "timeout_s": 3600,
})
```

Use `script` for inline Python. Run trusted code only. Keep paths within the project or parent worktree. `cwd` defaults to project scope. Save `run_id`, `bg_job_id` and `results_path`, then end the turn. Read selected `results.json` fields. Cancel with `bg_cancel(job_id=bg_job_id)`.

Top-level `await` works. Primitives, `args`, `RUN_ID`, `SCOPE`, `CWD`, `RESULTS_PATH`, `WorkflowResult`, `WorkflowError` and `SchemaValidationError` are globals or imports from `orchestra_wf`.

`hubopus` and `hubsonnet` require designated studio projects even on direct owner orders. Outside designated studio projects, Triplet and Quartet councils may use an admitted dedicated Claude Opus 5.6 profile configured in private `<overlay-context>` for the Opus 5.6 leg instead of `hubopus`. Use distinct families, at most one Gemini per council.
- **Triplet:** `["hubastra", "hubopus", "hubneon"]`
- **Quartet:** `["hubastra", "hubopus", "hubneon", "hubgrok"]`

`hubopus` runs Opus 5.6 at `high` by default via Direct Relay (replace with the admitted dedicated Claude Opus 5.6 profile outside designated studio projects). Both councils default to Mode C unless a mode is specified. No 3–5-round free-form chats.

## Mode A — 1 blind round

Use when asked for blind review or independent parallel coverage.

```python
phase("blind-council")
models = ["hubastra", "hubopus", "hubneon", "hubgrok"]  # Omit hubgrok for a Triplet.
answers = await parallel(
    models,
    lambda m: agent(args["question"] + "\nRead only. Reply here; do not message others.", model=m),
    fail_fast=False,
)
for m, ans in zip(models, answers):
    log(m, ans.text[:200] if ans.ok else f"ERR: {ans.error}")
```

## Mode B — 2 rounds, Blind → Anonymous Cross-Critique

Only for simple, quick choices. Reuse handles and stop after round two. In B and C, require unsigned replies. Strip identities and metadata before sharing labeled responses.

```python
phase("round1-blind")
models = ["hubastra", "hubopus", "hubneon"]  # add "hubgrok" for Quartet
labels = ["Response A", "Response B", "Response C", "Response D"]
handles = [agent(model=m) for m in models]
r1 = await parallel(
    handles,
    lambda a: a(args["question"] + "\nRead only. Give an unsigned reply here. Do not contact peers."),
    fail_fast=False,
)

phase("round2-anonymous-critique")
ok_idx = [i for i, res in enumerate(r1) if res.ok]

def critique_prompt(i):
    peers = "\n\n".join(f"=== {labels[j]} ===\n{r1[j].text}" for j in ok_idx if j != i)
    return (
        f"{peers}\n\nGive one critique. State concrete errors or gaps, what changes "
        "your position, and where you stand firm and why."
    )

if len(ok_idx) >= 2:
    await parallel(ok_idx, lambda i: handles[i](critique_prompt(i)), fail_fast=False)
await parallel(handles, lambda a: a.close(), fail_fast=False)
```

This assumes unsigned replies. The parent reports confirmed consensus, open tradeoffs and missing reviews.

## Mode C — 3-round Red-Team council

Use for either roster, including high-stakes decisions in complex architecture, data science or game design.

1. **Blind.** Send all members the same brief in parallel. Each independently proposes an approach, assumptions and checks.
2. **Anonymous Cross-Critique + hybrid.** Relay proposals as in B. Require evidence for critiques and a hybrid combining compatible parts, resolving conflicts and specifying acceptance checks. Plan synthesis before launch. Freeze one hybrid without another model turn. If none is defensible, close handles, report the gap and stop.
3. **Red-Team.** Reassign reviewers as adversaries. Send each the frozen hybrid and brief in parallel. For each new material defect, cite the affected decision, evidence or a reproducible counterexample, impact and a check or mitigation. Without new evidenced defects, return exactly `NO_NEW_DEFECTS_FOUND`. Never invent one. Close all handles and stop. Report findings, open assumptions and missing reviews.

A forecasting hybrid might combine a time-based split and rolling features. A red-team counterexample can show the feature at time `t` reads `t+1`, breaching the cutoff.

## Discover → parallel review → aggregate

```python
phase("discover")
topics = await agent("Find up to three risky interfaces", model="hubastra",
    schema={"type": "array", "items": {"type": "string"}, "maxItems": 3})
phase("review")
reviews = await parallel(topics.data, lambda topic: agent(
    "Review only: " + topic, model="hubneon"), max_concurrency=2)
phase("aggregate")
editor = agent(model="hubsol")
await editor("Compare evidence:\n" + "\n".join(str(item) for item in reviews if item.ok))
verdict = await editor("State the highest-impact risk and the next check.")
log(verdict.text[:500])
await editor.close()
```

## Gotchas

- `agent` is lazy. `await agent(prompt, model=...)` closes after one turn. Reuse `a = agent(model=...)` with `await a(prompt)` and `await a.close()` at the end. `str(result)` gives `result.text`. `schema` validates JSON with one repair turn. Read `result.data` or handle `SchemaValidationError`.
- `parallel` preserves order, including failures with `fail_fast=False`. `fail_fast=True` cancels siblings. `max_concurrency` limits parallelism. `pipeline(items, fn)` runs serially.
- Follow `model-routing` for tasks and effort. Hub Opus and `hubsonnet` (Sonnet 5.6, `high`, Direct Relay) are studio-only. Report scope, `deny_hub`, relay or quota blockers. Limit Opus to five workers across workflows, each single-threaded without subagents. Opus and workflow children cannot launch nested workflows.
- `max_workers` counts distinct workers (1–24). Run timeout is 30–14400 s. Agent `timeout` defaults to 1800 s. Clean workers are archived unless `keep_branch=True`. Dirty or committed work is preserved without auto-merge.
