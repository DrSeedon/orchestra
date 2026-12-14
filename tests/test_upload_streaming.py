"""Dashboard upload contract after Starlette has parsed the multipart body."""

import asyncio
import hashlib
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from starlette.datastructures import UploadFile
from starlette.requests import ClientDisconnect

from app.routes import tg
from app.upload_limits import MAX_UPLOAD_BYTES, MAX_UPLOAD_MB

pytestmark = pytest.mark.asyncio
MIB = 1024 * 1024


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    directory = tmp_path / "uploads"
    directory.mkdir()
    monkeypatch.setattr(tg, "UPLOADS_DIR", directory)
    cleanup = Mock()
    monkeypatch.setattr("app.tg_bridge._cleanup_uploads", cleanup)
    app = FastAPI()
    app.include_router(tg.router)
    reads = []
    original_read = UploadFile.read

    async def read(file, size=-1):
        assert 0 < size <= MIB
        chunk = await original_read(file, size)
        reads.append(len(chunk))
        return chunk

    monkeypatch.setattr(UploadFile, "read", read)

    async def post(payload):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/api/upload", files={"file": ("video.MP4", payload, "video/mp4")})

    return post, reads, cleanup


async def test_streamed_upload_publishes_exact_content_once(uploads, monkeypatch):
    post, reads, cleanup = uploads
    assert tg.MAX_UPLOAD_BYTES == MAX_UPLOAD_BYTES == 2000 * MIB
    payload = bytes(range(256)) * 8192 + b"tail"
    monkeypatch.setattr(tg, "MAX_UPLOAD_BYTES", len(payload))
    name = hashlib.md5(payload).hexdigest()[:12] + ".MP4"
    path = tg.UPLOADS_DIR / name

    response = await post(payload)
    assert response.status_code == 200
    assert response.json() == {"path": str(path), "url": f"/uploads/{name}"}
    assert reads == [MIB, MIB, 4, 0]
    assert path.read_bytes() == payload
    inode = path.stat().st_ino
    assert (await post(payload)).json() == response.json()
    assert path.stat().st_ino == inode
    assert list(tg.UPLOADS_DIR.iterdir()) == [path]
    assert cleanup.call_count == 2


async def test_oversize_stops_at_first_excess_byte_and_discards_partial_file(uploads, monkeypatch):
    post, reads, cleanup = uploads
    monkeypatch.setattr(tg, "MAX_UPLOAD_BYTES", MIB + 7)

    response = await post(b"x" * (3 * MIB))
    assert response.status_code == 413
    assert response.json() == {"error": f"file too large (max {MAX_UPLOAD_MB} MB)"}
    assert reads == [MIB, 8]
    assert list(tg.UPLOADS_DIR.iterdir()) == []
    cleanup.assert_not_called()


@pytest.mark.parametrize("failure", [ClientDisconnect, asyncio.CancelledError, OSError])
async def test_interrupted_upload_discards_partial_file(uploads, monkeypatch, failure):
    post, reads, cleanup = uploads
    original_read = UploadFile.read

    async def interrupted_read(file, size=-1):
        if reads:
            assert len(list(tg.UPLOADS_DIR.glob("*.tmp"))) == 1
            raise failure()
        return await original_read(file, size)

    monkeypatch.setattr(UploadFile, "read", interrupted_read)
    with pytest.raises(failure):
        await post(b"x" * (MIB + 1))
    assert reads == [MIB]
    assert list(tg.UPLOADS_DIR.iterdir()) == []
    cleanup.assert_not_called()
