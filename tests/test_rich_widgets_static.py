"""Offline static and Node unit tests for widget theming and header styling."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WIDGETS_JS = ROOT / "app/static/js/rich-widgets.js"
VISUALS_CSS = ROOT / "app/static/css/rich-visuals.css"

_NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const crypto = require('crypto');

const src = fs.readFileSync(process.argv[1], 'utf8');
const scenarios = JSON.parse(process.argv[2]);

function runScenario(cfg) {
    const listeners = new Map();
    let currentStyles = Object.assign({colorScheme: ''}, cfg.styles || {});
    const posted = [];
    let ioCallback = null;

    class Node {
        constructor(tag) {
            this.tagName = tag.toUpperCase();
            this.className = '';
            this.dataset = {};
            this.style = {};
            this.attributes = {};
            this.children = [];
            this.hidden = false;
            this.isConnected = true;
            this.clientWidth = 640;
            this.textContent = '';
            this.contentWindow = {
                postMessage: (msg, origin) => posted.push({msg, origin}),
            };
        }
        setAttribute(k, v) { this.attributes[k] = String(v); }
        getAttribute(k) { return this.attributes[k]; }
        addEventListener() {}
        append(...items) { this.children.push(...items); }
        replaceChildren(...items) { this.children = [...items]; }
        remove() { this.isConnected = false; }
        querySelectorAll(sel) {
            const out = [];
            const walk = node => {
                for (const child of node.children || []) {
                    if (sel === '.viz-widget' && /\bviz-widget\b/.test(child.className)) out.push(child);
                    walk(child);
                }
            };
            walk(this);
            return out;
        }
        get firstChild() { return this.children[0] || null; }
    }

    const docEl = new Node('html');
    const sandbox = {
        console,
        URL,
        Uint32Array,
        crypto: {
            getRandomValues: arr => {
                const buf = crypto.randomBytes(arr.byteLength);
                for (let i = 0; i < arr.length; i++) arr[i] = buf.readUInt32LE(i * 4);
                return arr;
            },
        },
        location: {origin: 'https://dashboard.test', href: 'https://dashboard.test/'},
        document: {
            documentElement: docEl,
            fullscreenElement: null,
            createElement: tag => new Node(tag),
            querySelector: () => null,
        },
        getComputedStyle: () => ({
            colorScheme: currentStyles.colorScheme || '',
            getPropertyValue: name => String(currentStyles[name] || ''),
        }),
        IntersectionObserver: class {
            constructor(cb) { ioCallback = cb; }
            observe() {}
            unobserve() {}
        },
        addEventListener: (type, fn) => {
            if (!listeners.has(type)) listeners.set(type, []);
            listeners.get(type).push(fn);
        },
        dispatchEvent: type => {
            for (const fn of listeners.get(type) || []) fn({type});
        },
        setTimeout,
        clearTimeout,
    };
    sandbox.window = sandbox;
    vm.runInNewContext(src, sandbox, {filename: 'rich-widgets.js'});

    const card = sandbox.OrchestraWidgets.create({
        kind: 'widget',
        title: 'Demo',
        desc: '',
        libs: '',
        height: 300,
        source: cfg.source || '<div>ok</div>',
    });
    sandbox.OrchestraWidgets.rebind(card);
    ioCallback([{target: card, isIntersecting: true}]);

    // Find mounted iframe inside card's stage.
    let frame = null;
    const findFrame = node => {
        for (const child of node.children || []) {
            if (child.tagName === 'IFRAME') { frame = child; return; }
            findFrame(child);
        }
    };
    findFrame(card);

    if (cfg.nextStyles) {
        currentStyles = Object.assign({colorScheme: ''}, cfg.nextStyles);
        sandbox.dispatchEvent('orchestra:theme-change');
    }

    return {
        srcdoc: frame ? frame.srcdoc : null,
        posted,
    };
}

const results = {};
for (const [name, cfg] of Object.entries(scenarios)) {
    results[name] = runScenario(cfg);
}
process.stdout.write(JSON.stringify(results));
"""


def _run_node(scenarios: dict) -> dict:
    assert shutil.which("node"), "node runtime is required for static widget tests"
    proc = subprocess.run(
        ["node", "-e", _NODE_HARNESS, str(WIDGETS_JS), json.dumps(scenarios)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(proc.stdout)


def test_rich_widgets_js_passes_node_syntax_check():
    assert shutil.which("node"), "node runtime is required for syntax checks"
    proc = subprocess.run(
        ["node", "--check", str(WIDGETS_JS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr


def test_fullscreen_large_font_scoped_to_viz_chart():
    css = VISUALS_CSS.read_text(encoding="utf-8")
    assert ".viz-card button[data-action=\"fullscreen\"]" not in css
    assert re.search(
        r"\.viz-chart\s+button\[data-action=\"fullscreen\"\]\s*\{\s*font-size:\s*19px;\s*line-height:\s*1;\s*\}",
        css,
    ), "Expected .viz-chart button[data-action=\"fullscreen\"] to keep 19px glyph sizing"


def test_declarative_root_theme_tokens_and_color_scheme():
    winter_styles = {
        "colorScheme": "normal",
        "--bg": "#0b1215",
        "--surface": "#0e171b",
        "--surface-2": "#142126",
        "--surface-3": "#1d2e35",
        "--border": "rgba(148, 197, 208, 0.11)",
        "--border-soft": "rgba(148, 197, 208, 0.08)",
        "--border-strong": "rgba(148, 197, 208, 0.20)",
        "--ink": "#e4eff1",
        "--ink-strong": "#f8fafc",
        "--ink-body": "#cce0e4",
        "--ink-soft": "#9bb5bc",
        "--ink-faint": "#7a979f",
        "--ink-muted": "#8eaab2",
        "--ink-dim": "#6c8891",
        "--accent": "#2dd4bf",
        "--accent-strong": "#14b8a6",
        "--accent-ink": "#ccfbf1",
        "--accent-mute": "#5eead4",
        "--accent-alt": "#38bdf8",
        "--accent-soft": "rgba(45, 212, 191, 0.14)",
        "--ok": "#10b981",
        "--warn": "#eab308",
        "--danger": "#ef4444",
        "--danger-ink": "#fca5a5",
        "--info": "#38bdf8",
        "--font-sans": "'Inter', system-ui, sans-serif",
        "--font-mono": "'JetBrains Mono', ui-monospace, monospace",
        "--r-sm": "6px",
        "--r-md": "8px",
        "--r-lg": "12px",
        "--r-pill": "9999px",
    }
    out = _run_node({
        "winter": {"styles": winter_styles},
        "classic": {"styles": {"--surface": "#0f172a", "--ink": "#e2e8f0"}},
        "light_named": {"styles": {"--surface": "white", "--accent": "teal"}},
        "light_hex": {"styles": {"--surface": "#f8fafc", "--ink": "#0f172a"}},
        "light_rgb": {"styles": {"--surface": "rgb(245, 247, 250)"}},
        "explicit_light": {"styles": {"colorScheme": "light", "--surface": "#0e171b"}},
        "explicit_dark": {"styles": {"colorScheme": "dark", "--surface": "white"}},
        "theme_switch": {
            "styles": {"--surface": "#0e171b", "--ink": "#e4eff1", "--accent": "#2dd4bf"},
            "nextStyles": {"--surface": "#ffffff", "--ink": "#111827", "--accent": "#2563eb"},
        },
    })

    winter_doc = out["winter"]["srcdoc"]
    assert winter_doc is not None
    head = winter_doc.split("</head>")[0]
    assert head.startswith('<!doctype html><html><head><meta http-equiv="Content-Security-Policy"')
    assert '"><script>' in head

    style_match = re.search(r"<style>(.*?)</style>", head, re.S)
    assert style_match, "Expected declarative <style> inside frameDocument head"
    style_text = style_match.group(1)

    root_match = re.search(r":root\{([^}]*)\}", style_text)
    assert root_match, "Expected declarative :root block in frameDocument <style>"
    root_block = root_match.group(1)

    assert "color-scheme:dark" in root_block
    assert "color:var(--ink)" in root_block
    assert "background:var(--surface)" in root_block
    for token in (
        "--border-soft:rgba(148, 197, 208, 0.08)",
        "--border-strong:rgba(148, 197, 208, 0.20)",
        "--ink-soft:#9bb5bc",
        "--ink-faint:#7a979f",
        "--ink-dim:#6c8891",
        "--accent-strong:#14b8a6",
        "--accent-ink:#ccfbf1",
        "--accent-mute:#5eead4",
        "--accent-soft:rgba(45, 212, 191, 0.14)",
        "--danger-ink:#fca5a5",
        "--r-sm:6px",
        "--r-md:8px",
        "--r-lg:12px",
        "--r-pill:9999px",
    ):
        assert token in root_block, f"Missing token {token} in declarative :root block"

    assert "body{display:flow-root;margin:0;background:var(--surface);color:var(--ink);" in style_text
    assert "input,button,select,textarea{font:inherit;color:inherit}" in style_text

    # Dark vs light surface & explicit color-scheme detection
    assert ":root{color-scheme:dark;" in out["classic"]["srcdoc"]
    assert ":root{color-scheme:light;" in out["light_named"]["srcdoc"]
    assert ":root{color-scheme:light;" in out["light_hex"]["srcdoc"]
    assert ":root{color-scheme:light;" in out["light_rgb"]["srcdoc"]
    assert ":root{color-scheme:light;" in out["explicit_light"]["srcdoc"]
    assert ":root{color-scheme:dark;" in out["explicit_dark"]["srcdoc"]

    # Live theme switch sends both tokens and updated colorScheme
    posted = out["theme_switch"]["posted"]
    assert len(posted) == 1
    msg = posted[0]["msg"]
    assert msg["type"] == "orch:theme"
    assert msg["colorScheme"] == "light"
    assert msg["tokens"]["--surface"] == "#ffffff"
    assert msg["tokens"]["--accent"] == "#2563eb"


def test_declarative_root_css_rejects_injection_payloads():
    out = _run_node({
        "malicious": {
            "styles": {
                "--surface": "#0e171b",
                "--ink": "#e4eff1",
                "--accent": "red}</style><script>alert(1)</script>",
                "--ink-soft": "#fff;background:url(x)",
                "--border-soft": "/*comment*/#111",
                "--r-sm": "6px\ncolor:red",
            },
        },
    })
    head = out["malicious"]["srcdoc"].split("</head>")[0]
    style_match = re.search(r"<style>(.*?)</style>", head, re.S)
    assert style_match
    style_text = style_match.group(1)
    assert "<script>" not in style_text
    assert "alert(1)" not in style_text
    assert "--accent:" not in style_text
    assert "--ink-soft:" not in style_text
    assert "--border-soft:" not in style_text
    assert "--r-sm:" not in style_text
    assert "--surface:#0e171b" in style_text
    assert "--ink:#e4eff1" in style_text
