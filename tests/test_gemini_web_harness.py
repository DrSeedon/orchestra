"""Gemini Web contracts. No real browser, credentials, provider or production DB."""

import asyncio
import json
from itertools import count
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import gemini_web_auth as auth
from app.harness import gemini_web as web
from app.harness import gemini_web_worker as worker
from app.models import get_model_spec, resolve_model, validate_harness_model_spec

TOOLS = [{"type": "function", "function": {
    "name": "read", "parameters": {"type": "object", "properties": {
        "path": {"type": "string"}}, "required": ["path"]},
}}]
AUTH = {"cookies": {"__Secure-1PSID": "fake-psid-for-unit-test",
                    "__Secure-1PSIDTS": "fake-psidts-for-unit-test"},
        "expected_email": "owner@example.com"}
POOL = {"accounts": [
    {"cookies": {name: f"fake-account-{index}-{name}" for name in auth.COOKIE_NAMES},
     "expected_email": f"owner{index}@example.com", "authuser_index": index}
    for index in range(3)
]}


@pytest.fixture(autouse=True)
def reset_session_counter(monkeypatch):
    monkeypatch.setattr(web.GeminiWebClient, "_session_counter", count())
    monkeypatch.setattr(web, "_ACCOUNT_STATS", {})


@pytest.fixture
def private_auth(tmp_path, monkeypatch):
    path = tmp_path / "gemini-web/auth.json"
    monkeypatch.setenv("GEMINI_WEB_AUTH_FILE", str(path))
    monkeypatch.setenv("GEMINI_WEB_PYTHON", sys.executable)
    auth.write_auth(AUTH)
    return path


@pytest.mark.parametrize("alias,raw", [
    ("gweb-argon", "gemini-argon"), ("gemini-web-argon", "gemini-argon"),
    ("gweb-pro", "gemini-pro"), ("gweb-flash", "gemini-flash"),
    ("gweb-flash-lite", "gemini-flash-lite"),
])
def test_models_and_aliases(private_auth, alias, raw):
    spec = get_model_spec(resolve_model(alias))
    assert spec.id == f"gemini-web/{raw}"
    assert (spec.runtime, spec.provider) == ("harness", "gemini-web")
    assert spec.name == "Gemini Web: " + auth.MODELS[raw]
    validate_harness_model_spec(spec)


def test_models_survive_proxy_refresh(monkeypatch):
    from app import models
    for name in ("MODELS", "CONTEXT_LIMITS", "TOKEN_PRICES", "BACKENDS",
                 "MODEL_PROVIDERS", "MODEL_SPECS", "ALIASES"):
        monkeypatch.setattr(models, name, dict(getattr(models, name)))
    models._clear_selectable_models()
    assert models.ALIASES["gweb-argon"] in models.MODEL_SPECS
    assert len([s for s in models.MODEL_SPECS.values() if s.provider == "gemini-web"]) == 4


def test_registry_accepts_unknown_web_context():
    from app.models import validate_model_registry
    validate_model_registry()


def test_auth_is_atomic_private_and_readiness_is_local(private_auth, monkeypatch):
    assert private_auth.stat().st_mode & 0o777 == 0o600
    assert private_auth.parent.stat().st_mode & 0o777 == 0o700
    assert auth.read_auth() == AUTH
    assert auth.gemini_web_readiness()["ready"]
    before = private_auth.read_bytes()
    with pytest.raises(ValueError):
        auth.write_auth({"cookies": {}})
    assert private_auth.read_bytes() == before
    assert list(private_auth.parent.iterdir()) == [private_auth]
    monkeypatch.setenv("GEMINI_WEB_PYTHON", "/missing-python")
    assert not auth.gemini_web_readiness()["ready"]


def test_three_account_pool_round_trip_and_single_compatibility(private_auth):
    assert auth.read_accounts() == [AUTH]
    auth.write_auth(POOL)
    assert auth.read_auth() == POOL
    assert auth.read_accounts(private_auth) == POOL["accounts"]
    assert private_auth.stat().st_mode & 0o777 == 0o600
    assert private_auth.parent.stat().st_mode & 0o777 == 0o700
    assert auth.gemini_web_readiness()["ready"]
    assert list(private_auth.parent.iterdir()) == [private_auth]


def test_disabled_accounts_are_excluded_from_active_pool(private_auth, monkeypatch):
    monkeypatch.setenv("GEMINI_WEB_DISABLED_EMAILS", "disabled-env@example.invalid")
    excluded = {**AUTH, "expected_email": "DISABLED-ENV@EXAMPLE.INVALID"}
    disabled = {**POOL["accounts"][0], "disabled": True}
    member_a = {**POOL["accounts"][1], "expected_email": "member-a@example.invalid", "disabled": False}
    member_b = {**POOL["accounts"][2], "expected_email": "member-b@example.invalid"}
    auth.write_auth({"accounts": [AUTH, excluded, disabled, member_a, member_b]})
    assert "disabled-env@example.invalid" in auth.disabled_account_emails()
    assert auth.read_accounts(private_auth) == [AUTH, member_a, member_b]
    assert auth.read_auth()["accounts"][2]["disabled"] is True


@pytest.mark.parametrize("disabled", [None, 0, 1, "true"])
def test_disabled_flag_requires_boolean(disabled):
    with pytest.raises(ValueError, match="disabled"):
        auth.validate_auth({**AUTH, "disabled": disabled})


@pytest.mark.parametrize("payload", [
    {"accounts": []}, {"accounts": {}}, {"accounts": [AUTH, {}]},
    {"accounts": [AUTH, {**AUTH, "expected_email": "OWNER@EXAMPLE.COM"}]},
    {"accounts": [AUTH, {"accounts": [AUTH]}]},
    {"accounts": [AUTH], **AUTH}, {"accounts": [None]},
])
def test_invalid_pool_does_not_replace_private_auth(private_auth, payload):
    before = private_auth.read_bytes()
    with pytest.raises(ValueError):
        auth.write_auth(payload)
    assert private_auth.read_bytes() == before


@pytest.mark.parametrize("index", [-1, "0", True, None])
def test_invalid_account_index_is_rejected(index):
    with pytest.raises(ValueError, match="index"):
        auth.validate_auth({**AUTH, "authuser_index": index})


@pytest.mark.parametrize("mode", [0o644, 0o666, 0o400])
def test_shared_auth_is_not_admitted(private_auth, mode):
    private_auth.chmod(mode)
    assert not auth.gemini_web_readiness()["ready"]
    with pytest.raises(ValueError, match="authorization"):
        validate_harness_model_spec(get_model_spec("gemini-web/gemini-argon"))


def test_symlink_and_missing_auth_are_not_admitted(private_auth):
    original = private_auth.with_name("original.json")
    private_auth.rename(original)
    private_auth.symlink_to(original)
    assert not auth.gemini_web_readiness()["ready"]
    private_auth.unlink()
    assert not auth.gemini_web_readiness()["ready"]


def test_auth_path_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_WEB_AUTH_FILE", raising=False)
    monkeypatch.delenv("ORCHESTRA_HOME", raising=False)
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(tmp_path / "db/orchestra.db"))
    assert auth.auth_path() == tmp_path / "db/gemini-web/auth.json"
    monkeypatch.setenv("ORCHESTRA_HOME", str(tmp_path / "state"))
    assert auth.auth_path() == tmp_path / "state/gemini-web/auth.json"


def test_history_protocol_preserves_system_calls_and_tool_result():
    messages = [{"role": "system", "content": "keep all files"},
                {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "c1", "function": {"name": "read", "arguments": '{"path":"a"}'}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "actual contents"}]
    prompt = web.format_prompt(messages, TOOLS)
    assert json.dumps(messages, ensure_ascii=False) in prompt
    assert json.dumps(TOOLS, ensure_ascii=False) in prompt
    assert prompt.endswith(
        "CONVERSATION:\n" + json.dumps(messages, ensure_ascii=False)
        + "\nAVAILABLE_TOOLS:\n" + json.dumps(TOOLS, ensure_ascii=False)
        + "\nRespond only as the next assistant turn.")


@pytest.mark.parametrize("prefix", worker.CANNED_REFUSAL_PREFIXES)
def test_prompt_omits_only_assistant_canned_refusals_without_mutation(prefix):
    refusal = " \n" + prefix + " Please try later.\n"
    messages = [{"role": "system", "content": refusal},
                {"role": "user", "content": refusal},
                {"role": "assistant", "content": refusal},
                {"role": "assistant", "content": "Useful previous answer"},
                {"role": "assistant", "content": None, "tool_calls": []},
                {"role": "tool", "content": refusal}]
    before = json.dumps(messages, ensure_ascii=False)
    prompt = web.format_prompt(messages, TOOLS)
    assert json.dumps(messages[:2] + messages[3:], ensure_ascii=False) in prompt
    assert json.dumps(messages, ensure_ascii=False) == before
    assert worker.is_canned_refusal(refusal)
    assert not worker.is_canned_refusal("Quoted response: " + prefix)


def test_prompt_with_only_refusals_has_empty_history():
    messages = [{"role": "assistant", "content": worker.CANNED_REFUSAL_PREFIXES[0]}]
    assert "CONVERSATION:\n[]\n" in web.format_prompt(messages, [])


@pytest.mark.parametrize("length", [12000, 12001, 37000])
@pytest.mark.parametrize("role", ["system", "user", "tool", "assistant"])
def test_prompt_compacts_large_content_without_mutation(length, role):
    content = "start " + "x" * (length - 10) + " end"
    messages = [{"role": role, "content": content, "name": "instructions"},
                {"role": "user", "content": "Short request"}]
    before = json.dumps(messages, ensure_ascii=False)
    expected = json.loads(before)
    if length > 12000:
        expected[0]["content"] = content[:8000] + "\n...[truncated]...\n" + content[-3000:]
    prompt = web.format_prompt(messages, TOOLS)
    assert json.dumps(expected, ensure_ascii=False) in prompt
    assert json.dumps(TOOLS, ensure_ascii=False) in prompt
    assert json.dumps(messages, ensure_ascii=False) == before


def test_prompt_keeps_only_latest_context_refresh_and_truncates_without_mutation():
    prefix = "[Orchestra platform note: refreshed context"
    latest = prefix + " latest]\n" + "я" * 37000 + "\nlatest end"
    messages = [{"role": "system", "content": prefix + " old system]"},
                {"role": "user", "content": prefix + " old user]"},
                {"role": "assistant", "content": None, "tool_calls": []},
                {"role": "tool", "content": prefix + " old tool]"},
                {"role": "user", "content": latest, "name": "refresh"},
                {"role": "user", "content": "Quoted: " + prefix},
                {"role": "user", "content": "Current request"}]
    before = json.dumps(messages, ensure_ascii=False)
    expected = [messages[2],
                {**messages[4], "content": latest[:8000] + "\n...[truncated]...\n" + latest[-3000:]},
                *messages[5:]]
    prompt = web.format_prompt(messages, TOOLS)
    assert json.dumps(expected, ensure_ascii=False) in prompt
    assert json.dumps(messages, ensure_ascii=False) == before


def test_text_and_usage_follow_loop_contract():
    events = web.parse_response("Привет", [])
    assert [(e.kind, e.text) for e in events] == [("text_delta", "Привет"), ("final", "")]
    assert events[-1].finish_reason == "stop"
    assert events[-1].usage["cost"] == 0
    assert events[-1].usage["token_counts_available"] is False


def test_multiple_tool_calls_and_prose():
    events = web.parse_response(
        'Read first.\n```tool_call\n{"name":"read","arguments":{"path":"a"}}\n```\n'
        '```tool_call\n{"name":"read","arguments":{"path":"b"}}\n```', TOOLS)
    assert [e.kind for e in events] == ["text_delta", "tool_call_done", "tool_call_done", "final"]
    assert [json.loads(e.arguments) for e in events[1:3]] == [{"path": "a"}, {"path": "b"}]
    assert events[1].tool_id != events[2].tool_id
    assert events[-1].finish_reason == "tool_calls"


@pytest.mark.parametrize("text", [
    "", "```tool_call\n{}", "```tool_call\nnot json\n```",
    '```tool_call\n{"name":"unknown","arguments":{}}\n```',
    '```tool_call\n{"name":"read","arguments":"wrong"}\n```',
    '```tool_call\n[]\n```',
])
def test_invalid_calls_fail_before_any_event(text):
    with pytest.raises(RuntimeError):
        web.parse_response(text, TOOLS)


def test_secrets_redacted_including_cache_filename():
    raw = 'error .cached_cookies_' + AUTH["cookies"]["__Secure-1PSID"] + '.json '
    raw += '__Secure-1PSIDTS="unseen-rotated-cookie"'
    clean = auth.redact_secrets(raw, AUTH["cookies"])
    assert all(value not in clean for value in AUTH["cookies"].values())
    assert "unseen-rotated-cookie" not in clean


@pytest.mark.parametrize("payload", [POOL, POOL["accounts"], AUTH, AUTH["cookies"]])
def test_redacts_all_pool_credentials(payload):
    accounts = POOL["accounts"] if payload in (POOL, POOL["accounts"]) else [AUTH]
    secrets = [value for account in accounts for value in account["cookies"].values()]
    clean = auth.redact_secrets(" ".join(secrets), payload)
    assert all(value not in clean for value in secrets)


def test_actual_audit_hook_prevents_cache_open(tmp_path):
    script = (
        "import sys; from app.harness.gemini_web_worker import prevent_cookie_files; "
        "sys.addaudithook(prevent_cookie_files); open(sys.argv[1], 'w')"
    )
    path = tmp_path / ".cached_cookies_dummy.json"
    result = subprocess.run([sys.executable, "-c", script, str(path)], capture_output=True)
    assert result.returncode != 0
    assert b"credential cache disabled" in result.stderr
    assert not path.exists()


@pytest.fixture
def vendor(monkeypatch):
    noop = lambda *args, **kwargs: None
    access = SimpleNamespace(_get_cookies_cache_path=lambda *_: "unsafe",
                             _get_cookie_cache_dir=lambda: Path("/tmp/gemini_webapi"),
                             _extract_payload=lambda response: ("token",),
                             AsyncSession=lambda **kw: kw, load_browser_cookies=noop)
    cache = SimpleNamespace(_get_cookies_cache_path=noop, save_cookies=noop, clear_cookies_cache=noop,
                            _get_cookie_cache_dir=lambda: Path("/tmp/gemini_webapi"))
    client_module = SimpleNamespace(save_cookies=noop, clear_cookies_cache=noop,
                                    _get_cookie_cache_dir=lambda: Path("/tmp/gemini_webapi"))
    for name, module in {"gemini_webapi.utils.get_access_token": access,
                         "gemini_webapi.utils.rotate_1psidts": cache,
                         "gemini_webapi.client": client_module,
                         "loguru": SimpleNamespace(logger=SimpleNamespace(remove=noop))}.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(sys, "addaudithook", noop)
    monkeypatch.setattr(worker, "version", lambda name: "2.1.1")
    return SimpleNamespace(access=access, cache=cache, client=client_module)


def test_cookie_patches_pin_account_and_reject_missing_or_wrong_principal(vendor):
    identity = {}
    worker.disable_cookie_files(identity, AUTH["expected_email"])
    assert vendor.access.AsyncSession(params={"x": 1}) == {
        "params": {"x": 1, "authuser": AUTH["expected_email"]}}
    assert vendor.access._get_cookies_cache_path({}) is None
    for module in (vendor.cache, vendor.access, vendor.client):
        assert module._get_cookie_cache_dir() == Path("/nonexistent")
    assert vendor.cache.save_cookies({}) is None
    assert vendor.client.save_cookies({}) is None
    assert vendor.access.load_browser_cookies() is None
    with pytest.raises(RuntimeError, match="cookies expired"):
        vendor.access._extract_payload(SimpleNamespace(text='{}'))
    with pytest.raises(RuntimeError, match="identity mismatch"):
        vendor.access._extract_payload(SimpleNamespace(text='{"oPEP7c":"someone@example.com"}'))
    vendor.access._extract_payload(SimpleNamespace(text='{"oPEP7c":"owner@example.com"}'))
    assert identity["owner_match"] is True


@pytest.mark.parametrize("path", ["/app", "/_/BardChatUi/data/batchexecute",
                                  "/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate"])
def test_account_url_pins_init_and_all_gemini_rpcs(path):
    url = "https://gemini.google.com" + path + "?x=1"
    assert worker.account_url(url, 2) == "https://gemini.google.com/u/2" + path + "?x=1"
    assert worker.account_url("https://gemini.google.com/u/0" + path, 2) == (
        "https://gemini.google.com/u/2" + path)
    assert worker.account_url(url, None) == url
    assert worker.account_url("https://accounts.google.com/RotateCookies", 2) == (
        "https://accounts.google.com/RotateCookies")


@pytest.mark.asyncio
async def test_numeric_account_session_routes_requests_and_checks_allowed_pool(vendor):
    request = AsyncMock()
    session = SimpleNamespace(request=request)
    vendor.access.AsyncSession = lambda **kw: (setattr(session, "params", kw["params"]) or session)
    identity = {}
    worker.disable_cookie_files(identity, AUTH["expected_email"], 2, ["other@example.com"])
    live = vendor.access.AsyncSession()
    await live.request("POST", "https://gemini.google.com/_/BardChatUi/data/batchexecute", data="x")
    request.assert_awaited_once_with(method="POST",
                                    url="https://gemini.google.com/u/2/_/BardChatUi/data/batchexecute",
                                    data="x")
    assert session.params == {"authuser": 2}
    vendor.access._extract_payload(SimpleNamespace(text='{"oPEP7c":"other@example.com"}'))
    assert identity == {"owner_match": True, "account_email": "other@example.com"}
    with pytest.raises(RuntimeError, match="identity mismatch"):
        vendor.access._extract_payload(SimpleNamespace(text='{"oPEP7c":"stranger@example.com"}'))


@pytest.mark.asyncio
@pytest.mark.parametrize("principal,model_available", [
    ("owner@example.com", True), ("someone@example.com", True), ("owner@example.com", False),
])
async def test_worker_identity_and_exact_model_gate(vendor, monkeypatch, principal, model_available):
    chosen = SimpleNamespace(model_name="gemini-argon", display_name="4 Argon", is_available=model_available)
    client = SimpleNamespace(close=AsyncMock(), account_status=SimpleNamespace(name="AVAILABLE"),
                             list_models=lambda: [chosen],
                             generate_content=AsyncMock(return_value=SimpleNamespace(text="OK")))

    async def initialize(**kwargs):
        assert kwargs["auto_refresh"] is True
        vendor.access._extract_payload(SimpleNamespace(text=json.dumps({"oPEP7c": principal})))

    client.init = initialize
    monkeypatch.setitem(sys.modules, "gemini_webapi", SimpleNamespace(GeminiClient=lambda *a: client))
    payload = {"auth": AUTH, "model": "gemini-argon", "prompt": "Reply OK"}
    if principal == AUTH["expected_email"] and model_available:
        result = await worker.generate(payload)
        assert result["selected_model"] == "gemini-argon"
        client.generate_content.assert_awaited_once_with("Reply OK", model=chosen, temporary=True)
    else:
        with pytest.raises(RuntimeError):
            await worker.generate(payload)
        client.generate_content.assert_not_awaited()
    client.close.assert_awaited_once()


@pytest.fixture
def generation_client(vendor, monkeypatch):
    models = [SimpleNamespace(model_name=name, display_name=display, is_available=True)
              for name, display in auth.MODELS.items()]

    async def initialize(**kwargs):
        vendor.access._extract_payload(SimpleNamespace(text=json.dumps({"oPEP7c": AUTH["expected_email"]})))

    client = SimpleNamespace(init=initialize, close=AsyncMock(),
                             account_status=SimpleNamespace(name="AVAILABLE"),
                             list_models=lambda: models,
                             generate_content=AsyncMock(return_value=SimpleNamespace(text="OK")))
    monkeypatch.setitem(sys.modules, "gemini_webapi", SimpleNamespace(GeminiClient=lambda *a: client))
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [None, "", " \n", *worker.CANNED_REFUSAL_PREFIXES])
async def test_worker_rejects_empty_and_canned_responses(generation_client, text):
    generation_client.generate_content.return_value = SimpleNamespace(text=text)
    with pytest.raises(RuntimeError) as error:
        await worker.generate({"auth": AUTH, "model": "gemini-pro", "prompt": "hi"})
    assert worker.safe_error(error.value)["error_code"] == "request_failed"
    generation_client.generate_content.assert_awaited_once()
    generation_client.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    SimpleNamespace(text="I'm having a hard time fulfilling your request. Please try again."),
    TimeoutError(),
])
async def test_flash_falls_back_to_lite_and_keeps_requested_model(generation_client, monkeypatch, failure):
    generation_client.generate_content.side_effect = [failure, SimpleNamespace(text="42")]
    wait_for = asyncio.wait_for
    timeouts = []

    async def observed_wait_for(awaitable, timeout):
        timeouts.append(timeout)
        return await wait_for(awaitable, timeout)

    monkeypatch.setattr(worker.asyncio, "wait_for", observed_wait_for)
    result = await worker.generate({"auth": AUTH, "model": "gemini-flash", "prompt": "17+25"})
    assert result["text"] == "42"
    assert result["selected_model"] == "gemini-flash"
    assert result["selected_display_name"] == auth.MODELS["gemini-flash-lite"]
    assert [call.kwargs["model"].model_name for call in generation_client.generate_content.await_args_list] == [
        "gemini-flash", "gemini-flash-lite"]
    assert all(call.args == ("17+25",) and call.kwargs["temporary"] is True
               for call in generation_client.generate_content.await_args_list)
    assert timeouts == [45, 25, 100]
    generation_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_flash_falls_back_in_order_and_stops_on_pro_success(generation_client):
    generation_client.generate_content.side_effect = [
        TimeoutError(), SimpleNamespace(text="Я просто языковая модель..."), SimpleNamespace(text="OK")]
    result = await worker.generate({"auth": AUTH, "model": "gemini-flash", "prompt": "hi"})
    assert result["selected_display_name"] == auth.MODELS["gemini-pro"]
    assert [call.kwargs["model"].model_name for call in generation_client.generate_content.await_args_list] == [
        "gemini-flash", "gemini-flash-lite", "gemini-pro"]


@pytest.mark.asyncio
async def test_successful_flash_does_not_try_fallbacks(generation_client):
    result = await worker.generate({"auth": AUTH, "model": "gemini-flash", "prompt": "hi"})
    assert result["selected_display_name"] == auth.MODELS["gemini-flash"]
    generation_client.generate_content.assert_awaited_once()


@pytest.mark.asyncio
async def test_flash_skips_unavailable_fallback(generation_client):
    for model in generation_client.list_models():
        if model.model_name == "gemini-flash-lite":
            model.is_available = False
    generation_client.generate_content.side_effect = [TimeoutError(), SimpleNamespace(text="OK")]
    result = await worker.generate({"auth": AUTH, "model": "gemini-flash", "prompt": "hi"})
    assert result["selected_display_name"] == auth.MODELS["gemini-pro"]


@pytest.mark.asyncio
async def test_flash_unavailable_does_not_fall_back(generation_client):
    for model in generation_client.list_models():
        if model.model_name == "gemini-flash":
            model.is_available = False
    with pytest.raises(RuntimeError, match="requested model unavailable"):
        await worker.generate({"auth": AUTH, "model": "gemini-flash", "prompt": "hi"})
    generation_client.generate_content.assert_not_awaited()


@pytest.mark.asyncio
async def test_flash_exhausted_fallbacks_reraise_last_error(generation_client):
    last_error = RuntimeError(worker.SAFE_ERROR_CODES["request_failed"])
    generation_client.generate_content.side_effect = [TimeoutError(), TimeoutError(), last_error]
    with pytest.raises(RuntimeError) as error:
        await worker.generate({"auth": AUTH, "model": "gemini-flash", "prompt": "hi"})
    assert error.value is last_error
    assert generation_client.generate_content.await_count == 3
    generation_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_flash_cancellation_does_not_fall_back(generation_client):
    generation_client.generate_content.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await worker.generate({"auth": AUTH, "model": "gemini-flash", "prompt": "hi"})
    generation_client.generate_content.assert_awaited_once()
    generation_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_vendor_post_stream_read_chat_times_out_immediately(vendor, monkeypatch):
    history_poll = AsyncMock(side_effect=AssertionError("history polling must be disabled"))
    recovered = []

    class Client:
        __slots__ = ()
        read_chat = history_poll
        close = AsyncMock()
        account_status = SimpleNamespace(name="AVAILABLE")

        async def init(self, **kwargs):
            vendor.access._extract_payload(SimpleNamespace(text=json.dumps({"oPEP7c": AUTH["expected_email"]})))

        def list_models(self):
            return [SimpleNamespace(model_name="gemini-pro", display_name="Pro", is_available=True)]

        async def _generate(self):
            yield SimpleNamespace(text="partial")
            yield SimpleNamespace(text="complete")
            # Mirror 2.1.1's post-stream recovery and its TimeoutError handler.
            try:
                await self.read_chat("cid")
            except TimeoutError:
                recovered.append(True)

        async def generate_content(self, *args, **kwargs):
            async for chunk in self._generate():
                output = chunk
            return output

    vendor.client.GeminiClient = Client
    client = Client()
    monkeypatch.setitem(sys.modules, "gemini_webapi", SimpleNamespace(GeminiClient=lambda *a: client))
    result = await asyncio.wait_for(worker.generate({"auth": AUTH, "model": "gemini-pro", "prompt": "hi"}), 1)
    assert result["text"] == "complete"
    assert recovered == [True]
    with pytest.raises(TimeoutError):
        await client.read_chat("cid")
    history_poll.assert_not_awaited()
    client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_stream_and_abort(private_auth, monkeypatch):
    client = web.GeminiWebClient("gemini-web/gemini-argon")
    request = AsyncMock(return_value={"text": "OK"})
    monkeypatch.setattr(client, "_request", request)
    assert [e.kind async for e in client.stream([{"role": "user", "content": "hi"}], [])] == ["text_delta", "final"]
    assert [e async for e in client.stream([], [], abort=lambda: True)] == []
    assert request.await_count == 1
    client.retarget("gemini-web/gemini-pro")
    assert client.model == "gemini-web/gemini-pro"


@pytest.mark.asyncio
async def test_new_sessions_round_robin_and_stay_sticky_after_retarget(private_auth, monkeypatch):
    auth.write_auth(POOL)
    clients = [web.GeminiWebClient("gemini-web/gemini-argon") for _ in range(6)]
    for index, client in enumerate(clients):
        request = AsyncMock(return_value={"text": "OK"})
        monkeypatch.setattr(client, "_request", request)
        for _ in range(3):
            assert [e.kind async for e in client.stream([], [])] == ["text_delta", "final"]
            client.retarget("gemini-web/gemini-pro")
        assert [call.args[1] for call in request.await_args_list] == [POOL["accounts"][index % 3]] * 3
    auth.write_auth(AUTH)
    assert [e.kind async for e in client.stream([], [])] == ["text_delta", "final"]
    assert request.await_args.args[1] == AUTH


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("rate limited"), OSError("transport"),
                                      RuntimeError("authorization failed")])
async def test_pool_failover_wraps_around(private_auth, monkeypatch, failure):
    auth.write_auth(POOL)
    client = web.GeminiWebClient("gemini-web/gemini-argon")
    client._next_account_idx = 2
    client._account_email = POOL["accounts"][2]["expected_email"]
    request = AsyncMock(side_effect=[failure, failure, {"text": "OK"}, {"text": "again"}])
    monkeypatch.setattr(client, "_request", request)
    events = [e async for e in client.stream([], [])]
    assert [e.kind for e in events] == ["text_delta", "final"]
    assert [call.args[1] for call in request.await_args_list] == [
        POOL["accounts"][i] for i in (2, 0, 1)]
    _ = [e async for e in client.stream([], [])]
    assert request.await_args.args[1] == POOL["accounts"][1]


@pytest.mark.asyncio
async def test_allowed_redirect_updates_sticky_identity(private_auth, monkeypatch):
    auth.write_auth(POOL)
    client = web.GeminiWebClient("gemini-web/gemini-argon")
    request = AsyncMock(return_value={"text": "OK", "account_email": POOL["accounts"][2]["expected_email"]})
    monkeypatch.setattr(client, "_request", request)
    _ = [e async for e in client.stream([], [])]
    _ = [e async for e in client.stream([], [])]
    assert request.await_args.args[1] == POOL["accounts"][2]
    assert request.await_args.kwargs["allowed_emails"] == [a["expected_email"] for a in POOL["accounts"]]


@pytest.mark.asyncio
async def test_pool_all_failures_are_bounded_and_private(private_auth, monkeypatch):
    auth.write_auth(POOL)
    client = web.GeminiWebClient("gemini-web/gemini-argon")
    raw = json.dumps(POOL)
    request = AsyncMock(side_effect=RuntimeError(raw))
    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(RuntimeError, match="all 3 accounts") as error:
        _ = [e async for e in client.stream([], [])]
    assert request.await_count == 3
    assert error.value.__suppress_context__
    assert raw not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, RuntimeError("failed"), asyncio.CancelledError()])
async def test_pool_abort_and_cancellation_never_fail_over(private_auth, monkeypatch, failure):
    auth.write_auth(POOL)
    client = web.GeminiWebClient("gemini-web/gemini-argon")
    aborted = False

    async def request(*args, **kwargs):
        nonlocal aborted
        aborted = True
        if failure is not None:
            raise failure
        return None

    mock = AsyncMock(side_effect=request)
    monkeypatch.setattr(client, "_request", mock)
    if isinstance(failure, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            _ = [e async for e in client.stream([], [], abort=lambda: aborted)]
    else:
        assert [e async for e in client.stream([], [], abort=lambda: aborted)] == []
    assert mock.await_count == 1


@pytest.mark.asyncio
async def test_stream_redacts_other_accounts_and_does_not_retry_invalid_tools(private_auth, monkeypatch):
    auth.write_auth(POOL)
    client = web.GeminiWebClient("gemini-web/gemini-argon")
    request = AsyncMock(return_value={"text": POOL["accounts"][2]["cookies"]["__Secure-1PSID"]})
    monkeypatch.setattr(client, "_request", request)
    events = [e async for e in client.stream([], [])]
    assert events[0].text == "[REDACTED]"
    request.return_value = {"text": "```tool_call\n{}\n```"}
    with pytest.raises(RuntimeError, match="invalid or unavailable"):
        _ = [e async for e in client.stream([], TOOLS)]
    assert request.await_count == 2


@pytest.mark.asyncio
async def test_helper_credentials_only_on_stdin_and_output_redacted(private_auth, monkeypatch):
    real_create = asyncio.create_subprocess_exec
    observed = []

    async def create(*args, **kwargs):
        assert all(value not in str(args) for value in AUTH["cookies"].values())
        observed.append(args)
        script = (
            "import sys,json; p=json.load(sys.stdin); "
            "print(json.dumps(dict(text=p['auth']['cookies']['__Secure-1PSID'], "
            "selected_model=p['model'], owner_match=True)))"
        )
        return await real_create(sys.executable, "-c", script, **kwargs)

    monkeypatch.setattr(web.asyncio, "create_subprocess_exec", create)
    client = web.GeminiWebClient("gemini-web/gemini-argon")
    result = await client._request("hello", AUTH)
    assert result["text"] == "[REDACTED]"
    assert len(observed) == 1
    assert not client._processes


@pytest.mark.asyncio
async def test_cancel_reaps_helper(private_auth, monkeypatch):
    real_create = asyncio.create_subprocess_exec
    created = asyncio.Event()
    processes = []

    async def create(*args, **kwargs):
        process = await real_create(sys.executable, "-c", "import time; time.sleep(30)", **kwargs)
        processes.append(process)
        created.set()
        return process

    monkeypatch.setattr(web.asyncio, "create_subprocess_exec", create)
    client = web.GeminiWebClient("gemini-web/gemini-argon")
    request = asyncio.create_task(client._request("hello", AUTH))
    await created.wait()
    await asyncio.sleep(0)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert processes[0].returncode is not None
    assert not client._processes


@pytest.mark.asyncio
async def test_backend_uses_gemini_without_openrouter_key(private_auth, monkeypatch, tmp_path):
    from app.backend_harness import HarnessBackend
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_KEY", raising=False)
    backend = HarnessBackend(cwd=str(tmp_path), model="gemini-web/gemini-argon")
    await backend.connect()
    try:
        assert isinstance(backend._llm, web.GeminiWebClient)
        assert backend.provider_account == auth.account_label(AUTH, short=True)
        assert backend._max_context() > 0
        backend.retarget_model("gemini-web/gemini-pro")
        assert backend._llm.model == "gemini-web/gemini-pro"
        with pytest.raises(RuntimeError, match="across Gemini Web"):
            backend.retarget_model("GigaChat-2")
    finally:
        await backend.disconnect()


@pytest.mark.asyncio
async def test_api_models_hides_unready_web_routes(private_auth, monkeypatch):
    from fastapi import Response
    from app.routes import system
    monkeypatch.setattr(system, "MODELS", {
        f"gemini-web/{raw}": "Gemini Web: " + display
        for raw, display in auth.MODELS.items()
    })
    monkeypatch.setattr(system, "get_model_flags", lambda mid: {"dashboard": True})
    result = await system.list_models(Response())
    assert len(result["models"]) == 4
    assert all(m["runtime"] == "harness" and m["provider"] == "gemini-web"
               for m in result["models"])
    catalog = await system.get_models_catalog()
    entries = [m for m in catalog["catalog"] if m["provider"] == "gemini-web"]
    assert len(entries) == 4
    assert all(m["harness_eligible"] and m["available"] for m in entries)
    private_auth.unlink()
    result = await system.list_models(Response())
    assert result["models"] == []
    catalog = await system.get_models_catalog()
    assert not any(m["harness_eligible"] or m["available"] for m in catalog["catalog"]
                   if m["provider"] == "gemini-web")


@pytest.mark.asyncio
async def test_helper_vendor_error_does_not_escape(private_auth, monkeypatch, caplog):
    real_create = asyncio.create_subprocess_exec

    async def create(*args, **kwargs):
        script = (
            "import sys,json; p=json.load(sys.stdin); "
            "print(p['auth']['cookies'],file=sys.stderr); print(p['auth']['cookies']); sys.exit(1)"
        )
        return await real_create(sys.executable, "-c", script, **kwargs)

    monkeypatch.setattr(web.asyncio, "create_subprocess_exec", create)
    client = web.GeminiWebClient("gemini-web/gemini-argon")
    with pytest.raises(RuntimeError) as error:
        await client._request("hello", AUTH)
    assert all(v not in str(error.value) + caplog.text for v in AUTH["cookies"].values())
    assert not client._processes


@pytest.mark.asyncio
async def test_helper_safe_diagnostics_preserve_cause(private_auth, monkeypatch, caplog):
    real_create = asyncio.create_subprocess_exec

    async def create(*args, **kwargs):
        script = (
            "import sys,json; p=json.load(sys.stdin); "
            "print(json.dumps(dict(error_type='AuthError', error_code='identity_mismatch', "
            "error=p['auth']['cookies']['__Secure-1PSID']))); sys.exit(1)"
        )
        return await real_create(sys.executable, "-c", script, **kwargs)

    monkeypatch.setattr(web.asyncio, "create_subprocess_exec", create)
    client = web.GeminiWebClient("gemini-web/gemini-argon")
    with pytest.raises(RuntimeError, match="AuthError: identity_mismatch"):
        await client._request("hello", AUTH)
    assert "AuthError: identity_mismatch" in caplog.text
    assert all(value not in caplog.text for value in AUTH["cookies"].values())


def test_worker_safe_errors_never_include_vendor_messages():
    secret = AUTH["cookies"]["__Secure-1PSID"]
    assert secret not in json.dumps(worker.safe_error(RuntimeError(secret)))
    assert worker.safe_error(RuntimeError("Gemini Web account identity mismatch"))["error_code"] == "identity_mismatch"


@pytest.mark.parametrize("name", ["ModelInvalidError", "UsageLimitExceededError", "GeminiError"])
def test_worker_preserves_real_vendor_exception_names(name):
    error = type(name, (Exception,), {})(json.dumps(POOL))
    result = worker.safe_error(error)
    assert result["error_type"] == name
    assert result["error_code"] == "request_failed"
    assert "cookies" not in json.dumps(result)


@pytest.mark.asyncio
async def test_worker_refuses_unpinned_library(monkeypatch):
    monkeypatch.setattr(worker, "version", lambda name: "9.9.9")
    with pytest.raises(RuntimeError, match="2.1.1"):
        await worker.generate({})


def test_full_google_cookie_jar_and_missing_ts(private_auth):
    full = {**AUTH, 'cookies': {'__Secure-1PSID': 'login', 'SID': 'sid', 'SAPISID': 'sapisid'}}
    auth.write_auth(full)
    assert auth.read_auth() == full
    assert auth.redact_secrets('sid sapisid', full) == '[REDACTED] [REDACTED]'
    assert worker.safe_error(RuntimeError('Gemini Web session cookies expired'))['error_code'] == 'cookies_expired'
    with pytest.raises(ValueError):
        auth.write_auth({**full, 'cookies': {**full['cookies'], 'unrelated': 'no'}})


def test_cookie_rotation_cas_updates_shared_slots_only(private_auth):
    shared = {'accounts': [AUTH, {**AUTH, 'expected_email': 'other@example.com'}, POOL['accounts'][0]]}
    auth.write_auth(shared)
    assert auth.persist_cookies(AUTH, {'__Secure-1PSIDTS': 'rotated'})
    accounts = auth.read_accounts()
    assert [a['cookies']['__Secure-1PSIDTS'] for a in accounts[:2]] == ['rotated'] * 2
    assert accounts[2] == POOL['accounts'][0]
    assert not auth.persist_cookies(AUTH, {'__Secure-1PSIDTS': 'stale-writer'})
    assert private_auth.stat().st_mode & 0o777 == 0o600
    assert list(private_auth.parent.iterdir()) == [private_auth]


def test_cookie_rotation_updates_drifted_shared_slot_after_cas(private_auth):
    drifted = {**AUTH, "expected_email": "other@example.com",
               "cookies": {**AUTH["cookies"], "__Secure-1PSIDTS": "drifted-ts", "SIDCC": "drifted-sidcc"}}
    auth.write_auth({"accounts": [AUTH, drifted, POOL["accounts"][0]]})
    updated = {"__Secure-1PSIDTS": "fresh-ts", "SIDCC": "fresh-sidcc"}
    assert auth.persist_cookies(AUTH, updated)
    accounts = auth.read_accounts()
    assert [account["cookies"] for account in accounts[:2]] == [{**AUTH["cookies"], **updated}] * 2
    assert accounts[2] == POOL["accounts"][0]
    before = private_auth.read_bytes()
    assert not auth.persist_cookies(AUTH, {"__Secure-1PSIDTS": "stale"})
    assert private_auth.read_bytes() == before


def test_cookie_rotation_noop_does_not_write(private_auth, monkeypatch):
    write = AsyncMock()
    monkeypatch.setattr(auth, "atomic_private_write", write)
    assert not auth.persist_cookies(AUTH, AUTH["cookies"])
    write.assert_not_called()


@pytest.mark.asyncio
async def test_expired_cookies_refresh_once_and_keep_sticky_account(private_auth, monkeypatch):
    client = web.GeminiWebClient('gemini-web/gemini-flash')
    mock = AsyncMock(side_effect=[RuntimeError('Gemini Web helper failed (RuntimeError: cookies_expired)'), {'text': '42'}])
    monkeypatch.setattr(client, '_request', mock)
    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr(web, 'refresh_opera_cookies', refresh)
    assert [e.text async for e in client.stream([], []) if e.kind == 'text_delta'] == ['42']
    assert refresh.await_count == 1 and mock.await_count == 2


@pytest.mark.asyncio
async def test_pool_status_contains_no_credentials_and_masks_identity(private_auth, monkeypatch):
    auth.write_auth(POOL)
    monkeypatch.setattr(web, '_ACCOUNT_STATS', {})
    client = web.GeminiWebClient('gemini-web/gemini-flash')
    monkeypatch.setattr(client, '_request', AsyncMock(return_value={'text': '42'}))
    _ = [e async for e in client.stream([], [])]
    session = SimpleNamespace(name='test-chat', _backend=SimpleNamespace(provider_account=client.provider_account))
    pool = web.pool_usage([session])
    assert pool['total'] == pool['usable'] == 3
    assert pool['accounts'][0]['requests_ok'] == 1
    assert pool['accounts'][0]['sessions'] == ['test-chat']
    encoded = json.dumps(pool)
    for a in POOL['accounts']:
        assert a['expected_email'] not in encoded
        assert not any(v in encoded for v in a['cookies'].values())


@pytest.mark.asyncio
async def test_worker_returns_rotated_cookie_without_cache(vendor, monkeypatch):
    class Jar:
        def __init__(self): self.values = {}
        def set(self, name, value, domain, secure): self.values[name] = value
        @property
        def jar(self):
            return [SimpleNamespace(name=k, value=v, domain='.google.com') for k, v in self.values.items()]
    jar = Jar()
    chosen = SimpleNamespace(model_name='gemini-flash', display_name='Flash', is_available=True)
    async def initialize(**kwargs):
        vendor.access._extract_payload(SimpleNamespace(text=json.dumps({'oPEP7c': AUTH['expected_email']})))
        jar.set('__Secure-1PSIDTS', 'new-ts', domain='.google.com', secure=True)
    client = SimpleNamespace(cookies=jar, init=initialize, close=AsyncMock(),
                             account_status=SimpleNamespace(name='AVAILABLE'),
                             list_models=lambda: [chosen], generate_content=AsyncMock(return_value=SimpleNamespace(text='42')))
    monkeypatch.setitem(sys.modules, 'gemini_webapi', SimpleNamespace(GeminiClient=lambda *a: client))
    result = await worker.generate({'auth': AUTH, 'model': 'gemini-flash', 'prompt': '17+25'})
    assert result['updated_cookies'] == {'__Secure-1PSIDTS': 'new-ts'}
    assert result['text'] == '42'


@pytest.mark.asyncio
async def test_helper_rotated_cookie_saved_before_redaction(private_auth, monkeypatch):
    real_create = asyncio.create_subprocess_exec
    async def create(*args, **kwargs):
        script = "import json,sys;p=json.load(sys.stdin);print(json.dumps(dict(text='rotated-ts',selected_model=p['model'],owner_match=True,updated_cookies={'__Secure-1PSIDTS':'rotated-ts'})))"
        return await real_create(sys.executable, '-c', script, **kwargs)
    monkeypatch.setattr(web.asyncio, 'create_subprocess_exec', create)
    result = await web.GeminiWebClient('gemini-web/gemini-flash')._request('hi', AUTH)
    assert result['text'] == '[REDACTED]'
    assert 'updated_cookies' not in result
    assert auth.read_auth()['cookies']['__Secure-1PSIDTS'] == 'rotated-ts'


@pytest.mark.asyncio
async def test_failed_shared_jar_refresh_is_bounded(private_auth, monkeypatch):
    auth.write_auth({'accounts': [AUTH, {**AUTH, 'expected_email': 'other@example.com'}]})
    client = web.GeminiWebClient('gemini-web/gemini-flash')
    monkeypatch.setattr(client, '_request', AsyncMock(side_effect=RuntimeError('cookies_expired')))
    refresh = AsyncMock(return_value=False)
    monkeypatch.setattr(web, 'refresh_opera_cookies', refresh)
    with pytest.raises(RuntimeError, match='all 2 accounts'):
        _ = [e async for e in client.stream([], [])]
    assert refresh.await_count == 1


@pytest.mark.asyncio
async def test_generation_failure_preserves_rotated_credentials(vendor, monkeypatch):
    class Jar:
        def __init__(self): self.values = {}
        def set(self, name, value, **kw): self.values[name] = value
        @property
        def jar(self):
            return [SimpleNamespace(name=k, value=v, domain='.google.com') for k, v in self.values.items()]
    jar = Jar()
    chosen = SimpleNamespace(model_name='gemini-flash', display_name='Flash', is_available=True)
    async def initialize(**kwargs):
        vendor.access._extract_payload(SimpleNamespace(text='{"oPEP7c":"owner@example.com"}'))
        jar.set('__Secure-1PSIDTS', 'new-on-error')
    client = SimpleNamespace(cookies=jar, init=initialize, close=AsyncMock(),
                             account_status=SimpleNamespace(name='AVAILABLE'), list_models=lambda:[chosen],
                             generate_content=AsyncMock(return_value=SimpleNamespace(text='Sorry, something went wrong. Please try your request again.')))
    monkeypatch.setitem(sys.modules, 'gemini_webapi', SimpleNamespace(GeminiClient=lambda *a:client))
    state = {}
    with pytest.raises(RuntimeError, match='request failed'):
        await worker.generate({'auth':AUTH,'model':'gemini-flash','prompt':'hi'},state)
    assert state['updated_cookies'] == {'__Secure-1PSIDTS':'new-on-error'}
    assert state['owner_match'] is True


@pytest.mark.asyncio
async def test_error_envelope_rotated_cookie_persisted(private_auth, monkeypatch):
    real_create = asyncio.create_subprocess_exec
    async def create(*args, **kwargs):
        script = "import json,sys;p=json.load(sys.stdin);print(json.dumps(dict(error_type='RuntimeError',error_code='request_failed',owner_match=True,account_email=p['auth']['expected_email'],updated_cookies={'__Secure-1PSIDTS':'error-ts'})));sys.exit(1)"
        return await real_create(sys.executable,'-c',script,**kwargs)
    monkeypatch.setattr(web.asyncio,'create_subprocess_exec',create)
    with pytest.raises(RuntimeError,match='request_failed'):
        await web.GeminiWebClient('gemini-web/gemini-flash')._request('hi',AUTH)
    assert auth.read_auth()['cookies']['__Secure-1PSIDTS'] == 'error-ts'


@pytest.mark.asyncio
async def test_opera_refresh_is_opt_in_and_rejects_unrelated_login(private_auth, monkeypatch):
    create=AsyncMock()
    monkeypatch.delenv('GEMINI_WEB_COOKIE_SOURCE',raising=False)
    monkeypatch.setattr(web.asyncio,'create_subprocess_exec',create)
    assert not await web.refresh_opera_cookies(AUTH)
    create.assert_not_awaited()
    monkeypatch.setenv('GEMINI_WEB_COOKIE_SOURCE','opera-laptop')
    child=SimpleNamespace(returncode=0,communicate=AsyncMock(return_value=(json.dumps(POOL['accounts'][0]['cookies']).encode(),b'')),wait=AsyncMock())
    create.return_value=child
    assert not await web.refresh_opera_cookies(AUTH)
    assert auth.read_auth() == AUTH
    child.wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_usage_endpoint_exposes_only_safe_pool_metadata(private_auth, monkeypatch):
    from app.routes import system
    monkeypatch.setattr(system, 'is_owner_mode', lambda: True)
    monkeypatch.setattr(system, '_get_usage_data', AsyncMock(return_value={'disabled_providers':['claude']}))
    response = await system.get_usage()
    assert response['gemini_web']['total'] == 1
    assert response['gemini_web']['accounts'][0]['status'] == 'ready'
    assert AUTH['expected_email'] not in json.dumps(response)
    assert not any(c in json.dumps(response) for c in AUTH['cookies'].values())


def test_large_mcp_tool_catalog_is_compacted_in_format_prompt():
    many_tools = [
        {"type": "function", "function": {
            "name": f"tool_{i}",
            "description": f"Sentence one for tool {i}. " + ("Extra verbose docs. " * 40),
            "parameters": {"type": "object", "properties": {
                "path": {"title": "Path", "type": "string", "description": "Long field docs"},
                "mode": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            }, "required": ["path"]},
        }}
        for i in range(12)
    ]
    messages = [{"role": "system", "content": "S" * 10000}, {"role": "user", "content": "hi"}]
    prompt = web.format_prompt(messages, many_tools)
    assert len(prompt) < 10000
    assert '"name": "tool_0"' in prompt
    assert '"path": "string"' in prompt
    assert '"mode?": "string"' in prompt
