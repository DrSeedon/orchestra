"""Hub Opus council policy and dashboard selection against the new catalog shape."""

import json
import re

import pytest

from app import pipeline
from tests import test_model_picker_v1205 as picker
from tests.test_model_picker_v1205 import browser  # noqa: F401


OPUS56 = "hub-claude-opus-5-6"
OPUS55_IDS = ("hub-claude-opus-5-5", "claude-opus-5-5[1m]", "shared/claude-opus-5-5[1m]")
SONNET56 = "hub-claude-sonnet-5-6"
DASHBOARD_MODELS = [
    {"id": OPUS56, "name": "Hub: Opus 5.6", "runtime": "hub", "provider": "hub",
     "orchestrator_effort": "max"},
    {"id": SONNET56, "name": "Hub: Sonnet 5.6", "runtime": "hub", "provider": "hub"},
]


@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator", "full-cycle"])
def test_spawning_prompts_deliver_the_direct_opus_and_legacy_fallback_policy(role):
    prompt = pipeline.build_system_prompt("default", role)
    routing = prompt.split("<model-routing>", 1)[1].split("</model-routing>", 1)[0]
    rows = dict(re.findall(r"^\| `([^`]+)` \| (.+) \|$", routing, re.MULTILINE))
    assert all(term in rows["hubopus"] for term in ("Opus 5.6", "Direct Relay", "`high`", "studio"))
    assert all(term in rows["hubopus55"] for term in ("Opus 5.5", "`high`", "fallback", "studio"))
    assert all(term in rows["hubsonnet"] for term in ("Sonnet 5.6", "Direct Relay", "`high`", "studio"))
    assert "3p-5h < 70%" in routing and "3p-weekly < 70%" in routing
    routing_text = " ".join(routing.split())
    for term in ("`deny_hub`", "nested workflows", "`xhigh`", "`max`", "five-worker", "second iteration"):
        assert term in routing_text


def test_council_skill_uses_the_canonical_opus_in_both_rosters():
    skill = pipeline.prompt_path("default", "skills/orchestra-workflow.md").read_text(encoding="utf-8")
    rosters = {
        name: json.loads(models)
        for name, models in re.findall(r"^- \*\*(Triplet|Quartet):\*\* `(\[.*\])`$", skill, re.MULTILINE)
    }
    assert rosters == {
        "Triplet": ["hubastra", "hubopus", "hubneon"],
        "Quartet": ["hubastra", "hubopus", "hubneon", "hubgrok"],
    }
    assert "studio-only" in skill and "direct owner orders" in skill
    assert len(skill.encode()) < 6144
    assert all(term in skill for term in ("Opus 5.6", "`high`", "Direct Relay", "`deny_hub`", "nested workflows"))


@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator", "worker", "full-cycle"])
def test_manifest_defaults_both_hub_opus_versions_and_hub_sonnet_to_high(role):
    effort = pipeline.get_role("default", role).effort
    for model in (OPUS56, OPUS55_IDS[0], SONNET56):
        assert pipeline.resolve_effort(effort, model, "hub") == "high"


@pytest.mark.browser
@pytest.mark.parametrize("current", OPUS55_IDS)
def test_picker_keeps_the_historical_current_id_and_selects_opus56(browser, monkeypatch, current):
    monkeypatch.setattr(picker, "CATALOG", DASHBOARD_MODELS)
    page = picker._open(browser, 1280, 720, current)
    try:
        heading = page.locator(".model-picker-current .model-picker-name")
        assert heading.text_content() == current
        assert heading.get_attribute("title") == current
        choices = page.locator("button.model-picker-row")
        assert choices.evaluate_all("items => items.map(item => item.title)") == [OPUS56, SONNET56]
        page.locator(f'button[title="{OPUS56}"]').click()
        assert page.evaluate("window.requests") == [
            {"url": "/api/sessions/w/change-model", "body": {"model": OPUS56, "scope": "synthetic"}},
        ]
    finally:
        page.close()


@pytest.mark.browser
def test_new_orchestrator_offers_the_56_effort_only_for_56(browser):
    page = picker._open_orchestrator_selector(browser)
    try:
        page.evaluate("""catalog => {
            $('#orch-model').insertAdjacentHTML('afterend',
                '<div id="orch-effort-row"><input id="orch-effort" type="checkbox"><span id="orch-effort-level"></span></div>');
            _renderModels({models: catalog, default_orchestrator_model: catalog[0].id});
        }""", DASHBOARD_MODELS)
        selector = page.locator("#orch-model")
        assert selector.locator("option").evaluate_all("items => items.map(item => item.value)") == [OPUS56, SONNET56]
        assert page.locator("#orch-effort").input_value() == "max"
        page.locator("#orch-effort").check()
        selector.select_option(SONNET56)
        assert page.locator("#orch-effort-row").is_hidden()
        selector.select_option(OPUS56)
        assert page.locator("#orch-effort").input_value() == "max"
        assert not page.locator("#orch-effort").is_checked()
    finally:
        page.close()
