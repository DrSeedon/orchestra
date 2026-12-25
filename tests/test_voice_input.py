"""Focused contract tests for dashboard voice transcription."""

import asyncio
import io
import json
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import Browser

from app.routes import tg


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(tg.router)
    return TestClient(app)


def test_shared_transcriber_reports_missing_key_without_network(tmp_path, monkeypatch):
    from app import transcription

    audio = tmp_path / "voice.webm"
    audio.write_bytes(b"audio")
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)

    result = asyncio.run(transcription.transcribe_audio(str(audio)))

    assert result == ("", "DEEPGRAM_API_KEY is not configured")


def test_transcribe_route_passes_browser_mime_and_cleans_temp_file(monkeypatch):
    seen = {}

    async def duration(path):
        assert Path(path).exists()
        return 3.5

    async def transcribe(path, unique_id, **kwargs):
        seen.update(path=path, unique_id=unique_id, **kwargs)
        assert Path(path).read_bytes() == b"recorded-audio"
        return "надиктованный текст", None

    monkeypatch.setattr(tg, "_audio_duration_seconds", duration)
    monkeypatch.setattr("app.transcription.transcribe_audio", transcribe)

    with _client() as client:
        response = client.post(
            "/api/transcribe",
            files={"audio": ("voice.m4a", b"recorded-audio", "audio/mp4;codecs=mp4a.40.2")},
            data={"session_name": "frontend", "scope": "/repo"},
        )

    assert response.status_code == 200
    assert response.json() == {"text": "надиктованный текст"}
    assert seen["content_type"] == "audio/mp4"
    assert seen["session_name"] == "frontend"
    assert seen["scope"] == "/repo"
    assert seen["unique_id"].startswith("dashboard-")
    assert not Path(seen["path"]).exists()


def test_send_voice_enqueues_the_shared_validated_upload(tmp_path, monkeypatch):
    queued = {}
    target = SimpleNamespace(id="s1", name="worker", scope="/repo")
    monkeypatch.setattr(
        "app.deps.manager", SimpleNamespace(get_by_name=lambda *_args: target),
    )
    monkeypatch.setattr(
        "app.db.dashboard_voice_enqueue",
        lambda *args: queued.setdefault("args", args),
    )
    monkeypatch.setattr(
        tg, "_schedule_dashboard_voice", lambda row: queued.setdefault("row", row),
    )
    monkeypatch.setattr(tg, "UPLOADS_DIR", tmp_path)

    with _client() as client:
        response = client.post(
            "/api/transcribe",
            files={"audio": ("voice.ogg", b"recorded-audio", "audio/ogg")},
            data={"session_name": "worker", "scope": "/repo", "send": "true"},
        )

    assert response.status_code == 200
    assert response.json()["accepted"] is True
    assert queued["args"][1:4] == ("s1", "worker", "/repo")
    assert Path(queued["row"]["path"]).read_bytes() == b"recorded-audio"


def test_transcribe_route_rejects_oversized_and_invalid_duration_before_deepgram(monkeypatch):
    calls = []

    async def transcribe(*args, **kwargs):
        calls.append((args, kwargs))
        return "transcribed long audio", None

    monkeypatch.setattr("app.transcription.transcribe_audio", transcribe)
    monkeypatch.setattr(tg, "VOICE_MAX_BYTES", 4)
    with _client() as client:
        too_large = client.post(
            "/api/transcribe",
            files={"audio": ("voice.webm", b"12345", "audio/webm")},
        )
    assert too_large.status_code == 413
    assert f"max {tg.VOICE_MAX_MB} MB" in too_large.json()["error"]

    monkeypatch.setattr(tg, "VOICE_MAX_BYTES", 100)
    monkeypatch.setattr(tg, "_audio_duration_seconds", lambda path: _async_value(float("nan")))
    with _client() as client:
        non_finite = client.post(
            "/api/transcribe",
            files={"audio": ("voice.webm", b"12345", "audio/webm")},
        )
    assert non_finite.status_code == 400
    assert non_finite.json() == {"error": "audio duration is invalid"}

    monkeypatch.setattr(tg, "_audio_duration_seconds", lambda path: _async_value(0.0))
    with _client() as client:
        zero_dur = client.post(
            "/api/transcribe",
            files={"audio": ("voice.webm", b"12345", "audio/webm")},
        )
    assert zero_dur.status_code == 400
    assert zero_dur.json() == {"error": "audio duration is invalid"}
    assert calls == []

    # Recordings longer than 5 minutes (e.g. 12 min and 60 min) are accepted without 413.
    for long_seconds in (720.0, 3600.0):
        monkeypatch.setattr(tg, "_audio_duration_seconds", lambda path, d=long_seconds: _async_value(d))
        with _client() as client:
            ok = client.post(
                "/api/transcribe",
                files={"audio": ("voice.webm", b"12345", "audio/webm")},
            )
        assert ok.status_code == 200
        assert ok.json() == {"text": "transcribed long audio"}
    assert len(calls) == 2


async def _async_value(value):
    return value


def test_transcribe_route_surfaces_deepgram_and_format_errors(monkeypatch):
    async def duration(path):
        return 1.0

    async def failed(*args, **kwargs):
        return "", "ReadTimeout: upstream stalled"

    monkeypatch.setattr(tg, "_audio_duration_seconds", duration)
    monkeypatch.setattr("app.transcription.transcribe_audio", failed)
    with _client() as client:
        upstream = client.post(
            "/api/transcribe",
            files={"audio": ("voice.webm", b"audio", "audio/webm")},
        )
        unsupported = client.post(
            "/api/transcribe",
            files={"audio": ("voice.bin", b"audio", "application/octet-stream")},
        )

    assert upstream.status_code == 502
    assert upstream.json() == {"error": "transcription failed: ReadTimeout: upstream stalled"}
    assert unsupported.status_code == 415
    assert "unsupported audio type" in unsupported.json()["error"]


def test_ffprobe_reads_actual_audio_duration(tmp_path):
    audio = io.BytesIO()
    with wave.open(audio, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(8000)
        output.writeframes(b"\0\0" * 8000)
    path = tmp_path / "one-second.wav"
    path.write_bytes(audio.getvalue())

    duration = asyncio.run(tg._audio_duration_seconds(str(path)))

    assert 0.99 <= duration <= 1.01


def test_transcribe_route_accepts_chromium_chunked_webm(monkeypatch):
    audio = Path(__file__).parent / "fixtures" / "dashboard_voice_chunked.webm"
    duration = asyncio.run(tg._audio_duration_seconds(str(audio)))
    assert 3.0 <= duration <= 4.0

    seen = {}

    async def transcribe(path, _unique_id, **kwargs):
        seen.update(content=Path(path).read_bytes(), **kwargs)
        return "recorded speech", None

    monkeypatch.setattr("app.transcription.transcribe_audio", transcribe)
    with _client() as client:
        response = client.post(
            "/api/transcribe",
            files={"audio": ("voice.webm", audio.read_bytes(), "audio/webm")},
            data={"session_name": "recording-agent", "scope": "/repo"},
        )

    assert response.status_code == 200
    assert response.json() == {"text": "recorded speech"}
    assert seen["content"] == audio.read_bytes()
    assert seen["content_type"] == "audio/webm"
    assert seen["session_name"] == "recording-agent"
    assert seen["scope"] == "/repo"


def test_voice_upload_streams_in_bounded_chunks_and_cleans_up_on_413(tmp_path, monkeypatch):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(tg, "UPLOADS_DIR", uploads)
    monkeypatch.setattr(tg, "_VOICE_STREAM_CHUNK_BYTES", 4)
    monkeypatch.setattr(tg, "VOICE_MAX_BYTES", 10)

    read_sizes = []
    closed = []

    class FakeUpload:
        content_type = "audio/webm;codecs=opus"

        def __init__(self, payload: bytes):
            self._buf = io.BytesIO(payload)

        async def read(self, size: int = -1) -> bytes:
            read_sizes.append(size)
            return self._buf.read(size)

        async def close(self) -> None:
            closed.append(True)

    # 1. Valid 9-byte upload streams in <= 4-byte chunks and computes exact SHA-256.
    ok_res = asyncio.run(tg._read_voice_upload(FakeUpload(b"abcdefghi")))
    assert isinstance(ok_res, tuple)
    tmp_path_out, ctype, suffix, digest = ok_res
    assert ctype == "audio/webm"
    assert suffix == ".webm"
    assert tmp_path_out.read_bytes() == b"abcdefghi"
    assert len(digest) == 64
    assert all(0 < s <= 4 for s in read_sizes)
    assert closed == [True]
    tmp_path_out.unlink()

    # 2. Oversized 11-byte upload returns 413 with updated MB cap and leaks zero temp files.
    read_sizes.clear()
    closed.clear()
    err_res = asyncio.run(tg._read_voice_upload(FakeUpload(b"0123456789X")))
    assert err_res.status_code == 413
    body = json.loads(err_res.body.decode())
    assert f"max {tg.VOICE_MAX_MB} MB" in body["error"]
    assert all(0 < s <= 4 for s in read_sizes)
    assert closed == [True]
    assert list(uploads.iterdir()) == []

    # 3. Dynamic MB error label reflects monkeypatched VOICE_MAX_BYTES (whole MiB).
    monkeypatch.setattr(tg, "VOICE_MAX_BYTES", 50 * 1024 * 1024)
    assert tg._voice_max_limit_label() == "50 MB"


def test_chat_js_unlimited_timer_and_upload_timeout_node():
    script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("app/static/js/chat.js", "utf8");
if (code.includes("_VOICE_MAX_MS")) throw new Error("_VOICE_MAX_MS must be removed");
const xhrMatch = code.match(/xhr\.open\('POST', '\/api\/transcribe'\);\s*xhr\.timeout\s*=\s*([^;]+);/);
if (!xhrMatch) throw new Error("xhr.timeout assignment not found");
const timeoutVal = vm.runInNewContext(xhrMatch[1], {});
if (timeoutVal !== 600000) throw new Error("Expected 600000ms XHR timeout, got " + timeoutVal);

const fnMatch = code.match(/function _formatVoiceTimer\([\s\S]*?\n\}/);
if (!fnMatch) throw new Error("_formatVoiceTimer not found");
const sandbox = {};
vm.runInNewContext(fnMatch[0], sandbox);
const cases = [
  [0, "0:00"],
  [-5, "0:00"],
  [NaN, "0:00"],
  [59, "0:59"],
  [60, "1:00"],
  [307, "5:07"],
  [375, "6:15"],
  [3599, "59:59"],
  [3600, "1:00:00"],
  [3912, "1:05:12"],
];
for (const [input, expected] of cases) {
  const actual = sandbox._formatVoiceTimer(input);
  if (actual !== expected) throw new Error(`_formatVoiceTimer(${input}) = ${actual}, expected ${expected}`);
}
console.log("VOICE_TIMER_AND_TIMEOUT_OK");
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert "VOICE_TIMER_AND_TIMEOUT_OK" in proc.stdout


@pytest.mark.browser
def test_browser_voice_recording_no_5min_autostop_and_32kbps_fallback(browser: Browser):
    root = Path(__file__).resolve().parents[1]
    page = browser.new_page(viewport={"width": 1024, "height": 700})
    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    html = """<!doctype html><html><body>
      <div class="composer-wrap">
        <div class="composer-row">
          <textarea id="chat-input"></textarea>
          <div class="composer-actions"><button id="send-btn" type="button">Send</button></div>
        </div>
      </div>
    </body></html>"""
    page.route("http://localhost/**", lambda route: route.fulfill(status=200, content_type="text/html", body=html))
    page.route("**/api/transcribe", lambda route: route.fulfill(
        status=200, content_type="application/json", json={"text": "long speech ok"},
    ))
    page.route("**/api/sessions/*/send", lambda route: route.fulfill(
        status=200, content_type="application/json", json={"ok": True},
    ))
    try:
        page.goto("http://localhost/", wait_until="domcontentloaded")
        page.add_script_tag(path=str(root / "app/static/css/vendor/marked.min.js"))
        page.add_script_tag(path=str(root / "app/static/css/vendor/purify.min.js"))
        page.add_script_tag(path=str(root / "app/static/js/i18n.js"))
        page.add_script_tag(path=str(root / "app/static/js/utils.js"))
        page.add_script_tag(path=str(root / "app/static/js/live-activity.js"))
        page.evaluate("""() => {
            window.selectedAgent = 'worker-1';
            window.currentScope = '/repo';
            window.currentSessions = [{name: 'worker-1', scope: '/repo', model: 'gpt-6.2-sol'}];
            window.drafts = {};
            window.pastedImages = [];
            window.clearPastePreview = () => {};
            window.updateInputState = () => {};
            window.showWaitingIndicator = () => {};
            window.removeWaitingIndicator = () => {};
            window.api = async (url, opts) => {
                window.__sentCalls = window.__sentCalls || [];
                window.__sentCalls.push({url, opts});
                return {ok: true};
            };
            window.__recorderCalls = [];
            window.__throwOnBitrate = false;
            window.__rafQueue = [];
            window.requestAnimationFrame = (cb) => {
                window.__rafQueue.push(cb);
                return window.__rafQueue.length;
            };
            window.cancelAnimationFrame = () => {};
            Object.defineProperty(navigator, 'mediaDevices', {
                configurable: true,
                value: {
                    getUserMedia: async () => ({getTracks: () => [{stop() {}}]}),
                },
            });
            class FakeAudioContext {
                createMediaStreamSource() { return {connect() {}}; }
                createAnalyser() {
                    return {
                        fftSize: 256,
                        getByteTimeDomainData(arr) { arr.fill(128); arr[0] = 200; },
                    };
                }
                close() { return Promise.resolve(); }
            }
            class FakeMediaRecorder {
                static isTypeSupported(t) { return t === 'audio/ogg;codecs=opus'; }
                constructor(_stream, options) {
                    window.__recorderCalls.push(options ? {...options} : null);
                    if (window.__throwOnBitrate && options && 'audioBitsPerSecond' in options) {
                        throw new TypeError('unsupported bitrate option');
                    }
                    this.mimeType = options?.mimeType || 'audio/ogg;codecs=opus';
                    this.state = 'inactive';
                    this.listeners = {};
                }
                addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
                start(timeslice) {
                    this.timeslice = timeslice;
                    this.state = 'recording';
                }
                stop() {
                    this.state = 'inactive';
                    for (const fn of (this.listeners.dataavailable || [])) {
                        fn({data: new Blob(['OggS-test'], {type: this.mimeType})});
                    }
                    for (const fn of (this.listeners.stop || [])) fn();
                }
            }
            window.AudioContext = FakeAudioContext;
            window.MediaRecorder = FakeMediaRecorder;
        }""")
        page.add_script_tag(path=str(root / "app/static/js/chat.js"))
        page.evaluate("initVoiceInput()")
        page.wait_for_function("() => Boolean(document.getElementById('voice-btn'))")

        # 1. Start recording: verify 32000 bps requested and recording continues past 5 min and 1 hour.
        page.locator("#voice-btn").click()
        page.wait_for_function("() => _voiceRecorder && _voiceRecorder.state === 'recording'")
        state_over_5m = page.evaluate("""() => {
            _voiceStartedAt = 1000;
            _voiceLastFrame = 0;
            _drawVoiceLevel(1000 + 375 * 1000);  // 6:15 (> 5 minutes)
            const t615 = document.getElementById('voice-timer').textContent;
            const recAt615 = _voiceRecorder && _voiceRecorder.state;
            _drawVoiceLevel(1000 + 3912 * 1000); // 1:05:12 (> 1 hour)
            const t105 = document.getElementById('voice-timer').textContent;
            const recAt105 = _voiceRecorder && _voiceRecorder.state;
            return {
                t615, recAt615, t105, recAt105,
                timeslice: _voiceRecorder?.timeslice,
                calls: window.__recorderCalls,
            };
        }""")
        assert state_over_5m["t615"] == "6:15"
        assert state_over_5m["recAt615"] == "recording"
        assert state_over_5m["t105"] == "1:05:12"
        assert state_over_5m["recAt105"] == "recording"
        assert state_over_5m["timeslice"] == 1000
        assert state_over_5m["calls"] == [{"mimeType": "audio/ogg;codecs=opus", "audioBitsPerSecond": 32000}]

        # Explicit user click stops recording and sends.
        page.locator("#voice-btn").click()
        page.wait_for_function("() => !_voiceRecorder && (window.__sentCalls || []).length === 1")

        # 2. Fallback when MediaRecorder throws on audioBitsPerSecond.
        page.evaluate("() => { window.__throwOnBitrate = true; window.__recorderCalls = []; }")
        page.locator("#voice-btn").click()
        page.wait_for_function("() => _voiceRecorder && _voiceRecorder.state === 'recording'")
        fallback_calls = page.evaluate("() => window.__recorderCalls")
        assert fallback_calls == [
            {"mimeType": "audio/ogg;codecs=opus", "audioBitsPerSecond": 32000},
            {"mimeType": "audio/ogg;codecs=opus"},
        ]
        page.locator("#voice-cancel-btn").click()
        page.wait_for_function("() => !_voiceRecorder")
        assert page_errors == []
    finally:
        page.close()
