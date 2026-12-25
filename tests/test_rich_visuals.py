"""Offline behavior of the chat visual boundary, independent of the card engines."""

import pytest
from playwright.sync_api import expect

from tests.test_chat_answers_v1271 import STATIC, _boot

pytestmark = pytest.mark.browser

CHART = '~~~chart title="A < B" desc="~15%" height=210\n{"name":"~15%"}\n~~~'
WIDGET = '```html-widget libs="echarts" height=1400\n<p>hello</p>\n```'


@pytest.fixture
def view(browser):
    page = browser.new_page(viewport={"width": 390, "height": 800}, reduced_motion="reduce")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        _boot(page)
        page.add_script_tag(path=str(STATIC / "js/rich-visuals.js"))
        page.evaluate("""() => {
            window.host = $('#chat');
            window.specs = [];
            window.disposed = [];
            window.engine = kind => {
                const managed = new WeakSet();
                const each = (root, fn) => {
                    for (const card of [root, ...root.querySelectorAll('.viz-card')]) {
                        if (managed.has(card)) fn(card);
                    }
                };
                return {
                    create(spec) {
                        specs.push(spec);
                        const card = document.createElement('section');
                        card.className = 'viz-card viz-' + kind;
                        managed.add(card);
                        return card;
                    },
                    rebind(root) {
                        each(root, card => {
                            if (!card.isConnected) throw Error('rebind before insertion');
                            if (!card.firstChild) card.append(document.createElement(
                                kind === 'chart' ? 'canvas' : 'iframe'));
                        });
                    },
                    suspend(root) { each(root, card => card.replaceChildren()); },
                    dispose(root) { each(root, card => {
                        disposed.push(card);
                        managed.delete(card);
                    }); },
                };
            };
            window.OrchestraCharts = engine('chart');
            window.paint = (text, live = false) => setRichMarkdown(host, text, {allowVisuals:true, live});
        }""")
        yield page
        assert not errors
    finally:
        page.close()


def test_marked_getter_and_opt_in_boundary(view):
    assert view.evaluate("""text => {
        const d = Object.getOwnPropertyDescriptor(marked, 'parse');
        setRichMarkdown(host, text);
        return [typeof d.get, typeof d.set, host.querySelector('code').textContent.trim(),
            host.innerHTML === renderRichMarkdown(text)];
    }""", CHART) == ["function", "undefined", '{"name":"~15%"}', True]
    spoof = '<div class="viz-slot viz-card" data-viz-token="fake:0" data-viz-payload="{}"></div>'
    view.evaluate("text => paint(text)", "\n\n".join([
        spoof, WIDGET, "```html\n<p>text</p>\n```", "```chart-extra\n{}\n```",
        "> " + CHART.replace("\n", "\n> "), "````md\n" + CHART + "\n````",
    ]))
    assert view.evaluate("specs") == []
    expect(view.locator("#chat pre code")).to_have_count(5)
    expect(view.locator("#chat iframe, #chat canvas")).to_have_count(0)
    # A previous render's genuine token must be useless as literal input.
    assert view.evaluate("""text => {
        let captured;
        window.OrchestraMath = {prepare(md) {
            captured = md;
            return {text: md, hydrate(root) {
                if (root.querySelector('.viz-chart')) throw Error('math saw a card');
            }};
        }};
        paint(text);
        const first = captured;
        paint(first + '\\n' + text);
        return [first.includes('data-viz-token'), first.includes('~15%'),
            specs.length, host.querySelectorAll('canvas').length];
    }""", CHART) == [True, False, 1, 1]


def test_exact_closing_lines_and_untouched_body(view):
    opening = '````echarts title="<b>Title</b>" height=5\n{}\n'
    for tail in ["", "```", "~~~~", "````~", "```` text", "    ````", "````\u2028"]:
        view.evaluate("text => paint(text, true)", opening + tail)
        expect(view.locator("#chat .viz-stage")).to_have_css("height", "80px")
        expect(view.locator("#chat .viz-title")).to_have_text("<b>Title</b>")
        expect(view.locator("#chat b")).to_have_count(0)
        view.evaluate("text => paint(text)", opening + tail)
        expect(view.locator("#chat pre code")).to_have_count(1)
    assert view.evaluate("specs") == []
    body = '  {\r\n  "name":"~15%"\r\n}\r\n'
    text = '  ````echarts desc="data"\r\n' + body + '\r\n   `````  \r\n:ok[done]'
    view.evaluate("text => paint(text)", text)
    assert view.evaluate("specs") == [
        dict(kind="chart", source=body, title="", desc="data", height=340, libs=""),
    ]
    expect(view.locator("#chat .rich-badge")).to_have_text("done")


def test_retention_replacement_and_widget_finality(view):
    text = "\n\n".join([CHART, WIDGET, CHART])
    view.evaluate("""text => {
        window.OrchestraWidgets = engine('widget');
        paint(text, true);
        window.cards = [...host.querySelectorAll('.viz-chart')];
    }""", text)
    expect(view.locator("#chat iframe")).to_have_count(0)
    expect(view.locator("#chat .viz-skeleton .viz-stage")).to_have_css("height", "1200px")
    view.evaluate("text => paint(text, true)", text + "\nmore")
    view.evaluate("text => paint(text)", text + "\nmore text")
    assert view.evaluate("""() => [...host.querySelectorAll('.viz-chart')].every((c,i) =>
        c === cards[i]) && specs.length === 3 && !disposed.length""")
    assert view.evaluate("specs[2]") == dict(
        kind="widget", source="<p>hello</p>", title="", desc="", height=1200, libs="echarts",
    )
    expect(view.locator("#chat iframe")).to_have_count(1)
    view.evaluate("text => paint(text)", CHART.replace("210", "240"))
    assert view.evaluate("disposed.length === 3 && cards.every(c => disposed.includes(c)) && specs.length === 4")
    view.evaluate("paint('ordinary')")
    assert view.evaluate("disposed.length") == 4


@pytest.mark.parametrize("item", ["", "acp:s:t:3", "rt:acp:s:t:3"])
def test_split_stream_and_authoritative_row(view, item):
    view.evaluate("""item => {
        window.send = (type, content) => addChatEntry(type, content, '', null, {item_id:item});
    }""", item)
    view.evaluate("text => send('stream', text)", CHART[:-1])
    expect(view.locator("#chat .viz-skeleton")).to_have_count(1)
    view.evaluate("send('stream', '~')")
    expect(view.locator("#chat canvas")).to_have_count(1)
    view.evaluate("""() => {
        window.first = host.querySelector('canvas');
        send('stream', '\\nmore');
    }""")
    expect(view.locator("#chat")).to_contain_text("more")
    view.evaluate("text => send('text', text)", CHART + "\nmore")
    assert view.evaluate("first === host.querySelector('canvas') && specs.length === 1 && !disposed.length")
    expect(view.locator("#chat .typing-cursor")).to_have_count(0)


@pytest.mark.parametrize("item", ["", "acp:s:t:3"])
def test_history_truncated_detail_and_reports(view, item):
    view.evaluate("""([text,item]) => {
        const prefix = text.padEnd(16384, ' ');
        _chatSessionId = 'fake';
        const full = row(10, 'text', prefix + '\\nend', {session_id:'fake', item_id:item});
        window.api = async () => full;
        _renderHistory(selectedAgent, [
            {...full, content:prefix, trunc:full.content.length},
            row(11, 'user_message', text, {origin:'agent', origin_detail:{senders:['test']}}),
            row(12, 'other', text),
            row(13, 'assistant', text),
        ]);
    }""", [CHART, item])
    expect(view.locator("#chat canvas")).to_have_count(1)
    expect(view.locator('[data-chat-log-id="13"] canvas')).to_have_count(1)
    expect(view.locator('[data-chat-log-id="12"] pre code')).to_have_count(1)
    view.locator("#chat .trunc-load").click()
    expect(view.locator('[data-chat-log-id="10"] canvas')).to_have_count(1)
    expect(view.locator("#chat .trunc-load")).to_have_count(0)
    assert view.evaluate("specs.length") == 2


def test_trim_refresh_park_and_evict(view):
    view.evaluate("""([chart, widget]) => {
        window.OrchestraWidgets = engine('widget');
        const rows = [row(1, 'text', chart), row(2, 'text', widget)];
        _renderHistory(selectedAgent, rows);
        _chatTrimLimit = 1;
        _chatFollow = true;
        _trimChatNodes(host);
        _renderChatLoadState(selectedAgent);
        host._trimmed = false;
        host.replaceChildren();
        _chatSessionId = 'offline';
        const logs = rows.map(r => ({...r, session_id:_chatSessionId}));
        host._snapshot = _commitChatSnapshot(currentScope, selectedAgent, logs, {hasMore:false});
        _renderHistory(selectedAgent, logs);
        host._nodeCount = _chatTreeSize(host);
        window.saved = host.querySelector('.viz-widget');
    }""", [CHART, WIDGET])
    assert view.evaluate("disposed.map(c => c.className)") == ["viz-card viz-chart", "viz-card viz-widget"]
    expect(view.locator("#chat iframe")).to_have_count(1)
    view.evaluate("_switchChatPanel(currentScope, 'other')")
    assert view.evaluate("_parkedChat?.chat === host && !host.querySelector('iframe')")
    view.evaluate("""() => {
        selectedAgent = 'other';
        _switchChatPanel(currentScope, 'synthetic');
        selectedAgent = 'synthetic';
    }""")
    assert view.evaluate("$('#chat') === host && saved === host.querySelector('.viz-widget')")
    expect(view.locator("#chat iframe")).to_have_count(1)
    expect(view.locator("#chat canvas")).to_have_count(1)
    view.evaluate("""() => {
        _switchChatPanel(currentScope, 'other');
        _disposeParkedChat();
    }""")
    assert view.evaluate("disposed.includes(saved) && disposed.length === 4 && !host.isConnected")


def test_media_scan_fallback_and_code_highlighting(view):
    view.add_script_tag(path=str(STATIC / "css/vendor/highlight.min.js"))
    view.evaluate("""text => {
        window.media = [];
        renderImages = (_, input) => media.push(input);
        OrchestraCharts.create = () => { throw Error('unavailable'); };
        addChatEntry('text', text);
    }""", "\n\n".join([
        "See /example.png", "```chart\n{\"label\":\"/inside.svg\"}\n```",
        "```widget\n<p>/sample.png</p>\n```", "```html\n<b>sample</b>\n```",
    ]))
    prose, = view.evaluate("media")
    assert "/example.png" in prose and "/inside.svg" not in prose and "/sample.png" not in prose
    expect(view.locator("#chat pre code")).to_have_count(3)
    expect(view.locator("#chat code.language-html.hljs")).to_have_text("<b>sample</b>")
    expect(view.locator("#chat b, #chat iframe")).to_have_count(0)
    expect(view.locator("#chat")).to_contain_text("/inside.svg")


def test_sealed_draft_waits_for_durable_text(view):
    view.evaluate("""text => {
        window.OrchestraWidgets = engine('widget');
        addChatEntry('stream', text, '', null, {});
        _sealLiveStreamForChronologicalEntry(host);
    }""", WIDGET)
    expect(view.locator("#chat .viz-skeleton")).to_have_count(1)
    assert view.evaluate("specs.length") == 0
    view.evaluate("text => addChatEntry('text', text, '', null, {id: 20})", WIDGET)
    expect(view.locator('[data-chat-log-id="20"] iframe')).to_have_count(1)
    assert view.evaluate("specs.length") == 1


def test_image_descriptor_in_fence_stays_part_of_the_answer(view):
    view.evaluate(r"""() => {
        const head = '~~~chart\n', json = '{"type":"image"}', tail = '\n~~~';
        addChatEntry('stream', head, '', null, {});
        addChatEntry('stream', json, '', null, {});
        addChatEntry('text', head + json + tail, '', null, {id: 1});
        addChatEntry('text', json, '', null, {id: 2});
    }""")
    expect(view.locator('#chat > .chat-bot')).to_have_count(2)
    expect(view.locator('[data-chat-log-id="1"] canvas')).to_have_count(1)
    expect(view.locator('[data-chat-log-id="2"] canvas')).to_have_count(0)
    assert view.evaluate("specs[0].source") == '{"type":"image"}'
