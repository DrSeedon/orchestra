"""Offline contract tests: no provider credentials or network requests."""
import base64
import io
import json
import xml.etree.ElementTree as ET

import httpx
import pytest
from PIL import Image

from scripts import nano_banana_image as nb


@pytest.fixture(autouse=True)
def isolated_config(monkeypatch, tmp_path):
    monkeypatch.setattr(nb, "DEFAULT_ENV_FILE", tmp_path / "missing.env")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_PROXY_URL", raising=False)


def image_bytes(mode="RGBA", fmt="PNG"):
    image = Image.new(mode, (4, 3), "blue")
    if mode == "RGBA":
        image.putpixel((0, 0), (0, 0, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def response_image(data):
    return {"candidates": [{"content": {"parts": [
        {"thought": True, "inlineData": {"mimeType": "image/png", "data": "invalid"}},
        {"text": "Generated image"},
        {"inlineData": {"mimeType": "image/png",
                        "data": base64.b64encode(data).decode()}},
    ]}}]}


def install_transport(monkeypatch, response):
    requests = []
    configs = []
    original_client = httpx.Client

    def handler(request):
        requests.append(request)
        return response

    def client(**kwargs):
        configs.append(kwargs.copy())
        kwargs.pop("proxy")
        return original_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(nb.httpx, "Client", client)
    return requests, configs


def test_config_file_and_overrides(tmp_path, monkeypatch):
    env = tmp_path / "local.env"
    env.write_text('export GEMINI_API_KEY="dummy_file_key"\nGEMINI_PROXY_URL=http://127.0.0.1:8123\n')
    assert nb.load_config(env, None) == ("dummy_file_key", "http://127.0.0.1:8123")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy_env_key")
    monkeypatch.setenv("GEMINI_PROXY_URL", "http://127.0.0.1:8888")
    assert nb.load_config(env, None) == ("dummy_env_key", "http://127.0.0.1:8888")
    assert nb.load_config(env, "http://127.0.0.1:9999") == (
        "dummy_env_key", "http://127.0.0.1:9999")


def test_config_default_proxy_and_missing_key(tmp_path, monkeypatch):
    env = tmp_path / "absent.env"
    with pytest.raises(nb.GenerationError, match="GEMINI_API_KEY is missing"):
        nb.load_config(env, None)
    monkeypatch.setenv("GEMINI_API_KEY", "dummy_key")
    assert nb.load_config(env, None) == ("dummy_key", nb.DEFAULT_PROXY)


def test_payload_and_reference_mime(tmp_path):
    reference = tmp_path / "misnamed.png"
    reference.write_bytes(image_bytes("RGB", "JPEG"))
    payload = nb.build_payload("Edit", [reference], transparent=True,
                               size="2K", aspect="16:9")
    parts = payload["contents"][0]["parts"]
    assert parts[0]["text"] == "Edit\n\n" + nb.TRANSPARENT_INSTRUCTION
    assert parts[1]["inlineData"]["mimeType"] == "image/jpeg"
    assert base64.b64decode(parts[1]["inlineData"]["data"]) == reference.read_bytes()
    assert payload["generationConfig"] == {
        "responseModalities": ["IMAGE"],
        "imageConfig": {"imageSize": "2K", "aspectRatio": "16:9"},
    }


def test_invalid_reference_and_oversize(tmp_path, monkeypatch):
    path = tmp_path / "bad.png"
    path.write_bytes(b"not an image")
    with pytest.raises(nb.GenerationError, match="Invalid input image"):
        nb.build_payload("Edit", [path], transparent=False, size="1K", aspect="1:1")
    monkeypatch.setattr(nb, "MAX_INLINE_BYTES", 5)
    with pytest.raises(nb.GenerationError, match="size limit"):
        nb.build_payload("Edit", [path], transparent=False, size="1K", aspect="1:1")


def test_cli_png_real_alpha_and_exact_single_request(tmp_path, monkeypatch):
    env = tmp_path / "gemini.env"
    env.write_text("GEMINI_API_KEY=dummy_key\n")
    out = tmp_path / "out.png"
    requests, configs = install_transport(
        monkeypatch, httpx.Response(200, json=response_image(image_bytes())))
    assert nb.main(["blue icon", "--env-file", str(env), "--transparent", "--size",
                    "2k", "--aspect", "4:3", "--output", str(out)]) == 0
    assert len(requests) == 1
    req = requests[0]
    assert req.method == "POST"
    assert str(req.url) == nb.API_URL
    assert req.headers["x-goog-api-key"] == "dummy_key"
    assert not req.url.query
    assert json.loads(req.content)["generationConfig"]["imageConfig"] == {
        "imageSize": "2K", "aspectRatio": "4:3"}
    assert configs == [{"proxy": nb.DEFAULT_PROXY, "trust_env": False,
                        "follow_redirects": False, "timeout": 120.0}]
    with Image.open(out) as image:
        assert image.format == "PNG"
        assert image.getchannel("A").getextrema() == (0, 255)


def test_svg_is_self_contained_and_preserves_alpha():
    data = nb.render_output(image_bytes(), transparent=True, svg=True)
    svg = ET.fromstring(data)
    assert svg.attrib["viewBox"] == "0 0 4 3"
    uri = svg[0].attrib["href"]
    assert uri.startswith("data:image/png;base64,")
    with Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))) as image:
        assert image.getchannel("A").getextrema() == (0, 255)


def test_transparent_refuses_opaque_without_output(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy_key")
    requests, _ = install_transport(
        monkeypatch, httpx.Response(200, json=response_image(image_bytes("RGB"))))
    out = tmp_path / "out.png"
    assert nb.main(["icon", "--transparent", "-o", str(out)]) == 1
    assert len(requests) == 1
    assert not out.exists()
    assert "genuine transparent" in capsys.readouterr().err


def test_normal_png_from_jpeg():
    png = nb.render_output(image_bytes("RGB", "JPEG"), transparent=False, svg=False)
    with Image.open(io.BytesIO(png)) as image:
        assert image.format == "PNG"
        assert image.size == (4, 3)


@pytest.mark.parametrize("status", [429, 403, 500])
def test_provider_error_redacts_key_no_retry_or_output(status, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy_private_key")
    requests, _ = install_transport(monkeypatch, httpx.Response(
        status, json={"error": {"message": "Free Tier limit: 0 dummy_private_key"}}))
    out = tmp_path / "out.png"
    assert nb.main(["icon", "-o", str(out)]) == 1
    assert len(requests) == 1
    error = capsys.readouterr().err
    assert f"HTTP {status}" in error
    assert "Free Tier limit: 0" in error
    assert "dummy_private_key" not in error
    assert not out.exists()


@pytest.mark.parametrize("body", [
    {"candidates": [{"content": {"parts": [{"text": "text only"}]}}]},
    {"candidates": [{"content": {"parts": [{"inlineData": {
        "mimeType": "image/png", "data": "invalid!"}}]}}]},
    {"candidates": None},
])
def test_invalid_response_fails(body, monkeypatch):
    requests, _ = install_transport(monkeypatch, httpx.Response(200, json=body))
    with pytest.raises(nb.GenerationError):
        nb.request_image({}, key="dummy_key", proxy=nb.DEFAULT_PROXY, timeout=1)
    assert len(requests) == 1


def test_existing_output_rejected_before_network(tmp_path, monkeypatch, capsys):
    out = tmp_path / "out.png"
    out.write_bytes(b"previous")
    requests, _ = install_transport(monkeypatch, httpx.Response(200))
    assert nb.main(["icon", "-o", str(out)]) == 1
    assert out.read_bytes() == b"previous"
    assert not requests
    assert "already exists" in capsys.readouterr().err


def test_empty_prompt_rejected():
    with pytest.raises(nb.GenerationError, match="empty"):
        nb.build_payload("  ", [], transparent=False, size="1K", aspect="1:1")


def test_transport_error_never_prints_proxy_credentials(monkeypatch):
    def broken_client(**kwargs):
        raise httpx.InvalidURL("invalid proxy dummy_proxy_password")

    monkeypatch.setattr(nb.httpx, "Client", broken_client)
    with pytest.raises(nb.GenerationError, match="InvalidURL") as err:
        nb.request_image({}, key="dummy_key", proxy="dummy_proxy_password", timeout=1)
    assert "dummy_proxy_password" not in str(err.value)
