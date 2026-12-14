---
name: orchestra-workflow
description: "Runs native Python workflows across admitted Orchestra models. Use for any Triplet/Quartet council (blind or 2-round critique), parallel review or pipeline. Триггеры: квартет, триплет, консилиум, слепое ревью, 2 раунда."
---

# Native workflows

Orchestrators and full-cycle sessions call the deferred tool (standard runner for all Triplet & Quartet councils, owner decision 2026-12-14):

```python
orchestra_tool_call(tool="workflow_run", arguments={
    "description": "Council review of the proposed change",
    "script_path": "review.py", "args": {"question": "Which contract could break?"},
    "max_workers": 8, "timeout_s": 3600,
})
```

Use `script` instead of `script_path` for inline Python. Only run trusted code: this is a local process, not a sandbox. `cwd` defaults to the project scope; paths must stay inside the project or parent worktree. Record `run_id`, `bg_job_id` and `results_path`, then end the turn. Read selected fields of `results.json` at `results_path`, not all worker transcripts at once; `bg_cancel(job_id=bg_job_id)` stops a run.

Top-level `await` works. Primitives, `args`, `RUN_ID`, `SCOPE`, `CWD`, `RESULTS_PATH`, `WorkflowResult`, `WorkflowError` and `SchemaValidationError` are globals (also via `import orchestra_wf`).

Canonical families (owner decision, 2026-12-13; never pair `hubhydrogen` with `hubneon`):
- **Triplet:** `["hubastra", "hubopus", "hubneon"]`
- **Quartet:** `["hubastra", "hubopus", "hubneon", "hubgrok"]`

## Mode A — 1-round blind council (parallel audit / coverage)

Use for independent audits or coverage across different files, modules, or areas.

```python
phase("blind-council")
models = ["hubastra", "hubopus", "hubneon", "hubgrok"]  # or Triplet: ["hubastra", "hubopus", "hubneon"]
answers = await parallel(
    models,
    lambda m: agent(args["question"] + "\nRead only. Reply here; do not message others.", model=m),
    fail_fast=False,
)
for m, ans in zip(models, answers):
    log(m, ans.text[:200] if ans.ok else f"ERR: {ans.error}")
```

## Mode B — 2-round council: Blind → single Anonymous Cross-Critique

Use for architectural/strategic forks, Red-Team reviews, and high-stakes decisions. Keep multi-turn handles (`a = agent(model=m)`), feed peers strictly as `Response A / B / C / D` with model names stripped (prevents deference/sycophancy), and stop after **one** critique round — never run 3–5 round free-form chat (sycophancy and quadrupled token burn).

```python
phase("round1-blind")
models = ["hubastra", "hubopus", "hubneon"]  # add "hubgrok" for Quartet
labels = ["Response A", "Response B", "Response C", "Response D"]
handles = [agent(model=m) for m in models]
r1 = await parallel(
    handles,
    lambda a: a(args["question"] + "\nRead only. Reply here; do not message others."),
    fail_fast=False,
)
for m, res in zip(models, r1):
    log("R1", m, res.text[:200] if res.ok else f"ERR: {res.error}")

phase("round2-anonymous-critique")
ok_idx = [i for i, res in enumerate(r1) if res.ok]
def critique_prompt(i):
    peers = "\n\n".join(f"=== {labels[j]} ===\n{r1[j].text}" for j in ok_idx if j != i)
    return (
        "Independent peer responses (anonymized; model names stripped):\n\n"
        f"{peers}\n\n"
        "One final critique turn only. Be concise:\n"
        "1. Concrete factual errors, bugs, or blind spots in peers (0 empty compliments).\n"
        "2. What genuinely changes your position.\n"
        "3. Where you stand firm and why."
    )

if len(ok_idx) >= 2:
    r2 = await parallel(ok_idx, lambda i: handles[i](critique_prompt(i)), fail_fast=False)
    for i, res in zip(ok_idx, r2):
        log("R2", models[i], res.text[:200] if res.ok else f"ERR: {res.error}")
await parallel(handles, lambda a: a.close(), fail_fast=False)
```

**Parent synthesis:** report (1) points of consensus confirmed after critique, and (2) sharp unresolved forks with tradeoffs for the owner.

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

- `agent` is lazy. `await agent(prompt, model=...)` closes after one turn; `a = agent(model=...)` then `await a(prompt)` keeps the worker open across turns (`a.close()` cleans up). `str(result)` is `result.text`; `schema` requests JSON, validates `result.data`, and allows one repair turn before `SchemaValidationError`.
- `parallel` preserves input order; default `fail_fast=False` keeps failures in their own slots (`fail_fast=True` cancels siblings). Use `max_concurrency` to cap parallelism; `pipeline(items, fn)` runs sequentially.
- Every worker needs an explicit admitted model or alias (no fallback or quota bypass). `hubopus` is admitted in `workflow_run` across Hub-admitted projects (still subject to `deny_hub`); `hubsonnet` stays restricted to designated studio projects. Neither `hubopus` nor workflow children can launch nested workflows. Never use a runtime's built-in `run_workflow`.
- `max_workers` (1–24) counts distinct workers, not turns. Run timeout is 30–14400 s; agent `timeout` defaults to 1800 s. Clean workers are archived unless `keep_branch=True`; dirty/committed work stays intact (no automatic merge).
