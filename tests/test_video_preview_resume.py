"""Offline dashboard regressions for native video preview playback and teardown."""

import base64
import json
import shutil
import subprocess
import zlib
from pathlib import Path
from urllib.parse import quote

import pytest
from PIL import Image
from playwright.sync_api import expect

from tests.test_file_preview_formats import _open_preview_page
from tests.test_frontend import dashboard_browser  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
LIGHTBOX = ".img-lightbox video"
MODAL = "#file-preview-content video"

# Eight seconds of 16×16 black VP8 frames at 2 fps and silent Opus audio.
# Generated with ffmpeg from color=c=black:s=16x16:r=2:d=8 and anullsrc=r=48000:cl=mono,
# using -t 8 -c:v libvpx -threads 1 -c:a libopus -frame_duration 60 -b:a 6k
# -fflags +bitexact -map_metadata -1. Compressed here so browser CI can run without ffmpeg.
CLIP_ZLIB_BASE64 = (
    "eNq112tMW2UYB/D3PdBRhNLTspnO7OYtmYMhJjOpZialazNIVooUGCQuKxToFt3EdcUtmUnfXqAIuzAgE4HQUi"
    "+ZqwTCZbo6YdklXSaKJoaZzDiyGLYEE6YYnVHnOQUy2fuP3zxp05xf+zx53vPh+aePmX+I9BobGDX+Jr1/ZsnG"
    "X5jS6PW/WVO1z9go3QaYoLN5nJTIV4ZRY+k6eM4Sa7ad8a8qOF1ri7Lwwt2jJf2vSndXLLEW6U5bctFpi3rpgY"
    "XbNbaY9KU3I3t2oQ+pIP/XJU8V2jQ16FMbDRaPf0dlfe3OvMSHqSloGMtP/Ege1vBB/+Iw+ilGXZeDiw1oNyNP"
    "jHT73Purg4w0BMp2lxXpfYw+ecvnXztRQ242DTDxHBPfZcJSg1emmPCggbC8QUPebmtRqa3sI58jJ1QW8ydfGi"
    "Y+Jky39jI6EjTM1CWKqqqZ6Ohrs9a5Xfk1ldWU6qknlvhGfpSGsMs14RhvdjyY0hl/xxxpNBdus5rMxabGZumE"
    "jg2v7a2qrzvkjIfNkaCptDivpMBaaGpsy819UX7pc3KXLuJyfbmsn+CMd/67X8tSv9elif6roX6x4fpto+7tvT"
    "OMRNq8hHh0wr1j8emv2j8/te4P7/6BSIRJKAqkh24SiUjIdmUgEAz4g4JA0lV28vf9M0WeyEkveUmqzMq+2HI9"
    "bUoxel78RrbDwEaA3eWNbga2F9j7wKYftg5G58kgJQoxSnREV/7sPFESIv1UWMuXCxXAOoB9zVuSClgBsACwC/"
    "zYSbfh2El/8eXJLwBzAxsE9hNvimeA1QALA/ueP4riBjzKitV8+YpSYK3AJnhLSQVmBsaAnefHTpmEY6fc48uV"
    "zwN7A9jHwO7wlvo0sEpgPfzYqZfg2Knf8eWPrAL2MrCjwK7ylqYAlgfsLWCf8kdJ+wQeJe1Xvjz9OWD7gJ0G9i"
    "NvqseB7QLWyY+tii6MLa60k0r72CTZkBhb9S1fnqEBZgHWBOwyb2oKDCxo9WF+bHUIPm012NtqsLdFsLdFsLdF"
    "sLfFad40YEFrwILWdPBH0bTDo2jA3taCva0Fe1sL9rb2AjCwoDPBgs5082NnBvmx5ZA27ZnxZg7KeUlAhm4Fdg"
    "jYMLA5kKHZwPYAew9k7TX43OlNkKFrgJUDawc2CTI0HVg+MD+wcZC/Yzh//wQZqgd2ENgAsFmQoRuBVQMLgawd"
    "gmMrboAM1QErAXYC2BcgQ5XATMA8IGs/xFn7GSj/HWToFmB1wKLAboNcfQqYHVg3yN8unL/XQYauBFYErAVYHG"
    "RoMjDDQxbqCkt6hCxXd5+f3s+yy//6WmPHhxg5+7b07/KuV1g9x3T/AKYQn2s="
)


def test_video_preview_resume_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the video preview lifecycle regression")
    subprocess.run([node, ROOT / "tests/video_preview_resume.cjs"], check=True, timeout=15)


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    directory = tmp_path_factory.mktemp("preview-video")
    first = directory / "first.webm"
    second = directory / "second.webm"
    clip = zlib.decompress(base64.b64decode(CLIP_ZLIB_BASE64))
    first.write_bytes(clip)
    second.write_bytes(clip)
    return first, second


def _raw(path):
    return f"/api/files/raw?path={quote(str(path), safe='')}"


def _lightbox(page, path):
    page.evaluate("url => openImageLightbox(url)", _raw(path))


def _modal(page, path):
    page.evaluate("path => openFilePreview(path)", str(path))


def _video(page, selector):
    video = page.locator(selector)
    expect(video).to_be_visible()
    page.wait_for_function("sel => document.querySelector(sel)?.readyState >= 2", arg=selector)
    return video


def _time_rate(video):
    return video.evaluate("v => [v.currentTime, v.playbackRate, v.paused]")


def _assert_resumed(video, time, rate):
    actual, restored_rate, paused = _time_rate(video)
    assert actual == pytest.approx(time, abs=0.05)
    assert restored_rate == rate
    assert paused is True


def _seek(video, time, rate):
    video.evaluate("""async (v, [time, rate]) => {
        v.playbackRate = rate;
        if (v.currentTime === time) return;
        const done = new Promise(resolve => v.addEventListener('seeked', resolve, {once: true}));
        v.currentTime = time;
        await done;
    }""", [time, rate])


@pytest.mark.browser
@pytest.mark.parametrize("open_preview, selector, box", [
    (_lightbox, LIGHTBOX, ".img-lightbox"),
    (_modal, MODAL, "#file-preview-modal"),
])
def test_close_methods_pause_and_resume(dashboard_browser, clips, open_preview, selector, box):
    page = _open_preview_page(dashboard_browser)
    try:
        clip = clips[0]
        for index, method in enumerate(("escape", "backdrop", "button")):
            open_preview(page, clip)
            video = _video(page, selector)
            assert _time_rate(video)[2] is True
            rate = 1.25 + 0.25 * index
            _seek(video, 2 + index, rate)
            video.evaluate("async v => { v.muted = true; await v.play(); }")
            closed = video.evaluate("""(v, [method, box]) => {
                const time = v.currentTime;
                const wasPlaying = !v.paused;
                if (method === 'escape') document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}));
                if (method === 'backdrop') document.querySelector(box).click();
                if (method === 'button') document.querySelector(`${box} button:is(.mobile-close, #file-preview-close)`).click();
                return {wasPlaying, time, paused: v.paused, connected: v.isConnected, src: v.hasAttribute('src')};
            }""", [method, box])
            assert closed["wasPlaying"] and closed["paused"]
            assert not closed["connected"] and not closed["src"]
            expect(page.locator(box)).to_be_hidden()
            open_preview(page, clip)
            time, restored_rate, paused = _time_rate(_video(page, selector))
            assert time == pytest.approx(closed["time"], abs=0.1)
            assert (restored_rate, paused) == (rate, True)
            page.keyboard.press("Escape")
    finally:
        page.close()


@pytest.mark.browser
def test_gallery_and_file_preview_switching(dashboard_browser, clips, tmp_path):
    first, second = clips
    images = [tmp_path / "left.png", tmp_path / "right.png"]
    for path in images:
        Image.new("RGB", (40, 30), (32, 96, 64)).save(path)
    page = _open_preview_page(dashboard_browser)
    try:
        page.evaluate("""paths => {
            const galleryHost = document.createElement('div');
            galleryHost.id = 'video-test-gallery';
            document.querySelector('#chat').append(galleryHost);
            renderImages(galleryHost, paths.join(' '));
        }""", [str(path) for path in [first, images[0], second, images[1]]])
        thumbs = page.locator("#video-test-gallery .chat-image-gallery-thumb")
        expect(thumbs).to_have_count(4)
        page.evaluate("document.querySelector('#video-test-gallery button:has(video)').click()")
        _seek(_video(page, LIGHTBOX), 3, 1.5)
        page.evaluate("""async () => {
            window.priorPreview = document.querySelector('.img-lightbox video');
            priorPreview.muted = true;
            await priorPreview.play();
        }""")
        thumbs.nth(1).evaluate("button => button.click()")
        assert page.evaluate("priorPreview.paused && !priorPreview.isConnected")
        expect(page.locator(".img-lightbox-counter")).to_have_text("1 / 2")
        page.keyboard.press("ArrowRight")
        expect(page.locator(".img-lightbox-counter")).to_have_text("2 / 2")
        assert "right.png" in page.locator(".img-lightbox img").get_attribute("src")
        page.keyboard.press("Escape")

        thumbs.nth(2).evaluate("button => button.click()")
        assert _time_rate(_video(page, LIGHTBOX)) == [0, 1, True]
        _seek(_video(page, LIGHTBOX), 4, 2)
        page.evaluate("""async path => {
            const v = document.querySelector('.img-lightbox video');
            v.muted = true;
            await v.play();
            const opening = openFilePreview(path);
            window.switchPaused = v.paused && !v.isConnected;
            await opening;
        }""", str(first))
        assert page.evaluate("switchPaused")
        time, rate, paused = _time_rate(_video(page, MODAL))
        assert time == pytest.approx(3, abs=0.2)
        assert (rate, paused) == (1.5, True)

        replaced = page.evaluate("""async path => {
            const v = document.querySelector('#file-preview-content video');
            v.muted = true;
            await v.play();
            const opening = openFilePreview(path);
            const paused = v.paused && !v.isConnected;
            await opening;
            return paused;
        }""", str(second))
        assert replaced
        time, rate, paused = _time_rate(_video(page, MODAL))
        assert time == pytest.approx(4, abs=0.2)
        assert (rate, paused) == (2, True)
        _lightbox(page, first)
        expect(page.locator("#file-preview-modal")).to_be_hidden()
        assert _time_rate(_video(page, LIGHTBOX))[0] == pytest.approx(3, abs=0.3)
    finally:
        page.close()


@pytest.mark.browser
def test_pending_play_metadata_reload_and_end(dashboard_browser, clips):
    page = _open_preview_page(dashboard_browser)
    try:
        clip = clips[0]
        url = _raw(clip)
        _lightbox(page, clip)
        _seek(_video(page, LIGHTBOX), 4, 1.75)
        page.keyboard.press("Escape")

        state = page.evaluate("""async url => {
            openImageLightbox(url);
            const v = document.querySelector('.img-lightbox video');
            v.muted = true;
            const play = v.play().then(() => 'played', error => error.name);
            const state = {ready: v.readyState, hidden: getComputedStyle(v).visibility === 'hidden', pending: !v.paused};
            v.closest('.img-lightbox').click();
            state.paused = v.paused;
            state.result = await play;
            return state;
        }""", url)
        assert state == {"ready": 0, "hidden": True, "pending": True, "paused": True, "result": "AbortError"}

        page.evaluate("""url => {
            openImageLightbox(location.origin + url + '&preview=640&t=10');
            const v = document.querySelector('.img-lightbox video');
            const observe = () => {
                if (getComputedStyle(v).visibility === 'visible') window.firstVisibleTime = v.currentTime;
                else requestAnimationFrame(observe);
            };
            requestAnimationFrame(observe);
        }""", url)
        video = _video(page, LIGHTBOX)
        _assert_resumed(video, 4, 1.75)
        page.wait_for_function("() => window.firstVisibleTime !== undefined")
        assert page.evaluate("firstVisibleTime") == pytest.approx(4, abs=0.05)
        _seek(video, 5, 1.5)
        page.reload(wait_until="domcontentloaded")
        _lightbox(page, clip)
        video = _video(page, LIGHTBOX)
        _assert_resumed(video, 5, 1.5)
        stored = page.evaluate("sessionStorage.getItem('orchestra.videoPreviewResume.v1')")
        assert str(clip) not in stored and "%2F" not in stored
        assert len(json.loads(stored)) == 1

        duration = video.evaluate("v => v.duration")
        _seek(video, duration - 0.75, 2)
        page.keyboard.press("Escape")
        _lightbox(page, clip)
        video = _video(page, LIGHTBOX)
        assert _time_rate(video) == [0, 2, True]
        _seek(video, duration - 0.25, 4)
        video.evaluate("""async v => {
            v.muted = true;
            const ended = new Promise(resolve => v.addEventListener('ended', resolve, {once: true}));
            await v.play();
            await ended;
        }""")
        page.keyboard.press("Escape")
        _lightbox(page, clip)
        assert _time_rate(_video(page, LIGHTBOX)) == [0, 4, True]
    finally:
        page.close()


@pytest.mark.browser
def test_video_fallback_with_unavailable_storage(dashboard_browser, clips):
    page = _open_preview_page(dashboard_browser)
    try:
        page.unroute("**/static/js/file-preview-renderers.js*")
        page.route("**/static/js/file-preview-renderers.js*", lambda route: route.abort())
        page.evaluate("""() => {
            Object.defineProperty(window, 'sessionStorage', {
                get() { throw new DOMException('Storage disabled', 'SecurityError'); },
            });
        }""")
        _modal(page, clips[0])
        video = _video(page, MODAL)
        assert video.get_attribute("class") is None
        _seek(video, 3, 2)
        page.keyboard.press("Escape")
        _modal(page, clips[0])
        _assert_resumed(_video(page, MODAL), 3, 2)
    finally:
        page.close()
