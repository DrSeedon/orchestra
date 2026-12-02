# V-1319

## Изменения

- ACP Antigravity без лимита параллельных ходов по умолчанию. Удалён неиспользуемый cross-process лимитер со слотом по умолчанию. Явное положительное значение `ANTIGRAVITY_MAX_CONCURRENT_TURNS` остаётся операторской настройкой. Тест удерживает восемь одновременных разрешений, проверяет отказ второго хода той же сессии и освобождение слотов.
- Hub Carbon, Hub Haiku и Hub Argon закрыты в allowlist. Прямой Claude Haiku выключен для агентов, включая попытку вернуть допуск через старые сохранённые флаги. Реестр, алиасы и исторические метаданные сохранены. Advisories для этих маршрутов не рекомендуют повторное назначение.
- `specialist` использует Hub Neon high. Для запуска Hub Antigravity сохранён контракт унаследованного runtime mode, распространённый с Argon на Neon и Hydrogen. MCP, quota hints, промпты и KB используют актуальные маршруты. Hub Sol по умолчанию high.
- Multicast-only, локальный Neon для оркестраторов, снятие локальных Carbon/Argon из маршрутизации и порог 3P 70% записаны как правила назначения в промптах и KB. Отдельные серверные запреты для этих правил и глобальная смена дефолта ролей оркестраторов не входят в этот патч. `app/static/` не изменялся.

## Проверка

Из изолированной копии через provisioned `uv 0.11.28` и `UV_OFFLINE=1`. Импортирован `/home/<REDACTED>/orchestra-ws/vmi3407579/hub-e156b872c6db4987/app/__init__.py`.

```sh
export PATH="$HOME/.local/share/orchestra/tools/uv/0.11.28/bin:$PATH"
UV_OFFLINE=1 uv run --frozen python -m pytest \
  tests/test_models.py tests/test_model_catalog.py tests/test_model_flags.py \
  tests/test_model_gates.py tests/test_catalog_api.py tests/test_default_pipeline.py \
  tests/test_prompting.py tests/test_local_delegation_prompts.py tests/test_antigravity_acp_steer.py \
  tests/test_wave19_all_pools_models.py tests/test_gemini_specialist_v1257.py \
  tests/test_hub_effort.py tests/test_pipeline.py tests/test_quota_gate.py \
  tests/test_context_optimizations_v1104.py::test_route_recommendation_is_advisory_and_rejects_disabled_candidates \
  tests/test_gemini_g1_routing.py::test_passport_lists_active_routes_and_actual_transport_limits \
  tests/test_gemini4_carbon_hydrogen.py::test_neon_and_hydrogen_admitted_across_all_project_scopes \
  tests/test_gemini4_carbon_hydrogen.py::test_default_pipeline_effort_for_neon_and_hydrogen \
  tests/test_dynamic_workflows.py tests/test_backend_hub.py tests/test_mcp_quota_gate.py \
  -q --basetemp .venv/v1319-pytest-final
UV_OFFLINE=1 uv run --frozen python scripts/check_instruction_contract.py
```

- Финальный pytest — **651 passed, 2 failed in 29.03s**, [вывод](pytest-final.log). Оба красных кейса `test_dynamic_workflow_rejects_platform_blocked_models` для `sol` и `astra` используют `Path.cwd()` как Git-репозиторий. В Hub-копии получают `fatal: not a git repository` до проверки ожидаемого запрета. Оба кейса сохранены.
- `check_instruction_contract.py` — exit 1 из-за отсутствующего корневого симлинка `CLAUDE.md → AGENTS.md`, как и до изменений. [Вывод](instruction-contract.log). Отдельно индекс KB прошёл. [Вывод](kb-index.log)
- Полный mock-stdio набор `test_antigravity_acp.py` требует штатной сетевой изоляции. Ранняя попытка упёрлась в защиту `use the isolated runner`, создание сетевого namespace в Hub запрещено (`unshare: write failed /proc/self/uid_map: Operation not permitted`). Финальный прогон включает все тесты `test_antigravity_acp_steer.py`, включая тест настоящего `AcpProfile` без провайдера.
- В промежуточном расширенном прогоне также красные проверки старого Sol 6.1 (2), общего префикса prompt (1) и регистрации pagination tool (1). Эти контракты не менялись. [Вывод](pytest-routing.log)
- Коммит и HEAD SHA присваивает Orchestra при импорте из Hub-копии.

## Дополнение от 02.12.2026

- Общий префикс worker-промпта снова совпадает до блока identity. Dynamic workflow проверяет запрет `gpt-6.1-terra`, `hubcarbon` и ранее удалённого `gpt-5.6-sol`.
- ACP принимает платформенные события `timer`, `cron`, `cron_command`, `cron_command_timeout`. В штатном пути планировщика событие остаётся `background_task`. Для него проверяется привязка одноразового таймера к адресу сессии либо активного cron к ID, scope и доверенному создателю. Частые расписания направлены на Luna по правилам назначения, без нового частотного порога в коде. Автоповторы, dreaming, limit wakes и запуск compaction из scheduled wake закрыты.
- Запрошенные пять файлов прогнаны командой ниже. Прямой запуск дал **218 passed, 7 errors**. Семь ошибок настройки `test_gemini_g1_routing.py` требуют mock-stdio runner с сетевым namespace. Hub блокирует unshare. Повтор с исключением только этих семи кейсов на финальном коде дал **218 passed, 7 deselected in 13.68s**. [Прямой](pytest-r2-final.log) · [Изолируемые тесты](pytest-r2-offline.log)
- Дополнительно `tests/test_always_on_agents.py` — **76 passed in 6.80s**. Расширенный прогон с двумя cron-drain файлами — **92 passed, 21 failed**. В стэках видны отклонения устаревшего `hub-gpt-6.1-sol` из fixtures, включая каскадные ошибки подготовки и таймауты. Эти два файла не редактировались. [Always-on](pytest-r2-always-on.log) · [Расширенный прогон](pytest-r2-scheduler.log)

```sh
export PATH="$HOME/.local/share/orchestra/tools/uv/0.11.28/bin:$PATH"
UV_OFFLINE=1 uv run --frozen python -m pytest \
  tests/test_prompt_prefix_and_stack_v1110.py tests/test_dynamic_workflows.py \
  tests/test_antigravity_acp_steer.py tests/test_gemini_g1_routing.py \
  tests/test_default_pipeline.py -q --basetemp .venv/v1319-r2-last \
  -k 'not test_fixed_g1_route_does_not_invent_high_variant_from_role_fallback and not test_real_worker_initial_delivery_accepts_verified_parent_once and not test_native_initial_ingress_rejects_foreign_or_unproved_assignment_before_rpc'
```
