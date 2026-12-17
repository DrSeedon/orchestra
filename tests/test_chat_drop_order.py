"""Batch attachment ordering through the dashboard's real upload queue."""

import re

import pytest
from playwright.sync_api import expect

from tests.test_frontend import dashboard_browser  # noqa: F401
from tests.test_offline_upload_cache_v1470 import (
    _make_rows,
    _open_v1470_harness,
    _wait_chat_ready,
)


@pytest.fixture
def composer(dashboard_browser):
    alpha = {"id": "sa", "name": "alpha", "scope": "/alpha", "status": "idle", "role": "orchestrator"}
    beta = {**alpha, "id": "sb", "name": "beta", "scope": "/beta"}
    same_name = {**alpha, "id": "sw", "scope": "/beta", "role": "worker"}
    page, state, _, errors = _open_v1470_harness(
        dashboard_browser,
        lang="en",
        orchestrators=[alpha, beta],
        sessions_by_scope={"/alpha": [alpha], "/beta": [beta, same_name]},
        logs_by_key={
            ("/alpha", "alpha"): _make_rows("sa", 101, 2),
            ("/beta", "beta"): _make_rows("sb", 201, 2),
            ("/beta", "alpha"): _make_rows("sw", 301, 2),
        },
    )
    held = {}

    def hold_upload(route):
        body = route.request.post_data or ""
        filename = re.search(r'filename="([^"]+)"', body)[1]
        held[filename] = route
        page.evaluate(
            """name => {
                window.heldUploads ??= {};
                window.heldUploads[name] = (window.heldUploads[name] || 0) + 1;
            }""",
            filename,
        )

    page.route("**/api/upload", hold_upload)
    _wait_chat_ready(page, "alpha", 102)
    try:
        yield page, state, held
        assert errors == []
    finally:
        state["context"].close()


def _drop(page, names):
    return page.locator("#chat-input").evaluate(
        """(input, names) => {
            const dataTransfer = new DataTransfer();
            for (const name of names) {
                dataTransfer.items.add(new File([name], name, {type: 'text/plain'}));
            }
            input.dispatchEvent(new DragEvent('drop', {
                bubbles: true, cancelable: true, dataTransfer,
            }));
            return [...document.querySelectorAll('.upload-file-card')].map(card => card.dataset.fileName);
        }""",
        names,
    )


def _succeed(held, name, path=None):
    held.pop(name).fulfill(json={"path": path or f"/tmp/{name}"})


def _wait_for_uploads(page, *names, attempt=1):
    page.wait_for_function(
        "([names, attempt]) => names.every(name => window.heldUploads?.[name] === attempt)",
        arg=[names, attempt],
    )


@pytest.mark.parametrize("entry", ["drop", "picker"])
def test_batch_uses_selection_order_at_caret_after_reversed_responses(composer, entry):
    page, _, held = composer
    names = ["z-first.txt", "a-second.txt"]
    input_box = page.locator("#chat-input")
    input_box.fill("before REPLACE after")
    input_box.evaluate("(input) => input.setSelectionRange(7, 14)")
    if entry == "drop":
        assert _drop(page, names) == names
    else:
        page.set_viewport_size({"width": 430, "height": 880})
        with page.expect_file_chooser() as picker:
            page.locator("#attach-btn").click()
        picker.value.set_files([
            {"name": name, "mimeType": "text/plain", "buffer": name.encode()} for name in names
        ])
    expect(page.locator(".upload-file-card")).to_have_count(2)
    # Both requests must reach the route before either response is released.
    _wait_for_uploads(page, *names)
    _succeed(held, names[1])
    page.wait_for_function("() => _pendingUploads.size === 1")
    _succeed(held, names[0])
    page.wait_for_function("() => _pendingUploads.size === 0")
    expected = "before \n/tmp/z-first.txt\n/tmp/a-second.txt\n after"
    assert input_box.input_value() == expected
    caret = expected.index("\n after")
    assert input_box.evaluate("(input) => [input.selectionStart, input.selectionEnd]") == [caret, caret]


@pytest.mark.parametrize("first_result", ["failure", "cancel", "retry"])
def test_batch_releases_successes_in_order_after_failure_cancel_or_retry(composer, first_result):
    page, _, held = composer
    names = ["first.txt", "z-middle.txt", "a-last.txt"]
    assert _drop(page, names) == names
    _wait_for_uploads(page, *names)
    _succeed(held, names[2])
    page.wait_for_function("() => _pendingUploads.size === 2")
    _succeed(held, names[1])
    page.wait_for_function("() => _pendingUploads.size === 1")
    first = page.locator('[data-file-name="first.txt"]')
    expected = "/tmp/z-middle.txt \n/tmp/a-last.txt "
    if first_result == "failure":
        held.pop(names[0]).fulfill(status=400, json={"error": "blocked file"})
        expect(page.locator("#chat-drop-error")).to_contain_text("first.txt: blocked file")
    elif first_result == "cancel":
        first.locator(".upload-file-remove").click()
        expect(first).to_have_count(0)
    else:
        page.evaluate("() => Object.defineProperty(navigator, 'onLine', {value: false, configurable: true})")
        held.pop(names[0]).fulfill(status=503, json={"error": "offline"})
        expect(first).to_have_attribute("data-upload-status", "waiting_network")
        page.evaluate("() => { delete navigator.onLine; window._retryOfflineQueues(); }")
        _wait_for_uploads(page, names[0], attempt=2)
        _succeed(held, names[0])
        expected = "/tmp/first.txt \n" + expected
    page.wait_for_function("() => _pendingUploads.size === 0")
    expect(page.locator("#chat-input")).to_have_value(expected)


def test_send_claims_completed_later_upload_and_does_not_restore_it_to_draft(composer):
    page, state, held = composer
    names = ["first.txt", "second.txt"]
    input_box = page.locator("#chat-input")
    input_box.fill("send together")
    assert _drop(page, names) == names
    _wait_for_uploads(page, *names)
    _succeed(held, names[1])
    page.wait_for_function("() => _pendingUploads.size === 1")
    page.locator("#send-btn").click()
    expect(page.locator(".chat-pending-attachments .chat-pending-file-name")).to_have_text(names)
    expect(input_box).to_have_value("")
    assert state["send_requests"] == []

    page.evaluate("() => selectOrchestrator('beta', '/beta')")
    _wait_chat_ready(page, "beta", 202)
    input_box.fill("other draft")
    with page.expect_response("**/api/sessions/alpha/send"):
        _succeed(held, names[0])
    assert [(r["body"]["scope"], r["body"]["message"]) for r in state["send_requests"]] == [
        ("/alpha", "send together\n/tmp/first.txt\n/tmp/second.txt")
    ]
    expect(input_box).to_have_value("other draft")
    page.evaluate("() => selectOrchestrator('alpha', '/alpha')")
    _wait_chat_ready(page, "alpha", 102)
    expect(input_box).to_have_value("")
    expect(page.locator(".upload-file-card")).to_have_count(0)


def test_queued_batch_can_send_successes_after_removing_failed_file(composer):
    page, state, held = composer
    names = ["first.txt", "z-middle.txt", "a-last.txt", "copy.txt"]
    input_box = page.locator("#chat-input")
    input_box.fill("send together")
    assert _drop(page, names) == names
    _wait_for_uploads(page, *names)
    _succeed(held, "copy.txt", "/tmp/a-last.txt")
    _succeed(held, "a-last.txt")
    page.wait_for_function("() => _pendingUploads.size === 2")
    page.locator("#send-btn").click()
    _succeed(held, "z-middle.txt")
    held.pop("first.txt").fulfill(status=413, json={"error": "file too large (max 2000 MB)"})
    pending = page.locator(".chat-pending-queued")
    expect(pending).to_have_attribute("data-pending-status", "error")
    expect(pending.locator(".chat-pending-retry")).to_be_hidden()
    assert state["send_requests"] == []

    with page.expect_response("**/api/sessions/alpha/send"):
        pending.get_by_role("button", name="Cancel upload: first.txt").click()
    assert [r["body"]["message"] for r in state["send_requests"]] == [
        "send together\n/tmp/z-middle.txt\n/tmp/a-last.txt"
    ]
    expect(input_box).to_have_value("")


def test_slow_batch_does_not_hold_a_separate_drop(composer):
    page, _, held = composer
    names = ["first.txt", "second.txt"]
    assert _drop(page, names) == names
    assert _drop(page, ["independent.txt"]) == [*names, "independent.txt"]
    _wait_for_uploads(page, *names, "independent.txt")
    _succeed(held, "second.txt")
    _succeed(held, "independent.txt")
    page.wait_for_function("() => _pendingUploads.size === 1")
    expect(page.locator("#chat-input")).to_have_value("/tmp/independent.txt ")

    _succeed(held, "first.txt")
    expect(page.locator("#chat-input")).to_have_value(
        "/tmp/independent.txt \n/tmp/first.txt \n/tmp/second.txt "
    )


def test_late_batch_restores_to_own_scope_once_with_duplicate_response_paths(composer):
    page, _, held = composer
    names = ["first.txt", "second.txt", "copy.txt"]
    input_box = page.locator("#chat-input")
    input_box.fill("owner draft")
    assert _drop(page, names) == names
    _wait_for_uploads(page, *names)
    _succeed(held, names[2], "/tmp/second.txt")
    _succeed(held, names[1])
    page.wait_for_function("() => _pendingUploads.size === 1")

    page.evaluate("() => selectOrchestrator('beta', '/beta')")
    _wait_chat_ready(page, "beta", 202)
    page.evaluate("() => selectAgent('alpha')")
    _wait_chat_ready(page, "alpha", 302)
    input_box.fill("same name, other scope")
    expect(page.locator(".upload-file-card")).to_have_count(0)
    page.evaluate("() => selectOrchestrator('alpha', '/alpha')")
    _wait_chat_ready(page, "alpha", 102)
    expect(page.locator(".upload-file-card")).to_have_count(3)

    page.evaluate("() => selectOrchestrator('beta', '/beta')")
    _wait_chat_ready(page, "beta", 202)
    page.evaluate("() => selectAgent('alpha')")
    _wait_chat_ready(page, "alpha", 302)
    expect(input_box).to_have_value("same name, other scope")
    _succeed(held, names[0])
    page.wait_for_function("() => _pendingUploads.size === 0")
    expect(input_box).to_have_value("same name, other scope")
    expect(page.locator(".upload-file-card")).to_have_count(0)
    page.evaluate("() => selectOrchestrator('alpha', '/alpha')")
    _wait_chat_ready(page, "alpha", 102)
    expect(input_box).to_have_value("owner draft\n/tmp/first.txt\n/tmp/second.txt ")
    expect(page.locator("#paste-preview > *")).to_have_count(2)
