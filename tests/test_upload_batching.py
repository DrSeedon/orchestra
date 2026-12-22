"""Multipart upload batching at the ASGI boundary."""

import asyncio
import hashlib
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from starlette.datastructures import UploadFile

from app import tg_bridge
from app.routes import tg

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("size", [256 * 1024, 1024 * 1024])
async def test_batch_keeps_large_frame_intact_and_stops_at_end_of_body(size):
    large = {"type": "http.request", "body": b"x" * size}
    source = AsyncMock(side_effect=[
        {"type": "http.request", "body": b"a", "more_body": True},
        {"type": "http.request", "body": b"b", "more_body": True},
        large,
        {"type": "http.disconnect"},
    ])
    receive = tg._upload_receiver(source)
    assert await receive() == {"type": "http.request", "body": b"ab", "more_body": True}
    assert await receive() is large
    assert source.await_count == 3
    assert await receive() == {"type": "http.disconnect"}


async def test_tiny_frames_are_bounded_and_disconnect_is_never_an_eof():
    frame = {"type": "http.request", "body": b"x", "more_body": True}
    source = AsyncMock(side_effect=[frame] * 33 + [{"type": "http.disconnect"}])
    receive = tg._upload_receiver(source)
    assert await receive() == {"type": "http.request", "body": b"x" * 32, "more_body": True}
    assert source.await_count == 32
    assert await receive() == {"type": "http.disconnect"}


async def test_cancelled_receive_does_not_leak_a_partial_body_into_a_retry():
    first = {"type": "http.request", "body": b"partial", "more_body": True}
    receive = tg._upload_receiver(AsyncMock(side_effect=[first, asyncio.CancelledError()]))
    with pytest.raises(asyncio.CancelledError):
        await receive()
    retry = tg._upload_receiver(AsyncMock(side_effect=[
        {"type": "http.request", "body": b"retry", "more_body": True},
        {"type": "http.request"},
    ]))
    assert await retry() == {"type": "http.request", "body": b"retry"}


async def test_fragmented_upload_batches_spool_writes_and_preserves_validation(tmp_path, monkeypatch):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(tg, "UPLOADS_DIR", uploads)
    monkeypatch.setattr(tg_bridge, "UPLOADS_DIR", uploads)
    app = FastAPI()
    app.include_router(tg.router)
    writes = []
    original = UploadFile.write

    async def write(file, data):
        writes.append(len(data))
        await original(file, data)

    monkeypatch.setattr(UploadFile, "write", write)
    payload = bytes(range(256)) * 8192 + b"tail"

    async def fragments(filename):
        yield b"--part\r\nContent-Disposition: form-data; name=\"file\"; filename=\""
        yield filename + b"\"\r\nContent-Type: video/mp4\r\n\r\n"
        for offset in range(0, len(payload), 16384):
            yield payload[offset:offset + 16384]
        yield b"\r\n--pa"
        yield b"rt--\r\n"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        headers={"content-type": "multipart/form-data; boundary=part"},
    ) as client:
        rejected = await client.post("/api/upload", content=fragments(b"bad.EXE"))
        assert rejected.status_code == 400
        assert not list(uploads.iterdir())
        writes.clear()
        response = await client.post("/api/upload", content=fragments(b"clip.mp4"))
    assert response.status_code == 200
    assert sum(writes) == len(payload)
    assert max(writes) <= tg._UPLOAD_BATCH_BYTES
    assert len(writes) < 16
    name = hashlib.md5(payload).hexdigest()[:12] + ".mp4"
    assert response.json()["path"] == str(uploads / name)
    assert (uploads / name).read_bytes() == payload
