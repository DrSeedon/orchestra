"""Helpers for native audio input (Gemini inline audio / Codex localAudio) without Deepgram."""

from __future__ import annotations

import asyncio
import base64
import math
import re
from pathlib import Path

NATIVE_AUDIO_INLINE_MAX_BYTES = 20 * 1024 * 1024
NATIVE_AUDIO_CHUNK_MAX_BYTES = 15 * 1024 * 1024
NATIVE_AUDIO_CHUNK_MAX_SECONDS = 20 * 60
NATIVE_AUDIO_EXTENSIONS = (".ogg", ".wav", ".mp3")
_VOICE_PATH_RE = re.compile(r"\[(?:voice|video_note):[^\]\n]*?(?:/[^\s\]|]+\.ogg)\b[^\]\n]*?\]")
_ABS_OGG_RE = re.compile(r"(/[^\s\]|]+\.ogg)\b")
_AUDIO_TAG_RE = re.compile(r"\[(?:voice|video_note|audio):[^\]\n]+\]")
_PART_NUM_RE = re.compile(r"-part(\d+)\.ogg$")


def format_native_voice_tag(
    path: str | Path,
    duration_seconds: float | int | None = None,
    *,
    source: str = "voice",
    companion_video: str | Path | None = None,
    filename: str = "",
) -> str:
    """Format the canonical prompt tag instructing audio-capable models to listen directly."""
    dur_part = ""
    if duration_seconds is not None:
        try:
            dur = int(round(float(duration_seconds)))
            if dur > 0:
                dur_part = f" ({dur}s)"
        except (TypeError, ValueError):
            pass

    if source == "video_note":
        video_str = str(companion_video or path)
        return (
            f"[video_note: {video_str} | audio: {path}{dur_part} — звук кружочка (без Deepgram): "
            f"прослушай .ogg файл сам напрямую через read_file (если аудио не приложено inline), "
            f"а кадры видео при необходимости извлеки через ffmpeg (не открывай .mp4 в read_file)]"
        )
    if source == "audio":
        label = filename or Path(str(path)).name
        return (
            f"[audio: {path} | {label}{dur_part} — "
            f"прослушай аудиофайл сам напрямую (через read_file, если аудио не приложено inline)]"
        )
    if source == "dashboard":
        return (
            f"[voice: {path}{dur_part} — голосовое сообщение с микрофона (без Deepgram): "
            f"прослушай аудиофайл сам напрямую ушами (через read_file, если аудио не приложено inline) и ответь по сути]"
        )
    return (
        f"[voice: {path}{dur_part} — голосовое сообщение (без Deepgram): "
        f"прослушай аудиофайл сам напрямую ушами (через read_file, если аудио не приложено inline) и ответь по сути]"
    )


def format_native_voice_parts_tag(
    parts: list[tuple[str | Path, float | int | None]],
    *,
    total_duration: float | int | None = None,
    source: str = "dashboard",
) -> str:
    """Format canonical native voice tag(s); preserves exact single-part tag when len(parts) == 1."""
    if not parts:
        raise ValueError("parts must be non-empty")
    if len(parts) == 1:
        path, dur = parts[0]
        return format_native_voice_tag(
            path,
            dur if dur is not None else total_duration,
            source=source,
        )
    total = len(parts)
    lines: list[str] = []
    for idx, (path, part_dur) in enumerate(parts, 1):
        dur_part = ""
        if part_dur is not None:
            try:
                dur_int = int(round(float(part_dur)))
                if dur_int > 0:
                    dur_part = f" ({dur_int}s)"
            except (TypeError, ValueError):
                pass
        if source == "dashboard":
            lines.append(
                f"[voice: {path}{dur_part} — голосовое сообщение с микрофона, часть {idx}/{total} (без Deepgram): "
                f"прослушай аудиофайл сам напрямую ушами (через read_file, если аудио не приложено inline) и ответь по сути]"
            )
        else:
            lines.append(
                f"[voice: {path}{dur_part} — голосовое сообщение, часть {idx}/{total} (без Deepgram): "
                f"прослушай аудиофайл сам напрямую ушами (через read_file, если аудио не приложено inline) и ответь по сути]"
            )
    return "\n".join(lines)


async def _run_ffmpeg_ogg(args: list[str], dst: Path) -> tuple[bool, str]:
    """Run one ffmpeg attempt producing a non-empty .ogg destination file."""
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-y", *args, str(dst),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=300)
    except TimeoutError:
        process.kill()
        await process.communicate()
        raise ValueError("audio conversion to .ogg timed out")
    ok = process.returncode == 0 and dst.is_file() and dst.stat().st_size > 0
    detail = stderr.decode(errors="replace").strip()[:200] or str(process.returncode)
    return ok, detail


async def convert_to_ogg_opus(src_path: str | Path, dst_path: str | Path) -> Path:
    """Remux Opus streams instantly via -c:a copy; fall back to libopus only when needed."""
    src = Path(src_path)
    dst = Path(dst_path)
    if src.resolve() != dst.resolve():
        dst.unlink(missing_ok=True)
    ok, _ = await _run_ffmpeg_ogg(["-i", str(src), "-vn", "-c:a", "copy"], dst)
    if ok:
        return dst
    if src.resolve() != dst.resolve():
        dst.unlink(missing_ok=True)
    ok, detail = await _run_ffmpeg_ogg(
        ["-i", str(src), "-vn", "-acodec", "libopus", "-ac", "1", "-b:a", "32k"],
        dst,
    )
    if not ok:
        raise ValueError(f"ffmpeg .ogg conversion failed: {detail}")
    return dst


async def _probe_ogg_duration(path: Path) -> float:
    """Return positive finite duration in seconds for an .ogg file via ffprobe/ffmpeg."""
    process = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
    except TimeoutError:
        process.kill()
        await process.communicate()
        raise ValueError("audio duration check timed out")
    if process.returncode != 0:
        detail = stderr.decode(errors="replace").strip()[:160]
        raise ValueError(f"invalid audio: {detail or 'ffprobe failed'}")
    try:
        duration = float(stdout.decode().strip())
        if math.isfinite(duration) and duration > 0:
            return duration
    except ValueError:
        pass
    dec_proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(path),
        "-map", "0:a:0", "-f", "null", "-", "-progress", "pipe:1", "-nostats",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        dec_stdout, dec_stderr = await asyncio.wait_for(dec_proc.communicate(), timeout=180)
    except TimeoutError:
        dec_proc.kill()
        await dec_proc.communicate()
        raise ValueError("audio duration check timed out")
    if dec_proc.returncode != 0:
        detail = dec_stderr.decode(errors="replace").strip()[:160]
        raise ValueError(f"invalid audio: {detail or 'ffmpeg decode failed'}")
    duration_us = None
    for line in dec_stdout.decode(errors="replace").splitlines():
        if line.startswith("out_time_us="):
            try:
                duration_us = int(line.removeprefix("out_time_us="))
            except ValueError:
                pass
    if duration_us is None or duration_us <= 0:
        raise ValueError("invalid audio duration")
    return duration_us / 1_000_000


async def prepare_native_voice_parts(
    ogg_path: Path,
    duration_seconds: float,
    *,
    max_bytes: int | None = None,
    max_seconds: int | None = None,
) -> list[tuple[Path, float]]:
    """Split long or large .ogg files into sequential parts within max_bytes and max_seconds."""
    limit_bytes = NATIVE_AUDIO_CHUNK_MAX_BYTES if max_bytes is None else max_bytes
    limit_seconds = NATIVE_AUDIO_CHUNK_MAX_SECONDS if max_seconds is None else max_seconds
    ogg = Path(ogg_path)
    duration = float(duration_seconds)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("audio duration is invalid")
    size_bytes = ogg.stat().st_size
    if size_bytes <= limit_bytes and duration <= limit_seconds:
        return [(ogg, duration)]

    pattern = ogg.with_name(f"{ogg.stem}-part%02d.ogg")
    part_prefix = f"{ogg.stem}-part"

    def _collect_parts() -> list[Path]:
        matched: list[tuple[int, Path]] = []
        for candidate in ogg.parent.glob(f"{part_prefix}*.ogg"):
            if not candidate.name.startswith(part_prefix):
                continue
            m = _PART_NUM_RE.search(candidate.name)
            if not m:
                continue
            matched.append((int(m.group(1)), candidate))
        matched.sort(key=lambda item: item[0])
        return [item[1] for item in matched]

    def _cleanup_parts(paths: list[Path] | None = None) -> None:
        for part in (paths if paths is not None else _collect_parts()):
            if part != ogg:
                part.unlink(missing_ok=True)

    safe_seconds = max(0.5, float(limit_seconds) * 0.95)
    parts_by_duration = math.ceil(duration / safe_seconds) if duration > limit_seconds else 1
    safe_copy_bytes = max(1, int(limit_bytes * 0.80))
    parts_by_size = math.ceil(size_bytes / safe_copy_bytes) if size_bytes > limit_bytes else 1
    target_parts = max(2, parts_by_duration, parts_by_size)
    # Add small headroom so exact division does not spill a ~13ms Opus padding tail into an extra part.
    copy_segment_s = min(safe_seconds, max(0.5, duration / target_parts + 0.15))

    async def _run_and_validate(segment_s: float, *, reencode: bool) -> tuple[list[tuple[Path, float]] | None, str]:
        _cleanup_parts()
        args = ["-i", str(ogg), "-vn"]
        if reencode:
            args.extend(["-acodec", "libopus", "-ac", "1", "-b:a", "24k"])
        else:
            args.extend(["-c:a", "copy"])
        args.extend([
            "-f", "segment",
            "-segment_time", f"{segment_s:.3f}",
            "-segment_start_number", "1",
            "-reset_timestamps", "1",
            str(pattern),
        ])
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-y", *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=300)
        except TimeoutError:
            process.kill()
            await process.communicate()
            _cleanup_parts()
            raise ValueError("audio splitting timed out")
        detail = stderr.decode(errors="replace").strip()[:200] or str(process.returncode)
        raw_parts = _collect_parts()
        non_empty: list[Path] = []
        for part in raw_parts:
            try:
                if part.is_file() and part.stat().st_size > 0:
                    non_empty.append(part)
                else:
                    part.unlink(missing_ok=True)
            except OSError:
                pass
        if process.returncode != 0 or not non_empty:
            _cleanup_parts(raw_parts)
            return None, detail
        if any(part.stat().st_size > limit_bytes for part in non_empty):
            _cleanup_parts(non_empty)
            return None, "segment exceeded max_bytes"
        result: list[tuple[Path, float]] = []
        for part in non_empty:
            try:
                part_dur = await _probe_ogg_duration(part)
            except ValueError:
                _cleanup_parts(non_empty)
                return None, f"invalid split part duration: {part.name}"
            result.append((part, part_dur))
        # Drop pure Opus priming/padding tail (<50 ms) if ffmpeg spilled one into a trailing file.
        while len(result) >= 2 and result[-1][1] < 0.05:
            tail_path, _ = result.pop()
            tail_path.unlink(missing_ok=True)
        return result, ""

    est_copy_part_bytes = size_bytes / target_parts
    parts: list[tuple[Path, float]] | None = None
    last_detail = ""
    if est_copy_part_bytes <= limit_bytes * 0.90:
        parts, last_detail = await _run_and_validate(copy_segment_s, reencode=False)

    if parts is None:
        header_overhead = min(1200, int(limit_bytes * 0.25))
        usable_bytes = max(256, int(limit_bytes * 0.80) - header_overhead)
        reencode_segment_s = min(safe_seconds, max(0.5, usable_bytes / 3400.0))
        reencode_segment_s = min(reencode_segment_s, max(0.5, duration / max(2, parts_by_duration)))
        parts, last_detail = await _run_and_validate(reencode_segment_s, reencode=True)

    if parts is None:
        _cleanup_parts()
        raise ValueError(f"failed to split native voice audio: {last_detail}")

    ogg.unlink(missing_ok=True)
    return parts


def extract_native_voice_paths(
    text: str,
    allowed_dir: Path,
    *,
    max_bytes: int = NATIVE_AUDIO_INLINE_MAX_BYTES,
) -> list[Path]:
    """Return validated .ogg file paths referenced in native voice tags inside allowed_dir."""
    if not text or "[voice:" not in text and "[video_note:" not in text:
        return []
    root = allowed_dir.resolve()
    seen: set[Path] = set()
    found: list[Path] = []
    for tag_match in _VOICE_PATH_RE.finditer(text):
        for path_match in _ABS_OGG_RE.finditer(tag_match.group(0)):
            candidate = Path(path_match.group(1)).resolve()
            if candidate in seen:
                continue
            try:
                candidate.relative_to(root)
            except ValueError:
                continue
            if candidate.suffix.lower() != ".ogg" or not candidate.is_file():
                continue
            try:
                if candidate.stat().st_size > max_bytes:
                    continue
            except OSError:
                continue
            seen.add(candidate)
            found.append(candidate)
    return found


def extract_native_audio_paths(
    text: str,
    allowed_dir: Path,
    *,
    max_bytes: int = NATIVE_AUDIO_INLINE_MAX_BYTES,
    extensions: tuple[str, ...] = NATIVE_AUDIO_EXTENSIONS,
) -> list[Path]:
    """Return validated audio file paths referenced in native audio tags inside allowed_dir."""
    if not text or (
        "[voice:" not in text
        and "[video_note:" not in text
        and "[audio:" not in text
    ):
        return []
    allowed_exts = {ext.lower() for ext in extensions if ext}
    if not allowed_exts:
        return []
    ext_alt = "|".join(re.escape(ext.lstrip(".")) for ext in sorted(allowed_exts, key=len, reverse=True))
    path_re = re.compile(
        rf"(/(?:[^\s\]|]| (?!/))+?\.(?:{ext_alt}))(?=$|[\s\]|,;)])",
        re.IGNORECASE,
    )
    root = allowed_dir.resolve()
    seen: set[Path] = set()
    found: list[Path] = []
    for tag_match in _AUDIO_TAG_RE.finditer(text):
        for path_match in path_re.finditer(tag_match.group(0)):
            raw_path = path_match.group(1)
            try:
                candidate = Path(raw_path).resolve()
            except (OSError, ValueError):
                continue
            if candidate in seen:
                continue
            try:
                candidate.relative_to(root)
            except ValueError:
                continue
            if candidate.suffix.lower() not in allowed_exts or not candidate.is_file():
                continue
            try:
                if candidate.stat().st_size > max_bytes:
                    continue
            except OSError:
                continue
            seen.add(candidate)
            found.append(candidate)
    return found


def build_codex_local_audio_inputs(
    text: str,
    allowed_dir: Path,
    *,
    max_bytes: int = NATIVE_AUDIO_INLINE_MAX_BYTES,
) -> list[dict[str, str]]:
    """Build Codex app-server LocalAudioUserInput items for validated audio uploads."""
    return [
        {"type": "localAudio", "path": str(path)}
        for path in extract_native_audio_paths(text, allowed_dir, max_bytes=max_bytes)
    ]


def build_inline_audio_blocks(
    text: str,
    allowed_dir: Path,
    *,
    max_bytes: int = NATIVE_AUDIO_INLINE_MAX_BYTES,
) -> list[dict]:
    """Build ACP audio content blocks for small native .ogg uploads."""
    blocks = []
    for path in extract_native_voice_paths(text, allowed_dir, max_bytes=max_bytes):
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        blocks.append({"type": "audio", "data": data, "mimeType": "audio/ogg"})
    return blocks
