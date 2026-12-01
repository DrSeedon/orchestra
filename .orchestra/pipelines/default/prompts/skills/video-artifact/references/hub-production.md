## На этом хабе (claude-hub, пользователь astrahancev-maxim) — читать первым

Скилл перенесён из Orchestra (Contabo, `/home/kesha/orchestra/.claude/skills/`) 26.10.2026. Ниже —
как он работает здесь; команды из остального текста (`ssh kesha@localhost`, `uv run`,
`bg_create`, `send_file`) на хабе не работают.

- **Сборка:** `/home/kesha/hub-projects/multicode/tools/video_artifact/hub-make.sh scene.html --out <папка> --no-check`.
  Это `make.py` из `multicode/tools/video_artifact/` с окружением хаба: venv `multicode/.cache/video-venv`
  (Playwright 1.64.1, httpx, dotenv), Chromium 1248 из `~/.cache/ms-playwright`, статический ffmpeg 7.0.2
  (`tools/video_artifact/bin/ffmpeg`, есть libx264 и aac), звуковой набор CC0 `multicode/.cache/orchestra-sfx`,
  lock и `TMPDIR` в `multicode/.cache/`. Полную сборку запускай в фоне (`run_in_background`).
- **Голос — СТРОГО дикторский `Sergey` (`XuEV9VY3VUASYgJVNBh0`, `Sergey - Rich, Engaging and Captivating`) на ElevenLabs `eleven_v4_turbo`** (новое ядро v4 за 0.5× цены: 1 кредит за 2 символа, 104 мс задержка, 94 языка, полная поддержка актёрских тегов `[sighs]`, `[laughs]`, `[whispers]`). Для полной не-турбо версии доступна `ELEVENLABS_MODEL_ID=eleven_v4` (1.0×).
  - **⛔ КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО использовать личный голосовой клон Максима (`Maxim Astrakhantsev (Studio Mic)`, `fhH7GjX0LC92bpqLcdfe`, `2ff19877355d47f789ac9fbabdc898da`) — во всех роликах Контент-Завода используется ТОЛЬКО профессиональный дикторский голос `Sergey` (`XuEV9VY3VUASYgJVNBh0`)!**
  - paid hub media services для озвучки и видео не использовать — решение пользователя 26.10.2026 / 08.11.2026.
- **Ключ** `ELEVENLABS_API_KEY` лежит на ноуте в `/mnt/data/Projects/Python/Claude-Code-Game-Master/.env`.
  `hub-make.sh` сам берёт его через `on-remote --pc-home`, когда нужен синтез, и держит только в окружении
  процесса. Не печатать, не копировать в файлы, сцены, кеш и отчёты. Ноут недоступен — остановиться и сказать.
- **Нет на хабе:** Tera, Vosk, Kokoro, Manim, TinyTeX, Deepgram. Значит: только HTML-сцены, только ElevenLabs,
  всегда `--no-check`; `--stress-only` для ElevenLabs не нужен. `pace.py` и `sfx.py` требуют `uv` — его на хабе нет.
- `--preview-step N` / `--preview-range A:B` работают без ключа и без затрат — показывай черновик кадров до платной озвучки.
- Ссылки вида `.orchestra/tasks/V-…` — это репозиторий Orchestra на Contabo. Посмотреть оттуда файл:
  `multicode/tools/scripts/contabo.sh '<команда>'` (ssh через ноут и прыжок через промежуточный VPS; только читать).
- Готовый MP4 показывай пользователю ссылкой на абсолютный путь в ответе: `![видео](/abs/path.mp4)`.

A video is a scene voiced step by step: load `html-artifacts` and read its
`references/animation.md` for HTML diagrams, or use Manim for charts and mathematics in motion.
This skill adds voice, the 16:9 frame (or 9:16 with `--format vertical`),
and video-specific checks. **Load `explainer-craft` before writing `STEPS`**: it covers what to
say and show, in what order and at what pace (script, storyboard, pauses, the "from the viewer's seat"
check); this skill does not repeat it. Numbers and facts come from a source (report, data, or code), as in
every artifact.

**Voice sets the timing.** Each step has a `say` phrase; the tool synthesizes phrases in parallel
with one loaded TTS model, then sets step duration to intro + phrase + pause (0.35 and 0.55 s
divided by `--rate`, default 1.0; `hold: seconds` replaces the default end pause on any step to give the viewer time). Do not write `d` in
steps: it is replaced. State changes are constructed to begin with the phrase. The phrase fills
almost the whole step, so `w: {id: [a, b]}` approximates its fraction: an object mentioned in
the middle uses `[.4, .6]`. For a second precise accent, split the phrase into two steps rather
than tuning windows. HTML renders each ordered step as soon as its phrase is ready; Manim waits
for all phrases because `construct()` needs the complete timing plan.

The published Hub instructions for vertical videos apply only to that toolchain. On Orchestra VPS the engine and its actual default are defined by the installed `make.py`. Use an explicit scenario override for approved Reels.
