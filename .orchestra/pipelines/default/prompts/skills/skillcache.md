---
name: skillcache
description: "Самообучающийся SkillCache v1: сначала активная read-only капсула (capsule_run / orch-capsule-run exec) для Tier A/B рутин >=5 шагов, describe/list для схем, самосоздание по invocation_id, 2-гейтовая проверка (replay + secret_mask + контрпример) и саморемонт stale/deopt (vN -> v(N+1)). Когда использовать: при запросе на описанную здесь процедуру."
---

# SkillCache v1 — самообучающийся протокол капсул

## Готовые команды из любого шелла (`$PATH`)

```sh
orch-capsule-run list
orch-capsule-run describe vps-health-preflight
orch-capsule-run exec vps-health-preflight
orch-capsule-run exec vps-health-preflight --in '{"query":{"units":["orchestra.service","kesha-bot-vps.service"],"include_sessions":true}}'
```
- `list` и `describe` автоматически подхватывают `${ORCHESTRA_ROOT:-$HOME/orchestra}/data/skillcache.json` и `data/orchestra.db`.
- `describe <skill>` выводит полную схему `bindings` и готовые копипаст-примеры для CLI (`exec`) и MCP (`run`/`continue`).
- `exec <skill> [--in JSON]` запускает любую активную read-only `vps`-капсулу; крипто-чек `run`/`continue` для MCP остаётся без изменений.

## 4 железных закона

1. **Сначала капсула (Tier A/B >= 5 шагов):** перед выполнением повторяющегося скилла из `>= 5` детерминированных чтений/API/MCP/CLI вызовов проверь `capsule_run` (у Кеши) или `orch-capsule-run list` / `orch-capsule-run exec <skill>` (в шелле).
2. **Само-создание:** если прошёл новый повторяющийся read-only маршрут из `>= 5` детерминированных шагов вручную (`invocation_id`), оформи его в капсулу (`app/skillcache/pilots.py` + read-only `sources.py` + `fixtures.py`). Запрещено принимать команды, URL, пути и токены от модели.
3. **Обязательный 2-гейтовый тест перед `active`:**
   - **Гейт A (Replay + Redaction):** seccomp-песочница (`app/skillcache/replay.py`) + `secret_mask` без утечек ключей/токенов.
   - **Гейт B (Контрпример с мутацией):** подмена даты/ящика/ID/батча/окна — замороженный ответ обязан упасть (`verification_failed`), динамический прогон обязан пересчитать итог и контрольную сумму SHA-256.
4. **Само-ремонт (`stale` / `deopt`) и граница Tier C:** при `status=stale` (изменился `SHA-256` файла скилла или схем тулов) либо `deopt` на шаге `k` — почини только шаг `k`, перепрогони контрпример (`orch-capsule-run qualify --scope vps --skill <name>`) и подними версию `vN -> v(N+1)`. На `unavailable`/`revoked`/`stale`/`deopt` — откатывайся к обычному скиллу.
   - **Граница Tier C:** чисто творческие, диалоговые и редакционные скиллы (`explainer-craft`, `grill-me`, `game-ui-design`, `codex-debate`, `teach-me`) в капсулы НЕ запекать!

## Пул 10 квалифицированных капсул (`status=active`)

- `kesha-mail` (`inbox_digest`) — Mail.ru IMAP + Gmail read-only сбор и проверка непрочитанных
- `direct-reports` (`reconcile_report`) — Яндекс Директ: сверка дневных строк и общих итогов
- `xiaomi-sleep` (`sleep_window`) — Xiaomi `sleep-log` и RHR медиана за окно дат
- `browser-control` (`inspect_page`) — origin-pinned headless DOM-снимок без редиректов
- `morning-digest` (`morning_collect`) — почта, сон, wellness-курсы и напоминания одним вызовом
- `wellness-dashboard` (`wellness_summary`) — курсы БАД, остатки и тренды сна/пульса
- `edo-1c-status` (`edo_readonly_status`) — строго read-only статус базы ЭДО/1С, лицензии, входящих XML и дедлайнов
- `youtube-reader` (`youtube_metadata`) — oEmbed-метаданные и кешированный транскрипт/таймкоды
- `vps-health-preflight` (`vps_preflight`) — сервисы systemd, RSS/RAM, диск, сессии и риск обрыва ходов
- `avito-stats` (`avito_inventory`) — read-only опись лотов Авито, статусы и предупреждения без фото

## Gotchas

- `run`/`continue`/MCP require cryptographic session proof. The shell `exec` path takes validated schema inputs.
- Freeze the old output in the mutation test and require `verification_failed` before confirming live recomputation. Manifest and capsule dependencies must match their digests.
