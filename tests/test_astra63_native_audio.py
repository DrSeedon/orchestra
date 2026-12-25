"""Tests for empirically verified native audio input on local and Hub gpt-6.3-astra."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app import backend_codex, models, native_voice
from app.backend_codex import CodexBackend


pytestmark = pytest.mark.usefixtures("isolated_hub_env")


class TestSupportsNativeAudioInputAstra63:
    def test_local_astra63_models_and_session_objects_enabled(self):
        spec = models.get_model_spec("gpt-6.3-astra")
        assert spec.input_modalities == ("text", "image", "audio")
        assert "gpt-6.3-astra" in models.NATIVE_CODEX_AUDIO_MODELS
        assert "hub-gpt-6.3-astra" in models.NATIVE_CODEX_AUDIO_MODELS

        hub_spec = models.get_model_spec("hub-gpt-6.3-astra")
        assert "audio" in hub_spec.input_modalities

        for target in (
            "gpt-6.3-astra",
            "astra",
            "astra63",
            "  GPT-6.3-ASTRA  ",
            SimpleNamespace(model="gpt-6.3-astra"),
            SimpleNamespace(model="astra"),
            SimpleNamespace(model="astra63"),
            {"model": "gpt-6.3-astra"},
            {"model": "astra"},
            {"model": "astra63"},
            "hub-gpt-6.3-astra",
            "hubastra",
            "hubastra63",
            "HUB-GPT-6.3-ASTRA",
            SimpleNamespace(model="hub-gpt-6.3-astra"),
            SimpleNamespace(model="hubastra"),
            SimpleNamespace(model="hubastra63"),
            {"model": "hub-gpt-6.3-astra"},
        ):
            assert models.supports_native_audio_input(target) is True, f"Expected True for {target!r}"

    def test_sol_and_older_codex_models_disabled(self, monkeypatch):
        monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", raising=False)
        for target in (
            "hub-gpt-6.2-sol",
            "hubsol",
            "gpt-6.2-astra",
            "astra62",
            "hub-gpt-6.2-astra",
            "hubastra62",
            "gpt-6-luna",
            "gpt-6.2-sol",
        ):
            assert models.supports_native_audio_input(target) is False, f"Expected False for {target!r}"


class TestBuildCodexLocalAudioInputs:
    def test_extracts_validated_ogg_wav_mp3_from_all_supported_tags(self, tmp_path):
        uploads = tmp_path / "uploads"
        nested = uploads / "sub"
        nested.mkdir(parents=True)

        ogg = uploads / "voice-1.ogg"
        ogg.write_bytes(b"OggS-opus")
        vnote_mp4 = uploads / "circle.mp4"
        vnote_mp4.write_bytes(b"ftypmp4")
        vnote_ogg = uploads / "circle.ogg"
        vnote_ogg.write_bytes(b"OggS-circle")
        mp3 = uploads / "track.mp3"
        mp3.write_bytes(b"ID3-mp3")
        wav = nested / "CLIP.WAV"
        wav.write_bytes(b"RIFF-wav")
        spaced_mp3 = uploads / "My Voice Note.mp3"
        spaced_mp3.write_bytes(b"ID3-spaced")

        voice_tag = native_voice.format_native_voice_tag(ogg, 7, source="voice")
        vnote_tag = native_voice.format_native_voice_tag(
            vnote_ogg, 9, source="video_note", companion_video=vnote_mp4,
        )
        audio_tag = native_voice.format_native_voice_tag(mp3, 12, source="audio", filename="track.mp3")
        wav_tag = f"[audio: {wav} | CLIP.WAV]"
        spaced_tag = native_voice.format_native_voice_tag(
            spaced_mp3, 15, source="audio", filename="My Voice Note.mp3",
        )
        # Duplicate reference must be deduplicated while preserving first-seen order.
        text = f"{voice_tag}\n{vnote_tag}\n{audio_tag}\n{wav_tag}\n{spaced_tag}\n[voice: {ogg}]"

        paths = native_voice.extract_native_audio_paths(text, uploads)
        assert paths == [ogg.resolve(), vnote_ogg.resolve(), mp3.resolve(), wav.resolve(), spaced_mp3.resolve()]

        items = native_voice.build_codex_local_audio_inputs(text, uploads)
        assert items == [
            {"type": "localAudio", "path": str(ogg.resolve())},
            {"type": "localAudio", "path": str(vnote_ogg.resolve())},
            {"type": "localAudio", "path": str(mp3.resolve())},
            {"type": "localAudio", "path": str(wav.resolve())},
            {"type": "localAudio", "path": str(spaced_mp3.resolve())},
        ]

        # Backward compatibility: Gemini extract_native_voice_paths still extracts only .ogg
        # from [voice:] and [video_note:] tags.
        assert native_voice.extract_native_voice_paths(text, uploads) == [
            ogg.resolve(),
            vnote_ogg.resolve(),
        ]

    def test_rejects_mp4_missing_oversized_traversal_symlink_and_untagged(self, tmp_path):
        uploads = tmp_path / "uploads"
        uploads.mkdir()

        mp4 = uploads / "video.mp4"
        mp4.write_bytes(b"ftyp-video")
        fake_double_ext = uploads / "clip.ogg.mp4"
        fake_double_ext.write_bytes(b"ftyp-fake")
        big_wav = uploads / "big.wav"
        big_wav.write_bytes(b"x" * 200)
        outside_ogg = tmp_path / "secret.ogg"
        outside_ogg.write_bytes(b"OggS-outside")
        symlink_ogg = uploads / "link.ogg"
        symlink_ogg.symlink_to(outside_ogg)
        untagged_mp3 = uploads / "untagged.mp3"
        untagged_mp3.write_bytes(b"ID3-untagged")
        missing_ogg = uploads / "missing.ogg"

        traversal_raw = f"{uploads}/../secret.ogg"
        text = "\n".join([
            f"[video_note: {mp4}]",
            f"[voice: {fake_double_ext}]",
            f"[audio: {big_wav} | big.wav]",
            f"[voice: {outside_ogg}]",
            f"[voice: {traversal_raw}]",
            f"[voice: {symlink_ogg}]",
            f"[voice: {missing_ogg}]",
            f"Plain mention without tag: {untagged_mp3}",
        ])

        assert native_voice.extract_native_audio_paths(text, uploads, max_bytes=100) == []
        assert native_voice.build_codex_local_audio_inputs(text, uploads, max_bytes=100) == []

    def test_multipart_native_voice_tag_builds_ordered_local_audio_inputs(self, tmp_path):
        uploads = tmp_path / "uploads"
        uploads.mkdir()
        parts = []
        for idx in (1, 2, 3):
            p = uploads / f"dashboard-voice-long-part0{idx}.ogg"
            p.write_bytes(f"OggS-part-{idx}".encode())
            parts.append((p, 1200.0 if idx < 3 else 300.0))

        tag = native_voice.format_native_voice_parts_tag(parts, total_duration=2700.0, source="dashboard")
        items = native_voice.build_codex_local_audio_inputs(tag, uploads)
        assert items == [
            {"type": "localAudio", "path": str(p.resolve())}
            for p, _ in parts
        ]


class TestCodexBackendNativeAudio:
    def _make_voice_uploads(self, tmp_path: Path):
        uploads = tmp_path / "uploads"
        uploads.mkdir()
        ogg = uploads / "note.ogg"
        ogg.write_bytes(b"OggS-test")
        mp3 = uploads / "clip.mp3"
        mp3.write_bytes(b"ID3-test")
        mp4 = uploads / "vid.mp4"
        mp4.write_bytes(b"ftyp-test")
        return uploads, ogg, mp3, mp4

    def test_build_user_input_items_local_astra63_vs_relay_and_other_models(self, tmp_path, monkeypatch):
        uploads, ogg, mp3, mp4 = self._make_voice_uploads(tmp_path)
        monkeypatch.setattr(backend_codex, "UPLOADS_DIR", uploads)

        msg = (
            f"{native_voice.format_native_voice_tag(ogg, 4, source='voice')}\n"
            f"{native_voice.format_native_voice_tag(mp3, 10, source='audio', filename='clip.mp3')}\n"
            f"[video_note: {mp4}]"
        )

        # Local VPS gpt-6.3-astra attaches validated localAudio items (never .mp4).
        local_astra63 = CodexBackend(model="gpt-6.3-astra", cwd=str(tmp_path))
        assert local_astra63._relay_spec is None
        assert local_astra63._build_user_input_items(msg) == [
            {"type": "text", "text": msg},
            {"type": "localAudio", "path": str(ogg.resolve())},
            {"type": "localAudio", "path": str(mp3.resolve())},
        ]

        # Plain text message produces only text item.
        assert local_astra63._build_user_input_items("just text") == [
            {"type": "text", "text": "just text"},
        ]

        # Local gpt-6.2-astra and gpt-6-luna must NOT attach localAudio.
        for other_model in ("gpt-6.2-astra", "gpt-6-luna", "gpt-6.2-sol"):
            other = CodexBackend(model=other_model, cwd=str(tmp_path))
            assert other._relay_spec is None
            assert other._build_user_input_items(msg) == [{"type": "text", "text": msg}]

        # Hub Astra uses the same validated localAudio inputs.
        monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
        monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
        hub_relay_astra63 = CodexBackend(model="hub-gpt-6.3-astra", cwd=str(tmp_path))
        assert hub_relay_astra63._relay_spec is not None
        assert hub_relay_astra63.model == "gpt-6.3-astra"
        assert hub_relay_astra63._build_user_input_items(msg) == local_astra63._build_user_input_items(msg)
        hub_sol = CodexBackend(model="hub-gpt-6.2-sol", cwd=str(tmp_path))
        assert hub_sol._build_user_input_items(msg) == [{"type": "text", "text": msg}]

    @pytest.mark.asyncio
    async def test_send_turn_start_and_steer_attach_local_audio_only_for_local_astra63(self, tmp_path, monkeypatch):
        uploads, ogg, _mp3, _mp4 = self._make_voice_uploads(tmp_path)
        monkeypatch.setattr(backend_codex, "UPLOADS_DIR", uploads)
        monkeypatch.setattr("app.provider_safety.verify_provider_egress", AsyncMock())
        monkeypatch.setattr("app.provider_safety.record_provider_activity", lambda _p: None)

        msg = native_voice.format_native_voice_tag(ogg, 5, source="voice")
        expected_input = [
            {"type": "text", "text": msg},
            {"type": "localAudio", "path": str(ogg.resolve())},
        ]

        backend = CodexBackend(model="gpt-6.3-astra", cwd=str(tmp_path))
        backend._proc = SimpleNamespace(returncode=None)
        backend._thread_id = "thread-astra63"
        backend._request = AsyncMock(return_value={"turn": {"id": "turn-1"}})

        # Idle turn/start
        await backend.send(msg)
        backend._request.assert_awaited_once_with("turn/start", {
            "threadId": "thread-astra63",
            "input": expected_input,
            "model": "gpt-6.3-astra",
            "effort": "high",
        })
        assert backend._active_turn_id == "turn-1"

        # Active turn/steer
        backend._request.reset_mock()
        backend._request.return_value = {"turnId": "turn-1"}
        await backend.send(msg)
        backend._request.assert_awaited_once_with("turn/steer", {
            "threadId": "thread-astra63",
            "expectedTurnId": "turn-1",
            "input": expected_input,
        })

        # send_turn_guard_hint stays text-only even if text references an audio tag.
        backend._request.reset_mock()
        await backend.send_turn_guard_hint(msg)
        backend._request.assert_awaited_once_with("turn/steer", {
            "threadId": "thread-astra63",
            "expectedTurnId": "turn-1",
            "input": [{"type": "text", "text": msg}],
        })

    @pytest.mark.asyncio
    async def test_send_attaches_local_audio_on_hub_astra63_only(self, tmp_path, monkeypatch):
        uploads, ogg, _mp3, _mp4 = self._make_voice_uploads(tmp_path)
        monkeypatch.setattr(backend_codex, "UPLOADS_DIR", uploads)
        monkeypatch.setattr("app.provider_safety.verify_provider_egress", AsyncMock())
        monkeypatch.setattr("app.provider_safety.record_provider_activity", lambda _p: None)

        msg = native_voice.format_native_voice_tag(ogg, 5, source="voice")

        # 1. Local gpt-6.2-astra: text only
        b62 = CodexBackend(model="gpt-6.2-astra", cwd=str(tmp_path))
        b62._proc = SimpleNamespace(returncode=None)
        b62._thread_id = "thread-62"
        b62._request = AsyncMock(return_value={"turn": {"id": "turn-62"}})
        await b62.send(msg)
        b62._request.assert_awaited_once_with("turn/start", {
            "threadId": "thread-62",
            "input": [{"type": "text", "text": msg}],
            "model": "gpt-6.2-astra",
            "effort": "high",
        })

        # 2. Hub relay gpt-6.3-astra: native audio (both turn/start and turn/steer)
        monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
        monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
        monkeypatch.setattr(backend_codex, "_CODEX_HOME_ROOT", tmp_path / "managed")
        mcp = {"orchestra": {"command": "mock-mcp", "env": {"ORCHESTRA_SESSION_ID": "sess-hub63"}}}
        bhub = CodexBackend(model="hub-gpt-6.3-astra", cwd=str(tmp_path), mcp_servers=mcp)
        assert bhub._relay_spec is not None
        bhub._proc = SimpleNamespace(returncode=None)
        bhub._thread_id = "thread-hub63"
        bhub._reload_stale_managed_config_before_turn = AsyncMock()
        bhub._request = AsyncMock(return_value={"turn": {"id": "turn-hub1"}})
        await bhub.send(msg)
        bhub._request.assert_awaited_once_with("turn/start", {
            "threadId": "thread-hub63",
            "input": [{"type": "text", "text": msg}, {"type": "localAudio", "path": str(ogg)}],
            "model": "gpt-6.3-astra",
            "effort": "high",
        })

        bhub._request.reset_mock()
        bhub._request.return_value = {"turnId": "turn-hub1"}
        await bhub.send(msg)
        bhub._request.assert_awaited_once_with("turn/steer", {
            "threadId": "thread-hub63",
            "expectedTurnId": "turn-hub1",
            "input": [{"type": "text", "text": msg}, {"type": "localAudio", "path": str(ogg)}],
        })

    def test_retarget_model_toggles_local_audio_support(self, tmp_path, monkeypatch):
        uploads, ogg, _mp3, _mp4 = self._make_voice_uploads(tmp_path)
        monkeypatch.setattr(backend_codex, "UPLOADS_DIR", uploads)
        msg = native_voice.format_native_voice_tag(ogg, 3, source="voice")

        backend = CodexBackend(model="gpt-6.2-astra", cwd=str(tmp_path))
        assert backend._build_user_input_items(msg) == [{"type": "text", "text": msg}]

        backend.retarget_model("gpt-6.3-astra")
        assert backend._build_user_input_items(msg) == [
            {"type": "text", "text": msg},
            {"type": "localAudio", "path": str(ogg.resolve())},
        ]

        backend.retarget_model("gpt-6.2-astra")
        assert backend._build_user_input_items(msg) == [{"type": "text", "text": msg}]


class TestTgBridgeAstra63Routing:
    @pytest.mark.parametrize("model", ["gpt-6.3-astra", "hub-gpt-6.3-astra"])
    def test_tg_voice_skips_deepgram_for_astra63(self, tmp_path, model):
        import app.tg_bridge as tg_bridge

        audio_file = tmp_path / "voice.ogg"
        audio_file.write_bytes(b"OggS-tg")
        base_msg = SimpleNamespace(
            chat=SimpleNamespace(id=123),
            from_user=SimpleNamespace(id=1, first_name="Максим", last_name=None, username="maxim", is_bot=False),
            caption=None,
            forward_from=None,
            forward_from_chat=None,
            forward_sender_name=None,
            forward_origin=None,
            reply_to_message=None,
            voice=SimpleNamespace(file_id="fid-1", file_unique_id="u-1", duration=5),
        )

        local_session = SimpleNamespace(name="local-astra63", scope="/scope", model=model)
        with (
            patch.object(tg_bridge, "_resolve_orch", new=AsyncMock(return_value=("local-astra63", local_session))),
            patch.object(tg_bridge, "_media_name", return_value="voice.ogg"),
            patch.object(tg_bridge, "_download_file", new=AsyncMock(return_value=str(audio_file))),
            patch.object(tg_bridge, "_transcribe_audio", new=AsyncMock(side_effect=AssertionError("Deepgram must not be called"))),
            patch.object(tg_bridge, "_register_media", new=AsyncMock(return_value="m1")),
            patch.object(tg_bridge, "_resolve_media", new=AsyncMock()) as mock_resolve,
        ):
            asyncio.run(tg_bridge.handle_voice(base_msg))
            mock_resolve.assert_awaited_once()
            assert native_voice.format_native_voice_tag(str(audio_file), 5, source="voice") in mock_resolve.call_args[0][1]
