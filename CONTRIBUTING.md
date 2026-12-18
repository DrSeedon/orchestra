# Contributing to Orchestra

## Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) — package manager
- Git

The local demo and test suite need no provider credentials. For live runtime configuration, see [Use Orchestra with your own project](README.md#use-orchestra-with-your-own-project).

## Setup

```bash
git clone https://github.com/DrSeedon/orchestra.git
cd orchestra

# Install dependencies
uv sync --frozen --group dev

# Install the secret gate (git hooks are not versioned — run this once per clone)
uv run python scripts/install_git_hooks.py

# Run the isolated local demo
python3 -I -B scripts/quickstart.py --demo
```

The hooks installed above (`pre-commit`, `pre-push`) refuse any commit or push carrying a
value in a provider's key format. They live in the shared git dir, so one install covers
every linked worktree. The pattern list has a single owner, `scripts/secret_scan.py`; a
false positive is fixed by tightening the format there, not by bypassing the hook.

## Running tests

```bash
uv run --frozen python scripts/run_tests.py
```

Tests are in `tests/`. No external services required — SQLite uses an in-memory DB for tests (see `tests/conftest.py`).

## Code style

- No inline comments unless the *why* is non-obvious
- Follow existing patterns — no new abstractions for one-off code
- Keep changes surgical: touch only what the task requires
- Dead code → delete, don't comment out

## Project structure

```
app/
  main.py           — FastAPI app, routes, startup
  session.py        — AgentSession: backend-agnostic session wrapper
  manager.py        — spawn/stop/archive workers, worktree management
  db.py             — SQLite schema + queries
  auth.py           — cookie + INTERNAL_TOKEN auth middleware
  mcp_stdio.py      — External MCP server (tools for Claude CLI agents)
  tg_bridge.py      — Telegram ↔ Orchestra bridge (aiogram)
  tm.py             — Task manager CRUD + payment tracking
  bg_jobs.py        — Server-side background jobs (timer/file/command/cron)
  backend_claude.py — Claude CLI backend (claude-agent-sdk)
  backend_codex.py  — Codex CLI backend
  workspace.py      — Git worktree creation and cleanup
  proxy_manager.py  — HTTP proxy rotation
  ssh_tunnel.py     — SSH tunnel auto-reconnect
  routes/           — Extra route blueprints (proxy, task manager, bg jobs)
  prompts/          — Agent role/module/skill prompts (Markdown)
    roles/          — orchestrator, worker, sub-orchestrator, full-cycle
    modules/        — git-workflow, orchestration, report-format
    skills/         — html-artifacts, video-artifact, explainer-craft, vps-deploy
  static/           — CSS, JS, favicon

deploy/
  install.sh                — one-shot VPS setup script
  nginx.conf.template       — Nginx reverse proxy config
  orchestra.service.template — systemd unit template

tests/              — pytest suite
```

## Pull request process

1. Fork the repo and create a branch: `git checkout -b feat/your-feature`
2. Make your changes — keep commits focused
3. Run tests: `uv run pytest -x -q`
4. Open a PR with a clear description of *what* and *why*

For significant changes (new features, architectural decisions) — open an issue first to discuss.
