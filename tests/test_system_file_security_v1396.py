from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app.routes import system


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(system, "_get_allowed_roots", lambda: [str(tmp_path)])
    app = FastAPI()
    app.include_router(system.router)
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("suffix", [".svg", ".svgz", ".xml", ".xhtml", ".htm", ".html"])
def test_active_raw_response_is_sandboxed(files, tmp_path, suffix):
    path = tmp_path / f"preview{suffix}"
    path.write_text("<root/>")
    params = {"path": str(path)}
    response = files.get("/api/files/raw", params=params)
    assert response.status_code == 200
    csp = response.headers["content-security-policy"]
    assert csp.startswith("sandbox")
    assert "allow-same-origin" not in csp
    assert response.headers["x-content-type-options"] == "nosniff"
    if suffix == ".svg":
        cached = files.get("/api/files/raw", params=params, headers={"If-None-Match": response.headers["etag"]})
        assert cached.status_code == 304
        assert cached.headers["content-security-policy"] == csp
        assert cached.headers["x-content-type-options"] == "nosniff"
    download = files.get("/api/files/raw", params={**params, "download": "true"})
    assert download.headers["content-disposition"].startswith("attachment")
    assert download.content == response.content == b"<root/>"


def test_credential_paths_are_hidden_across_file_endpoints(files, tmp_path):
    relative_paths = ["data/secrets/harmless.txt", ".env.bak-before", "env.bak-deploy", "access.TOKEN",
                      ".codex/auth.json", "codex-home/auth.json"]
    for candidate in relative_paths:
        path = tmp_path / candidate
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic fixture")

    ordinary = tmp_path / "readme.txt"
    ordinary.write_text("ordinary text")
    (tmp_path / ".codex/auth.json").unlink()
    (tmp_path / ".codex/auth.json").symlink_to(ordinary)
    (tmp_path / "alias.txt").symlink_to(tmp_path / ".codex/auth.json")
    (tmp_path / "alias-dir").symlink_to(tmp_path / "data/secrets", target_is_directory=True)
    (tmp_path / "loop").symlink_to("loop")
    (tmp_path / "docs").mkdir()
    for forbidden in [*relative_paths, "alias.txt", "alias-dir/harmless.txt", "alias-dir", "loop",
                      "docs/../data//secrets/./harmless.txt", "docs/../env.bak-deploy"]:
        for endpoint in ("/api/files/raw", "/api/files/content", "/api/files"):
            assert files.get(endpoint, params={"path": f"{tmp_path}/{forbidden}"}).status_code == 403

    listing = files.get("/api/files", params={"path": str(tmp_path)}).json()
    visible = {entry["name"] for entry in listing}
    assert visible.isdisjoint({"alias.txt", "alias-dir", "loop", ".env.bak-before", "env.bak-deploy", "access.TOKEN"})
    assert "readme.txt" in visible
    assert files.get("/api/files", params={"path": str(tmp_path / "data")}).json() == []
    assert files.get("/api/files/content", params={"path": str(ordinary)}).json()["content"] == "ordinary text"

    normal_alias = tmp_path / "normal-link.txt"
    normal_alias.symlink_to(ordinary)
    assert files.get("/api/files/raw", params={"path": str(normal_alias)}).text == "ordinary text"


def test_image_preview_and_ordinary_download(files, tmp_path):
    path = tmp_path / "image.png"
    Image.new("RGB", (200, 100)).save(path)
    params = {"path": str(path), "preview": 64}
    preview = files.get("/api/files/raw", params=params)
    assert preview.headers["content-type"] == "image/webp"
    assert preview.headers["x-preview-width"] == "64"
    download = files.get("/api/files/raw", params={**params, "download": "true"})
    assert download.headers["content-type"] == "image/png"
    assert download.headers["content-disposition"].startswith("attachment")
    assert download.content == path.read_bytes()
