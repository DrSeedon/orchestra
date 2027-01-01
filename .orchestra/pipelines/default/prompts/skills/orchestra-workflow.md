---
name: orchestra-workflow
description: "Use when running Duplet/Triplet/Quartet councils (blind, cross-critique, red team), parallel review or pipelines. Триггеры: квартет, триплет, дуплет, консилиум, слепое ревью, 2 или 3 раунда."
---

# Native workflows

Run every council via deferred `workflow_run` (orchestrators / full-cycle).

```python
orchestra_tool_call(tool="workflow_run", arguments={
    "description": "Council review",
    "script_path": "review.py", "args": {"question": "What could break?"},
    "max_workers": 8, "timeout_s": 3600,
})
```

Use `script` for inline Python; run trusted code only. Paths stay in project/parent worktree (`cwd` defaults to scope). Save `run_id`, `bg_job_id`, `results_path`, then end turn. Read selected `results.json` fields. Cancel: `bg_cancel(job_id=bg_job_id)`.

Top-level `await` works. Globals/imports from `orchestra_wf`: primitives, `args`, `RUN_ID`, `SCOPE`, `CWD`, `RESULTS_PATH`, `WorkflowResult`, `WorkflowError`, `SchemaValidationError`.

`hubopus`/`hubsonnet` are studio-only, even on direct owner orders. Outside designated studio projects, councils may substitute an admitted dedicated Claude Opus 5.6 profile from `<overlay-context>` for `hubopus`. Use distinct families (at most one Gemini).
- **Duplet:** `["hubastra", "hubopus"]` (outside designated studio projects, substitute an admitted dedicated Claude Opus 5.6 profile configured in private `<overlay-context>` for `hubopus`)
- **Triplet:** `["hubastra", "hubopus", "hubneon"]`
- **Quartet:** `["hubastra", "hubopus", "hubneon", "hubgrok"]`

`hubopus` defaults to Opus 5.6 `high` via Direct Relay (use the admitted `<overlay-context>` profile outside studio projects). Default: Mode C. No 3–5-round free-form chats.

## Mode A — 1 blind round

Blind review or independent parallel coverage.

```python
phase("blind-council")
models = ["hubastra", "hubopus", "hubneon", "hubgrok"]  # omit hubgrok for Triplet; also omit hubneon for Duplet
answers = await parallel(
    models,
    lambda m: agent(args["question"] + "\nRead only. Reply here; no peer messages.", model=m),
    fail_fast=False,
)
for m, ans in zip(models, answers):
    log(m, ans.text[:200] if ans.ok else f"ERR: {ans.error}")
```

## Mode B — 2 rounds, Blind → Anonymous Cross-Critique

Simple, quick choices only. Reuse handles; stop after round 2. B/C require unsigned replies; strip identities/metadata before sharing labeled responses.

```python
phase("round1-blind")
models = ["hubastra", "hubopus", "hubneon"]  # omit hubneon for Duplet; + "hubgrok" for Quartet
labels = ["Response A", "Response B", "Response C", "Response D"]
handles = [agent(model=m) for m in models]
r1 = await parallel(
    handles,
    lambda a: a(args["question"] + "\nRead only. Unsigned reply; no peer contact."),
    fail_fast=False,
)

phase("round2-anonymous-critique")
ok_idx = [i for i, res in enumerate(r1) if res.ok]

def critique_prompt(i):
    peers = "\n\n".join(f"=== {labels[j]} ===\n{r1[j].text}" for j in ok_idx if j != i)
    return (
        f"{peers}\n\nCritique: concrete errors/gaps, what changes "
        "your position, and where you stand firm."
    )

if len(ok_idx) >= 2:
    await parallel(ok_idx, lambda i: handles[i](critique_prompt(i)), fail_fast=False)
await parallel(handles, lambda a: a.close(), fail_fast=False)
```

Assumes unsigned replies. Report consensus, open tradeoffs, missing reviews.

## Mode C — 3-round Red-Team council

Any roster; high-stakes architecture, data science, or game design decisions.

1. **Blind.** Same brief in parallel: independent approach, assumptions, checks.
2. **Anonymous Cross-Critique + hybrid.** Relay proposals as in B. Require evidenced critiques and a hybrid merging compatible parts, resolving conflicts, and listing acceptance checks. Plan synthesis upfront; freeze one hybrid without another turn. If none is defensible, close handles, report the gap, stop.
3. **Red-Team.** Adversaries review frozen hybrid + brief in parallel. Report coverage and all new evidenced defects with severity, impact and check. Flag gaps. Return exactly `NO_NEW_DEFECTS_FOUND` only with full coverage and no defects. Coordinator prioritizes, reports gaps, closes handles and stops.

Example: a forecasting hybrid combining a time split and rolling features can fail red-team if feature `t` reads `t+1`, breaching the cutoff.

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

- `agent` is lazy: `await agent(prompt, model=...)` closes after 1 turn; reuse `a = agent(model=...)`, `await a(prompt)`, `await a.close()`. `str(r)` = `r.text`. `schema` validates JSON (1 repair turn); read `result.data` or handle `SchemaValidationError`.
- `parallel` keeps order (`fail_fast=False` keeps failures; `True` cancels siblings); `max_concurrency` caps fan-out. `pipeline(items, fn)` is serial.
- Follow `model-routing` for tasks/effort. `hubopus`/`hubsonnet` (Sonnet 5.6, `high`, Direct Relay) are studio-only. Report scope, `deny_hub`, relay, or quota blockers. Limit Opus to 5 single-threaded workers (no subagents) across workflows. Opus and workflow children cannot launch nested workflows.
- `max_workers`: distinct workers (1–24). Run timeout 30–14400 s; agent `timeout` defaults to 1800 s. Clean workers archive unless `keep_branch=True`. Dirty/committed work is preserved without auto-merge.
- Verify fan-out coverage: `if len(handled) != len(set(handled)) or set(handled) != set(expected): raise WorkflowError("input coverage mismatch")`
