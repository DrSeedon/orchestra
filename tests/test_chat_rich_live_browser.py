"""Offline Chromium coverage of rich chat text through SSE and persisted history."""

from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from tests.test_chat_answers_v1271 import _boot

pytestmark = pytest.mark.browser

FIRST = (
    'Очень длинный комментарий про выбор источника данных — добавил правило '
    '«для отчёта только один, `raw` для итогов, `aggregate`'
)
SECOND = ' для кампаний», жду финальный `OK` от `Astra`.'
SUFFIX = '\n\nКонтрольный итог сохранён.'
ITEM = 'rt:acp:step:0:5'
TEXT_TS = '2026-01-02T10:20:30Z'
END_TS = '2026-01-02T10:20:31Z'


@pytest.fixture
def chat_page(browser):
    page = browser.new_page(viewport={'width': 1000, 'height': 800}, timezone_id='UTC')
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('console', lambda message: errors.append(message.text)
            if message.text.startswith('SSE parse:') else None)
    try:
        _boot(page)
        start = datetime(2026, 1, 2, 10, tzinfo=timezone.utc)
        page.clock.install(time=start)
        page.clock.pause_at(start + timedelta(minutes=1))
        page.evaluate('connectSSE()')
        yield page
        assert not errors, errors
    finally:
        page.close()


def _deliver(page, kind, content, log_id=None, **extra):
    page.evaluate('entry => deliver(entry)', {'type': kind, 'content': content, 'id': log_id, **extra})


def _ended(page, log_id):
    # The backend turn_end is exposed to chat as a status row.
    _deliver(page, 'status', 'turn ended (end_turn, 1 turns, free)', log_id, ts=END_TS)


def _answer(page):
    return page.locator('#chat > .chat-bot.markdown-body')


def _badge_source(tone):
    return f':{tone}[{FIRST}{SECOND}]{SUFFIX}'


def _assert_complete(answer, tone, *, live=False):
    expect(answer).to_be_visible()
    badge = answer.locator(f'.rich-badge.rich-{tone}')
    expect(badge).to_have_text((FIRST + SECOND).replace('`', ''))
    expect(badge.locator('code')).to_have_text(['raw', 'aggregate', 'OK', 'Astra'])
    last_paragraph = answer.locator('p').last
    if live:
        assert last_paragraph.evaluate('''paragraph => {
            const copy = paragraph.cloneNode(true);
            copy.querySelector('.typing-cursor')?.remove();
            return copy.textContent;
        }''') == SUFFIX.strip()
    else:
        expect(last_paragraph).to_have_text(SUFFIX.strip())
    for raw in (':muted[', ':ok[', ']'):
        expect(answer).not_to_contain_text(raw)


def _assert_durable(answer, log_id):
    expect(answer).to_have_attribute('data-chat-log-id', str(log_id))
    expect(answer.locator('.chat-time')).to_have_text('10:20:30')
    expect(answer.locator('.chat-time')).to_be_visible()
    expect(answer.locator('.copy-btn')).to_have_count(1)
    expect(answer.locator('.typing-cursor')).to_have_count(0)


@pytest.mark.parametrize('tone', ['muted', 'ok'])
def test_paced_rich_preview_becomes_the_complete_timestamped_text(chat_page, tone):
    page = chat_page
    answer = _answer(page)
    _deliver(page, 'stream', f':{tone}[{FIRST}')
    page.clock.run_for(100)
    expect(answer).to_contain_text('Очень длинный')
    expect(answer).not_to_contain_text('aggregate')

    page.clock.run_for(1500)
    expect(answer.locator('code')).to_have_text(['raw', 'aggregate'])
    expect(answer).to_contain_text(FIRST.replace('`', ''))
    expect(answer).not_to_contain_text(f':{tone}[')
    expect(answer.locator('.chat-time')).to_have_count(0)

    _deliver(page, 'stream', SECOND)
    page.clock.run_for(1500)
    expect(answer.locator('code')).to_have_text(['raw', 'aggregate', 'OK', 'Astra'])
    expect(answer).not_to_contain_text(SUFFIX.strip())
    _deliver(page, 'stream', ']' + SUFFIX)
    # Durable text must flush the current draft even if the closing chunk has had no frame.
    _deliver(page, 'text', _badge_source(tone), 10, ts=TEXT_TS)
    _ended(page, 11)
    page.clock.run_for(1500)

    expect(answer).to_have_count(1)
    _assert_complete(answer, tone)
    _assert_durable(answer, 10)


@pytest.mark.parametrize('with_live_tail', [False, True])
def test_acp_rich_reply_stays_whole_across_inter_agent_message(chat_page, with_live_tail):
    page = chat_page
    answer = _answer(page)
    _deliver(page, 'stream', ':muted[' + FIRST, item_id=ITEM)
    page.clock.run_for(1500)
    expect(answer.locator('code')).to_have_text(['raw', 'aggregate'])

    _deliver(page, 'user_message', 'Synthetic note from another agent', 20,
             origin='agent', origin_detail={'senders': ['synthetic-peer']})
    _deliver(page, 'status', 'message held for the turn end (agent; 1 waiting)', 21)
    page.clock.run_for(187)
    if with_live_tail:
        _deliver(page, 'stream', SECOND, item_id=ITEM)
        _deliver(page, 'stream', ']' + SUFFIX, item_id=ITEM)
    _deliver(page, 'text', _badge_source('muted'), 22, event_id=ITEM, ts=TEXT_TS)
    _ended(page, 23)
    page.clock.run_for(1500)

    expect(answer).to_have_count(1)
    _assert_complete(answer, 'muted')
    _assert_durable(answer, 22)
    incoming = page.locator('#chat > [data-chat-log-id="20"]')
    expect(incoming).to_be_visible()

    # Exercise the actual copy control with a synthetic clipboard at the offline origin.
    page.evaluate('''() => {
        document.execCommand = command => {
            if (command === 'copy') window.copied = document.activeElement.value;
        };
    }''')
    answer.locator('.copy-btn').dispatch_event('click')
    assert page.evaluate('window.copied') == _badge_source('muted')

    _deliver(page, 'text', 'A distinct assistant reply.', 24, event_id='rt:acp:step:1:0', ts=TEXT_TS)
    expect(answer).to_have_count(2)
    expect(answer.last).to_contain_text('A distinct assistant reply.')
    ordered_ids = page.locator('#chat > [data-chat-log-id]').evaluate_all('''rows => rows
        .map(row => row.dataset.chatLogId).filter(id => ['20', '22', '24'].includes(id))''')
    assert ordered_ids == ['22', '20', '24']


def test_turn_end_without_text_keeps_the_complete_live_badge(chat_page):
    page = chat_page
    answer = _answer(page)
    _deliver(page, 'stream', ':ok[' + FIRST + SECOND)
    page.clock.run_for(1500)
    expect(answer.locator('code')).to_have_text(['raw', 'aggregate', 'OK', 'Astra'])
    _deliver(page, 'stream', ']' + SUFFIX)
    _ended(page, 30)
    page.clock.run_for(1500)

    expect(answer).to_have_count(1)
    _assert_complete(answer, 'ok', live=True)

    # A durable answer can arrive after turn-end status and must still complete this row.
    _deliver(page, 'text', _badge_source('ok'), 31, ts=TEXT_TS)
    expect(answer).to_have_count(1)
    _assert_complete(answer, 'ok')
    _assert_durable(answer, 31)


@pytest.mark.parametrize('tone', ['muted', 'ok'])
def test_complete_rich_reply_from_history_has_all_text_and_metadata(chat_page, tone):
    page = chat_page
    page.evaluate('''([content, ts, item]) => _renderHistory(selectedAgent, [
        row(40, 'text', content, {ts, event_id: item}),
        row(41, 'status', 'turn ended (end_turn, 1 turns, free'),
    ])''', [_badge_source(tone), TEXT_TS, ITEM])

    answer = _answer(page)
    expect(answer).to_have_count(1)
    _assert_complete(answer, tone)
    _assert_durable(answer, 40)


def test_previous_runtime_reply_is_kept_before_active_runtime_reply(chat_page):
    page = chat_page
    answer = _answer(page)
    active = 'rt:acp:now:0:2'
    _deliver(page, 'stream', 'Current reply', item_id=active)
    page.clock.run_for(1500)
    expect(answer.locator('p')).to_contain_text('Current reply')

    _deliver(page, 'text', 'Previous reply, complete.', 3, event_id='rt:acp:prev:0:8', ts=TEXT_TS)
    _deliver(page, 'text', 'Current reply, complete.', 4, event_id=active, ts=TEXT_TS)

    expect(answer).to_have_count(2)
    expect(answer.locator('p')).to_have_text(['Previous reply, complete.', 'Current reply, complete.'])
    _assert_durable(answer.first, 3)
    _assert_durable(answer.last, 4)


def test_legacy_acp_rich_preview_becomes_complete_durable_reply(chat_page):
    page = chat_page
    answer = _answer(page)
    item = 'acp:s:t:5'
    _deliver(page, 'stream', ':muted[' + FIRST, item_id=item)
    page.clock.run_for(1500)
    expect(answer.locator('code')).to_have_text(['raw', 'aggregate'])
    expect(answer).to_contain_text(FIRST.replace('`', ''))
    expect(answer).not_to_contain_text(':muted[')

    _deliver(page, 'text', _badge_source('muted'), 3, event_id=item, ts=TEXT_TS)
    expect(answer).to_have_count(1)
    _assert_complete(answer, 'muted')
    _assert_durable(answer, 3)


def test_anonymous_late_text_preserves_independent_runtime_stream(chat_page):
    page = chat_page
    answer = _answer(page)
    _deliver(page, 'stream', 'Anonymous reply')
    page.clock.run_for(1500)
    _deliver(page, 'user_message', 'Synthetic note from another agent', 1,
             origin='agent', origin_detail={'senders': ['synthetic-peer']})
    _deliver(page, 'stream', 'Independent runtime reply', item_id=ITEM)
    page.clock.run_for(1500)
    runtime = answer.filter(has_text='Independent runtime reply')
    expect(runtime).to_be_visible()

    _deliver(page, 'text', 'Anonymous reply', 4, ts=TEXT_TS)
    expect(answer).to_have_count(2)
    _assert_durable(answer.first, 4)
    expect(runtime).to_be_visible()
    expect(runtime.locator('.chat-time')).to_have_count(0)

    _deliver(page, 'text', 'Independent runtime reply, complete.', 5, event_id=ITEM, ts=TEXT_TS)
    expect(answer).to_have_count(2)
    expect(answer.locator('p')).to_have_text(['Anonymous reply', 'Independent runtime reply, complete.'])
    _assert_durable(answer.last, 5)
    ordered_ids = page.locator('#chat > [data-chat-log-id]').evaluate_all(
        'rows => rows.map(row => row.dataset.chatLogId)')
    assert ordered_ids == ['4', '1', '5']


@pytest.mark.parametrize('following', ['stream', 'interruption'])
def test_unseen_previous_runtime_reply_preserves_fifo(chat_page, following):
    page = chat_page
    answer = _answer(page)
    second = 'rt:acp:step:0:6'
    third = 'rt:acp:step:0:7'
    _deliver(page, 'stream', 'Second answer', item_id=second)
    page.clock.run_for(1500)
    expect(answer.locator('p')).to_contain_text('Second answer')

    if following == 'stream':
        _deliver(page, 'stream', 'Third answer', item_id=third)
        page.clock.run_for(1500)
        expect(answer.last.locator('p')).to_contain_text('Third answer')
    else:
        _deliver(page, 'user_message', 'Synthetic interruption', 1,
                 origin='agent', origin_detail={'senders': ['synthetic-peer']})

    # The first answer has no live node and arrives only after the later answer is visible.
    bodies = ['First answer, complete.', 'Second answer, complete.']
    _deliver(page, 'text', bodies[0], 2, event_id=ITEM, ts=TEXT_TS)
    _deliver(page, 'text', bodies[1], 3, event_id=second, ts=TEXT_TS)
    if following == 'stream':
        bodies.append('Third answer, complete.')
        _deliver(page, 'text', bodies[2], 4, event_id=third, ts=TEXT_TS)

    expect(answer).to_have_count(len(bodies))
    expect(answer.locator('p')).to_have_text(bodies)
    for index in range(len(bodies)):
        _assert_durable(answer.nth(index), index + 2)

    if following == 'interruption':
        notice = page.locator('#chat > [data-chat-log-id="1"]')
        expect(notice).to_contain_text('Synthetic interruption')
        ordered_ids = page.locator('#chat > [data-chat-log-id]').evaluate_all(
            'rows => rows.map(row => row.dataset.chatLogId)')
        assert ordered_ids == ['2', '3', '1']
