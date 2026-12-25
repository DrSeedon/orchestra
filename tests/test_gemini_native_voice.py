from __future__ import annotations

import asyncio
import base64
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.testclient import TestClient

from app import acp_mux, backend_antigravity, db, native_voice, transcription
from app.main import app as fastapi_app
from app.models import supports_native_audio_input
from app.routes import tg as tg_routes


class TestSupportsNativeAudioInput:
    def test_gemini_antigravity_models_and_aliases(self):
        for target in (
            "antigravity/gemini-4-neon-high",
            "antigravity/gemini-4-neon-medium",
            "antigravity/gemini-4-carbon",
            "antigravity/gemini-4-hydrogen-high",
            "antigravity/gemini-4-argon-high",
            "agy-neon",
            "agy-neon-high",
            "agy-carbon",
            "agy-hydrogen",
            "agy-argon",
            "agy-flash",
            "agy-pro",
            SimpleNamespace(model="agy-neon-high"),
            {"model": "antigravity/gemini-4-carbon"},
        ):
            assert supports_native_audio_input(target) is True, f"Expected True for {target}"

    def test_hub_gemini_active_models_and_aliases(self, monkeypatch):
        monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", raising=False)
        for target in (
            "hub-gemini-4-neon",
            "hubneon",
            "HUB-GEMINI-4-NEON",
            "hub-gemini-4-hydrogen",
            "hubhydrogen",
            "  HubHydrogen  ",
            SimpleNamespace(model="hub-gemini-4-neon"),
            SimpleNamespace(model="hubneon"),
            SimpleNamespace(model="hub-gemini-4-hydrogen"),
            SimpleNamespace(model="hubhydrogen"),
            {"model": "hub-gemini-4-neon"},
            {"model": "hubneon"},
            {"model": "hub-gemini-4-hydrogen"},
            {"model": "hubhydrogen"},
        ):
            assert supports_native_audio_input(target) is True, f"Expected True for {target}"

    def test_hub_astra_63_has_native_audio(self):
        for model in ("hub-gpt-6.3-astra", "hubastra", "hubastra63"):
            assert supports_native_audio_input(model) is True

    def test_unsupported_and_missing_model_false(self):
        for target in (
            None,
            "",
            SimpleNamespace(name="orch", scope="/scope"),
            SimpleNamespace(model=""),
            "gpt-6.2-sol",
            "gpt-6-luna",
            "claude-opus-5-5",
            "agy-opus",
            "agy-sonnet",
            "agy-gptoss",
            "hubargon",
            "hub-gemini-4-argon",
            "hubcarbon",
            "hub-gemini-4-carbon",
            "hub-gpt-6.2-sol",
            "hubsol",
            "hub-gpt-6.2-astra",
            "hubastra62",
            "hub-claude-opus-5-5",
            "hubopus",
            "hub-claude-sonnet-5-5",
            "hubsonnet",
            "hub-grok-4.7",
            "gemini-web",
            SimpleNamespace(model="hub-gpt-6.2-sol"),
            {"model": "hub-claude-opus-5-5"},
        ):
            assert supports_native_audio_input(target) is False, f"Expected False for {target}"


class TestNativeVoiceHelpers:
    def test_extract_and_build_inline_audio_blocks(self, tmp_path):
        uploads = tmp_path / "uploads"
        uploads.mkdir()
        ogg = uploads / "voice-1.ogg"
        ogg.write_bytes(b"OggS-fake-audio")
        other = tmp_path / "outside.ogg"
        other.write_bytes(b"outside")
        wav = uploads / "not-ogg.wav"
        wav.write_bytes(b"RIFF")

        tag = native_voice.format_native_voice_tag(ogg, 7, source="voice")
        assert str(ogg) in tag
        assert "read_file" in tag

        mixed = f"{tag}\n[voice: {other}]\n[voice: {wav}]\nhello"
        paths = native_voice.extract_native_voice_paths(mixed, uploads)
        assert paths == [ogg.resolve()]

        blocks = native_voice.build_inline_audio_blocks(mixed, uploads)
        assert len(blocks) == 1
        assert blocks[0]["type"] == "audio"
        assert blocks[0]["mimeType"] == "audio/ogg"
        assert base64.b64decode(blocks[0]["data"]) == b"OggS-fake-audio"

    def test_extract_respects_size_limit(self, tmp_path):
        uploads = tmp_path / "uploads"
        uploads.mkdir()
        ogg = uploads / "big.ogg"
        ogg.write_bytes(b"x" * 100)
        tag = native_voice.format_native_voice_tag(ogg, source="dashboard")
        assert native_voice.extract_native_voice_paths(tag, uploads, max_bytes=50) == []


class TestBackendAntigravityInlineAudio:
    def test_inline_audio_block_builder_matches_backend_condition(self, tmp_path):
        uploads = tmp_path / "uploads"
        uploads.mkdir()
        ogg = uploads / "msg.ogg"
        ogg.write_bytes(b"OggS-inline")
        tag = native_voice.format_native_voice_tag(ogg, 3, source="dashboard")

        backend = backend_antigravity.AntigravityBackend.__new__(backend_antigravity.AntigravityBackend)
        backend._owner = SimpleNamespace(capabilities={"promptCapabilities": {"audio": True}})
        backend.model = "gemini-4-neon-high"

        blocks = [{"type": "text", "text": tag}]
        prompt_caps = (getattr(backend._owner, "capabilities", None) or {}).get("promptCapabilities") or {}
        if prompt_caps.get("audio") and backend.model.startswith("gemini-"):
            blocks.extend(native_voice.build_inline_audio_blocks(tag, uploads))
        assert len(blocks) == 2
        assert blocks[1]["type"] == "audio"
        assert blocks[1]["mimeType"] == "audio/ogg"
        assert base64.b64decode(blocks[1]["data"]) == b"OggS-inline"

    @pytest.mark.parametrize(
        "hub_model,expected_underlying",
        [
            ("hub-gemini-4-neon", "gemini-4-neon-high"),
            ("hub-gemini-4-hydrogen", "gemini-4-hydrogen-high"),
            ("hub-gemini-4-helium", "gemini-helium-high"),
        ],
    )
    def test_hub_gemini_direct_relay_resolves_gemini_model_and_attaches_inline_audio(
        self, tmp_path, monkeypatch, hub_model, expected_underlying,
    ):
        monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
        monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
        uploads = tmp_path / "uploads"
        uploads.mkdir()
        ogg = uploads / "relay-msg.ogg"
        ogg.write_bytes(b"OggS-hub-relay-inline")
        tag = native_voice.format_native_voice_tag(ogg, 4, source="dashboard")

        ctx = SimpleNamespace(
            model=hub_model,
            effort=None,
            profile="",
            cwd=str(tmp_path),
            system_prompt="",
            mcp_servers={},
            context_limit=1_000_000,
            resume_session_id=None,
        )
        backend = backend_antigravity.AntigravityBackend(ctx)
        assert backend._relay_spec is not None
        assert backend.model == expected_underlying
        assert backend.model.startswith("gemini-")
        assert acp_mux.MODEL.fullmatch(backend.model) is not None

        backend._owner = SimpleNamespace(capabilities={"promptCapabilities": {"audio": True}})
        blocks = [{"type": "text", "text": tag}]
        prompt_caps = (getattr(backend._owner, "capabilities", None) or {}).get("promptCapabilities") or {}
        if prompt_caps.get("audio") and backend.model.startswith("gemini-"):
            blocks.extend(native_voice.build_inline_audio_blocks(tag, uploads))
        assert len(blocks) == 2
        assert blocks[1]["type"] == "audio"
        assert blocks[1]["mimeType"] == "audio/ogg"
        assert base64.b64decode(blocks[1]["data"]) == b"OggS-hub-relay-inline"
        acp_mux._validate_prompt(blocks)


def _tg_msg(**extra):
    base = {
        "chat": SimpleNamespace(id=123),
        "from_user": SimpleNamespace(id=1, first_name="Максим", last_name=None, username="maxim", is_bot=False),
        "caption": None,
        "forward_from": None,
        "forward_from_chat": None,
        "forward_sender_name": None,
        "forward_origin": None,
        "reply_to_message": None,
    }
    base.update(extra)
    return SimpleNamespace(**base)


class TestTgBridgeNativeVoice:
    @pytest.mark.parametrize(
        "model",
        [
            "agy-neon-high",
            "antigravity/gemini-4-neon-medium",
            "hub-gemini-4-neon",
            "hub-gemini-4-hydrogen",
        ],
    )
    def test_handle_voice_skips_deepgram_for_gemini(self, tmp_path, model):
        import app.tg_bridge as tg_bridge

        session = SimpleNamespace(name="gemini-agent", scope="/scope", model=model)
        audio_file = tmp_path / "voice.ogg"
        audio_file.write_bytes(b"OggS-tg")

        msg = _tg_msg(voice=SimpleNamespace(file_id="fid-1", file_unique_id="u-1", duration=5))

        with (
            patch.object(tg_bridge, "_resolve_orch", new=AsyncMock(return_value=("gemini-agent", session))),
            patch.object(tg_bridge, "_media_name", return_value="voice.ogg") as mock_name,
            patch.object(tg_bridge, "_download_file", new=AsyncMock(return_value=str(audio_file))),
            patch.object(tg_bridge, "_transcribe_audio", new=AsyncMock(side_effect=AssertionError("Deepgram must not be called"))),
            patch.object(tg_bridge, "_register_media", new=AsyncMock(return_value="m1")),
            patch.object(tg_bridge, "_resolve_media", new=AsyncMock()) as mock_resolve,
        ):
            asyncio.run(tg_bridge.handle_voice(msg))
            mock_name.assert_called_once()
            assert mock_name.call_args[0][1] == ".ogg"
            mock_resolve.assert_awaited_once()
            resolved_text = mock_resolve.call_args[0][1]
            expected_tag = native_voice.format_native_voice_tag(str(audio_file), 5, source="voice")
            assert expected_tag in resolved_text
            assert ".ogg" in resolved_text
            assert "read_file" in resolved_text

    @pytest.mark.parametrize(
        "model",
        [
            "hub-gpt-6.2-sol",
            "hub-claude-opus-5-5",
        ],
    )
    def test_handle_voice_calls_deepgram_for_non_gemini_hub_models(self, tmp_path, model):
        import app.tg_bridge as tg_bridge

        session = SimpleNamespace(name="non-gemini-agent", scope="/scope", model=model)
        audio_file = tmp_path / "voice.ogg"
        audio_file.write_bytes(b"OggS-tg")

        msg = _tg_msg(voice=SimpleNamespace(file_id="fid-2", file_unique_id="u-2", duration=5))

        with (
            patch.object(tg_bridge, "_resolve_orch", new=AsyncMock(return_value=("non-gemini-agent", session))),
            patch.object(tg_bridge, "_media_name", return_value="voice.ogg"),
            patch.object(tg_bridge, "_download_file", new=AsyncMock(return_value=str(audio_file))),
            patch.object(tg_bridge, "_transcribe_audio", new=AsyncMock(return_value=("привет от дипграма", None))) as mock_tr,
            patch.object(tg_bridge, "_register_media", new=AsyncMock(return_value="m-non-gem")),
            patch.object(tg_bridge, "_resolve_media", new=AsyncMock()) as mock_resolve,
        ):
            asyncio.run(tg_bridge.handle_voice(msg))
            mock_tr.assert_awaited_once_with(
                str(audio_file),
                "u-2",
                session_name="non-gemini-agent",
                scope="/scope",
            )
            mock_resolve.assert_awaited_once()
            resolved_text = mock_resolve.call_args[0][1]
            assert f"[voice: {audio_file} | привет от дипграма]" in resolved_text
            assert "read_file" not in resolved_text

    @pytest.mark.parametrize(
        "model",
        [
            "antigravity/gemini-4-carbon",
            "antigravity/gemini-4-neon-medium",
            "hub-gemini-4-neon",
            "hub-gemini-4-hydrogen",
        ],
    )
    def test_handle_video_note_skips_deepgram_for_gemini(self, tmp_path, model):
        import app.tg_bridge as tg_bridge

        session = SimpleNamespace(name="gemini-agent", scope="/scope", model=model)
        video_file = tmp_path / "vnote.mp4"
        video_file.write_bytes(b"mp4-bytes")

        msg = _tg_msg(video_note=SimpleNamespace(file_id="fid-vn", file_unique_id="u-vn", duration=9))

        class FakeProc:
            returncode = 0
            async def communicate(self):
                return (b"", b"")

        async def fake_exec(*cmd, **kw):
            Path(cmd[-1]).write_bytes(b"OggS-extracted")
            return FakeProc()

        with (
            patch.object(tg_bridge, "_resolve_orch", new=AsyncMock(return_value=("gemini-agent", session))),
            patch.object(tg_bridge, "_media_name", return_value="vnote.mp4"),
            patch.object(tg_bridge, "_download_file", new=AsyncMock(return_value=str(video_file))),
            patch.object(tg_bridge.asyncio, "create_subprocess_exec", side_effect=fake_exec),
            patch.object(tg_bridge, "_transcribe_audio", new=AsyncMock(side_effect=AssertionError("Deepgram must not be called"))),
            patch.object(tg_bridge, "_register_media", new=AsyncMock(return_value="m2")),
            patch.object(tg_bridge, "_resolve_media", new=AsyncMock()) as mock_resolve,
        ):
            asyncio.run(tg_bridge.handle_video_note(msg))
            mock_resolve.assert_awaited_once()
            resolved_text = mock_resolve.call_args[0][1]
            expected_audio = str(video_file).replace(".mp4", ".ogg")
            expected_tag = native_voice.format_native_voice_tag(
                expected_audio, 9, source="video_note", companion_video=str(video_file),
            )
            assert expected_tag in resolved_text
            assert ".ogg" in resolved_text
            assert "read_file" in resolved_text

    @pytest.mark.parametrize(
        "model",
        [
            "agy-hydrogen",
            "antigravity/gemini-4-neon-medium",
            "hub-gemini-4-neon",
            "hub-gemini-4-hydrogen",
        ],
    )
    def test_handle_audio_prompts_native_read_for_gemini(self, tmp_path, model):
        import app.tg_bridge as tg_bridge

        session = SimpleNamespace(name="gemini-agent", scope="/scope", model=model)
        audio_file = tmp_path / "track.mp3"
        audio_file.write_bytes(b"mp3-bytes")
        msg = _tg_msg(audio=SimpleNamespace(file_id="fid-aud", file_unique_id="u-aud", file_name="track.mp3", duration=12))

        with (
            patch.object(tg_bridge, "_resolve_orch", new=AsyncMock(return_value=("gemini-agent", session))),
            patch.object(tg_bridge, "_media_name", return_value="track.mp3"),
            patch.object(tg_bridge, "_download_file", new=AsyncMock(return_value=str(audio_file))),
            patch.object(tg_bridge, "_send_to_agent", new=AsyncMock()) as mock_send,
        ):
            asyncio.run(tg_bridge.handle_audio(msg))
            mock_send.assert_awaited_once()
            sent_text = mock_send.call_args[0][2]
            expected_tag = native_voice.format_native_voice_tag(
                str(audio_file), 12, source="audio", filename="track.mp3",
            )
            assert expected_tag in sent_text
            assert str(audio_file) in sent_text
            assert "read_file" in sent_text


class TestDashboardVoiceNativeGemini:
    @pytest.mark.parametrize(
        "model",
        [
            "agy-neon-high",
            "antigravity/gemini-4-neon-medium",
            "hub-gemini-4-neon",
            "hub-gemini-4-hydrogen",
        ],
    )
    def test_transcribe_upload_gemini_skips_deepgram_without_key(self, tmp_path, monkeypatch, model):
        from app import deps

        uploads = tmp_path / "uploads"
        uploads.mkdir()
        monkeypatch.setattr(tg_routes, "UPLOADS_DIR", uploads)
        monkeypatch.setattr(transcription, "DEEPGRAM_API_KEY", "", raising=False)
        monkeypatch.setattr(tg_routes, "_audio_duration_seconds", AsyncMock(return_value=4.2))

        gem_session = SimpleNamespace(name="gem-1", scope="/s", model=model)
        monkeypatch.setattr(deps.manager, "get_by_name", lambda name, scope: gem_session if name == "gem-1" else None)

        async def fake_conv(src, dst):
            Path(dst).write_bytes(b"OggS-conv")
            return Path(dst)

        with (
            patch.object(transcription, "transcribe_audio", new=AsyncMock(side_effect=AssertionError("Deepgram must not be called"))),
            patch.object(tg_routes, "convert_to_ogg_opus", side_effect=fake_conv),
            patch("app.tg_bridge._cleanup_uploads", lambda: None),
        ):
            with TestClient(fastapi_app) as client:
                resp = client.post(
                    "/api/transcribe",
                    data={"send": "false", "session_name": "gem-1", "scope": "/s"},
                    files={"audio": ("mic.webm", b"webm-bytes", "audio/webm")},
                )
        assert resp.status_code == 200
        body = resp.json()
        assert body["native_audio"] is True
        assert body["url"].startswith("/uploads/")
        assert body["url"].endswith(".ogg")
        assert Path(body["path"]).exists()
        assert body["text"] == native_voice.format_native_voice_tag(body["path"], 4.2, source="dashboard")
        assert "read_file" in body["text"]

    @pytest.mark.parametrize(
        "model",
        [
            "hub-gpt-6.2-sol",
            "hub-claude-opus-5-5",
        ],
    )
    def test_transcribe_upload_non_gemini_hub_models_use_deepgram(self, tmp_path, monkeypatch, model):
        from app import deps

        uploads = tmp_path / "uploads"
        uploads.mkdir()
        monkeypatch.setattr(tg_routes, "UPLOADS_DIR", uploads)
        monkeypatch.setattr(tg_routes, "_audio_duration_seconds", AsyncMock(return_value=4.2))

        non_gem_session = SimpleNamespace(name="hub-1", scope="/s", model=model)
        monkeypatch.setattr(deps.manager, "get_by_name", lambda name, scope: non_gem_session if name == "hub-1" else None)

        with patch.object(
            transcription, "transcribe_audio", new=AsyncMock(return_value=("текст через дипграм", None)),
        ) as mock_tr:
            with TestClient(fastapi_app) as client:
                resp = client.post(
                    "/api/transcribe",
                    data={"send": "false", "session_name": "hub-1", "scope": "/s"},
                    files={"audio": ("mic.webm", b"webm-bytes", "audio/webm")},
                )
        assert resp.status_code == 200
        assert resp.json() == {"text": "текст через дипграм"}
        mock_tr.assert_awaited_once()
        assert list(uploads.glob("*.ogg")) == []

    @pytest.mark.parametrize(
        "model",
        [
            "antigravity/gemini-4-carbon",
            "antigravity/gemini-4-neon-medium",
            "hub-gemini-4-neon",
            "hub-gemini-4-hydrogen",
        ],
    )
    def test_process_dashboard_voice_gemini_keeps_ogg_and_skips_deepgram(self, tmp_path, monkeypatch, model):
        from app import deps

        uploads = tmp_path / "uploads"
        uploads.mkdir()
        src = uploads / "dash-raw.webm"
        src.write_bytes(b"webm-raw")
        monkeypatch.setattr(tg_routes, "UPLOADS_DIR", uploads)
        monkeypatch.setattr(tg_routes, "_audio_duration_seconds", AsyncMock(return_value=6.0))

        gem_session = SimpleNamespace(id="sid-1", name="gem-1", scope="/s", model=model)
        sent = []
        row = {
            "voice_id": "v-1",
            "session_id": "sid-1",
            "session_name": "gem-1",
            "scope": "/s",
            "path": str(src),
            "content_type": "audio/webm",
        }
        statuses = []
        monkeypatch.setattr(deps.manager, "ensure_loaded_by_id", AsyncMock(return_value=gem_session))
        monkeypatch.setattr(deps.manager, "send", AsyncMock(side_effect=lambda sid, msg, **kw: sent.append(msg)))
        monkeypatch.setattr(db, "dashboard_voice_mark_running", lambda vid: statuses.append(("running", vid)))
        monkeypatch.setattr(db, "dashboard_voice_mark_sent", lambda vid: statuses.append(("sent", vid)))
        monkeypatch.setattr(db, "dashboard_voice_mark_failed", lambda vid, err: statuses.append(("failed", vid, err)))
        monkeypatch.setattr(db, "voice_cost_add", MagicMock(side_effect=AssertionError("voice_cost_add must not be called")))

        async def fake_conv(s, d):
            Path(d).write_bytes(b"OggS-kept")
            return Path(d)

        with (
            patch.object(transcription, "transcribe_audio", new=AsyncMock(side_effect=AssertionError("Deepgram must not be called"))),
            patch.object(tg_routes, "convert_to_ogg_opus", side_effect=fake_conv),
            patch("app.tg_bridge._cleanup_uploads", lambda: None),
        ):
            asyncio.run(tg_routes._process_dashboard_voice(row))

        expected_ogg = uploads / "dashboard-voice-v-1.ogg"
        assert len(sent) == 1
        assert sent[0] == native_voice.format_native_voice_tag(expected_ogg, 6.0, source="dashboard")
        assert ".ogg" in sent[0]
        assert "read_file" in sent[0]
        assert expected_ogg.exists()
        assert not src.exists()
        assert ("sent", "v-1") in statuses

    @pytest.mark.parametrize(
        "model",
        [
            "hub-gpt-6.2-sol",
            "hub-claude-opus-5-5",
        ],
    )
    def test_process_dashboard_voice_non_gemini_hub_models_use_deepgram(self, tmp_path, monkeypatch, model):
        from app import deps

        uploads = tmp_path / "uploads"
        uploads.mkdir()
        src = uploads / "dash-raw.webm"
        src.write_bytes(b"webm-raw")
        monkeypatch.setattr(tg_routes, "UPLOADS_DIR", uploads)
        monkeypatch.setattr(tg_routes, "_audio_duration_seconds", AsyncMock(return_value=6.0))

        non_gem_session = SimpleNamespace(id="sid-2", name="hub-1", scope="/s", model=model)
        sent = []
        row = {
            "voice_id": "v-2",
            "session_id": "sid-2",
            "session_name": "hub-1",
            "scope": "/s",
            "path": str(src),
            "content_type": "audio/webm",
        }
        statuses = []
        monkeypatch.setattr(deps.manager, "ensure_loaded_by_id", AsyncMock(return_value=non_gem_session))
        monkeypatch.setattr(deps.manager, "send", AsyncMock(side_effect=lambda sid, msg, **kw: sent.append(msg)))
        monkeypatch.setattr(db, "dashboard_voice_mark_running", lambda vid: statuses.append(("running", vid)))
        monkeypatch.setattr(db, "dashboard_voice_mark_sent", lambda vid: statuses.append(("sent", vid)))
        monkeypatch.setattr(db, "dashboard_voice_mark_failed", lambda vid, err: statuses.append(("failed", vid, err)))

        with patch.object(
            transcription, "transcribe_audio", new=AsyncMock(return_value=("расшифровка для не-gemini", None)),
        ) as mock_tr:
            asyncio.run(tg_routes._process_dashboard_voice(row))

        mock_tr.assert_awaited_once()
        assert sent == ["расшифровка для не-gemini"]
        assert not src.exists()
        assert list(uploads.glob("*.ogg")) == []
        assert ("sent", "v-2") in statuses


class TestFrontendChatNativeVoice:
    def test_chat_js_extract_native_voice_badges(self):
        voice_tag = native_voice.format_native_voice_tag(
            "/home/exampleuser/orchestra/data/uploads/dashboard-voice-1.ogg", 5, source="voice"
        )
        vnote_tag = native_voice.format_native_voice_tag(
            "/home/exampleuser/orchestra/data/uploads/vn-1.ogg", 9,
            source="video_note", companion_video="/home/exampleuser/orchestra/data/uploads/vn-1.mp4",
        )
        audio_tag = native_voice.format_native_voice_tag(
            "/home/exampleuser/orchestra/data/uploads/track.mp3", 12,
            source="audio", filename="track.mp3",
        )
        payload = json.dumps({
            "voice": f"{voice_tag}\nпроверь текст",
            "vnote": vnote_tag,
            "audio": audio_tag,
        })
        script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("app/static/js/chat.js", "utf8");
const sandbox = {{
  window: {{}},
  document: {{ getElementById: () => null, querySelector: () => null, createElement: () => ({{}}) }},
  navigator: {{}},
  localStorage: {{ getItem: () => null, setItem: () => {{}} }},
  T: (k) => k,
}};
const fnMatch = code.match(/function _nativeVoiceAudioSrc[\\s\\S]*?\\n\\}}\\n\\nfunction _extractNativeVoiceBadges[\\s\\S]*?\\n\\}}/);
if (!fnMatch) throw new Error("Functions not found in chat.js");
vm.runInNewContext(fnMatch[0], sandbox);
const input = {payload};
const out = {{
  src: sandbox._nativeVoiceAudioSrc("/home/exampleuser/orchestra/data/uploads/dashboard-voice-1.ogg"),
  voice: sandbox._extractNativeVoiceBadges(input.voice),
  vnote: sandbox._extractNativeVoiceBadges(input.vnote),
  audio: sandbox._extractNativeVoiceBadges(input.audio),
}};
console.log(JSON.stringify(out));
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        data = json.loads(proc.stdout.strip())
        assert data["src"] == "/uploads/dashboard-voice-1.ogg"
        assert len(data["voice"]["items"]) == 1
        assert data["voice"]["items"][0]["audioPath"] == "/home/exampleuser/orchestra/data/uploads/dashboard-voice-1.ogg"
        assert data["voice"]["cleanText"] == "проверь текст"
        assert len(data["vnote"]["items"]) == 1
        assert data["vnote"]["items"][0]["audioPath"] == "/home/exampleuser/orchestra/data/uploads/vn-1.ogg"
        assert len(data["audio"]["items"]) == 1
        assert data["audio"]["items"][0]["audioPath"] == "/home/exampleuser/orchestra/data/uploads/track.mp3"

    def test_convert_to_ogg_opus_remux_fast_path_and_libopus_fallback(self, tmp_path):
        import io
        import wave

        chunked_webm = Path(__file__).parent / "fixtures" / "dashboard_voice_chunked.webm"
        remux_dst = tmp_path / "remuxed.ogg"

        cmds = []
        real_exec = asyncio.create_subprocess_exec

        async def spy_exec(*args, **kwargs):
            cmds.append(args)
            return await real_exec(*args, **kwargs)

        with patch.object(native_voice.asyncio, "create_subprocess_exec", side_effect=spy_exec):
            out = asyncio.run(native_voice.convert_to_ogg_opus(chunked_webm, remux_dst))
        assert out == remux_dst
        assert remux_dst.is_file() and remux_dst.stat().st_size > 0
        assert len(cmds) == 1
        assert "-c:a" in cmds[0] and "copy" in cmds[0]
        assert "libopus" not in cmds[0]
        dur_ogg = asyncio.run(tg_routes._audio_duration_seconds(str(remux_dst)))
        assert 3.0 <= dur_ogg <= 4.0

        # Non-Opus .wav must fail stream copy cleanly and fall back to libopus.
        wav_buf = io.BytesIO()
        with wave.open(wav_buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(b"\0\0" * 4000)
        wav_src = tmp_path / "pcm.wav"
        wav_src.write_bytes(wav_buf.getvalue())
        fallback_dst = tmp_path / "fallback.ogg"
        cmds.clear()
        with patch.object(native_voice.asyncio, "create_subprocess_exec", side_effect=spy_exec):
            out_fb = asyncio.run(native_voice.convert_to_ogg_opus(wav_src, fallback_dst))
        assert out_fb == fallback_dst
        assert fallback_dst.is_file() and fallback_dst.stat().st_size > 0
        assert len(cmds) == 2
        assert "-c:a" in cmds[0] and "copy" in cmds[0]
        assert "-acodec" in cmds[1] and "libopus" in cmds[1]

    def test_transcribe_upload_gemini_checks_duration_after_ogg_conversion(self, tmp_path, monkeypatch):
        from app import deps

        uploads = tmp_path / "uploads"
        uploads.mkdir()
        monkeypatch.setattr(tg_routes, "UPLOADS_DIR", uploads)
        monkeypatch.setattr(transcription, "DEEPGRAM_API_KEY", "", raising=False)

        gem_session = SimpleNamespace(name="gem-1", scope="/s", model="antigravity/gemini-4-neon-medium")
        monkeypatch.setattr(deps.manager, "get_by_name", lambda name, scope: gem_session if name == "gem-1" else None)

        seen_paths = []
        real_duration = tg_routes._audio_duration_seconds

        async def spy_duration(path):
            seen_paths.append(str(path))
            return await real_duration(path)

        monkeypatch.setattr(tg_routes, "_audio_duration_seconds", spy_duration)
        chunked_webm = (Path(__file__).parent / "fixtures" / "dashboard_voice_chunked.webm").read_bytes()

        with (
            patch.object(transcription, "transcribe_audio", new=AsyncMock(side_effect=AssertionError("Deepgram must not be called"))),
            patch("app.tg_bridge._cleanup_uploads", lambda: None),
        ):
            with TestClient(fastapi_app) as client:
                resp = client.post(
                    "/api/transcribe",
                    data={"send": "false", "session_name": "gem-1", "scope": "/s"},
                    files={"audio": ("mic.webm", chunked_webm, "audio/webm")},
                )
        assert resp.status_code == 200
        body = resp.json()
        assert body["native_audio"] is True
        assert seen_paths == [body["path"]]
        assert body["path"].endswith(".ogg")
        assert 3 <= body["duration"] <= 4
        assert body["parts"] == [{
            "path": body["path"],
            "url": body["url"],
            "duration": body["duration"],
        }]

        # Invalid duration (<= 0) after conversion deletes the newly created .ogg file and returns 400.
        monkeypatch.setattr(tg_routes, "_audio_duration_seconds", AsyncMock(return_value=0.0))
        with (
            patch.object(transcription, "transcribe_audio", new=AsyncMock(side_effect=AssertionError("Deepgram must not be called"))),
            patch("app.tg_bridge._cleanup_uploads", lambda: None),
        ):
            with TestClient(fastapi_app) as client:
                resp_bad = client.post(
                    "/api/transcribe",
                    data={"send": "false", "session_name": "gem-1", "scope": "/s"},
                    files={"audio": ("mic.webm", chunked_webm, "audio/webm")},
                )
        assert resp_bad.status_code == 400
        assert len(list(uploads.glob("dashboard-voice-*.ogg"))) == 1

    def test_chat_js_native_audio_skips_transcribing_labels(self):
        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("app/static/js/chat.js", "utf8");
const i18nCode = fs.readFileSync("app/static/js/i18n.js", "utf8");
const i18nSandbox = {
  window: {},
  document: { documentElement: {}, readyState: "loading", addEventListener() {}, getElementById: () => null },
  localStorage: { getItem: () => "ru", setItem() {} },
};
i18nSandbox.window = i18nSandbox;
vm.runInNewContext(i18nCode, i18nSandbox);
const I18N_RU = i18nSandbox.orchDict;

function makeEl() {
  return {
    dataset: {},
    style: { setProperty() {} },
    hidden: false,
    disabled: false,
    textContent: "",
    setAttribute() {},
  };
}
const els = {
  "#voice-draft": makeEl(),
  "#voice-draft-label": makeEl(),
  "#voice-retry-btn": makeEl(),
  "#voice-delete-btn": makeEl(),
  "#voice-controls": makeEl(),
  "#voice-btn": makeEl(),
  "#voice-state-label": makeEl(),
  "#voice-cancel-btn": makeEl(),
  ".voice-progress": makeEl(),
  "#voice-progress-bar": makeEl(),
  "#ai-model": { textContent: "" },
};
let xhrInstances = [];
class FakeXHR {
  constructor() {
    this.listeners = {};
    this.upload = { listeners: {}, addEventListener: (k, fn) => { (this.upload.listeners[k] ||= []).push(fn); } };
    xhrInstances.push(this);
  }
  addEventListener(k, fn) { (this.listeners[k] ||= []).push(fn); }
  open() {}
  send() {}
}
const sandbox = {
  $: (sel) => els[sel] || null,
  document: { querySelector: (sel) => els[sel] || null },
  FormData: class { append() {} },
  XMLHttpRequest: FakeXHR,
  MediaRecorder: { isTypeSupported: (t) => t === "audio/ogg;codecs=opus" || t === "audio/webm;codecs=opus" },
  T: (k, vars) => {
    let s = I18N_RU[k] || k;
    if (vars) for (const [vk, vv] of Object.entries(vars)) s = s.replace("{" + vk + "}", vv);
    return s;
  },
  currentSessions: [
    { name: "gem-1", scope: "/s", model: "antigravity/gemini-4-neon-medium" },
    { name: "hub-neon-1", scope: "/s", model: "hub-gemini-4-neon" },
    { name: "hub-hydro-1", scope: "/s", model: "hub-gemini-4-hydrogen" },
    { name: "hub-argon-1", scope: "/s", model: "hub-gemini-4-argon" },
    { name: "hub-sol-1", scope: "/s", model: "hub-gpt-6.2-sol" },
    { name: "codex-1", scope: "/s", model: "gpt-6.2-sol" },
  ],
  selectedAgent: "gem-1",
  currentScope: "/s",
  _voiceTarget: { sessionName: "gem-1", scope: "/s" },
  _voiceDraftBlob: null,
  _voiceDraftId: null,
  _voicePendingMessage: null,
  _voiceDeleteRequested: false,
  _voiceSessionActive: false,
  _voiceRestorePending: false,
  _voiceXhr: null,
  _voiceLoadDraft: async () => ({ id: "d1", sessionName: "gem-1", scope: "/s", blob: { size: 123 } }),
  _voiceStorageFailed: () => {},
  _voiceExtension: () => "webm",
  _appendVoiceTranscript: (t) => ({ message: t, target: sandbox._voiceTarget }),
  _sendVoiceMessage: async () => {},
};
const sliceStart = code.indexOf("function _isNativeAudioTarget");
const sliceEnd = code.indexOf("async function startVoiceInput()");
if (sliceStart < 0 || sliceEnd < 0) throw new Error("Voice slice not found");
vm.runInNewContext(code.slice(sliceStart, sliceEnd), sandbox);

if (sandbox._voiceMimeType() !== "audio/ogg;codecs=opus") throw new Error("Unexpected mime preference: " + sandbox._voiceMimeType());
if (!sandbox._isNativeAudioTarget({ sessionName: "gem-1", scope: "/s" })) throw new Error("Expected Gemini target");
if (!sandbox._isNativeAudioTarget({ sessionName: "hub-neon-1", scope: "/s" })) throw new Error("Expected Hub Gemini Neon target");
if (!sandbox._isNativeAudioTarget({ sessionName: "hub-hydro-1", scope: "/s" })) throw new Error("Expected Hub Gemini Hydrogen target");
if (sandbox._isNativeAudioTarget({ sessionName: "hub-argon-1", scope: "/s" })) throw new Error("Unexpected retired Hub Argon match");
if (sandbox._isNativeAudioTarget({ sessionName: "hub-sol-1", scope: "/s" })) throw new Error("Unexpected Hub Sol match");
if (sandbox._isNativeAudioTarget({ sessionName: "codex-1", scope: "/s" })) throw new Error("Unexpected non-Gemini match");
for (const model of ["hubhelium", "hub-gemini-4-helium", "Hub: Gemini 4 Helium", "agy-helium", "agy-helium-low",
                     "antigravity/gemini-helium-medium", "hubhelium-xhigh", "agy-helium-xhigh", "antigravity/gemini-helium-xhigh"]) {
  sandbox.currentSessions.push({ name: model, scope: "/s", model });
  const result = sandbox._isNativeAudioTarget({ sessionName: model, scope: "/s" });
  if (result !== !model.endsWith("-xhigh")) throw new Error("Unexpected native audio decision for " + model);
}

(async () => {
  await sandbox._voiceRestoreDraft();
  const restored = els["#voice-draft-label"].textContent;
  const retryText = els["#voice-retry-btn"].textContent;
  if (restored !== "Голосовая запись восстановлена. Готова к отправке.") throw new Error("Bad restored label: " + restored);
  if (retryText !== "Отправить ещё раз") throw new Error("Bad retry button: " + retryText);

  const pGem = sandbox._sendVoiceBlob({ size: 10 }, "audio/webm;codecs=opus");
  const x1 = xhrInstances[xhrInstances.length - 1];
  for (const fn of (x1.upload.listeners.load || [])) fn();
  const stateDuring = els["#voice-controls"].dataset.state;
  const labelDuring = els["#voice-draft-label"].textContent;
  const btnDuring = els["#voice-state-label"].textContent;
  if (stateDuring !== "sending" || labelDuring !== "Отправка аудио…" || btnDuring !== "Отправка аудио…") {
    throw new Error("Unexpected native upload load UI: " + JSON.stringify({ stateDuring, labelDuring, btnDuring }));
  }
  for (const fn of (x1.listeners.error || [])) fn();
  await pGem;
  const errGem = els["#voice-draft-label"].textContent;
  if (!errGem.startsWith("Ошибка отправки аудио:")) throw new Error("Unexpected native error label: " + errGem);

  sandbox._voiceTarget = { sessionName: "codex-1", scope: "/s" };
  sandbox.selectedAgent = "codex-1";
  const pCodex = sandbox._sendVoiceBlob({ size: 10 }, "audio/webm;codecs=opus");
  const x2 = xhrInstances[xhrInstances.length - 1];
  for (const fn of (x2.upload.listeners.load || [])) fn();
  const stateCodex = els["#voice-controls"].dataset.state;
  const labelCodex = els["#voice-draft-label"].textContent;
  if (stateCodex !== "transcribing" || labelCodex !== "Расшифровка…") {
    throw new Error("Unexpected codex upload load UI: " + JSON.stringify({ stateCodex, labelCodex }));
  }
  for (const fn of (x2.listeners.error || [])) fn();
  await pCodex;
  const errCodex = els["#voice-draft-label"].textContent;
  if (!errCodex.startsWith("Ошибка расшифровки:")) throw new Error("Unexpected codex error label: " + errCodex);
  console.log("CHAT_JS_NATIVE_AUDIO_OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        assert "CHAT_JS_NATIVE_AUDIO_OK" in proc.stdout


def _make_synthetic_ogg(dst: Path, duration_s: float = 6.0, bitrate: str = "64k") -> Path:
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_s}",
            "-ac", "1", "-c:a", "libopus", "-b:a", bitrate,
            str(dst),
        ],
        check=True,
        capture_output=True,
    )
    return dst


class TestLongNativeVoiceChunking:
    def test_prepare_native_voice_parts_noop_under_limits_and_splits_by_duration_and_size(self, tmp_path):
        uploads = tmp_path / "uploads"
        uploads.mkdir()

        # 1. Under limits: zero overhead, returns original file unchanged and exact single-part tag.
        short_ogg = _make_synthetic_ogg(uploads / "short.ogg", duration_s=4.0, bitrate="32k")
        parts_short = asyncio.run(native_voice.prepare_native_voice_parts(short_ogg, 4.0))
        assert parts_short == [(short_ogg, 4.0)]
        assert short_ogg.is_file()
        assert native_voice.format_native_voice_parts_tag(
            parts_short, total_duration=4.0, source="dashboard",
        ) == native_voice.format_native_voice_tag(short_ogg, 4.0, source="dashboard")

        # 2. Exceeding max_seconds: splits into sequential -part01.ogg, -part02.ogg, ... and unlinks original.
        long_ogg = _make_synthetic_ogg(uploads / "long-dur.ogg", duration_s=6.0, bitrate="32k")
        parts_dur = asyncio.run(
            native_voice.prepare_native_voice_parts(
                long_ogg, 6.0, max_bytes=15 * 1024 * 1024, max_seconds=2,
            )
        )
        assert len(parts_dur) >= 3
        assert not long_ogg.exists()
        names = [p.name for p, _ in parts_dur]
        assert names == [f"long-dur-part{i:02d}.ogg" for i in range(1, len(parts_dur) + 1)]
        for part_path, part_dur in parts_dur:
            assert part_path.is_file() and part_path.stat().st_size > 0
            assert 0.5 <= part_dur <= 2.3
        tag = native_voice.format_native_voice_parts_tag(parts_dur, total_duration=6.0, source="dashboard")
        lines = tag.splitlines()
        assert len(lines) == len(parts_dur)
        for idx, (line, (part_path, _)) in enumerate(zip(lines, parts_dur), 1):
            assert f"часть {idx}/{len(parts_dur)}" in line
            assert str(part_path) in line
        expected_paths = [p.resolve() for p, _ in parts_dur]
        assert native_voice.extract_native_voice_paths(tag, uploads) == expected_paths
        assert native_voice.extract_native_audio_paths(tag, uploads) == expected_paths
        assert native_voice.build_codex_local_audio_inputs(tag, uploads) == [
            {"type": "localAudio", "path": str(p)} for p in expected_paths
        ]
        blocks = native_voice.build_inline_audio_blocks(tag, uploads)
        assert len(blocks) == len(parts_dur)
        assert all(b["type"] == "audio" and b["mimeType"] == "audio/ogg" for b in blocks)

        # 3. Exceeding max_bytes (high bitrate): splits (re-encoding to compact 24k mono if needed) under max_bytes.
        big_ogg = _make_synthetic_ogg(uploads / "big-bytes.ogg", duration_s=6.0, bitrate="96k")
        assert big_ogg.stat().st_size > 8000
        parts_size = asyncio.run(
            native_voice.prepare_native_voice_parts(
                big_ogg, 6.0, max_bytes=8000, max_seconds=1200,
            )
        )
        assert len(parts_size) >= 2
        assert not big_ogg.exists()
        for part_path, part_dur in parts_size:
            assert part_path.is_file()
            assert 0 < part_path.stat().st_size <= 8000
            assert part_dur > 0

    def test_transcribe_upload_and_process_dashboard_voice_accept_over_5min_and_split(self, tmp_path, monkeypatch):
        from app import deps

        uploads = tmp_path / "uploads"
        uploads.mkdir()
        monkeypatch.setattr(tg_routes, "UPLOADS_DIR", uploads)
        monkeypatch.setattr(transcription, "DEEPGRAM_API_KEY", "", raising=False)

        gem_session = SimpleNamespace(id="sid-long", name="gem-long", scope="/s", model="hub-gemini-4-neon")
        monkeypatch.setattr(deps.manager, "get_by_name", lambda name, scope: gem_session if name == "gem-long" else None)

        # 1. Recording > 5 min (12 min = 720s, under 20 min chunk limit) succeeds without 413.
        monkeypatch.setattr(tg_routes, "_audio_duration_seconds", AsyncMock(return_value=720.0))
        with (
            patch.object(transcription, "transcribe_audio", new=AsyncMock(side_effect=AssertionError("Deepgram must not be called"))),
            patch("app.tg_bridge._cleanup_uploads", lambda: None),
        ):
            with TestClient(fastapi_app) as client:
                resp_12m = client.post(
                    "/api/transcribe",
                    data={"send": "false", "session_name": "gem-long", "scope": "/s"},
                    files={"audio": ("long12.ogg", b"OggS-12m-placeholder", "audio/ogg")},
                )
        assert resp_12m.status_code == 200
        b12 = resp_12m.json()
        assert b12["native_audio"] is True
        assert b12["duration"] == 720
        assert len(b12["parts"]) == 1

        # 2. Recording exceeding NATIVE_AUDIO_CHUNK_MAX_SECONDS splits end-to-end in /api/transcribe.
        synth = _make_synthetic_ogg(tmp_path / "six-sec.ogg", duration_s=6.0, bitrate="32k")
        synth_bytes = synth.read_bytes()
        monkeypatch.setattr(tg_routes, "_audio_duration_seconds", tg_routes._audio_duration_seconds)
        monkeypatch.setattr(native_voice, "NATIVE_AUDIO_CHUNK_MAX_SECONDS", 2)
        with (
            patch.object(transcription, "transcribe_audio", new=AsyncMock(side_effect=AssertionError("Deepgram must not be called"))),
            patch("app.tg_bridge._cleanup_uploads", lambda: None),
        ):
            with TestClient(fastapi_app) as client:
                resp_split = client.post(
                    "/api/transcribe",
                    data={"send": "false", "session_name": "gem-long", "scope": "/s"},
                    files={"audio": ("six.ogg", synth_bytes, "audio/ogg")},
                )
        assert resp_split.status_code == 200
        bsplit = resp_split.json()
        assert bsplit["native_audio"] is True
        assert len(bsplit["parts"]) >= 3
        assert bsplit["path"] == bsplit["parts"][0]["path"]
        assert bsplit["url"] == bsplit["parts"][0]["url"]
        for idx, part in enumerate(bsplit["parts"], 1):
            assert Path(part["path"]).is_file()
            assert part["url"].startswith("/uploads/")
            assert f"часть {idx}/{len(bsplit['parts'])}" in bsplit["text"]
        assert len(native_voice.extract_native_voice_paths(bsplit["text"], uploads)) == len(bsplit["parts"])

        # 3. _process_dashboard_voice also splits and sends multi-part native tags without 5-min cap.
        bg_src = uploads / "bg-six.ogg"
        bg_src.write_bytes(synth_bytes)
        sent = []
        statuses = []
        monkeypatch.setattr(deps.manager, "ensure_loaded_by_id", AsyncMock(return_value=gem_session))
        monkeypatch.setattr(deps.manager, "send", AsyncMock(side_effect=lambda sid, msg, **kw: sent.append(msg)))
        monkeypatch.setattr(db, "dashboard_voice_mark_running", lambda vid: statuses.append(("running", vid)))
        monkeypatch.setattr(db, "dashboard_voice_mark_sent", lambda vid: statuses.append(("sent", vid)))
        monkeypatch.setattr(db, "dashboard_voice_mark_failed", lambda vid, err: statuses.append(("failed", vid, err)))
        row = {
            "voice_id": "v-long",
            "session_id": "sid-long",
            "session_name": "gem-long",
            "scope": "/s",
            "path": str(bg_src),
            "content_type": "audio/ogg",
        }
        with (
            patch.object(transcription, "transcribe_audio", new=AsyncMock(side_effect=AssertionError("Deepgram must not be called"))),
            patch("app.tg_bridge._cleanup_uploads", lambda: None),
        ):
            asyncio.run(tg_routes._process_dashboard_voice(row))
        assert ("sent", "v-long") in statuses
        assert len(sent) == 1
        extracted = native_voice.extract_native_voice_paths(sent[0], uploads)
        assert len(extracted) >= 3
        assert not bg_src.exists()

    @pytest.mark.browser
    def test_browser_multipart_native_voice_badges_render_all_audio_controls(self, browser):
        root = Path(__file__).resolve().parents[1]
        parts = [
            ("/home/exampleuser/orchestra/data/uploads/dashboard-voice-abc-part01.ogg", 1200),
            ("/home/exampleuser/orchestra/data/uploads/dashboard-voice-abc-part02.ogg", 1200),
            ("/home/exampleuser/orchestra/data/uploads/dashboard-voice-abc-part03.ogg", 415),
        ]
        tag = native_voice.format_native_voice_parts_tag(parts, total_duration=2815, source="dashboard")
        page = browser.new_page(viewport={"width": 800, "height": 600})
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.route("http://localhost/**", lambda route: route.fulfill(
            status=200, content_type="text/html", body="<!doctype html><html><body><div id='host'></div></body></html>",
        ))
        try:
            page.goto("http://localhost/", wait_until="domcontentloaded")
            page.add_script_tag(path=str(root / "app/static/css/vendor/marked.min.js"))
            page.add_script_tag(path=str(root / "app/static/css/vendor/purify.min.js"))
            page.add_script_tag(path=str(root / "app/static/js/i18n.js"))
            page.add_script_tag(path=str(root / "app/static/js/utils.js"))
            page.add_script_tag(path=str(root / "app/static/js/live-activity.js"))
            page.add_script_tag(path=str(root / "app/static/js/chat.js"))
            rendered = page.evaluate("""(text) => {
                const {cleanText, items} = _extractNativeVoiceBadges(text);
                const host = document.getElementById('host');
                _renderNativeVoiceBadges(host, items);
                const audios = [...host.querySelectorAll('audio.chat-native-voice-audio')];
                return {
                    cleanText,
                    count: items.length,
                    srcs: audios.map(a => a.getAttribute('src')),
                    controls: audios.map(a => a.controls),
                };
            }""", tag)
            assert rendered["cleanText"] == ""
            assert rendered["count"] == 3
            assert rendered["srcs"] == [
                "/uploads/dashboard-voice-abc-part01.ogg",
                "/uploads/dashboard-voice-abc-part02.ogg",
                "/uploads/dashboard-voice-abc-part03.ogg",
            ]
            assert rendered["controls"] == [True, True, True]
            assert page_errors == []
        finally:
            page.close()

