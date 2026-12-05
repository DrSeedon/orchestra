# V-1350 · ACP mux v2 client

## Изменения

- `app/acp_mux_client.py` добавляет флаг с дефолтом `0`, переговоры v2 и двусторонний JSONL-клиент. Один reader разводит ответы, native updates, подтверждение записи и callbacks. Отмена адресует SID и step ID. При потере соединения ввод автоматически не повторяется.
- `app/backend_antigravity.py` подключает внешний транспорт через существующий цикл подачи, steer и сборки событий. Подготовка аренды возвращает epoch, capabilities, модель и имя MCP. Адаптер суммирует дельты native шагов и сохраняет действующий режим расчёта при отсутствии измеренных счётчиков. Внешний режим использует пассивные квоты.
- `app/agy_acp_mux_daemon.py`, `app/acp_mux.py` и `app/backend_antigravity.py` гидратируют standalone-кеш через SQLite до READY. Внешние in-band observations сохраняются через слой БД. Embedded mux использует прежний кеш HTTP. FD fallback выключен при активном флаге.
- `app/main.py` сохраняет порядок завершения сессий. При флаге `1` listener и профили принадлежат демону. `app/routes/system.py` использует RPC с общим бюджетом 2 с для проверки MCP grant и сохраняет учёт локального mux в restart guard при флаге `0`. Этот же guard вызван из HTTP middleware.
- `tests/test_acp_mux_external_client_v1350.py` добавляет 9 сценариев, включая три варианта lifecycle. При настоящем SIGKILL клиентского процесса Kesha сохранил сокет и SID, получил 3 последующих чанка по порядку и terminal. Grant Orchestra был отозван до native terminal. Новый клиент получил terminal от того же listener, с теми же inode и поколением vendor transport. Тест использует реальный Unix-сокет и PID клиента, scripted ACP vendor и имитацию peer admission.

## Проверки

Рабочий checkout и путь проверенного импорта `/home/<hub-user>/orchestra-ws/vmi3407579/hub-03e39cc31080478b/app/acp_mux.py`. Использован broker uv **0.11.28**, Python **3.12.3**.

```sh
export PATH="$HOME/.local/share/orchestra/tools/uv/0.11.28/bin:$PATH"
ORCHESTRA_ACP_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --frozen python -m pytest tests/test_acp_mux_external_client_v1350.py tests/test_acp_mux_v2_daemon_v1349.py -q --basetemp=.orchestra/tasks/V-1350/pytest-tmp -p no:cacheprovider
PYTHONPATH="$PWD:$PWD/.orchestra/tasks/V-1350/bundle-harness" PYTHONDONTWRITEBYTECODE=1 ORCHESTRA_ACP_OFFLINE=1 uv run --frozen python -m pytest --noconftest tests/test_acp_mux_external_client_v1350.py tests/test_acp_mux_v2_daemon_v1349.py -q --basetemp=.orchestra/tasks/V-1350/pytest-tmp -p no:cacheprovider
uv run --frozen python -m py_compile app/acp_mux.py app/acp_mux_client.py app/agy_acp_mux_daemon.py app/backend_antigravity.py app/main.py app/routes/system.py tests/test_acp_mux_external_client_v1350.py
```

- Штатный прогон завершился с кодом **2**. Сбор обоих файлов остановился на `ModuleNotFoundError: No module named 'app.antigravity_auth'`. Эта же ошибка воспроизвелась на тестах PR1 до изменений.
- Дополнительный прогон с `bundle-harness` дал **20 passed, 0 skipped**. Шины UDS, SQLite ledger, обработчики mux, клиент, backend turn controller и SIGKILL настоящие. Заглушки покрывают отсутствующие зависимости, в том числе durable session binding, provider safety и хранилище quota history. Lifecycle и HTTP guard исполняют реальные ветви исходников с локальными подстановками, без полного запуска FastAPI.
- `py_compile` прошёл по всем 7 файлам. Тесты PR1 сохранены без изменений.

## Открыто перед активацией

Полный checkout нужен для проверки фактических транзитивных импортов демона, SQLite API, ручных разрешений через durable native-request UI и HTTP middleware. Systemd MainPID/cgroup, настоящий vendor, pinned release MCP и профиль с несколькими auth-home здесь не проверялись. У PR1 сохраняются квота в 32 соединения на listener и отдельный admission на каждый шаг steer. Во внешнем режиме наблюдения приходят из SQLite и native usage updates, активный внешний RPC для запуска quota probe отсутствует в протоколе PR1. Merge, push, деплой и рестарты сервисов не выполнялись.
