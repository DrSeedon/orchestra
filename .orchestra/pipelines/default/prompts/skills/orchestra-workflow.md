---
name: orchestra-workflow
description: "Use when running Duplet/Triplet/Quartet councils (blind, cross-critique, red team), parallel review or pipelines. Триггеры: квартет, триплет, дуплет, консилиум, слепое ревью, 2 или 3 раунда."
---

# Native workflows

Run every council via deferred `workflow_run` (orchestrators / full-cycle). Pass **exactly one** source: `workflow`, `script` (inline Python), or `script_path` (trusted file in scope/worktree; `cwd` defaults to scope).

## Built-in council recipe (`workflow="council"`)

```python
orchestra_tool_call(tool="workflow_run", arguments={
    "description": "Council review",
    "workflow": "council",
    "args": {
        "mode": "C",  # "A" | "B" | "C"
        "brief": "What could break? Cite concrete evidence.",  # non-empty, <= 16 KiB UTF-8
        "models": ["hubastra", "hubopus", "hubneon"],  # 2..4 distinct families
        # Optional: "repo_path": ".", "hybrid": "<frozen hybrid>", "synthesizer_seat": 2
    },
    "max_workers": 3,  # >= len(models) (1..24)
    "timeout_s": 3600,  # 30..14400
})
```

Optional `args`: `repo_path` (validated dir in scope/worktree), `hybrid` (Mode C R3-only entry), `synthesizer_seat` (defaults to last seat, surviving-seat fallback). `models` requires `2..4` unique admitted models across distinct families (at most one Gemini) and `max_workers >= len(models)`.

Save `run_id`, `bg_job_id`, `results_path`, then end turn. Cancel: `bg_cancel(job_id=bg_job_id)`. Always check the wake footer (`SDK turns failed: K/N`), `coverage_complete`, and any `WorkflowError` in `results.json`; `ok` alone does not prove full coverage.

## Rosters & scope

`hubopus`/`hubsonnet` are studio-only, even on direct owner orders. Outside designated studio projects, substitute an admitted dedicated Claude Opus 5.6 profile from `<overlay-context>` for `hubopus`.
- **Duplet:** `["hubastra", "hubopus"]`
- **Triplet:** `["hubastra", "hubopus", "hubneon"]`
- **Quartet:** `["hubastra", "hubopus", "hubneon", "hubgrok"]`

`hubopus` defaults to Opus 5.6 `high` via Direct Relay (max 5 single-threaded Opus workers, no subagents). Report scope, `deny_hub`, relay, or quota blockers. Default: Mode C. No 3–5-round free-form chats.

## Council protocol & anonymity

- **Mode A (1 blind round):** independent parallel coverage.
- **Mode B (2 rounds, Blind → Anonymous Cross-Critique):** simple, quick choices; stop after round 2.
- **Mode C (3-round Red-Team):** (1) blind proposals; (2) Anonymous Cross-Critique + one frozen hybrid (or stop if none is defensible); (3) adversaries red-team the frozen hybrid + brief, returning evidenced defects with severity or `NO_NEW_DEFECTS_FOUND` only with full coverage and no defects.
- **Anonymity:** B/C require unsigned replies. Strip identities/metadata at the envelope level using neutral worker names and `Response A`, `Response B`, `Response C`, `Response D` labels (do not rely on text redaction). Pass full answers without silent truncation (fail on overflow).

## Custom Python workflows (`script` / `script_path`)

For non-council coordination, use trusted Python with top-level `await`. Globals/imports from `orchestra_wf`: `agent`, `parallel`, `pipeline`, `phase`, `log`, `args`, `RUN_ID`, `SCOPE`, `CWD`, `RESULTS_PATH`, `WorkflowResult`, `WorkflowError`, `SchemaValidationError`.

```python
phase("discover")
topics = await agent("Find up to three risky interfaces", model="hubastra",
    schema={"type": "array", "items": {"type": "string"}, "maxItems": 3})
phase("review")
reviews = await parallel(topics.data, lambda t: agent("Review only: " + t, model="hubneon"),
    fail_fast=False, max_concurrency=2)
handled = [r for r in reviews if r.ok]
if len(handled) != len(topics.data):
    raise WorkflowError(f"partial coverage: {len(handled)}/{len(topics.data)}")
phase("aggregate")
editor = agent(model="hubsol")
verdict = await editor("Highest-impact risk:\n" + "\n".join(r.text for r in handled))
log(verdict.text[:500])
await editor.close()
```

## Gotchas

- `agent` is lazy: `await agent(prompt, model=...)` closes after 1 turn; reuse `a = agent(model=...)`, `await a(prompt)`, `await a.close()`. `str(r)` = `r.text`; `schema` validates JSON (1 repair turn, `result.data` / `SchemaValidationError`).
- `parallel` keeps order (`fail_fast=False` keeps failures; `True` cancels siblings); `max_concurrency` caps fan-out. `pipeline(items, fn)` is serial.
- Agent `timeout` defaults to 1800 s. Clean workers archive unless `keep_branch=True`; dirty/committed work is preserved without auto-merge.
- Opus and workflow children cannot launch nested workflows.
