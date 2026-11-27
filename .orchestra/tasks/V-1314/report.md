# V-1314

- `app/routes/sessions.py` записывает `status` через `AgentSession._log` после сброса контекста. SSE доставляет сохранённую строку с её идентификатором при штатном чтении хвоста SQLite.
- `tests/test_api.py` проверяет HTTP POST, событие в SSE-подписке, открытой до POST, строку SQLite и ту же видимую запись в HTTP GET истории.
- В `app/static/js/app.js` поток и снимок истории передают запись в `addChatEntry`. В `app/static/js/chat.js` функция `_renderStatusEntry` показывает строку с меткой времени. Текст уведомления проходит серверный и клиентский фильтры. Проверка фронтенда по исходникам, браузерный прогон не проводился.
- До исправления новый тест завершился `TimeoutError` на чтении следующего SSE-события. После исправления целевой прогон дал 23 passed, 0 skipped.
- Импорт приложения: `/home/<hub-user>/orchestra-ws/vmi3407579/hub-86677915aec8485c/app/__init__.py`.
- Hub-копия без `.git`. После импорта Orchestra фиксирует коммит `V-1314: Log context clearing in the session timeline` и определяет точный HEAD ветки `task-V-1314/clear-session-log`.

```sh
.venv/bin/pytest tests/test_api.py::test_clear_session_drops_auto_restorable_conversation_state tests/test_api.py::test_clear_session_status_reaches_open_stream_and_history tests/test_change_model_unloaded.py tests/test_codex_compact_immediate_1150.py tests/test_audit0901_delivery.py -q
```
