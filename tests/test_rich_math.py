"""Exercise math through the dashboard's Markdown stack with local assets only."""

import json
from pathlib import Path
import shutil
import subprocess
from urllib.parse import urlsplit

import pytest


STATIC = Path(__file__).parents[1] / 'app/static'
VENDOR = '/static/css/vendor/'


@pytest.mark.skipif(shutil.which('node') is None, reason='Node.js is required')
def test_prepare_distinguishes_prose_from_code_currency_and_open_delimiters():
    literal = [
        r'$5 и $10, $15–$20', r'\$x\$ and \$5', r'\\(a\\)', '$ x $',
        '`$x$` and ``a ` $x$ ``', '    $x$', '~~~tex\n$x$\n~~~',
        '> ```\n> $x$\n> ```', '```chart\n{"name":"$x$"}',
        '<span title="$x$"><i>$y$</i></span>', '<div>$$x$$</div>',
        '![image $x$](/a) [link](/$x$) https://example.test/$x$',
        'file:///tmp/$name$ 192.0.2.1/$path$',
        'before $$\n~~~text\nx\n~~~\n$$ after',
        'inline $x_i', '$$\nx_i + y_j\n$', r'\(x', '$x\ny$', '$$$',
        '$' + 'x' * 4097 + '$',
    ]
    code = """
        global.window = global;
        global.crypto ??= require('node:crypto').webcrypto;
        global.marked = require('./css/vendor/marked.min.js');
        require('./js/rich-math.js');
        const {prepare} = OrchestraMath;
        const assert = require('node:assert/strict');
        for (const raw of JSON.parse(process.argv[1])) {
            assert.equal(prepare(raw).text, raw);
        }
        const md = '**$x_i*y_j*z$** and `$x_i*y_j*z$`';
        const first = prepare(md);
        assert.notEqual(first.text, prepare(md).text);
        assert.match(first.text, /^\\*\\*[^$]+\\*\\* and `/);
        assert.ok(first.text.endsWith('`$x_i*y_j*z$`'));
    """
    subprocess.run(['node', '-e', code, json.dumps(literal)], cwd=STATIC, check=True, timeout=15)


@pytest.fixture
def math_page(browser):
    page = browser.new_page(viewport={'width': 390, 'height': 780})
    errors, requests = [], []
    page.on('pageerror', lambda error: errors.append(str(error)))

    def offline(route):
        url = urlsplit(route.request.url)
        if url.netloc == 'math.test' and url.path == '/':
            return route.fulfill(content_type='text/html', body=f"""<!doctype html>
                <body><main class="markdown-body"></main>
                <script src="{VENDOR}marked.min.js"></script>
                <script src="{VENDOR}purify.min.js"></script>
                <script src="/static/js/utils.js"></script>
                <script src="/static/js/live-activity.js"></script>
                <script src="/static/js/chat.js"></script>
                <script src="/static/js/rich-math.js"></script>
                <script id="rich-visuals" data-katex-src="{VENDOR}katex.min.js?v=1"
                        data-katex-css="{VENDOR}katex.min.css?v=1"></script>""")
        requests.append(url.path)
        if url.netloc == 'math.test' and url.path.startswith('/static/'):
            path = STATIC / url.path.removeprefix('/static/')
            if path.is_file():
                return route.fulfill(path=path)
        errors.append(route.request.url)
        route.abort()

    page.route('**/*', offline)
    try:
        page.goto('https://math.test/')
        assert not errors
        page.evaluate("""() => {
            window.showMath = (source, live = false) => {
                const stage = document.createElement('div');
                const prepared = OrchestraMath.prepare(source);
                stage.innerHTML = renderRichMarkdown(prepared.text, live);
                const pending = prepared.hydrate?.(stage);
                document.querySelector('main').replaceChildren(...stage.childNodes);
                return pending;
            };
        }""")
        yield page, requests
        assert not errors
    finally:
        page.close()


def test_streaming_and_rich_markdown_with_local_fonts(math_page):
    page, requests = math_page
    page.evaluate(r"""() => showMath('$5 и $10, `$x$`\n\n$$\nx_i + y_j\n$', true)""")
    assert not any('katex' in path for path in requests)
    assert page.locator('code').inner_text() == '$x$'
    source = (r'**$x_i * y_j * z$** and \(n^2\) :ok[$p < 0.05$] with `$x$`'
              '\n\n$$\n' + r'F=\frac{MS_b}{MS_w}' + '\n$$\n\n$5 и $10')
    page.evaluate('source => showMath(source, true)', source)
    page.evaluate('source => showMath(source)', source)
    assert page.locator('strong .katex, .rich-badge .katex').count() == 2
    assert page.locator('main annotation').all_text_contents() == [
        'x_i * y_j * z', 'n^2', 'p < 0.05', '\n' + r'F=\frac{MS_b}{MS_w}' + '\n',
    ]
    assert page.locator('.viz-math-display .katex-display .mfrac').is_visible()
    assert page.locator('code').inner_text() == '$x$'
    assert '$5 и $10' in page.locator('main').inner_text()
    page.evaluate('document.fonts.ready.then(() => true)')
    assert any(path.endswith('.woff2') for path in requests)
    for extension in ['js', 'css']:
        assert requests.count(VENDOR + 'katex.min.' + extension) == 1
    table = ('| Value | Label |\n|---|---|\n| $|x_i|$ | [example](/help) |'
             '\n\n<span>$plain$</span> and ' + r'\$5' + '\n\n~~~tex\n$code$\n~~~')
    page.evaluate('source => showMath(source)', table)
    assert page.locator('td').count() == 2
    assert page.locator('main annotation').all_text_contents() == ['|x_i|']
    assert page.locator('td a').get_attribute('href') == '/help'
    assert '$plain$ and $5' in page.locator('main').inner_text()
    assert page.locator('pre code').text_content().strip() == '$code$'


def test_slots_are_single_use_and_stale_loads_leave_newer_text_alone(math_page):
    page, requests = math_page
    page.evaluate("""async () => {
        const first = showMath('$old$');
        const current = showMath('$new$');
        await Promise.all([first, current]);
    }""")
    assert page.locator('main annotation').all_text_contents() == ['new']
    assert requests.count(VENDOR + 'katex.min.js') == 1
    assert requests.count(VENDOR + 'katex.min.css') == 1
    page.evaluate("""() => {
        const root = document.querySelector('main');
        const a = OrchestraMath.prepare('$a$');
        const b = OrchestraMath.prepare('$b$');
        root.innerHTML = renderRichMarkdown([a.text, a.text, b.text].join(' '));
        a.hydrate(root);
        a.hydrate(root);
    }""")
    assert page.locator('main annotation').all_text_contents() == ['a']


def test_fallback_retry_and_isolated_katex_options(math_page):
    page, requests = math_page
    page.evaluate("""async () => {
        const script = document.querySelector('script#rich-visuals');
        const local = script.dataset.katexSrc;
        script.dataset.katexSrc = 'https://other.test/static/css/vendor/katex.min.js';
        await showMath('$x$');
        script.dataset.katexSrc = local;
    }""")
    assert page.locator('main').inner_text().strip() == '$x$'
    assert not any('katex' in path for path in requests)
    page.route('**/katex.min.css*', lambda route: route.abort(), times=1)
    page.evaluate("showMath('$a_b$')")
    assert page.locator('main').inner_text().strip() == '$a_b$'
    many = r'\def\foo{1}' + r'\foo ' * 210 + '1'
    source = (r'$\frac{1}$ and $\href{/help}{help}$ and $\gdef\hello{x}\hello$'
              + r' then $\hello$ and $' + many + '$ and $z$')
    page.evaluate('source => showMath(source)', source)
    assert requests.count(VENDOR + 'katex.min.js') == 1
    assert page.locator('main a').count() == 0
    assert page.locator('main annotation').last.text_content() == 'z'
    text = page.locator('main').text_content()
    for raw in [r'$\frac{1}$', r'$\hello$', '$' + many + '$']:
        assert raw in text
