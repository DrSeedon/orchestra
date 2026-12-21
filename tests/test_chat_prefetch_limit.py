import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.gzip import GZipMiddleware

from app import db, main
from app.routes import sessions


PREFETCH = {"X-Orchestra-Chat-Prefetch": "1"}
LOGS = "/api/sessions/worker/logs?scope=/test"
BYTE_LIMIT = 256 * 1024


@pytest.fixture
def client():
    db.init_db()
    with db._conn() as conn:
        conn.execute(
            """INSERT INTO sessions(id, name, cwd, scope, model, created_at)
               VALUES ('session-1', 'worker', '/test', '/test', 'test', '2026-12-10')"""
        )
    app = FastAPI()
    app.include_router(sessions.router)
    app.add_middleware(main.AuthMiddleware)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    with TestClient(app) as client:
        yield client


def insert_rows(*contents, kind="text", raw_input=None):
    with db._conn() as conn:
        conn.executemany(
            """INSERT INTO logs(session_id, ts, type, content, tool_raw_input_json)
               VALUES ('session-1', '2026-12-10T12:00:00Z', ?, ?, ?)""",
            ((kind, content, raw_input) for content in contents),
        )


def assert_skipped(response):
    assert response.status_code == 204
    assert response.content == b""
    assert response.headers["cache-control"] == "no-store"
    assert "etag" not in response.headers
    assert "content-encoding" not in response.headers


def test_oversized_forward_page_and_normal_get_etag(client):
    insert_rows("cursor", "first", "x" * (BYTE_LIMIT * 4), "last")
    url = LOGS + "&after_id=1&limit=33"
    full = client.get(url, headers={"Accept-Encoding": "gzip"})
    assert full.status_code == 200
    assert full.headers["content-encoding"] == "gzip"
    assert int(full.headers["content-length"]) < BYTE_LIMIT < len(full.content)
    assert [row["id"] for row in full.json()] == [2, 3, 4]
    assert full.headers["cache-control"] == "no-store"
    assert client.get(url, headers={"If-None-Match": full.headers["etag"]}).status_code == 304
    assert client.get(url, headers={"X-Orchestra-Chat-Prefetch": "0"}).content == full.content
    assert client.get("/api/logs/3", headers=PREFETCH).json()["content"] == full.json()[1]["content"]

    for encoding in ("identity", "gzip"):
        assert_skipped(client.get(url, headers={
            **PREFETCH, "Accept-Encoding": encoding, "If-None-Match": full.headers["etag"],
        }))


@pytest.mark.parametrize(("contents", "kind", "raw_input"), [
    (["😀" * 34_000] * 2, "text", None),
    (["\n" * 70_000] * 2, "text", None),
    (["x" * 140_000], "user_message", None),
    (["small"], "tool", '"' + "x" * BYTE_LIMIT + '"'),
], ids=["utf8", "escaped-controls", "display-content", "raw-tool-input"])
def test_oversize_accounts_for_the_complete_annotated_json(client, contents, kind, raw_input):
    insert_rows("cursor")
    insert_rows(*contents, kind=kind, raw_input=raw_input)
    url = LOGS + "&after_id=1"
    assert len(client.get(url).content) > BYTE_LIMIT
    assert_skipped(client.get(url, headers=PREFETCH))


def test_exact_byte_boundary_and_gzip_keep_the_normal_etag(client):
    insert_rows("cursor", "")
    url = LOGS + "&after_id=1"
    overhead = len(client.get(url).content)
    with db._conn() as conn:
        conn.execute("UPDATE logs SET content = ? WHERE id = 2", ("x" * (BYTE_LIMIT - overhead),))
    plain = client.get(url, headers={"Accept-Encoding": "identity"})
    warm = client.get(url, headers={**PREFETCH, "Accept-Encoding": "gzip"})
    assert warm.status_code == 200
    assert warm.headers["content-encoding"] == "gzip"
    assert warm.headers["etag"] == plain.headers["etag"]
    assert warm.content == plain.content
    assert len(warm.content) == BYTE_LIMIT
    unchanged = client.get(url, headers={**PREFETCH, "If-None-Match": warm.headers["etag"]})
    assert unchanged.status_code == 304
    assert unchanged.content == b""
    with db._conn() as conn:
        conn.execute("UPDATE logs SET content = content || 'x' WHERE id = 2")
    assert_skipped(client.get(url, headers={**PREFETCH, "If-None-Match": warm.headers["etag"]}))


def test_large_forward_content_is_rejected_before_full_rows_are_decoded(client, monkeypatch):
    insert_rows("cursor", "small", "x" * (BYTE_LIMIT * 8))

    def unexpected_decode(row):
        raise AssertionError(f"decoded log {row['id']} before checking its page size")

    monkeypatch.setattr(db, "_decode_log_provenance", unexpected_decode)
    assert_skipped(client.get(LOGS + "&after_id=1", headers=PREFETCH))


@pytest.mark.parametrize(("query", "expected"), [
    ("", range(51, 151)),
    ("&before_id=141&limit=150", range(41, 141)),
    ("&after_id=1&limit=150", range(2, 35)),
    ("&after_id=0&limit=33", range(1, 34)),
    ("&after_id=150", range(0)),
])
def test_prefetch_page_limits_and_cursor_order(client, query, expected):
    insert_rows(*("row",) * 150)
    response = client.get(LOGS + query, headers=PREFETCH)
    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == list(expected)
    assert len(client.get(LOGS).json()) == 150


def test_canonical_backward_projection_keeps_rows_and_etag(client):
    insert_rows("small", "x" * (BYTE_LIMIT * 2), "last")
    url = LOGS + "&before_id=2147483647&limit=100&compact_tools=1&cap=16384"
    normal = client.get(url)
    warm = client.get(url, headers=PREFETCH)
    assert warm.status_code == 200
    assert warm.content == normal.content
    assert warm.headers["etag"] == normal.headers["etag"]
    assert [row["id"] for row in warm.json()] == [1, 2, 3]
    assert warm.json()[1]["trunc"] == BYTE_LIMIT * 2
    assert_skipped(client.get(url + "&max_bytes=2048", headers=PREFETCH))
    assert_skipped(client.get(LOGS + "&before_id=4", headers=PREFETCH))


def test_prefetch_keeps_route_authorization_and_not_found(client):
    insert_rows("x" * (BYTE_LIMIT * 2))
    invalid_proof = {"X-Orchestra-Session-Id": "session-1", "X-Orchestra-MCP-Proof": "invalid"}
    for url, headers, status in (
        (LOGS, invalid_proof, 403),
        (LOGS.replace("/worker/", "/missing/"), {}, 404),
    ):
        normal = client.get(url, headers=headers)
        warm = client.get(url, headers={**headers, **PREFETCH})
        assert warm.status_code == normal.status_code == status
        assert warm.content == normal.content


def test_prefetch_keeps_dashboard_authentication(client, monkeypatch):
    insert_rows("x" * (BYTE_LIMIT * 2))
    monkeypatch.setattr(main, "is_auth_enabled", lambda: True)
    normal = client.get(LOGS)
    warm = client.get(LOGS, headers=PREFETCH)
    assert warm.status_code == normal.status_code == 401
    assert warm.content == normal.content
