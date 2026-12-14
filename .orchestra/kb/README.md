# Исследования и опыт: оглавление KB

Порядок чтения и записи для всех ролей: [knowledge](../pipelines/default/prompts/modules/knowledge.md).
Операторские правила, квоты, бенчмарки инстанса и ранбуки живут в приватном оверлее `$ORCHESTRA_OVERLAY_DIR/global/kb.d/`.

- [agent-control](agent-control.md) — Инструкция не доставлена: ошибка до создания сессии #430; V-570: глобальный AGENTS вне managed Codex; V-572: две личные копии скилла; проверка «читает ли агент файл правил» ломается о включённые инструменты
- [always-on-agents](always-on-agents.md) — 5 нативных примитивов Always-On Agents (16.11.2026): timers (follow_up с автогашением и cron/interval schedule), идемпотентный Event Inbox с батчингом и разблокировкой WAITING_NEXT_TURN, Outbox (pacing, тихие часы, анти-дубли), Deferred Approvals и фоновый Dreaming памяти
- [chat-and-telegram](chat-and-telegram.md) — page.route и кеш, scroll anchoring, конечный SSE, coalescing без dropped
- [evidence-methods](evidence-methods.md) — MemoryHigh/reclaim, GIL-профиль, ложная CSS-абляция, плавающий baseline, бенчмарки: bwrap/AppArmor/userns и учёт при лимите
- [history](history.md) — Закреплённый Git-снимок исходных исследований и старых материалов
- [knowledge-base](knowledge-base.md) — Luna #454: 8/11 и 6/11, отменённое правило как current, пределы оценки; V-1114: «сон» памяти — сжатие без архива теряет факты, консолидация со ссылками не хуже, −7 % записи кеша
- [prompt-engineering](prompt-engineering.md) — #77: соблюдение ≠ сохранность; #147: фильтр и триггер; #148/#149: подписка и доставка; #125: пропущенная ветка; V-548/V-550: свобода метода; V-565/V-566: рекомендация для Astra помогла Luna; V-666: «сравни подходы/думай глубже» жгут токены без выигрыша; V-895: переписывание задания «deeper» (Ризеберг) ×2,07 токенов без прироста принятого
- [runtimes](runtimes.md) — Grok 1.0.3 doctor/trust/MCP, Relay Hub: проект с нашей папкой, steer/interrupt/runId, форма t3_thread_read (V-1008), контроль Codex 0.153.4, bwrap RC=0, ARTEMIS/Android отклонён за отсутствием предмета; V-831: input_json_delta, пустой thinking, файл вывода local_bash; 02.11: Codex сжимаем между ходами на 85% его лимита, Stop не переигрывает ящик
- [skillcache](skillcache.md) — SkillCache v1: 4 железных закона самообучения, пул 10 read-only капсул, 2-гейтовая libseccomp + контрпример приёмка и граница Tier C
- [tasks-and-projects](tasks-and-projects.md) — 33 коллизии UUID независимых узлов, расходящийся acceptance-контракт, эксперимент с карточками предложенных задач и удалённой сводкой дочерних работ INFO
