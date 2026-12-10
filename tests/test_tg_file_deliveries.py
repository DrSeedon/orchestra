from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT_EVENT = "00000000-0000-4000-8000-000000000402"
SINGLE_EVENT = "00000000-0000-4000-8000-000000000403"
PRIMARY_CHAT = -100402001
PRIMARY_THREAD = 4021
MIRROR_CHAT = -100402002
MIRROR_THREAD = 4022


class _AlbumBot:
    def __init__(self):
        self.groups = []
        self.singles = []
        self._message_id = 40200

    def _message(self, chat_id):
        self._message_id += 1
        return SimpleNamespace(
            message_id=self._message_id,
            chat=SimpleNamespace(id=chat_id),
        )

    async def send_media_group(self, chat_id, media, message_thread_id=None):
        self.groups.append({
            "chat_id": chat_id,
            "thread_id": message_thread_id,
            "types": [type(item).__name__ for item in media],
            "names": [Path(item.media.path).name for item in media],
            "captions": [item.caption for item in media],
        })
        return [self._message(chat_id) for _item in media]

    async def send_photo(self, chat_id, photo, caption=None, message_thread_id=None):
        self.singles.append(("photo", Path(photo.path).name, caption))
        return self._message(chat_id)

    async def send_document(
        self, chat_id, document, caption=None, message_thread_id=None,
    ):
        self.singles.append(("document", Path(document.path).name, caption))
        return self._message(chat_id)


@pytest.fixture
def batch_world(tmp_path, monkeypatch):
    from app import db
    import app.tg_bridge as bridge
    import app.tg_file_deliveries as deliveries

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "batch-402.db")
    db.init_db()
    monkeypatch.setattr(deliveries, "SPOOL_ROOT", tmp_path / "outbox")
    monkeypatch.setattr(deliveries, "ensure_chat_runner", lambda _chat_id: None)
    deliveries._chat_runner_tasks.clear()
    bot = _AlbumBot()
    monkeypatch.setattr(bridge, "bot", bot)
    return SimpleNamespace(
        db=db,
        deliveries=deliveries,
        bridge=bridge,
        bot=bot,
        root=tmp_path,
    )


def _files(root: Path, names: list[str]) -> list[str]:
    from PIL import Image

    formats = {
        ".bmp": "BMP",
        ".gif": "GIF",
        ".jpg": "JPEG",
        ".jpeg": "JPEG",
        ".png": "PNG",
        ".webp": "WEBP",
    }
    paths = []
    for index, name in enumerate(names):
        path = root / name
        image_format = formats.get(path.suffix.lower())
        if image_format:
            Image.new("RGB", (16, 16), (index, index, index)).save(
                path, format=image_format,
            )
        else:
            path.write_bytes(f"file-{index}-{name}".encode())
        paths.append(str(path))
    return paths


async def _accept(world, paths, *, event_id=ROOT_EVENT, targets=None):
    accept = getattr(world.deliveries, "accept_file_batch", None)
    assert callable(accept), "#402 RED: durable batch admission is missing"
    return await accept(
        event_id=event_id,
        source_session_id="source-402",
        source_name="worker-402",
        source_scope="/scope-402",
        source_paths=paths,
        caption="album caption",
        as_document=False,
        orch_name="orch-402",
        targets=targets or [{
            "target_kind": "primary",
            "chat_id": PRIMARY_CHAT,
            "thread_id": PRIMARY_THREAD,
        }],
    )


@pytest.mark.asyncio
async def test_send_files_12_photos_use_10_plus_2_and_one_caption(batch_world):
    world = batch_world
    paths = _files(world.root, [f"photo-{index:02}.png" for index in range(12)])

    accepted, status, _headers = await _accept(world, paths)
    assert status == 202
    assert accepted["event_id"] == ROOT_EVENT
    assert accepted["delivery_state"] == "QUEUED"
    await world.deliveries.run_chat_deliveries(PRIMARY_CHAT)

    assert [len(group["names"]) for group in world.bot.groups] == [10, 2]
    assert [name for group in world.bot.groups for name in group["names"]] == [
        Path(path).name for path in paths
    ]
    assert all(set(group["types"]) == {"InputMediaPhoto"} for group in world.bot.groups)
    captions = [caption for group in world.bot.groups for caption in group["captions"]]
    assert captions[0] == "📎 worker-402: album caption"
    assert captions[1:] == [None] * 11
    assert world.bot.singles == []


@pytest.mark.asyncio
async def test_send_files_mixed_types_make_stable_homogeneous_groups(batch_world):
    world = batch_world
    names = [
        "photo-0.png", "doc-0.pdf", "photo-1.jpg",
        *[f"doc-{index:02}.txt" for index in range(1, 12)],
        "photo-2.webp",
    ]
    paths = _files(world.root, names)

    _accepted, status, _headers = await _accept(world, paths)
    assert status == 202
    await world.deliveries.run_chat_deliveries(PRIMARY_CHAT)

    assert [len(group["names"]) for group in world.bot.groups] == [3, 10, 2]
    assert all(len(group["names"]) <= 10 for group in world.bot.groups)
    assert [set(group["types"]) for group in world.bot.groups] == [
        {"InputMediaPhoto"}, {"InputMediaDocument"}, {"InputMediaDocument"},
    ]
    assert world.bot.groups[0]["names"] == [
        "photo-0.png", "photo-1.jpg", "photo-2.webp",
    ]
    assert [name for group in world.bot.groups[1:] for name in group["names"]] == [
        "doc-0.pdf", *[f"doc-{index:02}.txt" for index in range(1, 12)],
    ]


@pytest.mark.asyncio
async def test_send_files_bad_path_rejects_whole_batch_before_acceptance(batch_world):
    world = batch_world
    valid = _files(world.root, ["valid-a.png", "valid-b.png"])
    paths = [valid[0], str(world.root / "missing.png"), valid[1]]
    error_type = getattr(world.deliveries, "BatchValidationError", None)
    assert error_type is not None, "#402 RED: batch validation error is missing"

    with pytest.raises(error_type) as caught:
        await _accept(world, paths)

    assert caught.value.invalid == [{
        "index": 1,
        "path": paths[1],
        "error": "FileNotFoundError",
    }]
    with world.db._conn() as connection:
        assert connection.execute("SELECT count(*) FROM tg_file_deliveries").fetchone()[0] == 0
    assert world.bot.groups == []
    assert world.bot.singles == []
    assert not any(path.is_file() for path in (world.root / "outbox").rglob("*"))


@pytest.mark.asyncio
async def test_send_files_root_event_is_idempotent_for_the_ordered_manifest(batch_world):
    world = batch_world
    paths = _files(world.root, ["one.png", "two.png", "three.png"])

    first, first_status, _ = await _accept(world, paths)
    second, second_status, _ = await _accept(world, paths)
    assert (first_status, second_status) == (202, 202)
    assert (first["acceptance"], second["acceptance"]) == (
        "ACCEPTED", "ALREADY_ACCEPTED",
    )
    assert first["event_id"] == second["event_id"] == ROOT_EVENT
    assert first["payload_hash"] == second["payload_hash"]
    with world.db._conn() as connection:
        assert connection.execute("SELECT count(*) FROM tg_file_deliveries").fetchone()[0] == 3

    Path(paths[1]).write_bytes(b"changed")
    conflict, conflict_status, _ = await _accept(world, paths)
    assert conflict_status == 409
    assert conflict["error"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_file_delivery_keys_are_scoped_and_uuid_identity_is_unchanged():
    from app.file_delivery_ids import normalize_file_delivery_event_id

    key = "lada-kp27-0810"
    first = normalize_file_delivery_event_id(key, "/projects/lada", "worker")

    assert first != normalize_file_delivery_event_id(key, "/projects/seedon", "worker")
    assert first != normalize_file_delivery_event_id(key, "/projects/lada", "another-worker")
    assert normalize_file_delivery_event_id(
        ROOT_EVENT, "/projects/lada", "worker",
    ) == ROOT_EVENT


@pytest.mark.asyncio
async def test_scoped_slug_delivery_replays_one_receipt(batch_world):
    world = batch_world
    path = world.root / "slug.pdf"
    path.write_bytes(b"slug payload")
    from app.file_delivery_ids import normalize_file_delivery_event_id
    event_id = normalize_file_delivery_event_id(
        "nedorosl-fon-1410-v2", "/scope-402", "worker-402",
    )
    arguments = dict(
        event_id=event_id,
        source_session_id="source-402",
        source_name="worker-402",
        source_scope="/scope-402",
        source_path=str(path),
        caption="",
        as_document=True,
        orch_name="orch-402",
        targets=[{
            "target_kind": "primary", "chat_id": PRIMARY_CHAT,
            "thread_id": PRIMARY_THREAD,
        }],
    )

    first, first_status, _ = await world.deliveries.accept_file_delivery(**arguments)
    second, second_status, _ = await world.deliveries.accept_file_delivery(**arguments)

    assert (first_status, second_status) == (202, 202)
    assert (first["acceptance"], second["acceptance"]) == (
        "ACCEPTED", "ALREADY_ACCEPTED",
    )
    assert first["event_id"] == second["event_id"] == event_id
    with world.db._conn() as connection:
        assert connection.execute(
            "SELECT count(*) FROM tg_file_deliveries WHERE event_id=?", (event_id,),
        ).fetchone()[0] == 1


@pytest.mark.asyncio
async def test_send_file_same_event_replays_one_accepted_receipt(batch_world):
    world = batch_world
    path = world.root / "single.pdf"
    path.write_bytes(b"single file")

    first, first_status, _ = await world.deliveries.accept_file_delivery(
        event_id=SINGLE_EVENT,
        source_session_id="source-402",
        source_name="worker-402",
        source_scope="/scope-402",
        source_path=str(path),
        caption="single",
        as_document=True,
        orch_name="orch-402",
        targets=[{
            "target_kind": "primary",
            "chat_id": PRIMARY_CHAT,
            "thread_id": PRIMARY_THREAD,
        }],
    )
    repeated, repeated_status, _ = await world.deliveries.accept_file_delivery(
        event_id=SINGLE_EVENT,
        source_session_id="source-402",
        source_name="worker-402",
        source_scope="/scope-402",
        source_path=str(path),
        caption="single",
        as_document=True,
        orch_name="orch-402",
        targets=[{
            "target_kind": "primary",
            "chat_id": PRIMARY_CHAT,
            "thread_id": PRIMARY_THREAD,
        }],
    )

    assert (first_status, repeated_status) == (202, 202)
    assert first["acceptance"] == "ACCEPTED"
    assert repeated["acceptance"] == "ALREADY_ACCEPTED"
    assert first["event_id"] == repeated["event_id"] == SINGLE_EVENT
    assert first["payload_hash"] == repeated["payload_hash"]
    with world.db._conn() as connection:
        assert connection.execute(
            "SELECT count(*) FROM tg_file_deliveries WHERE event_id=?",
            (SINGLE_EVENT,),
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT count(*) FROM tg_file_delivery_targets WHERE event_id=?",
            (SINGLE_EVENT,),
        ).fetchone()[0] == 1

    await world.deliveries.run_chat_deliveries(PRIMARY_CHAT)
    assert len(world.bot.singles) == 1
    assert world.bot.singles[0][:2] == ("document", "single.pdf")
    assert "single" in world.bot.singles[0][2]


@pytest.mark.asyncio
async def test_send_files_mirror_gets_its_own_album(batch_world):
    world = batch_world
    paths = _files(world.root, [f"mirror-{index}.png" for index in range(3)])
    targets = [
        {"target_kind": "primary", "chat_id": PRIMARY_CHAT, "thread_id": PRIMARY_THREAD},
        {"target_kind": "mirror", "chat_id": MIRROR_CHAT, "thread_id": MIRROR_THREAD},
    ]

    await _accept(world, paths, targets=targets)
    await world.deliveries.run_chat_deliveries(PRIMARY_CHAT)
    await world.deliveries.run_chat_deliveries(MIRROR_CHAT)

    assert [(group["chat_id"], group["thread_id"], group["names"]) for group in world.bot.groups] == [
        (PRIMARY_CHAT, PRIMARY_THREAD, ["mirror-0.png", "mirror-1.png", "mirror-2.png"]),
        (MIRROR_CHAT, MIRROR_THREAD, ["mirror-0.png", "mirror-1.png", "mirror-2.png"]),
    ]


@pytest.mark.asyncio
async def test_send_files_mcp_posts_one_batch_event_without_wrapping_send_file(monkeypatch):
    import app.mcp_stdio as mcp

    calls = []
    receipt = {
        "ok": True,
        "acceptance": "ACCEPTED",
        "event_id": ROOT_EVENT,
        "delivery_state": "QUEUED",
        "payload_hash": "a" * 64,
        "files": [{"index": 0}, {"index": 1}],
    }

    async def fake_api(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return receipt

    monkeypatch.setattr(mcp, "_api", fake_api)
    send_files = getattr(mcp, "send_files", None)
    assert callable(send_files), "#402 RED: MCP send_files tool is missing"

    output = await send_files(
        ["/scope/a.png", "/scope/b.png"], "batch", event_id=ROOT_EVENT,
    )

    assert calls == [(
        "POST",
        "/api/tg/send_file",
        {"json": {
            "paths": ["/scope/a.png", "/scope/b.png"],
            "caption": "batch",
            "scope": mcp.SCOPE,
            "sender": mcp.WORKER_NAME or mcp.ROLE,
            "as_document": False,
            "event_id": ROOT_EVENT,
        }, "timeout": 180},
    )]
    assert "Files accepted" in output
    assert ROOT_EVENT in output
    assert "2 files" in output


@pytest.mark.asyncio
async def test_quarantine_snapshot_respects_14_day_ttl_and_preserves_receipt(batch_world):
    from datetime import datetime, timedelta, timezone

    world = batch_world
    path = world.root / "quarantined-archive.zip"
    path.write_bytes(b"zip-blob-evidence")

    event_id = "78d0d47a-31c7-5c15-a442-742141ab060f"
    await world.deliveries.accept_file_delivery(
        event_id=event_id,
        source_session_id="source-q",
        source_name="worker-q",
        source_scope="/scope-q",
        source_path=str(path),
        caption="archive",
        as_document=True,
        orch_name="orch-q",
        targets=[{
            "target_kind": "primary",
            "chat_id": PRIMARY_CHAT,
            "thread_id": PRIMARY_THREAD,
        }],
    )
    with world.db._conn() as connection:
        connection.execute(
            "UPDATE tg_file_delivery_targets SET state='UNKNOWN' WHERE event_id=?",
            (event_id,),
        )

    t0 = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
    # 1) First cleanup moves UNKNOWN blob into quarantine/ and stamps quarantined_at.
    await world.deliveries.cleanup_file_deliveries(now=t0)
    with world.db._conn() as connection:
        row = connection.execute(
            "SELECT snapshot_path, quarantined_at, snapshot_deleted_at FROM tg_file_deliveries WHERE event_id=?",
            (event_id,),
        ).fetchone()
    q_path = Path(row["snapshot_path"])
    assert "quarantine" in q_path.parts
    assert q_path.is_file()
    assert row["quarantined_at"] == t0.isoformat()
    assert row["snapshot_deleted_at"] is None

    # 2) Below 14-day TTL (<14d): quarantined blob is preserved untouched.
    await world.deliveries.cleanup_file_deliveries(now=t0 + timedelta(days=13, hours=23))
    assert q_path.is_file()
    with world.db._conn() as connection:
        row = connection.execute(
            "SELECT snapshot_path, snapshot_deleted_at FROM tg_file_deliveries WHERE event_id=?",
            (event_id,),
        ).fetchone()
    assert row["snapshot_path"] == str(q_path)
    assert row["snapshot_deleted_at"] is None

    # 3) At/past 14-day TTL (>=14d): bulky blob copy and empty event dir are removed,
    #    while DB receipt metadata and UNKNOWN target state stay intact.
    t_expire = t0 + timedelta(days=14, seconds=1)
    await world.deliveries.cleanup_file_deliveries(now=t_expire)
    assert not q_path.exists()
    assert not q_path.parent.exists()
    assert path.is_file()  # original project source file is never touched
    with world.db._conn() as connection:
        row = connection.execute(
            "SELECT event_id, original_name, content_sha256, snapshot_path, quarantined_at, snapshot_deleted_at "
            "FROM tg_file_deliveries WHERE event_id=?",
            (event_id,),
        ).fetchone()
        target_state = connection.execute(
            "SELECT state FROM tg_file_delivery_targets WHERE event_id=?",
            (event_id,),
        ).fetchone()[0]
    assert row["event_id"] == event_id
    assert row["original_name"] == "quarantined-archive.zip"
    assert row["content_sha256"]
    assert row["snapshot_path"] == ""
    assert row["quarantined_at"] == t0.isoformat()
    assert row["snapshot_deleted_at"] == t_expire.isoformat()
    assert target_state == "UNKNOWN"
