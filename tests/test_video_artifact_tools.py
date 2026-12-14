"""Tests for video_artifact tooling upgrades: numeral-run pause stripping, --tts-only,
per-out-dir build locks, Playwright cache fallback, paper-kit.js, and scene_lint.py.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import wave
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts" / "video_artifact"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

_make_spec = importlib.util.spec_from_file_location("video_artifact_make_tools", SCRIPTS_DIR / "make.py")
make = importlib.util.module_from_spec(_make_spec)
_make_spec.loader.exec_module(make)

_lint_spec = importlib.util.spec_from_file_location("video_artifact_scene_lint", SCRIPTS_DIR / "scene_lint.py")
scene_lint = importlib.util.module_from_spec(_lint_spec)
_lint_spec.loader.exec_module(scene_lint)


@pytest.fixture(autouse=True)
def isolate_lock_and_env(tmp_path, monkeypatch):
    monkeypatch.setattr(make, "BUILD_LOCK_PATH", tmp_path / "lock-root" / "build.lock")
    monkeypatch.delenv("ORCHESTRA_VIDEO_LOCK", raising=False)
    monkeypatch.setattr(make.elevenlabs_tts, "load_environment", lambda: None)


def _write_wav(path: Path, seconds: float = 1.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(make.SR)
        out.writeframes(b"\0\0" * int(seconds * make.SR))
    return path


# ── 1. repeated_numeral_run / warn_numeral_runs ──

def test_repeated_numeral_run_strips_inline_pause_tags(capsys):
    assert make.repeated_numeral_run("[0.3] Пять") == 1
    assert make.repeated_numeral_run("[1,25] Пять") == 1
    assert make.repeated_numeral_run("[0.4] Один [1.2] два") == 2
    assert make.repeated_numeral_run("двадцать пять тысяч") == 3
    assert make.repeated_numeral_run("[0.5] двадцать пять тысяч [1.0] рублей") == 3

    make.warn_numeral_runs([
        {"say": "[0.3] Пять шагов."},
        {"say": "[0.4] Один [1.2] два шага."},
    ])
    assert capsys.readouterr().err == ""

    make.warn_numeral_runs([{"say": "[0.3] двадцать пять тысяч рублей"}])
    err = capsys.readouterr().err
    assert "шаг 1" in err and "подряд 3 числительных" in err


# ── 2. --tts-only & --timing-only Chromium leak fix ──

@pytest.mark.parametrize("flag", ["--tts-only", "--timing-only"])
def test_tts_only_and_timing_only_skip_pipeline_default_bed_and_render(tmp_path, monkeypatch, capsys, flag):
    out = tmp_path / "out"
    wav1 = _write_wav(tmp_path / "c1.wav", 1.2)
    wav2 = _write_wav(tmp_path / "c2.wav", 0.8)

    monkeypatch.setattr(
        make.sys,
        "argv",
        ["make.py", "demo.html", "--out", str(out), flag],
    )
    steps = [
        {"t": "One", "say": "Первая фраза.", "sub": None, "hold": None, "events": []},
        {"t": "Two", "say": "Вторая фраза.", "sub": None, "hold": 1.0, "events": []},
    ]
    monkeypatch.setattr(make, "read_steps", lambda *_: steps)
    monkeypatch.setattr(
        make,
        "HTMLRenderPipeline",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("HTMLRenderPipeline must not be instantiated")),
    )
    monkeypatch.setattr(
        make,
        "default_bed",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("default_bed must not be called")),
    )
    monkeypatch.setattr(
        make,
        "render",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("render must not be called")),
    )
    monkeypatch.setattr(
        make,
        "voice_track",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("voice_track must not be called")),
    )

    synth_calls = []

    def fake_synthesize(s, cache, speaker, rate, **kwargs):
        synth_calls.append((s, cache, kwargs["engine"]))
        on_ready = kwargs.get("on_ready")
        clips = [wav1, wav2]
        if on_ready:
            for i, clip in enumerate(clips):
                on_ready(i, clip)
        return clips

    monkeypatch.setattr(make, "synthesize", fake_synthesize)

    make.main()

    stdout = capsys.readouterr().out
    assert "stage 2/4: timing plan ready" in stdout
    assert "длина ролика" in stdout
    assert len(synth_calls) == 1
    timing_file = out / "demo.timing.json"
    assert timing_file.is_file()
    timing = json.loads(timing_file.read_text())
    assert len(timing["steps"]) == 2
    assert timing["T"] > 0


def test_tts_only_on_manim_scene_skips_manim_timing_check(tmp_path, monkeypatch):
    out = tmp_path / "manim-out"
    wav1 = _write_wav(tmp_path / "m1.wav", 1.0)
    monkeypatch.setattr(make.sys, "argv", ["make.py", "demo.py", "--out", str(out), "--tts-only"])
    monkeypatch.setattr(
        make,
        "manim_steps",
        lambda *_: ("DemoScene", [{"t": "One", "say": "Тест.", "sub": None, "hold": None, "events": []}]),
    )
    monkeypatch.setattr(make, "synthesize", lambda *_a, **_kw: [wav1])
    monkeypatch.setattr(
        make,
        "manim_timing_check",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("manim_timing_check must be skipped for --tts-only")),
    )
    monkeypatch.setattr(
        make,
        "default_bed",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("default_bed must not be called")),
    )
    make.main()
    assert (out / "demo.timing.json").is_file()


# ── 3. Per-out-dir build lock ──

def test_per_out_dir_lock_allows_concurrent_distinct_dirs_and_serializes_same_dir(tmp_path):
    out_a = tmp_path / "video-a"
    out_b = tmp_path / "video-b"
    out_a.mkdir()
    out_b.mkdir()

    lock_a = make.resolve_build_lock_path(out_a)
    lock_b = make.resolve_build_lock_path(out_b)
    lock_a_dup = make.resolve_build_lock_path(out_a / "." )
    assert lock_a != lock_b
    assert lock_a == lock_a_dup
    assert lock_a.parent == make.BUILD_LOCK_PATH.parent
    assert not list(out_a.iterdir())  # no dotfiles polluting --out

    # Distinct --out dirs must acquire concurrently without blocking
    barrier = threading.Barrier(2)

    def hold_lock(path: Path, name: str):
        with make.build_lock(path, name):
            barrier.wait(timeout=3)

    t1 = threading.Thread(target=hold_lock, args=(lock_a, "scene-a"))
    t2 = threading.Thread(target=hold_lock, args=(lock_b, "scene-b"))
    t1.start()
    t2.start()
    t1.join(timeout=4)
    t2.join(timeout=4)
    assert not t1.is_alive() and not t2.is_alive()

    # Same --out dir must serialize
    first_owned, release_first, second_waiting, second_owned = (threading.Event() for _ in range(4))

    def worker1():
        with make.build_lock(lock_a, "first"):
            first_owned.set()
            assert release_first.wait(3)

    def worker2():
        with make.build_lock(lock_a, "second", on_wait=lambda _m: second_waiting.set()):
            second_owned.set()

    s1 = threading.Thread(target=worker1)
    s2 = threading.Thread(target=worker2)
    s1.start()
    assert first_owned.wait(3)
    s2.start()
    assert second_waiting.wait(3)
    assert not second_owned.is_set()
    release_first.set()
    s1.join(3)
    s2.join(3)
    assert second_owned.is_set()


def test_global_lock_and_env_override_resolution(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    assert make.resolve_build_lock_path(out, global_lock=True) == make.BUILD_LOCK_PATH

    custom_lock = tmp_path / "hub" / "build.lock"
    monkeypatch.setenv("ORCHESTRA_VIDEO_LOCK", str(custom_lock))
    assert make.resolve_build_lock_path(out, global_lock=True) == custom_lock
    per_out = make.resolve_build_lock_path(out, global_lock=False)
    assert per_out.parent == custom_lock.parent
    assert per_out.name.startswith("build-") and per_out.suffix == ".lock"
    assert per_out != custom_lock


# ── 4. Playwright fallback + real Chromium smoke tests for paper-kit.js and scene_lint.py ──

CLEAN_KIT_SCENE = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"><title>PaperKit Smoke</title></head>
<body>
<div class="mv">
  <h1>PaperKit Smoke</h1>
  <div class="stg"><svg id="stage" viewBox="0 0 1280 590"></svg></div>
  <div class="cap">
    <div id="capA"><b id="capT"></b><span id="capX"></span></div>
    <div id="capB"><b></b><span></span></div>
  </div>
</div>
<script>
const STEPS = [
  {t: 'Loss', say: '[0.3] Пять эпох обучения снижают ошибку.', sub: '5 эпох обучения снижают ошибку.'},
  {t: 'Kernel', say: 'Свёрточный фильтр выделяет границы пикселей.', sub: 'Фильтр выделяет границы пикселей.'},
  {t: 'Layer', say: 'Один нейрон суммирует взвешенные сигналы.', sub: 'Один нейрон суммирует сигналы.'},
];
STEPS.forEach(s => s.x ??= s.sub ?? s.say);
window.voice?.(STEPS);

const svg = document.getElementById('stage');
const header = PaperKit.StepHeader(svg, {
  x: 36, y: 18, kicker: 'ML', title: 'Обучение нейросети', accent: PaperKit.PALETTE.blue,
});

const layout = PaperKit.FocusLayout(svg, ['left', 'mid', 'right']);

const chart = PaperKit.LineChart(layout.zones.left, {
  x: 36, y: 74, w: 370, h: 230,
  xDomain: [0, 5], yDomain: [0, 1],
  xLabel: 'Эпоха', yLabel: 'Ошибка',
  series: [
    {label: 'Train', points: [[0, 0.92], [1, 0.62], [2, 0.41], [3, 0.28], [4, 0.21], [5, 0.16]], color: PaperKit.PALETTE.blue},
    {label: 'Val', points: [[0, 0.95], [1, 0.70], [2, 0.50], [3, 0.37], [4, 0.31], [5, 0.27]], color: PaperKit.PALETTE.orange},
  ],
});
const lossMarker = chart.markerAt(5, 0.16, '0.16');

const formula = PaperKit.FormulaBox(layout.zones.left, {
  x: 40, y: 334, title: 'Кросс-энтропия',
  lines: ['L = -sum(y * log(p))', 'lr = 0.01, batch = 32'],
  maxWidth: 360,
});

const pill = PaperKit.AutoPill(layout.zones.left, {
  x: 220, y: 520, text: 'Сходимость достигнута', anchor: 'middle',
});

const hist = PaperKit.Histogram(layout.zones.mid, {
  x: 434, y: 74, w: 360, h: 210,
  values: [0.12, 0.74, 0.08, 0.06],
  labels: ['0', '1', '2', '3'],
  highlight: 1,
});

const grid = PaperKit.PixelGrid(layout.zones.mid, {
  x: 464, y: 318, cellSize: 34, gap: 3, showValues: true,
  matrix: [
    [0.1, 0.8, 0.9, 0.2],
    [0.2, 0.9, 0.3, 0.1],
    [0.1, 0.7, 0.8, 0.2],
    [0.0, 0.2, 0.9, 0.4],
  ],
});

const callout = PaperKit.Callout(layout.zones.mid, {
  x: 636, y: 336, targetX: 520, targetY: 374,
  text: 'Максимум яркости', maxWidth: 180,
});

const graph = PaperKit.LayerGraph(layout.zones.right, {
  x: 840, y: 84, w: 400, h: 360,
  layers: [3, 4, 2],
  layerLabels: ['Вход', 'Скрытый', 'Выход'],
  activations: [[0.8, 0.3, 0.6], [0.9, 0.2, 0.7, 0.4], [0.85, 0.15]],
});

const S = [];
let totalT = 0;
for (const s of STEPS) { S.push(totalT); totalT += s.d; }

const P = {
  t: 0,
  T: totalT,
  S,
  seek(t) {
    this.t = Math.max(0, Math.min(this.T, t));
    let i = S.length - 1;
    while (i > 0 && this.t <= S[i]) i--;
    const p = Math.max(0, Math.min(1, (this.t - S[i]) / STEPS[i].d));

    document.getElementById('capX').textContent = STEPS[i].x;
    document.getElementById('capA').style.opacity = '1';
    document.getElementById('capB').style.opacity = '0';

    if (i === 0) {
      header.setHeader({kicker: 'ШАГ 1', title: 'Снижение ошибки'});
      layout.focus('left', 1);
      chart.setProgress(0.2 + 0.8 * p);
      const pt = chart.series[0].valueAt(0.2 + 0.8 * p);
      lossMarker.move(pt[0], pt[1], pt[1].toFixed(2));
      hist.setProgress(1, 1);
      grid.highlightCell(null, null);
      graph.focusNode(null);
    } else if (i === 1) {
      header.setHeader({kicker: 'ШАГ 2', title: 'Признаки и распределение'});
      layout.focus('mid', 1);
      chart.setProgress(1);
      hist.setProgress(0.3 + 0.7 * p, 1);
      grid.highlightCell(1, 1);
      graph.focusNode(null);
    } else {
      header.setHeader({kicker: 'ШАГ 3', title: 'Фокус на одном нейроне'});
      layout.focus('right', 1);
      chart.setProgress(1);
      hist.setProgress(1, 1);
      grid.highlightCell(null, null);
      graph.setState({progress: 0.4 + 0.6 * p});
      graph.focusNode(1, 0);
    }
  },
};
P.seek(0);
</script>
</body>
</html>
"""

BROKEN_SCENE = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"><title>Broken Scene</title></head>
<body>
<div class="mv">
  <h1>Broken</h1>
  <div class="stg">
    <svg id="stage" viewBox="0 0 1280 590">
      <!-- (a) two overlapping texts -->
      <text id="t1" x="120" y="120" font-size="32">Перекрытие A</text>
      <text id="t2" x="140" y="124" font-size="32">Перекрытие B</text>

      <!-- (b) text overflowing backing rect inside <g> -->
      <g id="bad-pill">
        <rect id="tiny-bg" x="100" y="240" width="90" height="44" rx="8" fill="#d6e8f4" stroke="#0e5e9c"/>
        <text id="long-label" x="110" y="268" font-size="24">Слишком длинный текст для маленького прямоугольника</text>
      </g>

      <!-- (c) element outside SVG viewBox -->
      <rect id="outside-box" x="1230" y="40" width="120" height="60" fill="#c9551b"/>
    </svg>
  </div>
  <div class="cap">
    <div id="capA"><b id="capT"></b><span id="capX"></span></div>
    <div id="capB"><b></b><span></span></div>
  </div>
</div>
<script>
const STEPS = [
  {
    t: 'Broken',
    say: 'Короткая фраза для первого шага.',
    // (d) long caption wrapping to 2+ lines in landscape
    sub: 'Очень длинный субтитр который гарантированно не поместится в одну строку при шрифте двадцать семь пикселей и обязательно перенесётся на вторую или даже третью строку в кадре.',
  },
];
STEPS.forEach(s => s.x ??= s.sub ?? s.say);
window.voice?.(STEPS);

const P = {
  t: 0,
  T: STEPS[0].d,
  S: [0],
  seek(t) {
    this.t = t;
    document.getElementById('capX').textContent = STEPS[0].x;
    document.getElementById('capA').style.opacity = '1';
    document.getElementById('capB').style.opacity = '0';
  },
};
P.seek(0);
</script>
</body>
</html>
"""

NONDETERMINISTIC_SCENE = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"><title>Stateful Scene</title></head>
<body>
<div class="mv">
  <h1>Stateful</h1>
  <div class="stg">
    <svg id="stage" viewBox="0 0 1280 590">
      <text id="counter" x="120" y="160" font-size="36">seek 0</text>
    </svg>
  </div>
  <div class="cap">
    <div id="capA"><b id="capT"></b><span id="capX"></span></div>
    <div id="capB"><b></b><span></span></div>
  </div>
</div>
<script>
const STEPS = [
  {t: 'One', say: 'Первый шаг.', sub: 'Первый шаг.'},
  {t: 'Two', say: 'Второй шаг.', sub: 'Второй шаг.'},
];
STEPS.forEach(s => s.x ??= s.sub ?? s.say);
window.voice?.(STEPS);

let seekCalls = 0;
const S = [0, STEPS[0].d];
const P = {
  t: 0,
  T: STEPS[0].d + STEPS[1].d,
  S,
  seek(t) {
    this.t = t;
    seekCalls += 1;
    const i = t <= S[1] ? 0 : 1;
    document.getElementById('capX').textContent = STEPS[i].x;
    document.getElementById('counter').textContent = 'seek ' + seekCalls;
  },
};
P.seek(0);
</script>
</body>
</html>
"""


def _subprocess_env_without_playwright_path(tmp_path: Path) -> dict[str, str]:
    """Strip PLAYWRIGHT_BROWSERS_PATH and use an empty HOME so fallback to FALLBACK_PLAYWRIGHT_BROWSERS_PATH is tested."""
    fake_home = tmp_path / "empty-home"
    fake_home.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(fake_home),
    }
    return env


def test_open_scene_auto_injects_paper_kit_and_playwright_fallback(tmp_path, monkeypatch):
    scene = tmp_path / "clean.html"
    scene.write_text(CLEAN_KIT_SCENE, encoding="utf-8")

    fake_home = tmp_path / "no-pw-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)

    resolved = make.ensure_playwright_browsers_path()
    assert resolved == make.FALLBACK_PLAYWRIGHT_BROWSERS_PATH
    assert os.environ.get("PLAYWRIGHT_BROWSERS_PATH") == str(make.FALLBACK_PLAYWRIGHT_BROWSERS_PATH)

    with make.sync_playwright() as pw:
        browser, page = make.open_scene(pw, scene, {"d": [2.5, 2.5, 2.5]})
        try:
            exports = page.evaluate("""() => ({
                hasKit: typeof window.PaperKit === 'object' && window.PaperKit !== null,
                fns: ['AutoPill','FormulaBox','Callout','StepHeader','FocusGroup','FocusLayout',
                      'Chart2D','LineChart','Histogram','PixelGrid','LayerGraph']
                     .map(k => typeof window.PaperKit?.[k]),
            })""")
        finally:
            browser.close()
    assert exports["hasKit"] is True
    assert all(t == "function" for t in exports["fns"]), exports


def test_scene_lint_clean_paper_kit_scene_passes_and_creates_contact_sheet(tmp_path):
    scene = tmp_path / "clean_kit.html"
    scene.write_text(CLEAN_KIT_SCENE, encoding="utf-8")
    sheet = tmp_path / "contact_sheet.png"

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "scene_lint.py"),
            str(scene),
            "--contact-sheet",
            str(sheet),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=_subprocess_env_without_playwright_path(tmp_path),
        timeout=60,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    report = json.loads(proc.stdout)
    assert report["ok"] is True
    assert report["error_count"] == 0, report
    assert report["warning_count"] == 0, report  # "[0.3] Пять" must NOT trigger numeral-run warning
    assert report["determinism_ok"] is True
    assert report["step_count"] == 3
    assert sheet.is_file() and sheet.stat().st_size > 0
    with Image.open(sheet) as img:
        assert img.width >= 320 and img.height >= 180


def test_scene_lint_detects_all_four_broken_scene_error_classes(tmp_path):
    scene = tmp_path / "broken.html"
    scene.write_text(BROKEN_SCENE, encoding="utf-8")
    out_dir = tmp_path / "lint-out"

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "scene_lint.py"),
            str(scene),
            "--out",
            str(out_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=_subprocess_env_without_playwright_path(tmp_path),
        timeout=60,
    )
    assert proc.returncode != 0, f"expected failure, got 0:\n{proc.stdout}"
    report = json.loads(proc.stdout)
    assert report["ok"] is False
    assert len(report["steps"]) == 1
    step1 = report["steps"][0]
    assert step1["step"] == 1
    kinds = {err["kind"] for err in step1["errors"]}
    assert "text_collision" in kinds, step1["errors"]
    assert "text_rect_overflow" in kinds, step1["errors"]
    assert "viewbox_overflow" in kinds, step1["errors"]
    assert "caption_multiline" in kinds, step1["errors"]
    assert (out_dir / "broken-lint-contact.png").is_file()


def test_scene_lint_detects_nondeterministic_stateful_scene(tmp_path):
    scene = tmp_path / "stateful.html"
    scene.write_text(NONDETERMINISTIC_SCENE, encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "scene_lint.py"),
            str(scene),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=_subprocess_env_without_playwright_path(tmp_path),
        timeout=60,
    )
    assert proc.returncode != 0, f"expected nondeterminism failure, got 0:\n{proc.stdout}"
    report = json.loads(proc.stdout)
    assert report["ok"] is False
    assert report["determinism_ok"] is False
    assert report["determinism_errors"], report
    assert any(
        err["kind"] == "nondeterminism"
        for step in report["steps"]
        for err in step["errors"]
    )


def test_paper_kit_standalone_script_weights_focus_and_autopill_resize(tmp_path):
    scene = tmp_path / "standalone.html"
    kit_uri = (SCRIPTS_DIR / "paper-kit.js").resolve().as_uri()
    scene.write_text(
        f"""<!doctype html><html><body>
        <svg id="stage" viewBox="0 0 1280 590" width="1280" height="590"></svg>
        <script src="{kit_uri}"></script>
        </body></html>""",
        encoding="utf-8",
    )
    make.ensure_playwright_browsers_path()
    with make.sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 590})
            page.goto(scene.as_uri())
            probe = page.evaluate("""() => {
                const svg = document.getElementById('stage');
                const pill = PaperKit.AutoPill(svg, {x: 300, y: 100, text: 'Hi'});
                const w1 = pill.box().width;
                pill.setText('Much longer dynamic pill label');
                const w2 = pill.box().width;
                const tr = pill.textEl.getBoundingClientRect();
                const rr = pill.rect.getBoundingClientRect();
                const pillFits = tr.left >= rr.left && tr.right <= rr.right && tr.top >= rr.top && tr.bottom <= rr.bottom;

                const z1 = PaperKit.el(svg, 'g', {id: 'z1'});
                const z2 = PaperKit.el(svg, 'g', {id: 'z2'});
                const fg = PaperKit.FocusGroup({a: z1, b: z2});
                fg.focus('a', 1);
                const focusA = [parseFloat(z1.getAttribute('opacity')), parseFloat(z2.getAttribute('opacity'))];
                fg.focus('b', 1);
                const focusB = [parseFloat(z1.getAttribute('opacity')), parseFloat(z2.getAttribute('opacity'))];

                const lg = PaperKit.LayerGraph(svg, {
                    x: 100, y: 200, w: 400, h: 250,
                    layers: [2, 1],
                    weights: [[ [0.9], [-0.4] ]],
                });
                const edgeColors = lg.edges.map(e => e.el.getAttribute('stroke'));
                const edgeWidths = lg.edges.map(e => parseFloat(e.el.getAttribute('stroke-width')));
                return {w1, w2, pillFits, focusA, focusB, edgeColors, edgeWidths};
            }""")
        finally:
            browser.close()
    assert probe["w2"] > probe["w1"] and probe["pillFits"] is True, probe
    assert probe["focusA"] == [1.0, 0.22] and probe["focusB"] == [0.22, 1.0], probe
    assert probe["edgeColors"] == ["#1f7a4c", "#c0392b"], probe
    assert probe["edgeWidths"][0] > probe["edgeWidths"][1], probe


def test_scene_lint_strict_warnings_flag(tmp_path):
    scene = tmp_path / "warn_scene.html"
    scene.write_text(
        CLEAN_KIT_SCENE.replace(
            "[0.3] Пять эпох обучения снижают ошибку.",
            "Двадцать пять тысяч эпох обучения.",
        ),
        encoding="utf-8",
    )
    env = _subprocess_env_without_playwright_path(tmp_path)
    normal = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "scene_lint.py"), str(scene), "--json"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert normal.returncode == 0, normal.stdout + normal.stderr
    normal_report = json.loads(normal.stdout)
    assert normal_report["warning_count"] == 1 and normal_report["error_count"] == 0

    strict = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "scene_lint.py"), str(scene), "--strict-warnings", "--json"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert strict.returncode == 1
    strict_report = json.loads(strict.stdout)
    assert strict_report["ok"] is False and strict_report["warning_count"] == 1

