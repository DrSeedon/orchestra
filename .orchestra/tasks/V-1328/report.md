# V-1328 · Поповеры квот

Gemini, Claude/3P, Codex и Claude открывают панель шириной до 920 px. Вверху расположен график 5 ч, ниже в ряд идут два самостоятельных графика 7 д. После графиков идут время сброса, возраст наблюдения и решение гейта. История 5 ч берётся из снимков текущего окна и оставляет разрывы при пропусках. Отдельный блок спарклайнов из этих четырёх карточек убран. `window.openUsageOverview()` и существующие селекторы поповера сохранены.

Для Gemini и 3P пятичасовой стоп берётся из решения сервера. Для справочного окна Codex или Claude подписка исчерпывается на 100%, поэтому линия подписана «лимит провайдера». Если окно Codex 5 ч решающее, панель строит его фактическую линию гейта и применимый стоп. Недельные линии используют существующие функции политики, включая историю изменений и проекцию после текущего времени. Изменения серверной политики не потребовались.

Grok и OpenRouter остаются компактными. Gate размещает штатные графики в две колонки на десктопе, сохраняя контролы и возможность прокрутки карточки в узком или низком окне. При восстановлении карты квот открытая карточка дорисовывает графики на месте.

## Проверки

- `node --check` прошёл для `usage.js`, `quota-lines.js` и `i18n.js`.
- **68 passed, 0 skipped**. Из них 12 сценариев V-1328 и 9 проверок V-1326. Остальные проверили историю квот, Grok, Antigravity, прежний обзор и открытие Gate. Точный вывод в [verified.log](verified.log).
- Штатный uv 0.11.28 и зафиксированный Playwright 1.60.0 в `.venv`. Для браузерной части использован уже доступный Chromium 156.0.8078.4 через временный локальный `PLAYWRIGHT_BROWSERS_PATH`. Первый запуск со штатным браузером остановился до тестов из-за отсутствия `chromium_headless_shell-1223`. Lock-файл не менялся, браузер из сети не скачивался.
- Отдельный прогон `uv run --frozen --offline python -m pytest tests/test_t344_quota_lines_browser.py -q --maxfail=1` остановился на первом сценарии. Старый стенд кликает `#quota-lines-toggle` внутри скрытого `.ql-host` без открытия Gate. Playwright вернул `Page.click: Timeout 30000ms exceeded` и `element is not visible`. Остальные сценарии T344 не зачтены. CSS, который скрывает закрытый Gate, существовал до этой правки. Тест T344 не редактировался. Открытие Gate реальным чипом проходит в V-1322, V-1326 и V-1328. [Сырой вывод](t344.log).
- Тестовый дашборд импортировал `<hub-ws>/app/main.py` и работал на loopback с отдельной SQLite и подменёнными ответами квот.

```bash
export PATH="$HOME/.local/share/orchestra/tools/uv/0.11.28/bin:$PATH"
V1328_SHOTS=1 uv run --frozen --offline python -m pytest \
  tests/test_v1328_quota_popover.py tests/test_v1326_dashboard_polish.py \
  tests/test_usage_history_frontend.py tests/test_antigravity_usage_frontend.py \
  tests/test_grok_usage_frontend.py tests/test_usage_history_resolution.py \
  tests/test_usage_analytics_frontend.py::test_gemini_web_is_removed_from_usage_bar_and_details \
  tests/test_frontend.py::test_v1322_quota_pill_click_opens_focused_popover \
  tests/test_frontend.py::test_v1322_gate_chip_inline_and_answers_toggle_in_settings \
  -q -s --maxfail=1 --basetemp .orchestra/tasks/V-1328/.pytest-runtime
```

## Геометрия и просмотр PNG

Во всех восьми прогонах при 1440×900 и 1280×800 фактические `scrollWidth` и `scrollHeight` совпали с `clientWidth` и `clientHeight`. Все SVG-подписи помещаются по горизонтали. Нижняя граница карточки Gemini и 3P — 610 px, Codex — 622 px, Claude — 651 px. На 1280×800 остаётся не менее 149 px до низа окна.

Каждый PNG проверен в размере 1440×900. В Gemini читается резерв 60%, в 3P виден стоп 70% и вердикт при расходе 75%. В Codex и Claude подписи пятичасового потолка перенесены выше линии темпа. В каждом кадре полностью видны оба недельных графика и блок деталей. Телеметрия синтетическая.

- [01_gemini.png](01_gemini.png)
- [02_3p.png](02_3p.png)
- [03_codex.png](03_codex.png)
- [04_claude.png](04_claude.png)

## Передача

Изменения готовы к импорту в `task-V-1328/quota-popover-v1328`. Hub-копия без `.git`, поэтому коммит с префиксом `V-1328:` и точный SHA после импорта должен вернуть Orchestra. Деплой и рестарт не выполнялись.
