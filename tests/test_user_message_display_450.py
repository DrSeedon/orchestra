from datetime import datetime, timezone

from app.tg_bridge import _format_user_message_log
from app.user_message_display import (
    add_user_message_time_prefix,
    annotate_user_message,
    strip_user_message_time_prefix,
    user_message_display_content,
)


def _log(content: str, ts: str) -> dict:
    return {
        "type": "user_message",
        "content": content,
        "ts": ts,
        "origin": "user",
        "origin_detail": {"senders": ["user"], "subtype": "http_send"},
    }


def test_display_annotation_preserves_durable_content_and_strips_generated_prefix():
    ts = "2026-09-03T10:38:30+00:00"
    row = _log("[17:38] вопрос", ts)

    displayed = annotate_user_message(row)

    assert row["content"] == "[17:38] вопрос"
    assert displayed["content"] == "[17:38] вопрос"
    assert displayed["display_content"] == "вопрос"
    assert _format_user_message_log(row, "orch") == "👤\nвопрос"


def test_display_prefix_accepts_generation_and_write_minute_boundary():
    generated = add_user_message_time_prefix(
        "вопрос",
        datetime(2026, 9, 3, 10, 38, 59, 500000, tzinfo=timezone.utc),
    )
    written_at = "2026-09-03T10:39:00+00:00"

    assert generated == "[17:38] вопрос"
    assert strip_user_message_time_prefix(generated, written_at) == "вопрос"
    assert user_message_display_content(_log(generated, written_at)) == "вопрос"


def test_timestamped_provenance_strips_after_restart_queue_delay():
    row = _log("[17:38] вопрос", "2026-09-03T12:00:00+00:00")

    assert user_message_display_content(row) == "вопрос"


def test_dashboard_send_strips_generated_prefix():
    # /send from the dashboard adds the prefix like every other channel (app/routes/sessions.py).
    row = _log("[16:19] да запускай", "2026-09-22T09:19:13+00:00")
    row["origin_detail"]["subtype"] = "dashboard"

    assert user_message_display_content(row) == "да запускай"


def test_display_prefix_does_not_strip_similar_quoted_timestamp():
    quoted = "[17:38] — это цитата из лога"
    row = _log(quoted, "2026-09-03T10:38:00+00:00")
    row["origin_detail"]["subtype"] = "imported"

    assert annotate_user_message(row)["display_content"] == quoted
    assert _format_user_message_log(row, "orch") == f"👤\n{quoted}"


def test_telegram_prefix_generation_and_display():
    now = datetime(2026, 12, 5, 10, 38, tzinfo=timezone.utc)
    content = add_user_message_time_prefix("графики", now, channel="telegram")
    assert content == "[17:38 TG] графики"
    assert add_user_message_time_prefix("графики", now) == "[17:38] графики"
    assert strip_user_message_time_prefix(content, now) == "графики"
    assert strip_user_message_time_prefix(content, "2026-12-05T10:39:00+00:00") == "графики"
    assert strip_user_message_time_prefix(content, "2026-12-05T10:41:00+00:00") == content
    assert strip_user_message_time_prefix(content, None) == content
    row = _log(content, now.isoformat())
    row["origin_detail"]["subtype"] = "telegram"
    assert annotate_user_message(row)["display_content"] == "графики"
    assert annotate_user_message(row)["content"] == content
    assert _format_user_message_log(row, "orch") == "👤\nграфики"
    row["ts"] = "2026-12-05T12:00:00+00:00"
    assert user_message_display_content(row) == "графики"


def test_bridge_user_message_folded_as_internal_chatter():
    from app.tg_bridge import _incoming_message_parts, _is_internal_chatter

    row = _log("[Бобик] req_id=bobik-123 JSON payload", "2026-12-07T04:43:00+00:00")
    row["origin_detail"] = {"senders": ["bridge"], "subtype": "bridge"}
    header, body = _incoming_message_parts(row, "seedon-orchestrator")
    assert header == "🔌 bridge → seedon-orchestrator"
    assert _is_internal_chatter(row, header) is True
    assert "bobik-123" in body
