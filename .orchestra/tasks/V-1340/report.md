# V-1340 — видимость ответов Orchestra

Удалён `app/turn_markers.py` и весь спецрежим маркера в Telegram, зеркале проектного канала, автоотчётах, манифестах веера и веб-чате (история, SSE, обычный и ACP-стриминг). Сохранённый маркер проходит как обычный текст. Явный отчёт по-прежнему имеет приоритет при закрытии веера. Повторы доставки и пустые полосы завершения покрыты существующими тестами. В `safety.md` действует требование владельца оставлять видимое обновление на 1–2 строки после фоновой, cron- и межагентской работы.

## Проверки

- `node --check app/static/js/chat.js` и `node tests/antigravity_tools_v1288_node.cjs all </dev/null` прошли. Node-контрпримеры отдельно восстановили отбрасывание финала и скрытие обычного и ACP-стримов. Все три получили `AssertionError`, чистый повтор прошёл.
- Целевой pytest из пакетного `app/` прошёл, **151 тест**. Включал `TestTurnEndMention`, relay проектных каналов, автоотчёт с точным старым текстом при успехе и ошибке, отчёты и закрытие веера, default pipeline, V-1028, Codex deferred control и Node `universal_wave7`. Временное восстановление фильтров в памяти сделало красными все пять соответствующих проверок Python. Финальный повтор `tests/test_fan_enable.py tests/test_default_pipeline.py::test_retired_turn_suppression_is_absent` прошёл, **10 тестов**.
- Широкий офлайн-прогон через поставленный `uv 0.11.28` дал **786 passed, 26 failed, 5 skipped, 8 deselected**. Два падения `test_session.py` воспроизвелись при восстановленном фильтре: проверка телеметрии не ожидает `codex_speed=None`, а кейс переключения Terra → Sol получает `ok=False`. В неизменённом Python-наборе Antigravity 20 ошибок из-за отсутствующего `SimpleNamespace.profile` и 4 проверки мутаций ищут отсутствующие строки в ACP-бэкенде. 5 проверок медиа пропущены из-за отсутствия ffmpeg/ffprobe. 8 параметров исключены, поскольку их фикстуры вызывают `git commit`.
- `uv run --frozen python -m pytest tests/test_frontend.py -q -rs -k legacy_turn_marker` завершился двумя ошибками запуска фикстуры, `BrowserType.launch: Executable doesn't exist` для `chromium_headless_shell-1223`. История и SSE в реальном браузере остались непроверенными.
- `uv run --frozen python scripts/check_instruction_contract.py` завершился с кодом 2, файл отсутствует в пакете. Статический regression-тест и поиск подтвердили отсутствие файла маркера и ссылок из приложения и промптов.

Широкий прогон использовал `uv run --frozen python -m pytest -q -rs` с файлами:

```text
tests/test_tg_bridge.py tests/test_tg_project_channels.py tests/test_session.py
tests/test_fan_report_delivery.py tests/test_fan_report_final_selection_480.py
tests/test_fan_enable.py tests/test_fan_completion_modes_407.py tests/test_fan_terminal_kind.py
tests/test_backend_codex.py tests/test_default_pipeline.py tests/test_prompting.py
tests/test_v1028_auto_report.py tests/test_antigravity_tools_v1288.py
```

Фильтр `-k` исключил `test_includes_clean_committed_project_skill`, `test_excludes_non_committed_project_state`, `test_excludes_clean_tracked_symlink`, `test_invalid_utf8_project_skill_warns_and_skips` и `test_pipeline_skill_shadows_divergent_project_name`.

## Импорт

Предложение для сообщения коммита: `V-1340: Remove silent turn suppression`. В изолированной копии отсутствует `.git`, поэтому SHA появится после импорта Orchestra на `task-V-1340/remove-silent-turn-v1340`. Деплой и рестарт не выполнялись.
