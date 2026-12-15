"""У просматриваемого файла в списке отправки есть кнопка «Открыть».

28.08.2026: агент прислал `kiosk-flow-real.html` вместе с картинкой, и у HTML была только
кнопка скачивания — интерактивную карту приходилось сохранять на диск и открывать руками.
"""

import pathlib
import re

import pytest

APP_JS = pathlib.Path("app/static/js/app.js")
CHAT_JS = pathlib.Path("app/static/js/chat.js")


def _pattern() -> re.Pattern:
    source = APP_JS.read_text(encoding="utf-8")
    raw = re.search(r"const _SEND_FILE_OPENABLE = /(.+?)/i;", source)
    assert raw, "паттерн просматриваемых файлов должен существовать"
    return re.compile(raw.group(1).replace("\\\\", "\\"), re.I)


@pytest.mark.parametrize("path", [
    "/a/kiosk-flow-real.html", "/a/report.pdf", "/a/notes.md",
    "/a/data.json", "/a/rows.csv", "/a/run.log", "/a/conf.yaml",
])
def test_viewable_files_get_the_open_button(path):
    assert _pattern().search(path), f"{path} браузер показывает — кнопка «Открыть» обязана быть"


@pytest.mark.parametrize("path", [
    "/a/shot.png", "/a/photo.jpeg", "/a/clip.webp",   # у картинок уже есть лайтбокс
    "/a/arc.zip", "/a/voice.wav", "/a/bin.exe",       # браузер их всё равно скачает
])
def test_non_viewable_files_do_not_get_a_fake_button(path):
    assert not _pattern().search(path), (
        f"{path} браузер не покажет — кнопка обманывала бы пользователя"
    )


def test_open_does_not_pass_the_download_flag():
    """`download=1` заставляет браузер СОХРАНЯТЬ — с ним кнопка «Открыть» бесполезна."""
    source = APP_JS.read_text(encoding="utf-8")
    body = source[source.index("function _openSendFile"):source.index("function _downloadSendFile")]

    assert "_sendFileRawUrl(path)" in body
    assert "true" not in body.split("_sendFileRawUrl(path")[1][:20]


def test_open_and_download_actions_are_both_rendered():
    source = APP_JS.read_text(encoding="utf-8")
    block = source[source.index("_SEND_FILE_OPENABLE.test(path)"):]

    assert "_openSendFile(path)" in block[:250]
    assert "openFilePreview(path)" not in block[:250]
    assert "_downloadSendFile(path)" in block[:500]


def test_single_send_file_open_button_opens_new_tab_directly():
    source = CHAT_JS.read_text(encoding="utf-8")
    idx = source.index("T('🔗 Open')")
    snippet = source[idx:idx + 120]

    assert "_openSendFile(fp)" in snippet
    assert "_openSendFilePreview" not in snippet


@pytest.mark.parametrize("filename,body,expected_ct", [
    ("report.html", "<!doctype html><h1>OK</h1>", "text/html"),
    ("notes.md", "# Heading\n\nBody text\n", "text/"),
])
@pytest.mark.parametrize("fetch_site", ["same-origin", "none"])
def test_raw_file_opens_inline_in_new_tab_under_browser_boundary(
    tmp_path, monkeypatch, filename, body, expected_ct, fetch_site
):
    from fastapi.testclient import TestClient
    from app.main import app

    target = tmp_path / filename
    target.write_text(body, encoding="utf-8")
    monkeypatch.setattr("app.routes.system._safe_file_target", lambda p: target if p == str(target) else None)
    monkeypatch.setattr("app.auth.is_auth_enabled", lambda: False)

    with TestClient(app) as client:
        resp = client.get(
            "/api/files/raw",
            params={"path": str(target)},
            headers={
                "Sec-Fetch-Site": fetch_site,
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "document",
            },
        )
    assert resp.status_code == 200
    assert resp.headers.get("content-type", "").startswith(expected_ct)
    assert "attachment" not in resp.headers.get("content-disposition", "").lower()
    assert body in resp.text
