"""Entrypoint executed by orchestra-runner for one trusted Python workflow."""

import ast
import asyncio
import inspect
import json
import os
import signal
import sys
import time
import traceback
from dataclasses import asdict
from pathlib import Path

from app import workflow_sdk as sdk
from app.runner.spool import atomic_write_json

EXPORTS = ("agent", "parallel", "pipeline", "phase", "log", "args", "RUN_ID", "SCOPE", "CWD",
           "RESULTS_PATH", "WorkflowResult", "WorkflowError", "SchemaValidationError",
           "render_template", "RenderedTemplate")


async def execute(folder, workflow):
    script = folder / "script.py"
    sys.modules["orchestra_wf"] = sdk
    namespace = {name: getattr(sdk, name) for name in EXPORTS}
    namespace.update(__name__="__main__", __file__=str(script))
    if workflow.request.get("workflow") == "council":
        namespace.update(council_result=workflow.council_result, timeout_s=workflow.request["timeout_s"])
    code = compile(script.read_text(encoding="utf-8"), str(script), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    result = eval(code, namespace)
    if inspect.isawaitable(result):
        await result


def persist(workflow, error, elapsed):
    request = workflow.request
    workers = [asdict(worker.turns[-1]) for worker in workflow.agents if worker.turns]
    for worker in workers:
        del worker["text"], worker["data"]
    title = f"Workflow {request['run_id']} {'failed: ' + error if error else 'completed'} ({elapsed:.2f}s)\n"
    rows = [f"{worker['worker_name']} {'ok' if worker['ok'] else 'failed'} "
            f"{worker['branch']} {worker['head']} {'kept' if worker['kept'] else 'archived'}"
            for worker in workers]
    tail = "\n".join(workflow.logs)
    turns_total = len(workflow.results)
    turns_failed = sum(1 for result in workflow.results if not result.ok)
    footer = (f"\nSDK turns failed: {turns_failed}/{turns_total}\n"
              f"Full structured results saved to: {workflow.folder / 'results.json'}\n")
    table = title[:900] + "\n".join(rows) + "\n"
    available = max(0, 8000 - len(footer))
    budget = max(0, available - len(table))
    summary = table[:available] + (tail[-budget:] if budget else "") + footer
    output = dict(run_id=request["run_id"], description=request["description"], ok=not error,
                  error=error, elapsed_s=round(elapsed, 3), phases=workflow.phases, logs=list(workflow.logs),
                  workers=workers, results=[asdict(result) for result in workflow.results],
                  turns_total=turns_total, turns_failed=turns_failed,
                  output_truncated=workflow.truncated or len(title) > 900 or len(table) + len(tail) > available)
    if request.get("workflow") == "council":
        output.update({key: request[key] for key in ("workflow", "release_revision", "sha256")})
        output.update(workflow.council_result)
    atomic_write_json(workflow.folder / "results.json", output)
    atomic_write_json(workflow.folder / "manifest.json", dict(output, finished=True, complete=not error))
    return summary


async def run(folder):
    started = time.monotonic()
    request = json.loads((folder / "request.json").read_text())
    workflow = sdk.Workflow(folder, request)
    sdk.configure(workflow)
    original_tasks = asyncio.all_tasks()
    main = asyncio.current_task()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, main.cancel)
    error = None
    try:
        council = request.get("workflow") == "council"
        if council:
            workflow.council_result = {"coverage_complete": False}
            os.chdir(Path(__file__).resolve().parents[1])
        else:
            os.chdir(sdk.CWD)
            sys.path.append(sdk.CWD)
        await execute(folder, workflow)
        if council and not workflow.council_result["coverage_complete"]:
            raise sdk.WorkflowError("incomplete council coverage")
    except asyncio.CancelledError:
        error = "cancelled"
    except BaseException as exc:
        error = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        pending = asyncio.all_tasks() - original_tasks
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await workflow.close()
    return persist(workflow, error, time.monotonic() - started), error


def main():
    folder = Path(sys.argv[1]).resolve()
    os.environ.pop("LC_CTYPE", None)
    with os.fdopen(os.dup(1), "w", encoding="utf-8") as wakeup, (folder / "stdout.log").open("w") as output:
        os.dup2(output.fileno(), 1)
        os.dup2(output.fileno(), 2)
        summary, error = asyncio.run(run(folder))
        wakeup.write(summary)
    return int(error is not None and error != "cancelled")


if __name__ == "__main__":
    sys.exit(main())
