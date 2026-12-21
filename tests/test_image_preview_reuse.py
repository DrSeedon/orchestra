"""Exercise the actual viewer loader with offline fetch and image events."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "app/static/js/app.js"

HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync(process.argv[2], 'utf8');
const origin = 'https://viewer.example.test';
const raw = '/api/files/raw?path=%2Fa.png';
const upload = '/uploads/b.webp';
const inert = 'data:image/svg+xml,%3Csvg%20xmlns=%22http://www.w3.org/2000/svg%22%20width=%220%22%20height=%220%22/%3E 1x';
const flush = () => new Promise(resolve => setImmediate(resolve));

class Image extends EventTarget {
    dataset = {};
    naturalWidth = 2560;
    naturalHeight = 1440;
    removeAttribute(name) { delete this[name]; }
    event(type, src = this.srcset?.split(' ')[0] || new URL(this.src, origin).href) {
        this.currentSrc = src;
        this.dispatchEvent(new Event(type));
    }
}

function dashboard() {
    const window = Object.assign(new EventTarget(), {location: new URL(origin)});
    const document = Object.assign(new EventTarget(), {querySelector: () => null});
    const requests = [];
    const blobs = new Set();
    const timers = new Map();
    let serial = 0;
    let now = 1000;
    let reads = 0;
    class MediaURL extends URL {
        static createObjectURL() {
            const url = `blob:${origin}/${++serial}`;
            blobs.add(url);
            return url;
        }
        static revokeObjectURL(url) {
            assert.ok(blobs.delete(url), `unexpected revoke of ${url}`);
        }
    }
    const context = vm.createContext({
        window, document, AbortController, Image, TextEncoder, URL: MediaURL,
        Date: {now: () => now}, localStorage: {getItem: () => null},
        setTimeout: (callback, delay) => {
            const id = ++serial;
            timers.set(id, {callback, at: now + delay});
            return id;
        },
        clearTimeout: id => timers.delete(id),
        fetch: (url, options) => {
            if (url === '/api/role-icons') return Promise.reject(new Error('Offline fixture'));
            return new Promise(resolve => requests.push({url, options, resolve}));
        },
    });
    vm.runInContext(source, context, {filename: 'app.js'});
    return {
        blobs, requests,
        get reads() { return reads; },
        open(src = raw) {
            const img = new Image();
            const close = context._loadViewerImage(img, src);
            assert.equal(img.src, src);
            return {img, close};
        },
        async respond({status = 200, etag = '"v1"', control = 'no-cache', size = 1024,
                       body, redirected = false} = {}) {
            const request = requests.shift();
            request.resolve({
                status, ok: status >= 200 && status < 300, redirected,
                headers: new Headers({etag, 'cache-control': control}),
                blob: () => {
                    assert.equal(status, 200);
                    reads++;
                    return body || Promise.resolve({size});
                },
            });
            await flush();
        },
        async loaded(src) {
            const {img, close} = this.open(src);
            await this.respond();
            const url = img.srcset.split(' ')[0];
            assert.match(url, /^blob:/);
            img.event('load');
            return {img, close, url};
        },
        advance(ms) {
            now += ms;
            for (const [id, timer] of timers) {
                if (timer.at > now) continue;
                timers.delete(id);
                timer.callback();
            }
        },
        leave() { window.dispatchEvent(new Event('pagehide')); },
    };
}

const cases = {
    async revalidate() {
        for (const src of [raw, upload]) {
            const tab = dashboard();
            const first = await tab.loaded(src);
            first.close();
            const next = tab.open(src);
            const {url, options} = tab.requests[0];
            assert.equal(url, src + (src.includes('?') ? '&' : '?') + 'preview=2560');
            assert.equal(options.mode, 'same-origin');
            assert.equal(options.headers?.['If-None-Match'], '"v1"');
            assert.equal(options.cache, 'no-store');
            assert.equal(next.img.srcset, inert);
            await tab.respond({status: 304});
            assert.equal(next.img.srcset, `${first.url} 1x`);
            next.img.event('load');
            assert.equal(tab.reads, 1);
            assert.deepEqual([...tab.blobs], [first.url]);
            next.close();
            assert.equal(next.img.srcset, undefined);
            assert.equal(next.img.src, undefined);
            tab.advance(120000);
            assert.equal(tab.blobs.size, 0);
            tab.open(src);
            assert.equal(tab.requests[0].options.headers, undefined);
        }
    },
    async replacement() {
        const tab = dashboard();
        const first = await tab.loaded();
        const repeat = tab.open();
        await tab.respond({etag: '"v2"'});
        repeat.img.event('load');
        const secondUrl = repeat.img.currentSrc;
        assert.notEqual(secondUrl, first.url);
        assert.ok(tab.blobs.has(first.url), 'old resource is still displayed');
        first.close();
        assert.deepEqual([...tab.blobs], [secondUrl]);
        const different = await tab.loaded(upload);
        repeat.close();
        assert.deepEqual([...tab.blobs], [different.url]);
        tab.open();
        assert.equal(tab.requests[0].options.headers, undefined);
    },
    async admission() {
        for (const response of [{etag: 'W/"v1"'}, {etag: ''}, {etag: '*'},
                                {control: 'private, No-Store'}, {size: 100 * 1024 * 1024},
                                {redirected: true}, {width: 4096}, {decodeError: true}]) {
            const tab = dashboard();
            const attempt = tab.open();
            await tab.respond(response);
            if (response.decodeError) {
                attempt.img.event('error');
                assert.equal(attempt.img.srcset, undefined);
                assert.equal(attempt.img.src, raw);
            } else {
                if (response.width) attempt.img.naturalWidth = response.width;
                attempt.img.event('load');
            }
            attempt.close();
            assert.equal(tab.blobs.size, 0);
            tab.open();
            assert.equal(tab.requests[0].options.headers, undefined);
        }
    },
    async invalidation() {
        for (const response of [{status: 401}, {status: 403}, {status: 304, control: 'no-store'},
                                {status: 304, etag: '"other"'}, {status: 304, expire: true}]) {
            const tab = dashboard();
            (await tab.loaded()).close();
            const next = tab.open();
            if (response.expire) tab.advance(120000);
            await tab.respond(response);
            assert.equal(tab.blobs.size, 0);
            if (response.status === 304) {
                assert.equal(next.img.srcset, inert);
                assert.equal(tab.requests[0].options.headers, undefined);
                await tab.respond({etag: '"fresh"'});
                next.img.event('load');
                assert.equal(tab.reads, 2);
            } else {
                assert.equal(next.img.srcset, undefined);
                assert.equal(next.img.src, raw);
            }
        }
    },
    async cancellation() {
        const tab = dashboard();
        (await tab.loaded()).close();
        const abandoned = tab.open();
        abandoned.close();
        assert.ok(tab.requests[0].options.signal.aborted);
        await tab.respond({status: 304});
        assert.equal(abandoned.img.srcset, undefined);
        const leaving = tab.open();
        assert.equal(tab.requests[0].options.headers?.['If-None-Match'], '"v1"');
        tab.leave();
        await tab.respond({status: 304});
        assert.equal(leaving.img.srcset, inert);
        assert.equal(tab.blobs.size, 0);
        assert.equal(tab.requests.length, 0);
        const loading = tab.open();
        let finishBody;
        await tab.respond({body: new Promise(resolve => { finishBody = resolve; })});
        loading.close();
        finishBody({size: 1024});
        await flush();
        assert.equal(loading.img.srcset, undefined);
        assert.equal(tab.blobs.size, 0);
    },
};

cases[process.argv[3]]().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
"""


@pytest.mark.parametrize("case", ["revalidate", "replacement", "admission", "invalidation", "cancellation"])
def test_image_preview_reuse(case):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the offline viewer fixture")
    subprocess.run(
        [node, "-", APP_JS, case],
        input=HARNESS,
        text=True,
        check=True,
        timeout=15,
        env={"PATH": os.defpath},
    )
