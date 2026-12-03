# V-1330 / V-63

Fan-out starts one hub thread per PNG with an independent workspace and recovery record. A single generation client and SSH transport serve the batch. Results preserve input order, return successful local paths on partial failure, and report the first generation error in that order. Foreground cleanup failures retain the existing `cleanup_error` field and include each affected workspace’s retry command.

MCP schedules cleanup per workspace with a separate client and drains outstanding tasks during stdio shutdown. Background cleanup is bounded to 65 s including client lifecycle, with the original 60 s cleanup bound. When cleanup fails, the retry command goes to stderr and the recovery record remains. Forced process termination can interrupt the drain. The CLI waits for cleanup and still reports its failure.

The shared HTTP client serializes MCP initialization and rejects late session updates from older requests. Independent tool calls can run concurrently.

## Validation

The original test expected `gpt-6.1-sol`, while the existing `HUB_MODELS["hub-gpt-6.2-sol"]` mapping returns `("codex", "gpt-6.2-sol")`. See [reduced-initial.log](reduced-initial.log) for the observed failure. The corrected test also verifies two sends, two launches, two valid PNGs and two releases.

All commands used the provisioned uv 0.11.28 and Python 3.12.3. The final runs used `UV_OFFLINE=1`.

```sh
export PATH="$HOME/.local/share/orchestra/tools/uv/0.11.28/bin:$PATH"
export UV_OFFLINE=1
uv run --frozen python -m pytest tests/test_hub_image*.py -q --basetemp=.orchestra/tasks/V-63/focused-tmp
uv run --frozen python -m pytest tests/test_multicode_client.py -q --tb=short --maxfail=1 --basetemp=.orchestra/tasks/V-63/adjacent-tmp
uv run --frozen python .orchestra/tasks/V-63/check_reduced_bundle.py --noconftest tests/test_hub_image.py -q --basetemp=.orchestra/tasks/V-63/reduced-tmp -k 'not test_stdio_tools_list_real_process and not test_cli_reports_configuration_error_as_json'
uv run --frozen python -m pytest --noconftest tests/test_multicode_client.py -q -k 'not test_multicode_run_is_registered_in_orchestra_mcp' --basetemp=.orchestra/tasks/V-63/client-tmp
uv run --frozen python -m py_compile app/hub_image.py app/hub_image_mcp.py app/multicode_client.py tests/test_hub_image.py tests/test_multicode_client.py
```

- [Focused suite](focused.log) exited 2 at collection, missing `app.hub_outbox`. [Adjacent suite](adjacent.log) exited 1 in the session fixture, missing `app.routes`.
- [Reduced image diagnostic](reduced.log) passed 43 tests, with 2 subprocess tests deselected. It uses in-process stand-ins for missing outbox and publication imports and loads the original model mapping, terminal states and provider limit classifier from `backend_hub.py`. The three-job barrier verifies overlap without using a wall-clock speed ratio.
- [Reduced client suite](client-reduced.log) passed 21 tests with real `MultiCodeClient` and mocked HTTP transport. MCP registration was deselected. Compilation passed.
- Full-checkout gates are the normal focused test command, including the stdio and CLI subprocess checks, and the adjacent client suite. Live hub throughput was not measured.


Changed source files are `app/hub_image.py`, `app/hub_image_mcp.py`, `app/multicode_client.py`, `tests/test_hub_image.py`, and `tests/test_multicode_client.py`. The isolated bundle has no Git metadata. Orchestra owns the import and commit on `task-V-63/v63-hub-image-fast`. Requested subject is `V-1330: parallelize hub image generation and cleanup`.
Checked against local worktree checkout: 67 passed in tests/test_hub_image.py and tests/test_multicode_client.py.
