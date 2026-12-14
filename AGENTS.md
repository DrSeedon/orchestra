# Orchestra — repository guide

This repository is public (owner decision, 2026-12-14). Third-party client, studio,
employer and private relay names are forbidden in code, tests, prompts, KB,
filenames and commit messages. Keep operator-specific names, profiles and scopes
only in untracked `data/*.json` and `.env`. Block publication of those names via
`data/secrets/forbidden-strings.txt`.

> **VPS-only checkout mode (09.11.2026, решение Максима):**
> Все проекты вне выделенной студии вынесены с хаба на `orchestra-vps` (`<vps-host>`). Полный репозиторий Orchestra, код `app/`, `.venv` и задачи лежат на VPS в `$HOME/orchestra` (и в GitHub `https://github.com/DrSeedon/orchestra.git`). На хабе в `<hub-stub-dir>/orchestra` оставлена только лёгкая папка-заглушка (`AGENTS.md`, `CLAUDE.md`, `skills/`), чтобы треды T3 Code продолжали работать. Все правки кода, git-операции и тесты выполнять напрямую на `orchestra-vps` через `ssh orchestra-vps` в `$HOME/orchestra` — обратно на хаб репозиторий не клонировать.

> **Режим «как мыши» (04.11.2026, правило Максима):**
> Избегать перегрузок сервера, многопоточных скачиваний (Яндекс.Диск/облака/архивы > 50 МБ запрещены без отдельного «да»), роёв тяжёлых воркеров и сжигания лимитов API. Работать тихо и дозированно (уточнение 05.11: лёгких агентов не ограничивать — этап Workflow из N частей идёт N агентами сразу; тяжёлое — по RAM и потокам нашего cgroup, а не по общему `loadavg`; headless Chrome — не больше 2 на всё наше; за собой убирать все процессы). Полный регламент — в глобальных правилах (`$ORCHESTRA_OVERLAY_DIR/global/rules.d/`).

Orchestra coordinates persistent AI agents through FastAPI, SSE, SQLite, provider CLIs
and stdio MCP. Work on Orchestra itself follows this file. Agent behavior in projects
belongs to `.orchestra/pipelines/default/prompts/`; keep each rule with its owning module.
`CLAUDE.md` must remain a symlink to this versioned `AGENTS.md`. Keep root instructions
below 16 KiB; put task evidence and history in their directories, not here.

## Find the relevant code

- `app/session.py`: agent turns, injected messages, context compaction and recovery.
- `app/manager.py`: session registry, worker creation, lifecycle, role prompt assembly.
- `app/merge_operations.py`: durable merge operations, exact-HEAD acceptance, idempotency
  and recovery. `app/routes/merge_operations.py` exposes the HTTP surface.
- `app/merge_test_gate.py`: bounded merge-time test selection; it is not the full suite.
- `app/pipeline.py`: pipeline validation, role resolution, prompt layers and effort.
- `app/models.py`: model registry, aliases and provider/worker admission;
  `app/quota_gate.py` owns quota admission. Catalog presence alone is not permission.
- `app/provider_safety.py`: subscription OAuth residential-proxy egress gate, env
  sanitization, worker shell proxy exclusion and permanent ban circuit-breaker
  (`docs/provider-safety-checklist.md`).
- `app/prompting.py`: safe template substitution, instruction and memory delivery.
- `app/kb_index.py`: the knowledge index injected into agent prompts.
- `app/`: API, provider backends and dashboard code; `tests/`: behavior and integration
  contracts; `scripts/`: checks and tooling; `deploy/`: deployment configuration.
- `.orchestra/pipelines/default/`: manifest, roles, reusable modules and skills.
- `.orchestra/kb/`: accepted knowledge; `.orchestra/tasks/<id>/`: task evidence;
  `.orchestra/workers/`: worker memory. Historical conclusions are not current policy.

Read the current implementation and relevant tests first. Use `rg`/`rg --files` and
targeted reads. Consult symbol history for a regression or unclear prior decision.
Search knowledge on demand using the knowledge module; a new topic needs both a file
and a descriptive entry in `.orchestra/kb/README.md` to reach agents.

## Scope and worktrees

- Preserve existing changes. Work in an assigned branch/worktree and edit repository
  files only there. Do not switch a managed worker's branch or edit the main checkout.
- Deliver the authorized outcome. Research ends at findings; a recommendation does not
  authorize implementation. Do not change neighboring systems or add speculative rules.
- Inspect `git remote -v`: `origin` is our public remote. Leave other remotes alone;
  no force-push, discarded commits or shared-worktree stash operations.
- Successful tests do not authorize merge, push, deployment or service startup. Workers
  report their result; merge authority and lifecycle gates belong to the orchestrator.
- Owner decision, 2026-11-25: resolve confirmed P0, P1 and P2 defects autonomously, from
  diagnosis through verification and the authorized rollout. This is standing approval for repairs.
- Existing authorization covers bug fixes and red CI repair; it does not cover data
  deletion, new spending, disruptive restarts or consequential architectural choices.
  After an authorized push, check CI with `~/.local/bin/gh-clean run list`.
- Before closing a worker, preserve accepted work or findings/rejection with the source
  branch (`worker_wip`); a preserve tag alone is insufficient.
- Owner decision, 2026-12-11 (`17:41`): `orchestra-cto` and sub-orchestrator tech leads
  (in their worktree) may apply small 1–2-file prompt/config/doc/minor fixes directly with
  verification; keep `$0` Hub workers for multi-file code, parallel work and heavy runs
  (`$ORCHESTRA_OVERLAY_DIR/global/rules.d/`).
- Root Orchestra CEO cadence (`Orchestra-orchestrator` only): keep owner turns to at most
  two quick read-only checks; delegate SSH, test suites, merges and incident investigation
  to technical lead `orchestra-cto` or an available worker instead of blocking the dialog.

## Runtime and safety

- **Независимость Кеши и Orchestra (20.11.2026):**
  Кеша (`/opt/service/companion-bot`, `kesha-bot-vps.service`) и Orchestra (`$HOME/orchestra`) — два независимых процесса с нулевым общим кодовым импортом (Кеша — Out-of-Band контур восстановления с `sudo`; права `sudo` не урезать, `kesha-bot-vps.service` не трогать, чат Кати на другого Linux-юзера не выносить). Связь только по внешнему HTTP/CLI контракту (`/orch`, `Bearer INTERNAL_TOKEN`, тег `last-known-good`, `:18081/inbox`).
- **Автономные улучшения и авто-деплой на `orchestra-vps` (04.11, 03.12, 10.12.2026):**
  Баги, телеметрию, стабильность и внутренние улучшения Orchestra чинить и выкатывать автономно (`hubsol` / `hubneon` / `hubastra` → тесты → `orchestra-vps:$HOME/orchestra/` → `sudo systemctl restart orchestra.service` с проверкой `is-active` и `cut_names`). Спрашивать Максима перед новыми расходами, удалением данных, переписыванием чужой git-истории, действиями с `telegram-bot-api.service` / `kesha-bot-vps.service` и деструктивными операциями. **Owner-quiet gate (10.12.2026):** не перезапускать при активном владельце (`<10` мин) — откладывать до `≥10` мин тишины (`deferred_owner_active`), кроме команды «перезапусти сейчас» или живого P0 (`force_while_owner_active=True`). `telegram-bot-api.service` не перезапускать.
- **Маршрутизация моделей и кроны (25.11, 01.12, 07.12, 08.12, 12.12, 14.12.2026):**
  Сторожа, `*-cron`/`*-watch*`, сводки и алерты (вне `SkillCache`) — только на локальную `gpt-6-luna` (`luna`), без сложных/инженерных задач на `luna` и без `sol`/`astra` на кронах. Локальный `sol` отключён для воркеров (`MANUAL_ONLY_MODEL_IDS`); кодинг/аудиты — на Хаб (`hubsol`, `hubneon`, `hubhydrogen`, `hubastra` → `hub-gpt-6.3-astra`; откат `hubastra62`/`astra62`, `persistent` только opt-in; `hubopus` — для выделенной студии или по приказу владельца; `hubluna` и `hub-*terra*` запрещены), локальные задачи с контуром VPS — на `agy-sonnet` (`3p < 70%`) или на Хаб без секретов (`astra` → `gpt-6.3-astra`, у `astra` и `hubastra` нативный `localAudio` на Codex CLI `0.177.3`). `Argon` и `Carbon` выведены из маршрутизации (актуальные Gemini: Хаб `hubneon`/`hubhydrogen`, локально `antigravity/gemini-4-neon-medium`).
  Для `effort="persistent"` разрешён только `worker` на `hubastra` с `acceptance_command`, один неархивированный на весь инстанс. Нужна свежая недельная загрузка активного слота Hub Codex Pro `<70%`. Дедлайн `persistent_deadline_seconds` от 600 до 21600 с, по умолчанию 7200 с. При остановке сохраняются коммиты и рабочая копия.
- **Прагматичный `SkillCache` (20.11.2026):**
  Применять капсулы (`orch-capsule-run` / `capsule_run`) для повторяющихся цепочек `>= 5` сетевых/MCP/API-шагов или критичных инвариантов с проверкой контрпримерами (`qualify`); не оборачивать 1-шаговые проверки и творческие/диалоговые задачи.
- **Решения владельца в приватном оверлее (`$ORCHESTRA_OVERLAY_DIR/global/rules.d/`):**
  - Картинки и дизайн — сначала Relay Hub (`hubsol` + `gpt-image-2`, 22.10.2026); платные генераторы только fallback.
  - Обновления Claude Code CLI на паузе до решения владельца; обновления Codex CLI продолжаются (31.10.2026).
- Do not coordinate infrastructure through other projects' orchestrators. Verify service
  state read-only; files on disk are not proof that a live Python process loaded them.
- On the VPS, resource priority is kesha-bot-vps, Orchestra, then agents. Do not change
  infrastructure limits or move jobs to another cgroup to bypass them.
- Before heavy work, check available memory and the process cgroup limits. Keep tests
  sequential unless parallelism is justified. On the owner's laptop use nice=15 and
  MemoryMax=2G; use `/mnt/data` for large temporary files. Stop only precisely owned PIDs.
- Owner decision, 2026-11-04: all project tasks, internal company data, documents,
  commercial offers, tenders and KB indexes, including Seedon, may be sent to
  `hubneon`, `hubhydrogen`, `hubsol`, `hubastra`, `hubgrok`, `hubopus` (designated studio projects or explicit owner order)
  and `hubsonnet` (designated studio projects). Their presence must not block Hub dispatch. Credential
  exclusion still applies. Disabled providers remain disabled; provider failure does not
  authorize a paid fallback.
- New paid API routes require permission. Harness admits exact free routes and only
  paid routes in PAID_HARNESS_ROUTES in `app/models.py`. Claude API credits are opt-in
  for specific tasks, never the ordinary-worker fallback.

## Data and implementation conventions

- Keep one canonical owner for policy and state. API/configuration/current code outrank
  historical measurements; an index or projection cannot replace its source.
- Prefer small, explicit changes following surrounding style. Enforce safety at the
  operation it protects; unavailable optional metadata must not block a safe native path.
- Fresh network snapshot + SSE remain authoritative; bounded warm parked panels and
  `fullById` in RAM may preview a session during background ETag/diff/SSE reconciliation,
  bounded read-only `localStorage` snapshots are for offline/failure/stall only, and
  IndexedDB history mirrors remain forbidden (owner decision, 2026-12-12 13:16).
- `data/` is ignored runtime state. `db.add_log`, `live_broker.publish` and delivery
  copies preserve content verbatim for the owner. Do not mask this display path.
- `app/secret_mask.py` and `scripts/secret_scan.py` own masking and scanning at publication
  boundaries. Scan raw exports before putting them in tracked artifacts or sending them
  outside. Do not publish credentials, `.env` contents or secrets from logs. A secret in
  private storage is not itself a leak; report a confirmed public leak immediately without
  unilateral rotation.
- Use isolated test state, never the production database, Telegram tokens,
  NOTIFY_SOCKET of a live service or real provider CLIs without an explicit probe goal.
  Copy live SQLite using backup(), not a filesystem copy.

## Validation and completion

Use the repository virtual environment, not system Python or an unrelated `pytest`:

```sh
uv sync --frozen --group dev
.venv/bin/pytest tests/test_default_pipeline.py tests/test_prompting.py tests/test_local_delegation_prompts.py
uv run --frozen python -m pytest <test-paths> -q
uv run --frozen python scripts/run_tests.py
uv run --frozen python scripts/check_instruction_contract.py
```

Run focused checks for the changed contract; the full runner is for full-suite validation.
Tests should cover behavior, authorization, failure/retry, concurrency and recovery where
relevant. Do not weaken frozen acceptance tests. For prompts, preserve module delivery,
role isolation and template contracts rather than pinning editorial wording.

Before handoff, inspect the diff, required checks, secret boundaries and unrelated changes.
Report the outcome, actual checks including failures/skips, evidence paths and remaining
risk. Name the absolute imported `app` path so the checked checkout is unambiguous.
Use `report_bug` for platform defects when available; keep task evidence under the task
directory. Distinguish measured behavior from proposals and on-disk changes from activation.
