# Orchestra

Run a team of coding agents on your own machine. Each worker changes a separate Git worktree. Follow a task from assignment to a tested diff, then decide what to merge.

[Русский](README.ru.md) · [How it works](#how-it-works) · [Product tour](#product-tour) · [Changelog](CHANGELOG.md)

## Quick Start

Install Git and Python 3.12 or later, then run the demo from a terminal.

```bash
git clone https://github.com/DrSeedon/orchestra.git
cd orchestra
python3 -I -B scripts/quickstart.py --demo
```

Open the printed loopback URL and enter the temporary access code from the terminal. Run the regression test, apply the fix, and inspect the Git diff for the $50 free-shipping rule. The two workers are simulated. The test failure, passing rerun, and diff come from a real disposable Git repository.

The Python command uses only the standard library. The running demo uses loopback only and needs no provider account or API key. Press Ctrl+C to stop it and remove its temporary repository.

If you already use [uv](https://docs.astral.sh/uv/), the following also works. This path can download locked dependencies and update the project's virtual environment.

```bash
uv run --frozen --no-dev python scripts/quickstart.py --demo
```

### Use Orchestra with your own project

Install uv and run as your regular user. Use a disposable Git project for your first task. Agents can read and modify files accessible to the Orchestra user. Git worktrees isolate repository changes, and Claude Code tool calls can be automatically approved subject to Orchestra’s hooks and tool restrictions. Real runtimes use your subscription limits or API balance.

1. Copy `.env.example` to `.env` for a new install. Set both `DASHBOARD_USER` and `DASHBOARD_PASSWORD`, then generate a separate random `INTERNAL_TOKEN` (for example with `openssl rand -hex 32`). Set `DEFAULT_MODEL=sonnet` to give the starter orchestrator a valid initial model. You can change its model in the dashboard before sending a task.
2. Choose a runtime.
   - **Claude Code subscription.** Install Claude Code CLI, sign in with your subscription as the user running Orchestra, and check `claude --version`. Select a Claude Code model for the orchestrator and its workers. Use Orchestra’s [subscription egress configuration](docs/provider-safety-checklist.md) where required. `ANTHROPIC_API_KEY` is a separate API billing route.
   - **OpenRouter (Harness).** Set `OPENROUTER_API_KEY` in `.env` to your own OpenRouter key. After startup, refresh the dashboard’s Models catalog and choose an available OpenRouter route that supports tools and is enabled for both the orchestrator and its workers. Orchestra admits eligible `:free` routes and explicitly allowed paid routes. Paid calls draw from your OpenRouter balance.
3. Start the dashboard on loopback.

   ```bash
   uv run --frozen --no-dev uvicorn app.main:app --env-file .env --host 127.0.0.1 --port 8888
   ```

4. Open <http://127.0.0.1:8888/login> and select **English** if needed. A fresh session database gets a starter Git project beside the database. You can also create an orchestrator for a different Git project by selecting its path on the server. Confirm the selected runtime works for the project’s orchestrator and worker roles before assigning a task. If a runtime reports missing credentials, check the CLI login or API key for the same user and restart after changing `.env`.

For a first task, try **“Find an untested branch in a small function. Add a regression test, show the test output and diff, and stop before merging.”** Follow the worker in the dashboard and inspect its changes before you approve a merge.

## Product Tour

[Watch the product tour with sound](https://github.com/user-attachments/assets/4e1cc784-9d47-4dd6-af51-d1f314b42506) · [See the task-to-merge walkthrough](docs/dashboard-live.gif) · [View the dashboard screenshot](docs/dashboard-real.png)

## How It Works

```
You (Dashboard / optional Telegram bridge)
  │
  ▼
Project orchestrator ── plans work and coordinates workers
  │
  ├─► Worker A ── isolated Git worktree
  ├─► Worker B ── isolated Git worktree
  ├─► Worker C ── isolated Git worktree
  │
  ▼
Review coverage + mapped tests + applicable mutation gate
  │
  ▼
Squash merge, when all active gates pass
```

Each worker is a persistent agent session in its own worktree. Available runtimes include Claude Code, Codex, Grok, and Orchestra's in-process Harness for configured providers; the installed runtimes and model routes depend on the project setup. Workers do not share context, but can message one another to coordinate interfaces and sequencing. The orchestrator follows progress and returns actionable results to you.

## What Orchestra Does—and Does Not—Enforce

| Capability | Current status |
|---|---|
| Task planning and worker assignment | The orchestrator decomposes the goal and coordinates project workers. |
| Durable sessions | Workers can resume across turns, hibernation, and platform restarts. |
| Repository isolation | A worker uses its own Git worktree; sparse checkouts are project-configured. |
| Team communication | Workers can message directly; project orchestrators can message across projects. |
| Merge checks | Mapped tests and applicable changed-test mutation checks run before eligible merges; required failures or inconclusive results block. |
| Model-based cross-vendor review | Frozen by policy; not currently an active review service. Review-coverage enforcement remains available where that gate is active. |
| Shell isolation | Not a general sandbox. A narrow pre-execution guard blocks selected long waits and recursive searches. |
| Project knowledge | Lexical search over rules, task reports, and KB; semantic/vector search is not part of the current product. |
| Runtime selection | Several backends are supported; actual model availability depends on provider access and route configuration. |
| User interface | Web dashboard is primary; Telegram is an optional bridge. |
| Quota-aware delivery | Queued deliveries can resume when a worker gate opens; a temporary gate override can end at a selected time. |

This is a capability summary, not a guarantee that every configured project enables every optional integration.

### A Team at Work

**Coordinate a shared boundary.** A task can name the workers whose changes touch related files or interfaces. The assigned worker can contact those peers, agree on an order—for example, publish a schema before integration—and record that progress in its checklist. This keeps the user out of routine message relay.

**See progress in the Info tab.** Worker checklists persist across turns and show completed items and the current step. When checklist reminders are enabled, the platform can nudge a worker whose checklist has gone stale. Step time estimates and estimate-versus-actual tracking are still in progress.

**Route a cross-project platform issue.** Project orchestrators can message orchestrators in other projects. When one finds a defect in a shared platform tool, it can send the evidence to the platform team, which handles the fix in the platform repository; the reporting project does not silently take over that repository.

**Enforce selected rules before shell execution.** The shell guard rejects `sleep` calls longer than five seconds and recursive `find` searches; recursive `grep` searches are blocked when `rg` is available. Violations are recorded. This is a narrow command policy, not a general-purpose sandbox or filesystem isolation.

**Require evidence before merge.** The merge workflow runs mapped tests and, when a change includes identifiable changed tests and sources, checks that those tests fail against the pre-change target-source snapshot. Review coverage is checked against the exact snapshot too. A failed or inconclusive required gate blocks the merge; passing gates do not prove the absence of every defect.

## Features

### 🏗️ Persistent Agent Fleet

Agents are durable sessions, not one-shot functions. They can resume after idle hibernation or a platform restart, preserving their task context and project worktree.

### 🌳 Git Worktree Isolation

Workers get separate Git worktrees and branches. Project ownership rules reject overlapping assignments where configured; projects can also configure sparse worker checkouts to include only relevant directories. Merge operations pin and verify repository state before publishing changes.

### 📱 Telegram Bridge

Optionally mirror conversations and status updates to Telegram topic threads. Send text, files, images, or voice messages from Telegram; voice transcription requires its configured provider. The web dashboard remains the primary interface.

### 🔀 Cross-Model Review

Cross-model review is currently frozen by policy and should not be treated as an active review service. The merge system retains review-coverage enforcement for workflows where that gate is active; this README does not imply that a model review is currently being run.

### 🏰 Orchestrator Hierarchy and Cross-Project Messaging

An orchestrator manages a project team; sub-orchestrators can manage bounded subteams, and workers carry out assigned tasks. Project orchestrators can exchange messages across project boundaries to coordinate or route a platform issue to the team that owns it.

### 🔄 Built with Orchestra

Orchestra is developed using its own worker and merge workflow: agents contribute to the platform repository through isolated worktrees, review, and automated merge checks.

### ⚙️ Per-Role Runtime and Model Policy

Pipeline roles and task routing determine which configured runtime handles a session. Supported backends include Claude Code, Codex, Grok, and the in-process Harness; the usable models depend on credentials, route configuration, and current provider availability.

### 📋 Task Manager and Checklists

Tasks have durable assignments and run history. Workers maintain task checklists that survive across turns and are visible in the dashboard's Info tab. Proposals for new tasks are discussed in the orchestrator chat; the former approval-card UI has been removed.

### 💾 Persistent Sessions and Background Jobs

Session and delivery state is stored so workers and queued messages can resume after a restart. Idle Claude and Codex sessions can hibernate their process trees and resume when needed. Background jobs support durable timers and other scheduled work.

### 🐞 Durable Bug Inbox

Agents can report platform defects through `report_bug`. Reports are stored outside Git checkouts and surfaced in the dashboard so a report does not dirty a worker's branch.

### 🧠 Project Memory

Agents can search project rules, task reports, and the knowledge base. Retrieval uses lexical search with `rg`; vector and semantic search are not part of the current product.

### 📊 Real-Time Dashboard

The web dashboard provides chat, live session activity, worker checklists, files, quota information, and project controls. Chat history is fetched fresh when switching sessions; live updates continue from that snapshot rather than a browser-side history cache.

### 🧰 Merge and Repository Safeguards

Mapped tests, applicable mutation checks, review-coverage checks, diff limits, and repository-state checks protect eligible merges. Squash merges can automatically union append-only `.gitignore` additions; ordinary conflicting edits still require conflict resolution.

## Real Projects Built with Orchestra

Examples of work completed with Orchestra, described without client or private-project identifiers:

| Work area | Examples |
|---|---|
| Data systems | Import pipelines, deduplication, and search tools |
| Business software | Registration, accounting, and operational web tools |
| Automation | Telegram bots and self-hosted service management |
| Creative and technical work | Software translations, test protocols, research, and technical documentation |
| Orchestra | The platform is developed with its own agent-team workflow |

## Architecture

```
Dashboard ◄──────► FastAPI service ◄──────► Session manager
                         │                         │
                    SQLite state           Project orchestrators
                                                   │
                                      ┌────────────┴───────────┐
                                      ▼                        ▼
                                    Workers                 Workers
                                      │                        │
                                Git worktree              Git worktree
                                      └────────────┬───────────┘
                                                   ▼
                                  Review and merge operations

Optional Telegram bridge ◄──────► Orchestra service
```

SQLite stores sessions, logs, task state, deliveries, background jobs, and usage snapshots. Git worktrees isolate worker changes; merge operations coordinate publication back to the target branch. The Telegram bridge and individual agent runtimes are optional integrations.

## Offline deployment on Linux

Build a Linux x86-64 / CPython 3.12 bundle on a connected build machine:

```bash
scripts/build_offline_bundle.sh
```

The archive contains the application and hash-pinned runtime wheels. On the target Linux machine, install Python 3.12 with `venv`, Git, and `openssl`, extract the archive, then run:

```bash
sudo ./deploy/install-offline.sh
```

The installer creates a service account, virtual environment, and systemd service; it generates dashboard credentials if no `.env` exists and preserves existing `.env` and `data/`. Use `--dir`, `--user`, `--port`, or `--no-service` to customize installation. The bundle builder and [offline installer](deploy/install-offline.sh) are the source of truth for current behavior.

## Telegram Bridge Setup

Set the bot token and target group in `.env`; voice transcription is optional and needs a transcription provider:

```dotenv
TG_BRIDGE_TOKEN=your_bot_token
TG_BRIDGE_GROUP=your_group_id
DEEPGRAM_API_KEY=your_api_key
```

Do not commit real credentials. Leave `DEEPGRAM_API_KEY` unset if voice transcription is not configured.

## Stack

- Python 3.12+, FastAPI, Jinja2, and server-sent events
- SQLite and Git worktrees
- Claude Code, Codex, and Grok CLI runtimes, plus the in-process Harness for configured providers
- Browser dashboard with JavaScript, Tailwind CSS, and bundled client-side libraries
- aiogram for the optional Telegram bridge
- Configurable voice transcription; local speech synthesis is available to the `video-artifact` workflow

## Currently in Progress

- A more consistent visual system across the dashboard.
- Time estimates for checklist steps and an estimate-versus-actual view.
- Further improvements to speech in generated `video-artifact` explainers.

These are active work areas, not delivery commitments; no dates are promised.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, testing, and contribution guidance.

## License

Orchestra is licensed under [AGPL-3.0](LICENSE). See [NOTICE](NOTICE) for project-specific licensing information.
