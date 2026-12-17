const assert = require('node:assert/strict');
const {createHash} = require('node:crypto');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const vm = require('node:vm');

const source = readFileSync(process.argv[2] || resolve(__dirname, '../app/static/js/app.js'), 'utf8');
const origin = 'http://localhost';
const storageKey = 'orchestra.videoPreviewResume.v1';

class Video extends EventTarget {
    paused = true;
    ended = false;
    seeking = false;
    duration = NaN;
    readyState = 0;
    playbackRate = 1;
    played = [];
    time = 0;
    style = {removeProperty(name) { delete this[name]; }};

    set currentTime(value) {
        assert.ok(this.readyState >= 1, 'resume seek needs metadata');
        this.time = value;
        this.seeking = true;
    }
    get currentTime() { return this.time; }
    metadata(duration = 12) {
        this.duration = duration;
        this.readyState = 1;
        this.dispatchEvent(new Event('loadedmetadata'));
    }
    seeked() {
        this.seeking = false;
        this.dispatchEvent(new Event('seeked'));
    }
    pause() { this.paused = true; }
    removeAttribute(name) { delete this[name]; }
    load() { assert.equal(this.paused, true, 'pause must precede unloading'); }
}

function dashboard({store = new Map(), blocked = false, digest = true} = {}) {
    const window = Object.assign(new EventTarget(), {location: new URL(origin)});
    const body = {appendChild(element) { this.overlay = element; }};
    const document = Object.assign(new EventTarget(), {
        body,
        querySelector: () => null,
        createElement(tag) {
            if (tag === 'video') return new Video();
            return Object.assign(new EventTarget(), {
                children: [],
                setAttribute() {},
                append(...children) { this.children.push(...children); },
                remove() { if (body.overlay === this) delete body.overlay; },
            });
        },
    });
    const timers = new Map();
    let timerId = 0;
    const context = vm.createContext({
        window, document, URL, TextEncoder, AbortController, T: key => key,
        setTimeout: (callback) => { timers.set(++timerId, callback); return timerId; },
        clearTimeout: id => timers.delete(id),
        crypto: digest ? {subtle: {digest: (_, bytes) => createHash('sha256').update(bytes).digest()}} : {},
        localStorage: {getItem: () => null},
        get sessionStorage() {
            if (blocked) throw new DOMException('Storage disabled', 'SecurityError');
            return {getItem: key => store.get(key) ?? null, setItem: (key, value) => store.set(key, value)};
        },
        fetch: () => Promise.reject(new Error('Network disabled')),
    });
    vm.runInContext(source, context, {filename: 'app.js'});
    const prepare = (video, url) => context._prepareVideoPreview(video, url);
    const release = video => context._releaseVideoPreview(video);
    const expire = () => { for (const callback of [...timers.values()]) callback(); };
    const openLightbox = (url) => {
        context.openImageLightbox(url);
        return body.overlay.children[0];
    };
    const closeLightbox = () => body.overlay.children.at(-1).dispatchEvent(new Event('click'));
    return {window, store, prepare, release, expire, openLightbox, closeLightbox};
}

const flush = () => new Promise(resolve => setImmediate(resolve));

async function open(tab, url, duration) {
    const video = new Video();
    tab.prepare(video, url);
    assert.equal(video.style.visibility, 'hidden');
    await flush();
    video.metadata(duration);
    return video;
}

async function main() {
    const tab = dashboard();
    const a = '/api/files/raw?path=%2Fa.webm';
    const b = '/media/b.webm?sig=sample-value';
    const first = tab.openLightbox(a);
    await flush();
    first.metadata();
    assert.equal(first.style.visibility, undefined);
    first.currentTime = 4;
    first.playbackRate = 1.5;
    first.paused = false;
    tab.closeLightbox();
    assert.equal(first.paused, true);
    assert.equal(first.src, undefined);

    const reopened = tab.openLightbox(a);
    await flush();
    reopened.metadata();
    assert.equal(reopened.currentTime, 4, 'closing and reopening the real lightbox restores its position');
    reopened.seeked();
    tab.closeLightbox();

    const second = await open(tab, b);
    assert.equal(second.currentTime, 0);
    assert.equal(second.playbackRate, 1);
    second.currentTime = 7;
    second.playbackRate = 2;
    tab.release(second);

    const alias = `${origin}${a}&preview=640&t=10#top`;
    const early = new Video();
    tab.prepare(early, alias);
    tab.release(early);
    early.metadata();
    await flush();
    assert.equal(early.currentTime, 0, 'released media must ignore late metadata and key callbacks');

    const noPreload = new Video();
    tab.prepare(noPreload, alias);
    await flush();
    tab.expire();
    assert.equal(noPreload.style.visibility, undefined, 'controls must be reachable without metadata preload');
    noPreload.metadata();
    assert.equal(noPreload.currentTime, 0, 'late metadata must not seek a visible player');
    tab.release(noPreload);

    const stalled = await open(tab, alias);
    assert.equal(stalled.currentTime, 4);
    assert.equal(stalled.style.visibility, 'hidden');
    tab.expire();
    assert.equal(stalled.style.visibility, undefined, 'release controls after a stalled seek');
    assert.equal(stalled.currentTime, 0, 'cancel the stalled seek before revealing controls');
    stalled.seeked();
    tab.release(stalled);

    const restored = await open(tab, alias);
    assert.equal(restored.currentTime, 4);
    assert.equal(restored.playbackRate, 1.5);
    assert.equal(restored.style.visibility, 'hidden', 'keep the first frame hidden until the seek completes');
    restored.seeked();
    assert.equal(restored.style.visibility, undefined);
    assert.equal(restored.paused, true);
    restored.currentTime = 6;
    restored.seeked();
    tab.window.dispatchEvent(new Event('pagehide'));

    const restarted = dashboard({store: tab.store});
    const afterReload = await open(restarted, a);
    assert.equal(afterReload.currentTime, 6);
    afterReload.seeked();
    afterReload.currentTime = 11;
    afterReload.seeked();
    restarted.release(afterReload);
    const afterEnd = await open(restarted, a);
    assert.equal(afterEnd.currentTime, 0);
    assert.equal(afterEnd.playbackRate, 1.5);

    const otherSignature = await open(restarted, '/media/b.webm?sig=other-value');
    assert.equal(otherSignature.currentTime, 0);
    assert.equal(otherSignature.playbackRate, 1);
    const stored = JSON.parse(tab.store.get(storageKey));
    assert.equal(stored.length, 2);
    assert.ok(stored.every(([key]) => /^[a-f0-9]{64}$/.test(key)));
    assert.ok(!tab.store.get(storageKey).includes('sample-value'));

    for (let i = 0; i < 36; i++) {
        const video = await open(restarted, `/media/${i}.webm`);
        restarted.release(video);
    }
    assert.equal(JSON.parse(tab.store.get(storageKey)).length, 32);
    assert.equal((await open(restarted, b)).currentTime, 0, 'evict old state in memory as well');

    for (const options of [{blocked: true}, {digest: false}]) {
        const unavailable = dashboard(options);
        const video = await open(unavailable, b);
        video.currentTime = 3;
        unavailable.release(video);
        assert.equal((await open(unavailable, b)).currentTime, 3);
        assert.equal(unavailable.store.size, 0);
    }
    const invalid = dashboard({store: new Map([[storageKey, 'invalid JSON']])});
    assert.equal((await open(invalid, a)).currentTime, 0);
}

main().catch(error => { console.error(error); process.exitCode = 1; });
