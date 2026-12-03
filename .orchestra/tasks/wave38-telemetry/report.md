# Волна 38. Телеметрия turn_usage

База `cffcdb5b9`. Проверенный импорт `/home/kesha/orchestra-worktrees/wave38-telemetry/app/__init__.py`.

- Codex. Основной источник reasoning — `reasoning_output_tokens` в rollout и `reasoningOutputTokens` в app-server. Поддержаны прежнее имя и вложенное поле события завершения. Из `last_token_usage` reasoning переносится в накопительный счётчик, только если последний вызов покрывает весь накопленный output. Reasoning хранится отдельно и уже включён в оплачиваемый output.
- Antigravity ACP. Ветка `_end(terminal=…)` раньше заменяла локальное время значением `terminal.duration_seconds`. ACP может вернуть `usage` без этого поля. Отдельно ветки ранней отмены и исключений обходили замер. Теперь хранится валидная дельта длительности провайдера при полном покрытии шагов или положительное время по монотонным часам. Оба источника описывают длительность хода, поэтому `duration_basis=turn`. Приоритет у сообщённого reasoning с известной базой, иначе используется оценка по символам. Запись проверена через AgentSession и SQLite.
- Hub. Read-only SQL по конкретным thread/run, root node и provider thread. `turnTokenUsage` уже содержит дельту основного агента. `tokenUsage` описывает контекст последнего вызова. Максимум один SSH-запрос за ход, лимит внешнего ожидания 2,9 с, удалённый процесс ограничен 2 с. При неполных либо отсутствующих записях сохраняется `accuracy=unknown`. `cost_usd=0` отражает маршрут Hub с `billing_mode=free`. Счётчики подагентов не входят в область `main_agent`.
- Проверка T3 SQLite на Хабе, по 10 завершённых ходов на провайдера. Codex 10/10, Claude 10/10, Antigravity 0/10. Максимум по всем чтениям 56 мс. Повтор штатным SSH с VPS, по 3 хода. Codex 3/3 за 263 мс суммарно, Claude 3/3 за 339 мс, Antigravity 0/3 за 250 мс. У Antigravity в проверенной выборке из 8 062 связанных provider turns нет `turnTokenUsage`. Найдены 25/25 файлов нативной сессии, в пяти проверенных файлах идентификатор T3 provider turn не найден в `trajectory_meta`. Точную границу хода для `gen_metadata` установить не удалось.

## Воспроизведение

Команда основного набора на базе и в ветке. Для ветки добавляется `tests/test_hub_turn_usage.py`. Тесты Unix-сокета запускались в приватном mount namespace с `/tmp` из worktree.

```sh
/home/kesha/orchestra/.venv/bin/pytest -q --tb=no -r fE --basetemp /tmp/tests \
  tests/test_backend_codex.py tests/test_codex_review_artifact.py \
  tests/test_codex_rollout_tail_1179.py tests/test_acp_mux.py tests/test_wave14_antiban.py \
  tests/test_backend_hub.py tests/test_turn_usage.py tests/test_usage_analytics.py \
  tests/test_usage_contract.py tests/test_hub_workspace.py tests/test_hub_message_v1066.py \
  tests/test_hub_switch_orphan.py tests/test_hub_report_order_v1213.py \
  tests/test_hub_orchestrator_outbox.py tests/test_backend_harness_turn_usage_422.py
```

Команда ACP внутри отдельного сетевого namespace с loopback, синтетическим HOME, `ORCHESTRA_ACP_OFFLINE=1` и `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`. Раннер вызывает pytest через виртуальное окружение и допускает только тестовый ACP-клиент.

```sh
/home/kesha/orchestra/.venv/bin/python scripts/run_antigravity_offline.py -q --tb=no -r fE \
  tests/test_antigravity_acp.py tests/test_antigravity_acp_r2.py \
  tests/test_antigravity_acp_review.py tests/test_antigravity_acp_steer.py \
  tests/test_antigravity_acp_submission.py tests/test_antigravity_audit_fixes.py \
  tests/test_antigravity_split_stand.py
/home/kesha/orchestra/.venv/bin/python scripts/check_instruction_contract.py
/home/kesha/orchestra/.venv/bin/python scripts/secret_scan.py --staged
git diff --cached --check
```

## Результат

| Набор | База | Волна 38 |
|---|---:|---:|
| Основной | 345 passed, 103 failed, 39 errors, 2 subtests passed | 356 passed, 103 failed, 39 errors, 2 subtests passed |
| ACP в offline namespace | 215 passed, 14 failed | 219 passed, 14 failed |

Наборы красных кейсов на базе и в ветке совпали по идентификаторам. Все 15 добавленных тестов прошли. Сырые протоколы прогонов лежат под `data/wave38-validation/suites/` в worktree и не входят в коммит. Проверка инструкций, скан staged-файлов и `git diff --cached --check` прошли. PID `orchestra.service` до и после проверки — 452048, сервис активен.

Door — Two-way. Изменения касаются новых записей телеметрии и чтения Hub SQLite. Деплой, изменение схемы и backfill не выполнялись.

## Закрытие замечаний R1

1. Codex читает свежий rollout для каждого хода. Последний принятый снимок имеет приоритет над отстающим rollout. Без свежих данных или известной начальной базы дельта остаётся неизвестной. Дополнительный контрпример Astra R2 `(100,60,10)` в rollout при базе `(150,100,35)` закрыт тестом. Следующий итог `(180,120,40)` даёт ровно `(30,20,5)`.
2. Codex принимает решение о смене эпохи для всего вектора. Переход `(100,100,60) → (50,110,80)` даёт `unknown`, оценка стоимости не записывается. В достоверной дельте reasoning ограничен output.
3. Прямой ACP и mux применяют общий контракт. Падение только reasoning `21 → 3` при неизменных основных счётчиках даёт `0 input, 0 output, 0 cache, 3 reasoning, $0`.
4. Mux возвращает положительную монотонную длительность с `duration_basis=turn` в accounting результата, отмены и ошибок, включая cooldown. Прямой backend сохраняет эти поля через Orchestra Session. Внешний клиент Кеши принимает только четыре поля счётчиков и отбрасывает длительность. Исправление клиента лежит за пределами рабочей ветки Orchestra.
5. Hub проверяет все попытки run, включая те, для которых отсутствует связанный root turn. При неполном наборе `accuracy=unknown`.
6. Hub Codex передаёт текущий контекст из последнего однозначно связанного root turn. В живой выборке SQLite контекст найден у 10 из 10 Codex. Hub Antigravity вернул `unknown` для 10 из 10.

Astra R2 подтвердил пп. 2–6 на стороне Orchestra и воспроизвёл отставший rollout в п. 1. После R2 добавлена проверка свежести и пройден отдельный контрпример из замечания.

Команды повторной проверки из worktree. В основном наборе `/tmp` отображён на каталог worktree внутри приватного mount namespace. ACP запускался в отдельном сетевом namespace с loopback и тестовым HOME, как описано выше.

```sh
/home/kesha/orchestra/.venv/bin/pytest -q --basetemp /tmp/tests \
  tests/test_backend_codex.py tests/test_codex_review_artifact.py \
  tests/test_acp_mux.py tests/test_hub_turn_usage.py tests/test_backend_hub.py
/home/kesha/orchestra/.venv/bin/python scripts/run_antigravity_offline.py -q --tb=short -r fE \
  tests/test_antigravity_acp.py tests/test_antigravity_split_stand.py
/home/kesha/orchestra/.venv/bin/python scripts/check_instruction_contract.py
/home/kesha/orchestra/.venv/bin/python scripts/secret_scan.py --staged
git diff --check
git diff --cached --check
```

Итог повторной проверки — 201 passed в основном наборе, 71 passed и 12 failed в изолированном ACP-наборе. Те же 12 ACP-кейсов падали на `719e00244`. Все тесты шести контрпримеров и дополнительного отставшего rollout прошли. Протоколы в `data/wave38-r2/`. PID Orchestra сохранился.
