"""Stable prompt prefix, worker tool profile and the 09.11.2026 model stack."""

import json
import os

import pytest

from app import models
from app.manager import ROLE_SYSTEM_PROMPT, _identity_last
from app.pipeline import get_role, resolve_effort
from app.prompting import safe_format_prompt
from app.tool_scoping import _ORCHESTRATOR_ONLY_TOOLS, role_tool_names


def _worker_prompt(name: str, branch: str) -> str:
    return safe_format_prompt(
        ROLE_SYSTEM_PROMPT("default", "worker"),
        worker_name=name, orchestrator_name="orch", scope="/s", branch=branch,
    )


def test_identity_is_the_last_layer_of_a_worker_prompt():
    for role in ("worker", "full-cycle"):
        prompt = ROLE_SYSTEM_PROMPT("default", role)
        assert prompt.startswith("<platform>")
        assert prompt.count("<identity>") == 1
        assert prompt.rstrip().endswith("</identity>")


def test_two_workers_share_everything_before_their_identity():
    first = _worker_prompt("alpha", "task-1/alpha")
    second = _worker_prompt("beta", "task-2/beta")
    shared = os.path.commonprefix([first, second])

    assert shared.endswith("<identity>\n- Worker name: ")
    assert len(shared) > 0.9 * len(first)


def test_identity_move_keeps_every_other_section_once():
    raw = "<role>\nR\n</role>\n\n<identity>\n- Worker name: x\n</identity>\n\n<boundaries>\nB\n</boundaries>"
    moved = _identity_last(raw)

    assert moved == "<role>\nR\n</role>\n\n<boundaries>\nB\n</boundaries>\n\n<identity>\n- Worker name: x\n</identity>"
    assert _identity_last("<role>\nno identity\n</role>") == "<role>\nno identity\n</role>"


def test_orchestrator_prompt_is_unchanged_by_the_identity_move():
    prompt = ROLE_SYSTEM_PROMPT("default", "orchestrator")
    assert "<identity>" not in prompt and prompt.startswith("<platform>")


def test_ordinary_worker_profile_hides_orchestrator_tools_but_full_cycle_keeps_them():
    names = set(_ORCHESTRATOR_ONLY_TOOLS) | {"read", "task_get", "send_message", "update_progress"}

    assert role_tool_names(names, "worker") == {"read", "task_get", "send_message", "update_progress"}
    # full-cycle has can_spawn in the manifest: it delegates, so it keeps the management tools.
    assert role_tool_names(names, "full-cycle") == names
    assert role_tool_names(names, "orchestrator") == names


def test_owner_stack_efforts_resolve_in_every_spawning_and_working_role():
    for role in ("orchestrator", "sub-orchestrator", "worker", "full-cycle"):
        policy = get_role("default", role).effort
        assert resolve_effort(policy, "hubopus", "hub") == "high", role
        assert resolve_effort(policy, "hubopus55", "hub") == "high", role
        assert resolve_effort(policy, "claude-opus-5-5[1m]", "claude") == "xhigh", role
        assert resolve_effort(policy, "claude-opus-5-6[1m]", "claude") == "xhigh", role
        assert resolve_effort(policy, "hub-claude-sonnet-5-5", "hub") == "high", role
        assert resolve_effort(policy, "claude-sonnet-5-5[1m]", "claude") == "high", role
        assert policy["hub-claude-sonnet-5-6"] == "high", role
        assert policy["claude-sonnet-5-6[1m]"] == "high", role
        assert resolve_effort(policy, "hub-gemini-4-neon", "hub") == "high", role
    assert resolve_effort(get_role("default", "specialist").effort, "hub-gemini-4-neon", "hub") == "high"


def test_context_windows_follow_the_owner_decision():
    assert models.get_model_spec("free/auto:free").context_length == 131072
    for raw in ("gemini-4-argon-high", "gemini-4-argon-medium", "gemini-4-argon-low",
                "claude-opus-4-6-thinking"):
        assert models.get_model_spec(f"antigravity/{raw}").context_length == 1_000_000
    assert models.get_model_spec("antigravity/gemini-3.6-flash-low").context_length == 128_000


def test_hub_opus_is_admitted_and_haiku_stays_closed(tmp_path, monkeypatch):
    studio = str(tmp_path / "sample-studio")
    other = str(tmp_path / "other")
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "sample-studio")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")

    assert models.resolve_model("hubopus") == "hub-claude-opus-5-6"
    assert models.resolve_model("hubopus55") == "hub-claude-opus-5-5"
    models.ensure_hub_worker_allowed("hubopus", scope=studio)
    models.ensure_hub_worker_allowed("hubopus55", scope=studio)
    models.ensure_hub_worker_allowed("hubopus", scope=other)
    models.ensure_hub_worker_allowed("hubopus55", scope=other)
    models.ensure_hub_worker_allowed("hubsonnet", scope=studio)
    with pytest.raises(ValueError, match="designated studio"):
        models.ensure_hub_worker_allowed("hubsonnet", scope=other)
    with pytest.raises(ValueError, match=models.HUB_SOL_ONLY_RULE) as denied:
        models.ensure_hub_worker_allowed("hub-claude-haiku-5-5", scope=studio)
    assert "hubopus" in str(denied.value)

    accounts = tmp_path / "accounts.json"
    accounts.write_text(json.dumps({"accounts": {}, "scope_policies": {other: {"deny_hub": True}}}))
    with monkeypatch.context() as denied_scope:
        denied_scope.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(accounts))
        for model in ("hubopus", "hubopus55"):
            with pytest.raises(ValueError, match="scope_pinned"):
                models.ensure_hub_worker_allowed(model, scope=other)

    monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS")
    with pytest.raises(ValueError, match="direct Claude relay"):
        models.ensure_hub_worker_allowed("hubopus", scope=other)
