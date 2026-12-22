"""Exercise aiogram's actual file reader without contacting Telegram."""

from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMediaGroup, SendVideo
from aiogram.types import FSInputFile

from app import tg_bridge, tg_video


@pytest.mark.asyncio
@pytest.mark.parametrize("album", [False, True])
async def test_video_stream_and_rejected_upload_replay(tmp_path, monkeypatch, album):
    items = []
    originals = {}
    for index in range(2 if album else 1):
        path = tmp_path / f"snapshot-{index}.mp4"
        name = f"clip-{index}.mp4" if album else path.name
        originals[name] = bytes([index]) * (2 * 1024 * 1024) + b"tail"
        path.write_bytes(originals[name])
        items.append({"snapshot_path": str(path), "original_name": name, "kind": "video"})

    async def no_metadata(path, thumb_dir):
        return tg_video.VideoMeta()

    attempts = []

    async def consume(files):
        attempts.append([file.filename for file in files])
        for file in files:
            assert isinstance(file, FSInputFile)
            expected = originals[file.filename]
            offset = 0
            sizes = []
            async for chunk in file.read(None):
                sizes.append(len(chunk))
                assert chunk == expected[offset:offset + len(chunk)]
                offset += len(chunk)
            assert offset == len(expected)
            assert 64 * 1024 < max(sizes) <= 1024 * 1024
        return [SimpleNamespace(message_id=i) for i in range(len(files))]

    class Sink:
        async def send_video(self, chat_id, video, **kwargs):
            assert kwargs["supports_streaming"]
            await consume([video])
            raise TelegramBadRequest(method=SendVideo(chat_id=chat_id, video=video), message="rejected")

        async def send_document(self, chat_id, document, **kwargs):
            return (await consume([document]))[0]

        async def send_media_group(self, chat_id, media, **kwargs):
            messages = await consume([item.media for item in media])
            if len(attempts) == 1:
                assert all(item.supports_streaming for item in media)
                raise TelegramBadRequest(
                    method=SendMediaGroup(chat_id=chat_id, media=media), message="rejected",
                )
            assert all(item.type == "document" for item in media)
            return messages

    monkeypatch.setattr(tg_video, "probe_video", no_metadata)
    monkeypatch.setattr(tg_bridge, "bot", Sink())
    if album:
        await tg_bridge._submit_file_group_once(-1, items, 7)
    else:
        await tg_bridge._submit_file_snapshot_once(
            -1, items[0]["snapshot_path"], "", 7, is_photo=False, is_video=True,
        )
    assert attempts == [list(originals), list(originals)]
