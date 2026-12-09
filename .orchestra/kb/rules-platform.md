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
