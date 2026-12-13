---
name: orchestra-workflow
description: "Runs native Python workflows across admitted Orchestra models. Use when asked for a blind quartet/triplet, parallel review or multi-turn pipeline. Триггеры: слепой квартет, триплет, параллельное ревью, цепочка агентов."
---

# Native workflows

Orchestrators and full-cycle sessions call the deferred tool:

```python
orchestra_tool_call(tool="workflow_run", arguments={
    "description": "Independent review of the proposed change",
    "script_path": "review.py", "args": {"question": "Which contract could break?"},
    "max_workers": 8, "timeout_s": 3600,
})
```

Use `script` instead of `script_path` for inline Python. Only run trusted code:
this is a local process, not a sandbox. `cwd` defaults to the project scope.
Paths must stay inside the project or parent worktree. Record the returned
`run_id`, `bg_job_id` and `results_path`, then end the turn. The background job
wakes its parent; use `bg_cancel(job_id=bg_job_id)` to stop it. Read selected
fields of `results.json` at `results_path`, not all worker transcripts at once.

Top-level `await` works. Primitives, `args`, `RUN_ID`, `SCOPE`, `CWD`,
`RESULTS_PATH`, `WorkflowResult`, `WorkflowError` and `SchemaValidationError`
are globals and also available via `import orchestra_wf`.

## Blind quartet & triplet

```python
phase("blind review")
models = ["hubastra", "hubopus", "hubneon", "hubgrok"]  # canonical 4-family Quartet
answers = await parallel(models, lambda model: agent(
    args["question"] + " Read only. Reply here; do not message others.", model=model))
for model, answer in zip(models, answers):
    log(model, answer.text[:200] if answer.ok else answer.error)
```

Canonical 3-family Triplet: `["hubastra", "hubopus", "hubneon"]` (owner decision,
2026-12-13; never duplicate a family such as `hubneon` + `hubhydrogen`).

`parallel` preserves input order. With default `fail_fast=False`, failures
occupy their own slots; `fail_fast=True` cancels siblings and raises.
Set `max_concurrency` to limit simultaneous calls. `pipeline(items, fn)` awaits
one item at a time in input order. `phase` groups journal entries; `log` adds a
timestamped entry. Keep summaries short.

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

- `agent` is lazy. `await agent(prompt, model=...)` closes after one turn;
  `await editor(prompt)` serializes turns on one worker. `str(result)` is
  `result.text`; `schema` requests JSON, validates `result.data` and allows
  one repair turn before `SchemaValidationError`.
- Every worker needs an explicit admitted model or alias. No fallback or quota
  bypass. `workflow_run` currently enforces the studio scope check for
  `hubopus` and `hubsonnet` (`app/routes/workflows.py`), whereas `spawn_worker`
  allows `hubopus` in non-studio projects on an explicit owner Triplet/Quartet
  council order. Neither `hubopus` nor workflow children can launch workflows.
  Never use a runtime's built-in `run_workflow`.
- `max_workers` (1–24) counts distinct workers, not turns. Run timeout is
  30–14400 seconds; agent `timeout` defaults to 1800. Queued is not completed.
- Clean workers are archived unless `keep_branch=True`. Dirty, committed or
  uncertain work stays intact. Inspect `worker_name`, `branch`, `head`, `dirty`,
  `unmerged_commits` and `kept` before review. No automatic merge.
