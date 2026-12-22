import sqlite3
from contextlib import closing

import pytest

from app import tg_read_native

_SESSION = "synthetic-session"
_DEST = (_SESSION, -100123, 42)
_NATIVE = "11111111-2222-4333-8444-555555555555"
_EVENT = "66666666-7777-4888-8999-aaaaaaaaaaaa"
_TURN = "0123456789abcdef" * 2
_CALL = b"call_A0123456789abcDEF_-"
_TIMES = b"Created At: 2026-01-02T03:04:05+00:00\nCompleted At: 2026-01-02T03:05:06+00:00\n"
_HELP = b"Terminal delivery failures wake the sender automatically; do not poll. "
_SINGLE = (
    b"File accepted; event_id=" + _EVENT.encode() + b"; state=QUEUED. " + _HELP
    + b"If the call outcome was ambiguous, repeat send_file with event_id=" + _EVENT.encode() + b"."
)
_BATCH = (
    b"Files accepted; event_id=" + _EVENT.encode() + b"; state=SENT; 3 files. " + _HELP
    + b"If the call outcome was ambiguous, repeat send_files with event_id=" + _EVENT.encode() + b"."
)


def _varint(number):
    encoded = bytearray()
    while number >= 128:
        encoded.append((number & 127) | 128)
        number >>= 7
    return bytes(encoded) + bytes([number])


def _field(number, data):
    return _varint(number * 8 + 2) + _varint(len(data)) + data


def _metadata(call=_CALL, tool=b"mcp_orchestra_0123456789ab_send_file"):
    return _field(4, _field(1, call) + _field(2, tool))


def _log(call=_CALL, *, step="", tool="send_file", **changes):
    return {
        "id": 9, "session_id": _SESSION, "type": "tool_result", "content": "",
        "tool_use_id": f"acp:{_NATIVE}:{_TURN}:{step}{call.decode()}",
        "tool_name": f"mcp__orchestra__{tool}", "tool_is_error": 0,
    } | changes


def _insert(native, idx=0, *, metadata=None, payload=None, result=_TIMES + _SINGLE,
            step_type=132, status=3, step_format=0):
    if metadata is None:
        metadata = _metadata()
    if payload is None:
        payload = _field(5, metadata) + _field(140, _field(2, _field(1, result)))
    native.execute(
        "INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?)",
        (idx, step_type, status, step_format, metadata, payload),
    )
    native.commit()


@pytest.fixture
def store(tmp_path, monkeypatch):
    from app.native_requests import profile_key

    home = tmp_path / "synthetic-profile"
    monkeypatch.setattr("app.backend_antigravity.ANTIGRAVITY_AUTH_HOME", home)
    path = home / ".gemini" / "antigravity-acp" / "conversations" / f"{_NATIVE}.db"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(":memory:")) as app_db, closing(sqlite3.connect(path)) as native:
        app_db.execute("CREATE TABLE acp_session_bindings (profile_key, native_id, owner_id, epoch)")
        app_db.execute(
            "INSERT INTO acp_session_bindings VALUES (?, ?, ?, ?)",
            (profile_key(home), _NATIVE, _SESSION, "synthetic-epoch"),
        )
        app_db.commit()
        native.execute("""
            CREATE TABLE steps (
                idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, step_format INTEGER,
                metadata BLOB, step_payload BLOB
            )
        """)
        yield app_db, native, path


def test_reads_unique_native_wal_receipt_read_only(store, monkeypatch):
    app_db, native, path = store
    assert native.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    native.execute("PRAGMA wal_autocheckpoint=0")
    before = path.read_bytes()
    _insert(native)
    wal = path.with_name(path.name + "-wal")
    wal_before = wal.read_bytes()
    opens = []
    connect = sqlite3.connect

    def observe_open(database, *args, **kwargs):
        connection = connect(database, *args, **kwargs)
        opens.append((database, kwargs, []))
        connection.set_trace_callback(opens[-1][2].append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", observe_open)
    assert tg_read_native.lookup(app_db, _DEST, _log()) == _EVENT
    [(uri, options, queries)] = opens
    assert uri == path.as_uri() + "?mode=ro"
    assert options == {"uri": True, "timeout": 0.1}
    assert "PRAGMA query_only=ON" in queries
    assert path.read_bytes() == before and wal.read_bytes() == wal_before
    assert {item.name for item in path.parent.iterdir()} == {
        path.name, path.name + "-shm", path.name + "-wal",
    }


def test_batch_with_optional_step_matches_receipt_and_ignores_substring(store):
    app_db, native, _ = store
    _insert(native, metadata=_metadata(_CALL + b"-other"))
    _insert(native, 1, metadata=_metadata(tool=b"mcp_orchestra_0123456789ab_send_files"),
            result=_TIMES + _BATCH)
    assert tg_read_native.lookup(app_db, _DEST, _log(step="12:", tool="send_files")) == _EVENT
    assert tg_read_native.lookup(app_db, _DEST, _log(step="12:")) is None


@pytest.mark.parametrize("changes", [
    {"content": "already has a result"},
    {"type": "tool_update"},
    {"tool_is_error": 1},
    {"tool_name": "mcp__orchestra__publish_artifact"},
    {"session_id": "foreign"},
    {"tool_use_id": f"acp:../synthetic:{_TURN}:{_CALL.decode()}"},
    {"tool_use_id": f"acp:{_NATIVE}:short:{_CALL.decode()}"},
    {"tool_use_id": f"acp:{_NATIVE}:{_TURN}:../{_CALL.decode()}"},
    {"tool_use_id": f"acp:{_NATIVE}:{_TURN}:1:2:{_CALL.decode()}"},
])
def test_rejects_ineligible_log_without_opening_native_db(store, monkeypatch, changes):
    app_db, native, _ = store
    _insert(native)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("native database opened"))
    assert tg_read_native.lookup(app_db, _DEST, _log(**changes)) is None


@pytest.mark.parametrize("binding_change", [
    "DELETE FROM acp_session_bindings",
    "UPDATE acp_session_bindings SET owner_id='foreign'",
    "UPDATE acp_session_bindings SET profile_key='foreign'",
    "UPDATE acp_session_bindings SET native_id='foreign'",
    "INSERT INTO acp_session_bindings SELECT * FROM acp_session_bindings",
])
def test_rejects_missing_foreign_or_ambiguous_binding(store, monkeypatch, binding_change):
    app_db, native, _ = store
    _insert(native)
    app_db.execute(binding_change)
    app_db.commit()
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("native database opened"))
    assert tg_read_native.lookup(app_db, _DEST, _log()) is None


def test_never_reads_native_db_inside_orchestra_write_transaction(store, monkeypatch):
    app_db, native, _ = store
    _insert(native)
    app_db.execute("BEGIN IMMEDIATE")
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("native database opened"))
    assert tg_read_native.lookup(app_db, _DEST, _log()) is None


@pytest.mark.parametrize("native_columns", [{"step_type": 131}, {"status": 2}, {"step_format": 1}])
def test_ignores_noncompleted_mcp_steps(store, native_columns):
    app_db, native, _ = store
    _insert(native, **native_columns)
    assert tg_read_native.lookup(app_db, _DEST, _log()) is None


def test_duplicate_exact_id_is_ambiguous_even_if_one_tool_is_wrong(store):
    app_db, native, _ = store
    _insert(native)
    _insert(native, 1, metadata=_metadata(tool=b"mcp_orchestra_0123456789ab_send_message"))
    assert tg_read_native.lookup(app_db, _DEST, _log()) is None


@pytest.mark.parametrize("payload", [
    _field(5, _metadata()) + _field(141, _field(2, _field(1, _TIMES + _SINGLE))),
    _field(5, _metadata()) + _field(140, _field(2, _field(3, _TIMES + _SINGLE))),
    _field(5, _metadata(_CALL + b"x")) + _field(140, _field(2, _field(1, _TIMES + _SINGLE))),
    _field(5, _metadata()) + _field(5, _metadata()) + _field(140, _field(2, _field(1, _TIMES + _SINGLE))),
    _field(5, _metadata()) + _field(140, _field(2, _field(1, _TIMES + _SINGLE) * 2)),
    _field(5, _metadata()) + b"\x80" * 10,
    _field(5, _metadata()) + _field(140, _field(2, _field(1, _TIMES + _SINGLE)))[:-1],
    _field(5, _metadata()) + _field(100, b"z" * 65536),
])
def test_rejects_wrong_path_duplicate_truncated_or_oversized_payload(store, payload):
    app_db, native, _ = store
    _insert(native, payload=payload)
    assert tg_read_native.lookup(app_db, _DEST, _log()) is None


@pytest.mark.parametrize("metadata", [
    _metadata(tool=b"mcp_other_0123456789ab_send_file"),
    _metadata(tool=b"send_file"),
    _metadata(tool=b"mcp_orchestra_0123456789ab_send_file "),
    _metadata(tool=b"mcp_orchestra_0123456789ab_send_files"),
    _field(4, _field(1, _CALL) * 2 + _field(2, b"mcp_orchestra_0123456789ab_send_file")),
    _metadata() + _field(9, b"z" * 65536),
])
def test_rejects_wrong_tool_ambiguous_id_or_oversized_metadata(store, metadata):
    app_db, native, _ = store
    _insert(native, metadata=metadata)
    assert tg_read_native.lookup(app_db, _DEST, _log()) is None


@pytest.mark.parametrize("receipt", [
    _SINGLE,
    _TIMES + _SINGLE + b"\n",
    _TIMES + b"Other tool display: " + _SINGLE,
    _TIMES.replace(b"2026-01-02", b"2026-02-31") + _SINGLE,
    _TIMES + _SINGLE.replace(b"state=QUEUED", b"state=UNRECOGNIZED"),
    _TIMES + _SINGLE.replace(_EVENT.encode(), b"------------------------------------"),
    _TIMES + _SINGLE[:-2] + b"b.",
])
def test_rejects_malformed_receipt_text(store, receipt):
    app_db, native, _ = store
    _insert(native, result=receipt)
    assert tg_read_native.lookup(app_db, _DEST, _log()) is None


def test_only_considers_latest_1024_steps_including_ineligible_steps(store):
    app_db, native, _ = store
    _insert(native)
    unrelated = _metadata(b"call_other")
    large_metadata = unrelated + _field(9, b"z" * (18_137 - len(unrelated) - 4))
    assert len(large_metadata) == 18_137
    _insert(native, 1, metadata=large_metadata)
    native.executemany(
        "INSERT INTO steps (idx, step_type, status, step_format, metadata) VALUES (?, 132, 3, 0, ?)",
        [(i, unrelated) for i in range(2, 304)],
    )
    native.executemany("INSERT INTO steps (idx, step_type) VALUES (?, 1)", [(i,) for i in range(304, 1024)])
    native.commit()
    assert tg_read_native.lookup(app_db, _DEST, _log()) == _EVENT
    native.execute("INSERT INTO steps (idx, step_type) VALUES (1024, 1)")
    native.commit()
    assert tg_read_native.lookup(app_db, _DEST, _log()) is None


@pytest.mark.parametrize("component", ["profile", "conversations", "db", "-wal", "-shm"])
def test_does_not_follow_symlinks(store, component, monkeypatch):
    app_db, native, path = store
    if component.startswith("-"):
        assert native.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    _insert(native)
    chosen = {
        "profile": path.parents[3],
        "conversations": path.parent,
        "db": path,
        "-wal": path.with_name(path.name + "-wal"),
        "-shm": path.with_name(path.name + "-shm"),
    }[component]
    moved = chosen.with_name(chosen.name + ".moved")
    chosen.rename(moved)
    chosen.symlink_to(moved, target_is_directory=moved.is_dir())
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("native database opened"))
    try:
        assert tg_read_native.lookup(app_db, _DEST, _log()) is None
    finally:
        chosen.unlink()
        moved.rename(chosen)


def test_reads_cleanly_closed_wal_without_creating_sidecars(store):
    app_db, native, path = store
    assert native.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    _insert(native)
    native.close()
    before = path.read_bytes()
    assert list(path.parent.iterdir()) == [path]
    assert tg_read_native.lookup(app_db, _DEST, _log()) == _EVENT
    assert path.read_bytes() == before and list(path.parent.iterdir()) == [path]


def test_rejects_incomplete_wal_sidecars(store, monkeypatch):
    app_db, native, path = store
    assert native.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    _insert(native)
    shm = path.with_name(path.name + "-shm")
    moved = shm.with_name(shm.name + ".moved")
    shm.rename(moved)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("native database opened"))
    try:
        assert tg_read_native.lookup(app_db, _DEST, _log()) is None
    finally:
        moved.rename(shm)


def test_discards_closed_wal_read_when_writer_reopens(store, monkeypatch):
    app_db, native, path = store
    assert native.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    _insert(native)
    native.close()
    connect = sqlite3.connect
    with closing(connect(path)) as writer:
        def reopen_wal(database, *args, **kwargs):
            assert database == path.as_uri() + "?mode=ro&immutable=1"
            _insert(writer, 1)
            return connect(database, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", reopen_wal)
        assert tg_read_native.lookup(app_db, _DEST, _log()) is None
