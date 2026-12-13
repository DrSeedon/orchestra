import asyncio
import json
import re
import threading

import pytest

from app import tool_output_compactor as compactor
from app.tool_output_compactor import MAX_PAGE_CHARS, ToolResultStore


@pytest.fixture
def store():
    store = ToolResultStore()
    try:
        yield store
    finally:
        store.close()


@pytest.fixture
def off_loop_store(store, monkeypatch):
    calling_thread = threading.get_ident()
    original_read = store.read

    def read_from_worker(*args, **kwargs):
        assert threading.get_ident() != calling_thread
        return original_read(*args, **kwargs)

    monkeypatch.setattr(store, "read", read_from_worker)
    return store


def archive(store, lines, *, owner="session", reader_tool="read_tool_result_page", budget=64):
    raw = lines + ("ordinary archived tail\n" * 100)
    receipt = json.loads(store.present(raw, owner=owner, reader_tool=reader_tool, budget=budget))
    return receipt, raw


@pytest.mark.parametrize("rolled", [False, True])
def test_search_keeps_legacy_unicode_character_pagination(store, rolled):
    head = "é🐈\r\nHTTP 504\rNested line\n"
    receipt, raw = archive(store, head + ("padding\n" * 34_000 if rolled else ""))
    result_id = receipt["result_id"]
    options = {"result_id": result_id, "owner": "session", "cursor": 2, "limit": 7}
    expected = {
        "result_id": result_id, "text": raw[2:9], "cursor": 2, "total_chars": len(raw),
        "omitted_chars": len(raw) - 7, "complete": False, "next_cursor": 9,
    }
    assert store.read(**options) == expected
    search = store.read(result_id, owner="session", query="http 504", context_lines=1)
    assert search["text"] == "@@ lines 1-3 @@\n    1: é🐈\n    2: HTTP 504\n    3: Nested line"
    assert store.read(result_id, owner="session", cursor=9, limit=7)["text"] == raw[9:16]
    assert store.read(**options, query="") == expected
    assert store.read(**options, query=" \t\n", context_lines=-1) == expected
    assert store.read(result_id, owner="session", cursor=len(raw), query="") == {
        **expected, "text": "", "cursor": len(raw), "omitted_chars": len(raw),
        "complete": True, "next_cursor": None,
    }
    with pytest.raises(ValueError, match="^cursor must be a nonnegative character offset$"):
        store.read(result_id, owner="session", cursor=True)
    with pytest.raises(ValueError, match="^cursor is beyond the end of the result$"):
        store.read(result_id, owner="session", cursor=len(raw) + 1)


def test_phrase_precedes_all_terms_and_fallback_ranks_distinct_terms(store):
    receipt, _ = archive(store,
        "HTTP 504 at ingress\n"
        "504 response in HTTP\n"
        "network network network\n"
        "separation\n"
        "UPSTREAM connect timed out on the network\n"
        "separation\n"
        "connect UPSTREAM again\n"
    )
    opts = {"result_id": receipt["result_id"], "owner": "session", "context_lines": 0}
    exact = store.read(**opts, query="http 504")
    assert exact["match_mode"] == "phrase" and exact["total_matches"] == 1
    assert "HTTP 504 at ingress" in exact["text"]
    assert "response in HTTP" not in exact["text"]

    all_terms = store.read(**opts, query="504 HTTP")
    assert all_terms["match_mode"] == "all_terms" and all_terms["total_matches"] == 2
    assert all_terms["total_hunks"] == 1

    any_term = store.read(**opts, query="upstream network network absent")
    assert any_term["match_mode"] == "any_term" and any_term["total_matches"] == 3
    assert re.findall(r"@@ lines (\d+)-", any_term["text"]) == ["5", "3", "7"]
    assert store.read(**opts, query="upstream network network absent", limit=70)["next_cursor"] == 1
    assert "network network network" in store.read(
        **opts, query="upstream network network absent", cursor=1, limit=70,
    )["text"]


def test_regex_uses_bounded_case_insensitive_line_prefix(store, monkeypatch):
    receipt, _ = archive(store, "diagnostic e42\nHTTP   503\n" + ("x" * 100_000) + " HTTP 504\n")
    opts = {"result_id": receipt["result_id"], "owner": "session", "context_lines": 0}
    pattern = r"^http\s+5\d{2}$|^DIAGNOSTIC E[0-9]{2}$"
    result = store.read(**opts, query=pattern, regex=True)
    assert result["regex"] and result["match_mode"] == "regex"
    assert result["query"] == pattern and result["total_matches"] == 2
    assert "HTTP   503" in result["text"] and "diagnostic e42" in result["text"]
    assert store.read(**opts, query="http 504")["total_matches"] == 1
    monkeypatch.setattr(compactor, "_REGEX_SCAN_SECONDS", -1)
    with pytest.raises(ValueError, match="regex search exceeded its time budget"):
        store.read(**opts, query=pattern, regex=True)


@pytest.mark.parametrize(("kwargs", "message"), [
    ({"cursor": True}, "nonnegative hunk index"),
    ({"cursor": -1}, "nonnegative hunk index"),
    ({"cursor": 1.0}, "nonnegative hunk index"),
    ({"cursor": "0"}, "nonnegative hunk index"),
    ({"limit": False}, "positive character count"),
    ({"limit": 0}, "positive character count"),
    ({"limit": 2.5}, "positive character count"),
    ({"context_lines": True}, "integer from 0 to 10"),
    ({"context_lines": -1}, "integer from 0 to 10"),
    ({"context_lines": 11}, "integer from 0 to 10"),
    ({"context_lines": "2"}, "integer from 0 to 10"),
    ({"query": 20}, "query must be a string"),
    ({"query": "q" * 513}, "at most 512 characters"),
    ({"regex": "yes"}, "regex must be a boolean"),
    ({"regex": True, "query": ""}, "regex query must not be empty"),
    ({"regex": True, "query": "("}, "invalid regex:"),
    ({"regex": True, "query": "(a+)+"}, "unsafe regex:"),
    ({"regex": True, "query": "(.*)*"}, "unsafe regex:"),
    ({"regex": True, "query": "([a-z]+)+"}, "unsafe regex:"),
    ({"regex": True, "query": "(a|aa)+z"}, "unsafe regex:"),
    ({"regex": True, "query": "a*a*a*z"}, "unsafe regex:"),
    ({"regex": True, "query": "q" * 257}, "at most 256 characters"),
])
def test_invalid_search_parameters(store, kwargs, message):
    receipt, _ = archive(store, "HTTP 504\n")
    with pytest.raises(ValueError, match=message):
        store.read(receipt["result_id"], owner="session", **{"query": "HTTP", **kwargs})


@pytest.mark.parametrize(("context", "ranges"), [
    (0, ["1-1", "4-4", "9-9", "15-15"]),
    (2, ["1-11", "13-17"]),
    (10, ["1-25"]),
])
def test_context_merges_overlapping_and_adjacent_hunks(store, context, ranges):
    lines = ["match" if n in {1, 4, 9, 15} else f"line {n}" for n in range(1, 16)]
    receipt, raw = archive(store, "\n".join(lines) + "\n")
    page = store.read(receipt["result_id"], owner="session", query="MATCH", context_lines=context)
    assert page["total_matches"] == page["returned_matches"] == 4
    assert page["total_hunks"] == page["returned_hunks"] == len(ranges)
    assert page["total_lines"] == len(raw.splitlines())
    assert page["total_chars"] == len(raw)
    assert re.findall(r"@@ lines ([0-9-]+) @@", page["text"]) == ranges
    assert "    1: match" in page["text"]


def test_hunk_cursor_packs_consecutive_hunks_and_caps_oversized_lines(store):
    receipt, _ = archive(store, "match\nseparation\nmatch\nseparation\nmatch " + "🐈" * 100_000 + "\n")
    opts = {"result_id": receipt["result_id"], "owner": "session", "query": "match", "context_lines": 0}
    first = store.read(**opts, limit=60)
    assert (first["cursor"], first["next_cursor"], first["complete"]) == (0, 2, False)
    assert first["total_matches"] == first["total_hunks"] == 3
    assert first["returned_matches"] == first["returned_hunks"] == 2
    assert len(first["text"]) <= 60
    for limit in (1, 48, MAX_PAGE_CHARS + 1):
        last = store.read(**opts, cursor=2, limit=limit)
        assert last["returned_hunks"] == last["returned_matches"] == 1
        assert last["complete"] and last["next_cursor"] is None
        assert len(last["text"]) == min(limit, MAX_PAGE_CHARS)
        assert last["text"].endswith("…")
    with pytest.raises(ValueError, match="^cursor is beyond the end of the search results$"):
        store.read(**opts, cursor=3)


def test_zero_matches_cursor_and_scope_and_expiry(store, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(compactor.time, "monotonic", lambda: clock[0])
    receipt, raw = archive(store, "HTTP 504\n")
    opts = {"result_id": receipt["result_id"], "query": "missing", "owner": "session"}
    assert store.read(**opts) == {
        "result_id": receipt["result_id"], "query": "missing", "regex": False, "context_lines": 2,
        "match_mode": "phrase", "text": "", "cursor": 0, "next_cursor": None, "complete": True,
        "total_matches": 0, "returned_matches": 0, "total_hunks": 0, "returned_hunks": 0,
        "total_lines": len(raw.splitlines()), "total_chars": len(raw),
    }
    with pytest.raises(ValueError, match="^cursor is beyond the end of the search results$"):
        store.read(**opts, cursor=1)
    with pytest.raises(ValueError, match="outside caller scope"):
        store.read(**{**opts, "owner": "other"})
    clock[0] += store.ttl_seconds
    with pytest.raises(ValueError, match="tool result unavailable"):
        store.read(**opts)


@pytest.mark.asyncio
async def test_search_does_not_hold_store_lock_and_survives_eviction(monkeypatch, store):
    receipt, raw = archive(store, "HTTP 504\n")
    result_id = receipt["result_id"]
    store.max_results = 1
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original_scan = compactor._scan_search

    def wait_then_scan(*args):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return original_scan(*args)

    monkeypatch.setattr(compactor, "_scan_search", wait_then_scan)
    search = asyncio.create_task(asyncio.to_thread(store.read, result_id, owner="session", query="504"))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        offset = await asyncio.wait_for(
            asyncio.to_thread(store.read, result_id, owner="session", limit=8), timeout=3,
        )
        assert offset["text"] == raw[:8]
        await asyncio.wait_for(asyncio.to_thread(archive, store, "new result\n"), timeout=3)
        with pytest.raises(ValueError, match="tool result unavailable"):
            store.read(result_id, owner="session", query="504")
    finally:
        release.set()
        page = await search
    assert page["total_matches"] == 1


@pytest.mark.asyncio
async def test_mcp_direct_and_deferred_search_schema_and_errors(monkeypatch, off_loop_store):
    from app import mcp_stdio as mcp

    store = off_loop_store
    monkeypatch.setattr(mcp, "TOOL_RESULTS", store)
    monkeypatch.setattr(mcp, "SCOPE", "/project")
    monkeypatch.setattr(mcp, "SESSION_ID", "session")
    monkeypatch.setattr(mcp, "ROLE", "worker")
    monkeypatch.setattr(mcp, "ACCESS_MODE", "full")
    monkeypatch.setattr(mcp, "DISABLED_TOOLS", set())
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    name = "read_log_result_page"
    receipt, _ = archive(store, "HTTP 504\n", owner="/project:session", reader_tool=name, budget=512)
    assert receipt["read_with"].startswith(name + "(") and 'query=""' in receipt["read_with"]
    tools = {tool.name: tool for tool in await mcp.mcp.list_tools()}
    assert name not in tools and name in tools["orchestra_tool_call"].description
    described = await mcp.mcp.call_tool("orchestra_tool_describe", {"tool": name})
    schema = described.structuredContent["result"]["inputSchema"]
    assert schema["required"] == ["result_id"]
    assert set(schema["properties"]) == {"result_id", "cursor", "limit", "query", "regex", "context_lines"}

    args = {"result_id": receipt["result_id"], "query": r"http [0-9]+", "regex": True, "context_lines": 0}
    for via_meta in (False, True):
        async def call(arguments):
            if via_meta:
                return await mcp.mcp.call_tool("orchestra_tool_call", {"tool": name, "arguments": arguments})
            return await mcp.mcp.call_tool(name, arguments)

        found = await call(args)
        assert not found.isError
        assert json.loads(found.structuredContent["result"])["total_matches"] == 1
        for invalid in ({"query": "("}, {"cursor": True}, {"limit": 1.0}, {"context_lines": "2"}, {"regex": 1}):
            result = await call({**args, **invalid})
            assert result.isError and result.structuredContent["error"]["code"] == "invalid_argument"
        for key, value in (("SESSION_ID", "other"), ("SCOPE", "/other")):
            with monkeypatch.context() as patch:
                patch.setattr(mcp, key, value)
                result = await call(args)
                assert result.isError and result.structuredContent["error"]["code"] == "tool_result_unavailable"
    store.ttl_seconds = 0
    expired = await mcp.mcp.call_tool(name, args)
    assert expired.isError and expired.structuredContent["error"]["code"] == "tool_result_unavailable"


@pytest.mark.asyncio
async def test_harness_dispatch_search_and_schema(monkeypatch, off_loop_store, tmp_path):
    from app.harness import tools

    store = off_loop_store
    monkeypatch.setattr(tools, "TOOL_RESULTS", store)
    name = "read_tool_result_page"
    receipt, _ = archive(store, "HTTP 504\n", owner=str(tmp_path), budget=512)
    assert receipt["read_with"].startswith(name + "(") and 'query=""' in receipt["read_with"]
    schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in tools.readonly_tool_schemas()}
    assert schemas[name]["required"] == ["result_id"]
    assert set(schemas[name]["properties"]) == {"result_id", "cursor", "limit", "query", "regex", "context_lines"}
    args = {"result_id": receipt["result_id"], "query": r"HTTP 50[0-9]", "regex": True, "context_lines": 0}
    page, changed = await tools.dispatch(name, args, str(tmp_path))
    assert not changed and json.loads(page)["text"] == "@@ lines 1-1 @@\n    1: HTTP 504"
    error, changed = await tools.dispatch(name, {**args, "context_lines": True}, str(tmp_path))
    assert not changed and "context_lines must be an integer" in error
