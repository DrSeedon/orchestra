"""Exercise the dashboard's Sonnet cutover with the production catalog and renderer."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db, models
from app.routes import system
from tests import test_model_picker_v1205 as picker
from tests.test_model_picker_v1205 import browser  # noqa: F401


LOCAL55 = "claude-sonnet-5-5[1m]"
LOCAL56 = "claude-sonnet-5-6[1m]"
HUB55 = "hub-claude-sonnet-5-5"
HUB56 = "hub-claude-sonnet-5-6"


@pytest.fixture
def dashboard_catalog(monkeypatch):
    db.init_db()
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    app = FastAPI()
    app.include_router(system.router)
    with TestClient(app) as client:
        response = client.get("/api/models")
    assert response.status_code == 200, response.text
    return response.json()


def test_sonnet_catalog_offers_56_and_preserves_55_lookup(dashboard_catalog):
    choices = {entry["id"]: entry for entry in dashboard_catalog["models"]}
    assert models.resolve_model("sonnet") == LOCAL56
    assert models.resolve_model("hubsonnet") == HUB56
    assert choices[LOCAL56]["runtime"] == "claude"
    assert choices[HUB56]["runtime"] == "hub"
    assert "orchestrator_effort" not in choices[HUB56]
    for model in (LOCAL55, HUB55):
        assert model not in choices
        assert models.get_model_spec(model).id == model


@pytest.mark.browser
@pytest.mark.parametrize("current,target", [(LOCAL55, LOCAL56), (HUB55, HUB56)])
def test_existing_sonnet_picker_keeps_saved_id_and_selects_56(browser, monkeypatch, dashboard_catalog, current, target):
    monkeypatch.setattr(picker, "CATALOG", dashboard_catalog["models"])
    page = picker._open(browser, 1280, 720, current)
    try:
        heading = page.locator(".model-picker-current .model-picker-name")
        assert heading.text_content() == current
        assert heading.get_attribute("title") == current
        for old_model in (LOCAL55, HUB55):
            assert page.locator(f'button[title="{old_model}"]').count() == 0
        page.locator(f'button[title="{target}"]').click()
        assert page.evaluate("window.requests") == [
            {"url": "/api/sessions/w/change-model", "body": {"model": target, "scope": "synthetic"}},
        ]
    finally:
        page.close()


@pytest.mark.browser
def test_orchestrator_selector_offers_sonnet_56(browser, dashboard_catalog):
    page = picker._open_orchestrator_selector(browser)
    try:
        page.evaluate("catalog => _renderModels(catalog)", dashboard_catalog)
        selector = page.locator("#orch-model")
        options = selector.locator("option").evaluate_all("items => items.map(item => item.value)")
        assert {LOCAL56, HUB56} <= set(options)
        assert {LOCAL55, HUB55}.isdisjoint(options)
        selector.select_option(HUB56)
        assert selector.input_value() == HUB56
    finally:
        page.close()
