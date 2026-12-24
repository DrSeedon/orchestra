"""Offline dashboard projections and private Telegram /limits delivery."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import time
from unittest.mock import AsyncMock

import pytest

from app import charts, db, hub_pool, limits_card as card, tg_bridge as tg
from app.routes import system

NOW = datetime(2026, 8, 14, 8, tzinfo=timezone.utc)
HIDDEN = "synthetic-hidden-marker"


def snapshot(n=3, now=NOW):
    def window(used, minutes):
        return {"utilization": used, "resets_at": (now + timedelta(minutes=minutes)).isoformat()}

    profiles = []
    for i in range(n):
        family = ("claude", "codex", "antigravity")[i % 3]
        data = {"five_hour": window(60, 150), "seven_day": window(0, 5040),
                "display_name": HIDDEN, "fetched_at": now.timestamp()}
        if family == "antigravity":
            data.update(third_party_five_hour=window(17, 120), third_party_seven_day=window(89, 3500))
        profiles.append({"provider": family, "label": f"Sample {i + 1}", "profile_id": f"{HIDDEN}-{i}",
                         "history_provider": HIDDEN, "data": data})
    return {
        "quota_profiles": profiles, "disabled_providers": ["claude", "codex", "grok"],
        "openrouter": {"available": True, "daily": {"count": 35, "limit": 100},
                       "minute": {"count": 0, "limit": 20}, "reconciliation": HIDDEN},
        "relay_capacity": {"codex": (2, 4, 1)},
    }


def test_profile_and_counter_projection_is_shared_and_does_not_duplicate_aliases():
    usage = snapshot(4)
    usage["isolated_codex"] = {"five_hour": {"utilization": 99}}
    usage["isolated_codex_label"] = HIDDEN
    data = card.collect(usage, now=NOW)
    groups = data["extras"]
    assert len(groups) == 6
    assert [r.percent for r in groups[0].rows] == [35, 0]
    assert [r.elapsed for r in groups[2].rows] == [50, 50]
    for output in (tg._format_limits_message_for_chat(usage, now=NOW), card.build_html(data)):
        for expected in ("OpenRouter", "35/100", "0/20", "Direct Relay", "2/4", "Claude Sample 1",
                         "Codex Sample 2", "Antigravity Sample 3", "Claude Sample 4",
                         "Gemini 5h", "Gemini 7d", "3P 5h", "3P 7d", "17%", "89%", "0%",
                         "14.08 17:30", "обгон +10 п.п."):
            assert expected in output
        assert HIDDEN not in output and "99%" not in output


def test_partial_stale_expired_and_unavailable_data_never_imply_free_quota():
    usage = snapshot(5)
    first, second, third, fourth, fifth = usage["quota_profiles"]
    first.update(error=HIDDEN, data=None, label=f"<{HIDDEN}>")
    second.update(data={"seven_day": {"utilization": 21}, "stale": True, "stale_reason": HIDDEN})
    third["data"]["five_hour"].update(utilization=98, resets_at=NOW.isoformat())
    fourth["data"]["fetched_at"] -= 300 * 60
    fifth.update(data={"five_hour": {"utilization": True}, "seven_day": {"utilization": float("nan")}})
    usage["openrouter"].update(available=False, reason=HIDDEN)
    router, _, failed, weekly, partial, aged, missing = card.extra_limits(usage, NOW)
    assert all(r.percent is None for r in router.rows)
    assert failed.status and missing.status and not failed.rows and not missing.rows
    assert weekly.status and len(weekly.rows) == 1
    assert weekly.rows[0].label == "7d" and weekly.rows[0].elapsed is None and not weekly.rows[0].pace
    for group in (partial, aged):
        assert group.rows[0].value == "истекло" and not group.rows[0].pace
        assert group.rows[1].percent == 0
    for output in (tg._format_limits_message_for_chat(usage, now=NOW, limit=None),
                   card.build_html(card.collect(usage, now=NOW))):
        assert HIDDEN not in output and "98%" not in output and "35/100" not in output
        assert "устарело" in output and "сброс не указан" in output


def test_absent_or_disabled_counters_keep_the_original_layout():
    usage = snapshot(0)
    usage.pop("relay_capacity")
    usage["disabled_providers"].append("harness")
    plain = {"disabled_providers": usage["disabled_providers"]}
    assert card.collect(plain, now=NOW) == card.collect(usage, now=NOW)
    assert tg._live_limits_caption(plain, now=NOW) == tg._live_limits_caption(usage, now=NOW)


def test_caption_reserves_alerts_and_clock_even_with_large_profile_lists():
    usage = snapshot(80)
    usage.update(disabled_providers=[], antigravity_cooldown={"until_krs": "18:45"},
                 anthropic={"extra_usage": {"spend_limit_reached": True}})
    caption, _ = tg._live_limits_caption(usage, now=NOW)
    assert tg._utf16_len(caption) <= 1024
    for label in ("OpenRouter", "Direct Relay", "18:45", "extra usage", "ещё профилей", "следующее"):
        assert label in caption
    assert "Sample 80" in tg._format_limits_message_for_chat(usage, now=NOW, limit=None)


def test_invalid_or_over_limit_counts_do_not_fabricate_usage():
    usage = snapshot(0)
    usage["openrouter"].update(daily={"count": 101, "limit": 100}, minute={"count": True, "limit": 0})
    daily, minute = card.extra_limits(usage, NOW)[0].rows
    assert daily.value == "101/100" and daily.percent == 100
    assert minute.percent is None


@pytest.mark.asyncio
async def test_card_reads_only_fresh_safe_relay_counts(monkeypatch):
    fetch = AsyncMock(side_effect=AssertionError("unexpected relay fetch"))
    monkeypatch.setattr(hub_pool, "_fetch_relay_limits", fetch)
    cached = {"ts": time.monotonic(), "ttl": 300, "payload": None}
    monkeypatch.setattr(hub_pool, "_cache", cached)
    source = AsyncMock(return_value={"quota_headroom": None})
    monkeypatch.setattr(system, "_get_usage_data", source)
    assert "relay_capacity" not in await system._get_card_usage()
    cached["payload"] = {"available": True, "providers": {
        "codex": {"accounts": 5, "usable": 3, "unknown": 1, "windows": [HIDDEN]},
        "claude": {"accounts": 1, "usable": True}, HIDDEN: {"accounts": 8, "usable": 8},
    }}
    result = await system._get_card_usage()
    assert result["relay_capacity"] == {"codex": (3, 5, 1)}
    assert HIDDEN not in repr(result)
    cached["ts"] -= cached["ttl"]
    assert "relay_capacity" not in await system._get_card_usage()
    cached.update(ts=time.monotonic(), payload={"available": False, "reason": HIDDEN})
    assert "relay_capacity" not in await system._get_card_usage()
    fetch.assert_not_awaited()
    assert source.await_count == 4


@pytest.fixture
def delivery(monkeypatch, tmp_path):
    state = {}
    monkeypatch.setattr(db, "kv_get", lambda key: state.get(key, ""))
    monkeypatch.setattr(db, "kv_set", state.__setitem__)
    bot = AsyncMock()
    bot.get_chat_member.return_value = SimpleNamespace(status="creator")
    bot.send_photo.return_value = SimpleNamespace(message_id=7)
    bot.send_document.return_value = SimpleNamespace(message_id=8)
    monkeypatch.setattr(tg, "bot", bot)
    monkeypatch.setattr(tg, "config", {"group_id": -10})
    monkeypatch.setattr(tg, "_live_limits_wake", None)
    monkeypatch.setattr(system, "usage_history_data", lambda hours: {})
    monkeypatch.setattr(charts, "CHART_DIR", tmp_path)

    async def immediate(chat_id, call, **kwargs):
        return await call()

    monkeypatch.setattr(tg, "_tg_call_safe", immediate)
    monkeypatch.setattr(tg, "_get_limits_usage", AsyncMock(return_value=snapshot(now=datetime.now(timezone.utc))))
    return bot, SimpleNamespace(chat=SimpleNamespace(id=42), from_user=SimpleNamespace(id=42))


@pytest.mark.asyncio
async def test_saved_extended_card_rechecks_private_recipient(monkeypatch, delivery):
    bot, _ = delivery
    tg._save_live_limits_state(42, 7, NOW)
    bot.get_chat_member.return_value.status = "member"
    render = AsyncMock()
    monkeypatch.setattr(card, "render_limits_card", render)
    with pytest.raises(PermissionError):
        await tg._refresh_live_limits_message()
    render.assert_not_awaited()
    bot.edit_message_media.assert_not_awaited()
    tg._save_live_limits_state(-10, 7, NOW)
    assert not await tg._refresh_live_limits_message()
    tg._get_limits_usage.assert_awaited_once()


@pytest.mark.asyncio
async def test_byte_overflow_and_deleted_message_replacement(monkeypatch, delivery, tmp_path):
    from aiogram.exceptions import TelegramBadRequest
    from PIL import Image

    bot, message = delivery
    path = tmp_path / "card.png"
    Image.new("RGB", (4, 4)).save(path)
    monkeypatch.setattr(tg, "MAX_PHOTO_BYTES", path.stat().st_size - 1)
    monkeypatch.setattr(card, "render_limits_card", AsyncMock(return_value=str(path)))
    await tg.handle_limits(message)
    bot.send_document.assert_awaited_once()
    bot.send_document.return_value.message_id = 9
    bot.edit_message_media.side_effect = TelegramBadRequest(method=AsyncMock(), message="message to edit not found")
    assert await tg._refresh_live_limits_message()
    assert bot.edit_message_media.await_args.kwargs["media"].type == "document"
    assert bot.send_document.await_count == 2 and tg._live_limits_state()["message_id"] == 9


@pytest.mark.asyncio
async def test_delivery_failure_splits_full_safe_text_including_last_profile(monkeypatch, delivery):
    bot, message = delivery
    tg._get_limits_usage.return_value = snapshot(60, datetime.now(timezone.utc))
    monkeypatch.setattr(card, "render_limits_card", AsyncMock(side_effect=ValueError(HIDDEN)))
    await tg.handle_limits(message)
    chunks = [call.args[1] for call in bot.send_message.await_args_list]
    assert len(chunks) > 1 and all(tg._utf16_len(chunk) <= tg.TG_MSG_LIMIT for chunk in chunks)
    assert "Sample 60" in chunks[-1] and HIDDEN not in "".join(chunks)


@pytest.mark.browser
@pytest.mark.asyncio
async def test_real_render_and_live_media_switch_with_many_long_profiles(delivery):
    from PIL import Image

    bot, message = delivery
    try:
        await tg.handle_limits(message)
        bot.send_photo.assert_awaited_once()
        caption = bot.send_photo.await_args.kwargs["caption"]
        assert "Sample 3" in caption and tg._utf16_len(caption) <= 1024
        usage = snapshot(64, datetime.now(timezone.utc))
        for profile in usage["quota_profiles"]:
            profile["label"] = "W" * 250 + " " + profile["label"]
        tg._get_limits_usage.return_value = usage
        assert await tg._refresh_live_limits_message()
        media = bot.edit_message_media.await_args.kwargs["media"]
        assert media.type == "document" and "ещё профилей" in media.caption
        assert "следующее" in media.caption and tg._utf16_len(media.caption) <= 1024
        with Image.open(media.media.path) as png:
            assert png.width == card.CARD_WIDTH and png.height + png.width > 10000
            png.verify()
        page = await card._renderer_browser.new_page(viewport={"width": card.CARD_WIDTH, "height": 1200})
        await page.set_content(card.build_html(card.collect(usage)))
        assert await page.locator(".group").count() == 66
        assert "Sample 64" in await page.locator(".group").last.inner_text()
        assert await page.evaluate("""() => [...document.querySelectorAll('.group, .group *')]
            .every(el => el.scrollWidth <= el.clientWidth + 1)""")
        await page.close()
        await tg.handle_limits(message)
        bot.send_document.assert_awaited_once()
        assert tg._live_limits_state()["message_id"] == 8
        tg._get_limits_usage.return_value = snapshot(now=datetime.now(timezone.utc))
        assert await tg._refresh_live_limits_message()
        assert bot.edit_message_media.await_args.kwargs["media"].type == "photo"
        assert len(list(Path(media.media.path).parent.glob("*.png"))) == 4
    finally:
        await card.shutdown_renderer()
