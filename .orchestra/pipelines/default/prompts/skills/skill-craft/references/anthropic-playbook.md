# Anthropic Skills Playbook — Справочник паттернов и шаблонов

Источник: Thariq Shihipar (Claude Code team, Anthropic), *«Lessons from building Claude Code: How we use skills»* (Jun 2026).

## 1. Подробная матрица 9 категорий

| # | Категория | Что внутри | Примеры из нашей экосистемы |
|---|---|---|---|
| 1 | **Library & API reference** | Края SDK/CLI, частые ошибки, сниппеты в `references/` | `skillcache`, `mcp-builder`, `video-artifact` |
| 2 | **Product verification ★** | Playwright/HTTP/ассерты состояния, скриншоты/видео проверки | `product-verify`, `game-ui-art-gate`, `webapp-testing` |
| 3 | **Data fetching & analysis** | Источники, канонические поля, хелперы с граблями в docstring | `direct-reports`, `tg-metrics-charts`, `research-sources` |
| 4 | **Business process & automation** | Повторяемый SOP + лог прошлых запусков (`*.log`/`state.json`) | `content-factory`, `tender-apply`, `dream-queue` |
| 5 | **Code scaffolding & templates** | Шаблоны в `assets/` + правила нейминга/конвенций | `html-artifacts`, `video-artifact`, `game-ui-design` |
| 6 | **Code quality & review** | Детерминированные чеки, adversarial review, стиль | `skill-craft`, `self-analysis`, `game-full-roast` |
| 7 | **CI/CD & deployment** | Сборка → smoke → деплой → откат | `vps-deploy`, `google-play-publish`, `deploy-client` |
| 8 | **Runbooks** | Симптом → инструменты диагностики → структурированный отчёт | `ops-runbook` |
| 9 | **Infrastructure operations** | Рутина инфры с обязательными подтверждениями и гардами | `vps-deploy`, `orchestra-agents`, `careful`, `freeze` |

## 2. Шаблон нового `SKILL.md`

```markdown
---
name: my-narrow-skill
description: "Делает конкретную задачу X через инструмент Y. Использовать когда пользователь просит «триггер 1», «триггер 2» или при симптоме Z."
---

# Название скилла

Краткая цель (1–2 предложения) и жёсткие инварианты.

## Когда и как использовать
- Шаг / правило 1 (цель и ограничения, без микроменеджмента).
- Подробные таблицы / шаблоны: [references/details.md](references/details.md) (читать только при условии ...).
- Автопроверка: `python3 scripts/check.py ...`

## Gotchas
- **Грабли 1:** конкретный баг/подводный камень и точный обход.
- **Грабли 2:** ...
```

## 3. Паттерн настройки (`config.json`) и памяти скилла

- Если скиллу нужны проектные параметры (канал, ID таблицы, директория), храни их в `config.json` рядом со `SKILL.md` (вне публичного git!). Если файла нет или поле пустое — агент спрашивает пользователя и сохраняет ответ.
- Для повторяемых бизнес-процессов (стендап, сводки, отчёты) веди append-only лог прошлых запусков (`history.jsonl` или в `${CLAUDE_PLUGIN_DATA}`), чтобы агент видел дельту относительно вчерашнего запуска.

## 4. Паттерн on-demand хуков и телеметрии (`PreToolUse`)

- **Телеметрия вызовов:** лёгкий `PreToolUse` скрипт перехватывает `Skill` и `Read` на `*/skills/*/SKILL.md` и пишет `{"ts": "...", "skill": "...", "tool": "...", "cwd": "..."}` в `~/.claude/skill-usage.jsonl`. Раз в 2 недели запускается сводка:
  - частые скиллы → инвестировать в скрипты и `Gotchas`;
  - редкие при ожидаемой частоте → переписать `description` с точными триггерами;
  - `0` вызовов за месяц → перенести в `skills-archive-YYYYMMDD/`.
- **On-demand хуки:**
  - `/careful` — включает в текущей сессии блокировку `rm -rf`, `DROP TABLE`, `git push --force`, `systemctl restart telegram-bot-api`.
  - `/freeze <dir>` — ограничивает правки файлов одной целевой директорией на время дебага.
