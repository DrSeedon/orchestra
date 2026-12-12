# Платформенные инварианты Orchestra ↔ Кеша (Волна 15, 20.11.2026)

## Железный закон независимости Кеши и Orchestra
Кеша (`/opt/kesha-bot`) и Orchestra (`/home/kesha/orchestra`) — два на 100% независимых процесса и репозитория с нулевым общим кодовым импортом (Кеша — последний оплот Out-of-Band восстановления сервера с полным `sudo`; права `sudo` у Кеши не урезать и чат Кати на отдельного Linux-юзера не выносить). Запрещено импортировать модули рабочего дерева Orchestra внутрь Кеши или сливать их рантаймы; общение Кеши с воркерами Orchestra идёт строго через внешний локальный HTTP/CLI контракт с graceful fallback.

## Межсервисный контракт
- **Orchestra API (`127.0.0.1:8888`):** все запросы от Кеши (`send_to_orchestrator`, `orch_list_sessions`, `orch_spawn_worker`, `orch_task_status`, `orch_read_logs`, `/orch status`) авторизуются `Authorization: Bearer <INTERNAL_TOKEN>`.
- **Kesha Inbox (`127.0.0.1:18081/inbox`):** принимает пуши от Orchestra строго с `Authorization: Bearer <INTERNAL_TOKEN>` (`hmac.compare_digest`). Сессии/воркеры, запущенные с `kesha_handoff` или `kesha_worker` (`kv` `kesha_notify:<session_id>`), при завершении хода отправляют компактное уведомление в `/inbox` fail-soft.
- **ACP Mux (`.acp-mux.sock`):** Кеша подключается только как клиент к существующему UNIX-сокету, никогда не запускает `python -m app.acp_mux` из рабочего дерева Orchestra; при недоступности сокета или лимите — `1 с` авто-failover в `GPT-6.2-Sol`.
- **Точка возврата:** при успешном старте lifespan Orchestra сдвигает git-тег `last-known-good` на `HEAD` для отката из карманного пульта `/orch rollback`.

## Автономная чистка локального незапушенного хвоста при срабатывании `scripts/secret_scan.py` (решение владельца, 09.12.2026)
- При срабатывании `scripts/secret_scan.py --pre-push` на реальном секрете или записи из стоп-листа `data/secrets/forbidden-strings.txt` в **локальных незапущенных коммитах** `ORCHESTRA_TASK_REPOSITORY` (`task_repo`) или внутренних локальных бэкап-репозиториев разрешено и предписано **автономно как security-фикс (без ожидания отдельного апрува)**:
  1. Сделать локальный бэкап (`git bundle create` в `.orchestra/private/`).
  2. Обезличить затронутую задачу/файл (включая живую БД, если это `task_repo`, значения секретов нигде не печатать).
  3. Аккуратно переписать **только локальный незапущенный хвост** (`<remote_sha>..HEAD`), не трогая уже опубликованную на remote или чужую историю.
  4. Подтвердить `scripts/secret_scan.py --pre-push` (`rc=0`) и выполнить штатный `scripts/orchestra_backup.py --push-task-store`.
- Чужую историю и уже запушенные коммиты без прямого приказа владельца переписывать по-прежнему запрещено; обходить `scripts/secret_scan.py` запрещено.

## Мгновенный рестарт Orchestra по умолчанию (решение владельца, 09.12.2026)
- **Superseded:** правило от `05.12.2026` про дефолтный `wait_for_idle` / `SOFT_DRAIN` (ожидание простоя всех агентов 90–180 с и парковка новых ходов до рестарта) **отменено 09.12.2026**.
- Цитата владельца (`09.12.2026 22:14`): *«Всё зависает, все воркеры зависают до рестарта. Рестарт должен быть мгновенный. Похер, что кого-то там сбило — сразу рестартим и не ебёмся. И все воркеры потом рестартятся и их будится, как сейчас ивенты и всё.»*
- **Действующее поведение:**
  - `restart_orchestra(reason=...)` и `POST /api/system/restart-orchestra` / `POST /api/restart` по умолчанию выполняют **мгновенный рестарт** (`mode="force"`, 0 ожидания других занятых воркеров, быстрый dispatch через polkit `systemctl restart --no-block orchestra.service`).
  - Прерванных воркеров после старта штатно будит `auto_resume_all()` / `cut_names` (а Codex/Grok/`bg_jobs` в `orchestra-runner.service` переживают рестарт веб-процесса).
  - `mode="graceful"` и `mode="drain_then_force"` сохранены **только как явный opt-in** параметр (никогда не по умолчанию).
  - `agy-hub-mux` не включать (`ORCHESTRA_HUB_ACP_MUX=0`) до отдельного решения владельца; `polkit` (`PR-1D`), `orchestra-runner.service` и 0-restart hot-reload статики (`PR-1A`) остаются активны.

## Автономная защита при `DISK WATCH CRIT` и системных течах (решение владельца, 10.12.2026)
- Цитата владельца (`10.12.2026 15:02–15:03`): *«все да это крит автоматически мог бы улучшать все в рулы запиши»*.
- **Разрешено и предписано автономно (без ожидания отдельного «да», с отчётом постфактум):**
  - при `DISK WATCH CRIT` на корневом разделе VPS, системных течах логов (`/var/log/syslog`, настройка `rsyslog`/`logrotate`, оборванные `*.tmp` бэкапов) и подтверждённых старых времянках в `/tmp` (тестовые каталоги, старые распаковки/кэши после проверки отсутствия открытых дескрипторов и процессов) — устранять причину и безопасно очищать сразу, с отчётом `df -h /` до/после.
- **Красные линии (по-прежнему только по прямому «да» владельца):**
  - личные данные владельца, архивы (`hub-rescue*`, валидные бэкапы), активные рабочие артефакты проектов (`/tmp/university-*` и т.п.) и любые облачные выгрузки не удалять и не отправлять без прямого согласия.

## Запрет выгрузки в `steve:` (решение владельца, 10.12.2026)
- Remote `steve:` — это купленная общая групповая учётка, а не приватное хранилище.
- **Строго запрещено** загружать в `steve:` любые архивы, бэкапы, БД, дампы, личные или рабочие файлы. Напротив, оставшиеся там файлы владельца нужно забрать обратно на доверенное хранилище.

## Запрет рестарта при активном владельце — 10-минутный quiet gate (решение владельца, 10.12.2026 19:46)
- Цитата владельца (`10.12.2026 19:46`): *«сука не ребутай когда я активно работаю и пишу сделай это правило или механизм»*.
- **Механизм и действующее правило (`app/owner_activity.py`, `app/routes/system.py`):**
  - Любая реальная активность владельца (набор текста/навигация/отправка/голос в дашборде, сообщения в Telegram) обновляет `last_owner_activity_ts` (фоновые поллы `/api/orchestrators`, `/api/stats`, `/api/sessions`, `/api/restart/pending` активность не трогают).
  - Пока с последней активности прошло меньше `ORCHESTRA_RESTART_OWNER_QUIET_S` (по умолчанию `600` с = **10 минут**), `restart_orchestra` **не перезапускает** сервис сразу: возвращает `status="deferred_owner_active"` и ставит единственный фоновый сторож `deferred_until_owner_quiet`, который перепроверяет тишину и выполняет быстрый `mode="force"` рестарт только после непрерывных `≥10` мин тишины (без пугающего баннера отсчёта на фронте).
  - Несрочные Python-коммиты копить и дожидаться тихого окна `≥10` мин. Параметры `mode="force"` / `force=True` управляют только дренажом воркеров и **не обходят** quiet gate; флаг `force_while_owner_active=True` разрешён **строго** по явной команде владельца «перезапусти сейчас» или при живом P0-аварийном восстановлении.

## Генерация изображений и дизайна через MultiCode Hub (`hubsol`, `gpt-image-2`) (решение владельца, 22.10.2026)
- Перенесено из глобального `.orchestra/temp-rules.yaml` (`rule-9c4419609f`, `created_at: 2026-10-22T16:51:58.310067+00:00`, `targets: [all]`, `project: '*'`) в рамках Unhobbling PR #4 (`V-1435` / `V-1440`), чтобы убрать постоянный налог `-897 Б` на каждом воркере и оркестраторе во всех проектах без потери правила.
- **Дословная формулировка правила (`rule-9c4419609f`):**
  > Image generation goes to the MultiCode hub first: spawn a `hubsol` worker and have it draw with Codex's built-in image generator (gpt-image-2). This applies to any picture or design work: icons, illustrations, mockups, UI/visual designs, video frames. It costs our money nothing and ranked above Nano Banana 2.1 on Arena text-to-image (1383 vs 1328, October 2026). For a set of related images, ask for one sheet per set in one request, then cut it up if needed. Paid generators (OpenRouter via the websearch MCP `generate_image`, any API key of ours) are only a fallback: use them when the hub is unavailable, for a live chat reply that cannot wait about 40 seconds, or when the task data must not leave our machines. Do not use the hub's paid hub media service credits until the owner clarifies whose they are.
- **Основание (`reason`):**
  > Owner decision 2026-10-22 23:51 KRS: katya-work showed that a hub Sol worker drew a 9-image sheet in 40 s with Codex's built-in gpt-image-2 without our money; the owner ordered using it as much as possible instead of our paid generator, for any images and designs, as a permanent rule for everyone.

## Пауза обновлений Claude Code CLI (решение владельца, 31.10.2026)
- Перенесено из глобального `.orchestra/temp-rules.yaml` (`rule-bcbb1c8260`, `created_at: 2026-10-31T04:11:50.651392+00:00`, `targets: [orchestrators]`, `project: '*'`) в рамках Unhobbling PR #4 (`V-1435` / `V-1440`), чтобы убрать постоянный налог `-529 Б` на каждом оркестраторе во всех проектах без потери правила.
- **Дословная формулировка правила (`rule-bcbb1c8260`):**
  > Owner decision, 2026-10-31: Claude Code updates are paused until the owner explicitly resumes them. Do not install newer Claude Code versions or run update canaries for Claude on the VPS or laptop. Keep the currently installed Claude version. Continue the existing authorized Codex CLI update workflow: read release notes, isolated canary, then install and verify only if successful. This pause does not change model routing, subscriptions, credentials or service restart policy.
- **Основание (`reason`):**
  > The owner explicitly paused Claude updates after the subscription-refused update canary and reaffirmed continuing Codex updates. No expiry is assumed; the pause remains until his next explicit decision.

## Прямые 1–2-файловые правки в `orchestra-cto` и sub-orchestrator техлидах (решение владельца, 11.12.2026 `17:41`)
- Цитата владельца (`11.12.2026 17:41`, голосовое по итогам аудита `V-1435`, шаг `#5`): *«пакет 1–4 да, давай чини; пятое оркестра CTO да, конечно разрешаем; с первого по пятое — всё да»*.
- **Действующее правило:**
  - Технический лид (`orchestra-cto` и sub-orchestrator техлиды в собственном выделенном worktree) имеет право выполнять мелкие 1–2-файловые правки (промпты, конфиги, документация, небольшие точечные фиксы) напрямую с обязательной локальной проверкой/тестами и чистым git-статусом, без запуска одноразового cold-start воркера (`~41–60 КБ` контекста и `4–5` MCP-вызовов).
  - Многофайловые изменения кода, параллельные задачи, шумные прогоны (Playwright, полные сьюты pytest, сборки) и тяжёлые исследования по-прежнему делегируются `$0` Hub-воркерам (`hubsol`, `hubneon`, `hubhydrogen`, `hubastra`).

## Не трогать `openrouter-lab/AGENTS.md` (решение владельца, 11.12.2026 `21:23 КРС`)
- Цитата владельца (`11.12.2026 21:23 КРС`): *«опен роутер лаб я верну как было промпт запомни его не трогать»*.
- **Действующее правило:** файл `openrouter-lab/AGENTS.md` (даже если он `> 16 KiB`) **не сжимать, не переписывать и не трогать** в рамках кросс-проектных аудитов, Unhobbling-чисток или автоматических правок правил — только по отдельному прямому поручению владельца.

## Публичная гигиена репозитория `DrSeedon/orchestra` и `.orchestra/tasks/` в `.gitignore` (решение владельца, 11.12.2026 `23:12 КРС`)
- Цитата владельца (`11.12.2026 23:12–23:13 КРС`, голосовые): *«Может быть нам `.orchestra/tasks` вынести из гита, в `.gitignore` автоматически как-то сделать? Всю эту хуйню давай вычищать из истории... Нет, я хочу, чтобы публичным оставался, но давай перепишем историю к хуям и всё.»*
- **Действующее правило:**
  - Репозиторий `DrSeedon/orchestra` остаётся **PUBLIC**; вся рабочая документация задач (`.orchestra/tasks/`) и локальный операционный scratchpad (`.orchestra/workers/Orchestra-orchestrator.md`) хранятся только локально на хосте и занесены в `.gitignore` (в публичный Git не коммитятся).
  - Персональные/корпоративные скиллы и локальные заметки окружения (ЭДО, доступ к ноутбуку, production-конфиги хаба) живут только локально вне публичного Git (в пользовательских каталогах скиллов и `.orchestra/private/`).
  - В отслеживаемых файлах кода, тестов, деплоя, скриптов и KB запрещено хардкодить личные email, боевые IP/ASN, имена хостов, боевые Telegram-группы/топики, реквизиты компаний и клиентские/NDA-данные — для тестов использовать синтетические фикстуры (`example.invalid`, RFC 5737 `198.51.100.0/24`, `203.0.113.0/24`), для хоста — переменные окружения и неотслеживаемые конфиги в `data/` или `/etc/`.
  - Перед каждым пушем обязательна проверка `scripts/secret_scan.py --pre-push` с актуальным локальным стоп-листом `data/secrets/forbidden-strings.txt`.

## `.orchestra/tasks/` в `.gitignore` по умолчанию для всех проектов (решение владельца, 11.12.2026)
- Цитата владельца (`11.12.2026`, голосовое): *«А `.orchestra/tasks/` в `.gitignore` может вообще для всех репозиториев — ну всех наших оркестраторов сделать, всех проектов? Типа мы же ни с кем не шаримся git-ами, вот. А кто хочет, тот сам снимет `.gitignore`, а по дефолту `.gitignore` везде будет, окей?»*
- **Действующее правило:**
  - `app/orchestra_layout.py` / `scripts/migrate_orchestra_layout.py --repair` по умолчанию добавляет `.orchestra/tasks/` в `.gitignore` любого нового или мигрируемого проекта (сразу после `!.orchestra/**`), чтобы артефакты задач оставались локальными на хосте и не попадали в Git; проект, которому нужно версионировать задачи, может осознанно убрать эту строку.
  - Проектные оркестраторы хранят `.orchestra/tasks/` вне Git (в `.gitignore` / `.orchestra/.gitignore`), не удаляя файлы задач с диска.

## Переключение канонических алиасов Astra на GPT-6.3 Astra (решение владельца, 12.12.2026 `08:27 КРС`)
- По итогам парного A/B-бенчмарка на Хабе (`#V-1457`: `26/30` (86.7%) strict / `30/30` (100%) combined против `19/30` (63.3%) / `23/30` (76.7%), `2.02×` быстрее `TTFT text` и `-47.9%` wall time на `high`, `0` ошибок протокола/инструментов на Hub Codex `0.174.0`) канонические алиасы и дефолты переведены на **GPT-6.3 Astra**:
  - `hubastra` → `hub-gpt-6.3-astra` (`HUB_ASTRA_MODEL = "hub-gpt-6.3-astra"`), `astra` → `gpt-6.3-astra`, `DEFAULT_CODEX_ACCOUNT_MODEL = "gpt-6.3-astra"`.
  - Явный откат/резерв сохранён: `hubastra62` → `hub-gpt-6.2-astra` (`HUB_ASTRA62_MODEL`), `astra62` → `gpt-6.2-astra` остаются в каталоге, `ALLOWED_HUB_WORKER_MODELS`, `NATIVE_CODEX_AGENT_MODELS` и `app/hub_relay.py` / `app/backend_hub.py`.
  - Дефолтный effort для всех ролей — **`high`**; режим `persistent` остаётся строго opt-in (только для явных evaluation-акторов, не для обычных воркеров); `xhigh` — точечно для тяжёлого дебага с таймаутами хода `≥ 360–480 с`.
  - **Нативное аудио:** локальный VPS `gpt-6.3-astra` (`astra`, `codex-cli 0.177.3`) поддерживает нативный ввод аудио (`localAudio`), тогда как Hub `hub-gpt-6.3-astra` (`codex-cli 0.174.0`) остаётся на транскрибации Deepgram до обновления Codex CLI на Хабе.

## Вывод роли `specialist` из дефолтного пайплайна (решение владельца, 12.12.2026 `11:40 КРС`)
- **Действующее правило:** дефолтный пайплайн (`.orchestra/pipelines/default/pipeline.yaml`) содержит ровно **4 роли**: `orchestrator`, `sub-orchestrator`, `worker`, `full-cycle`. Роль `specialist` выведена и слита в `worker`; спавн новых сессий с `role='specialist'` отклоняется через `can_spawn` / `validate_spawn`.
- **Обратная совместимость:** существующие и архивные сессии с `role='specialist'` в `data/orchestra.db` сохраняют чтение, рестарт, сборку промпта, effort и неспавнящий tool-scoping через совместимый fallback на `worker` (`RETIRED_ROLE_FALLBACKS` в `app/pipeline.py`, `NON_SPAWNING_WORKER_ROLES` в `app/tool_scoping.py`, безопасный fallback в `app/backend_hub.py`).

## Вывод `update_progress` и `update_checklist` (решение владельца, 12.12.2026; `#V-1478`, `#V-1483`, `#V-1485`)
- **verdict:** `hurt / retired` (полные эмпирические замеры — в [self-estimation](self-estimation.md)).
- **Причина:** `update_progress` после удаления прогресс-бара (`2026-08-24`, `#309`) потерял потребителей (`98.96%` вызовов в пустоту, `#2` MCP-тул, `MdAPE = 69.8%`); `update_checklist` + `estimates_minutes` давал `5–7×` инфляцию «человеко-минут» (`6.48×` на нативных шагах, `31.1%` брошенных шагов) и органически умер после снятия напоминаний.
- **Действующее правило:** оба инструмента убраны из промптов дефолтного пайплайна, Hub outbox-инструкций, MCP-каталога (`tools/list`, deferred, `orchestra_tool_describe`), `app/acp_tools.py` и `app/tool_scoping.py`. Для уже запущенных сессий сохраняется мягкий no-op без ошибок в `app/mcp_stdio.py` и `app/hub_outbox.py`; архивные маршруты/БД/рендер истории не трогаются.
- **cue:** перед любой попыткой вернуть LLM-проценты прогресса или оценки в минутах требовать активного UI-потребителя и эмпирическое доказательство калибровки; для наблюдения за ходом работы использовать поток tool-вызовов и wall-clock время.
