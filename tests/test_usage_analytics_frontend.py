from pathlib import Path
import re

import pytest
from playwright.sync_api import Browser, Page, expect, sync_playwright


ROOT = Path(__file__).parent.parent
ANALYTICS_JS = ROOT / "app/static/js/analytics.js"
APP_JS = ROOT / "app/static/js/app.js"
CHAT_JS = ROOT / "app/static/js/chat.js"
USAGE_JS = ROOT / "app/static/js/usage.js"
UTILS_JS = ROOT / "app/static/js/utils.js"
TEMPLATE = ROOT / "app/templates/dashboard.html"


def test_frontend_provider_metadata_is_exhaustive():
    from app.models import PROVIDER_METADATA

    source = UTILS_JS.read_text()
    colors_block = UTILS_JS.with_name("theme.js").read_text().split("const _PROVIDER_COLORS = {", 1)[1].split("};", 1)[0]
    color_ids = {
        quoted or bare
        for quoted, bare in re.findall(
            r"(?:'([^']+)'|([a-z][a-z0-9_-]*))\s*:",
            colors_block,
        )
    }
    block = source.split("const _PROVIDER_META = {", 1)[1].split(
        "\n};\nconst _PROVIDER_CAPACITY_KEY",
        1,
    )[0]
    frontend_ids = set(re.findall(r"^    ([a-z][a-z0-9_]*): \{$", block, re.MULTILINE))

    assert frontend_ids == set(PROVIDER_METADATA)
    assert "unknown" in frontend_ids
    assert "opencode" in frontend_ids and "opencode" in color_ids
    model_providers = {
        provider
        for metadata in PROVIDER_METADATA.values()
        for provider in metadata.model_providers
    }
    assert model_providers <= color_ids
    # Каждый var(--provider-*) из theme.js обязан иметь токен, иначе цвет молча пропадёт.
    tokens = (ROOT / "app/static/css/design-system.css").read_text()
    assert {pid for pid in color_ids if f"--provider-{pid}:" not in tokens} == set()


def test_frontend_knows_the_hub_provider():
    """Hub workers' usage rows need a title, a provider id and a colour token to render."""
    block = UTILS_JS.read_text().split("const _PROVIDER_META = {", 1)[1].split(
        "\n};\nconst _PROVIDER_CAPACITY_KEY", 1)[0]
    hub = block.split("    hub: {", 1)[1].split("\n    },", 1)[0]
    assert "provider: 'hub'" in hub and "title: 'Relay Hub'" in hub
    assert "hub: 'var(--provider-hub)'" in UTILS_JS.with_name("theme.js").read_text()
    assert "--provider-hub:" in (ROOT / "app/static/css/design-system.css").read_text()


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        instance = playwright.chromium.launch(headless=True)
        yield instance
        instance.close()


def _payload():
    return {
        "generated_at": "2026-07-25T07:52:00+00:00",
        "period": {
            "days": 7,
            "complete": True,
            "observed_from": "2026-07-18T00:00:00+00:00",
            "observed_to": "2026-07-25T07:52:00+00:00",
        },
        "capacity": {
            "anthropic": {
                "five_hour": {
                    "utilization": 68,
                    "resets_at": "2026-07-25T08:00:00Z",
                },
                "seven_day": {
                    "utilization": 45,
                    "resets_at": "2026-07-28T07:00:00Z",
                },
            },
            "codex": {
                "primary": {
                    "utilization": 33,
                    "window_minutes": 10080,
                    "resets_at": "2026-07-30T10:25:45Z",
                },
                "spark": {
                    "primary": {
                        "utilization": 1,
                        "window_minutes": 10080,
                        "resets_at": "2026-07-31T13:54:00Z",
                    },
                },
            },
            "grok": {
                "primary": {
                    "utilization": 10,
                    "window_minutes": 10080,
                    "resets_at": "2026-08-01T18:49:05Z",
                },
            },
        },
        "wake_after_reset": {
            "candidate_count": 2,
            "monthly_agents": [],
            "manual_action_url": None,
            "scheduled": [],
        },
        "summary": {
            "observed_cost_usd": 1156.25,
            "agent_turns": 716,
            "priced_turns": 716,
            "unaccounted_turns": 0,
            "completed_tasks": 17,
            "linked_completed_tasks": 12,
            "fully_observed_linked_tasks": 12,
            "fully_costed_linked_tasks": 12,
            "task_cost_coverage_complete": True,
            "cost_per_linked_task": 21.62,
            "lifetime": {
                "agents": 297,
                "active_agents": 1,
                "cost_usd": 10689.92,
                "turns": 23217,
                "tool_calls": 25775,
            },
        },
        "providers": {
            "claude": {
                "turns": 534,
                "priced_turns": 534,
                "unaccounted_turns": 0,
                "cost_usd": 703.56,
                "comparable_turns": 507,
                "cold_starts": 68,
                "cache_hit_pct": 86.6,
                "cache_ttl_seconds": 3600,
                "cache_ttl_approximate": False,
            },
            "codex": {
                "turns": 182,
                "priced_turns": 182,
                "unaccounted_turns": 0,
                "cost_usd": 452.69,
                "comparable_turns": 133,
                "cold_starts": 38,
                "cache_hit_pct": 71.4,
                "cache_ttl_seconds": 1800,
                "cache_ttl_approximate": True,
            },
            "grok": {
                "turns": 12,
                "priced_turns": 12,
                "unaccounted_turns": 0,
                "cost_usd": 4.5,
                "comparable_turns": 8,
                "cold_starts": 2,
                "cache_hit_pct": 75,
                "cache_ttl_seconds": 1800,
                "cache_ttl_approximate": False,
            },
        },
        "daily": [
            {
                "day": "2026-07-24",
                "turns": 111,
                "priced_turns": 111,
                "unaccounted_turns": 0,
                "cost_usd": 143.02,
                "providers": {
                    "claude": {"cost_usd": 39.17, "turns": 76, "priced_turns": 76, "unaccounted_turns": 0},
                    "codex": {"cost_usd": 103.85, "turns": 35, "priced_turns": 35, "unaccounted_turns": 0},
                },
            },
            {
                "day": "2026-07-25",
                "turns": 40,
                "priced_turns": 40,
                "unaccounted_turns": 0,
                "cost_usd": 33.33,
                "providers": {
                    "claude": {"cost_usd": 8.34, "turns": 17, "priced_turns": 17, "unaccounted_turns": 0},
                    "codex": {"cost_usd": 24.99, "turns": 23, "priced_turns": 23, "unaccounted_turns": 0},
                },
            },
        ],
        "agents": [
            {
                "id": "a",
                "name": "Orchestra-orchestrator",
                "scope": "/scope",
                "model": "claude-opus-5[1m]",
                "provider": "claude",
                "turns": 151,
                "priced_turns": 151,
                "unaccounted_turns": 0,
                "cost_usd": 263.36,
                "cost_per_turn": 1.74,
                "cost_per_priced_turn": 1.74,
                "last_turn": "2026-07-25T07:52:00Z",
                "anomaly": False,
            },
            {
                "id": "b",
                "name": "research-codex-cache",
                "scope": "/scope",
                "model": "gpt-5.6-sol",
                "provider": "codex",
                "turns": 2,
                "priced_turns": 2,
                "unaccounted_turns": 0,
                "cost_usd": 22.21,
                "cost_per_turn": 11.11,
                "cost_per_priced_turn": 11.11,
                "last_turn": "2026-07-18T09:43:00Z",
                "anomaly": True,
            },
        ],
        "models": [
            {
                "model": "claude-opus-5[1m]",
                "provider": "claude",
                "turns": 534,
                "priced_turns": 534,
                "unaccounted_turns": 0,
                "cost_usd": 703.56,
                "cost_share_pct": 60.8,
            },
            {
                "model": "gpt-5.6-sol",
                "provider": "codex",
                "turns": 182,
                "priced_turns": 182,
                "unaccounted_turns": 0,
                "cost_usd": 452.69,
                "cost_share_pct": 39.2,
            },
        ],
        "model_speeds": {
            "current": {
                "last_hour": [
                    {
                        "model": "claude-opus-5[1m]",
                        "runtime": "claude",
                        "median_tokens_per_second": 62.5,
                        "samples": 3,
                        "duration_basis": "api",
                    },
                    {
                        "model": "gpt-5.6-sol",
                        "runtime": "codex",
                        "median_tokens_per_second": 18.2,
                        "samples": 2,
                        "duration_basis": "model_estimate",
                    },
                ],
                "last_day": [],
            },
            "series": [
                {
                    "bucket": "2026-07-25T07:00:00+00:00",
                    "model": "claude-opus-5[1m]",
                    "runtime": "claude",
                    "median_tokens_per_second": 62.5,
                    "samples": 3,
                    "duration_basis": "api",
                },
                {
                    "bucket": "2026-07-25T07:00:00+00:00",
                    "model": "gpt-5.6-sol",
                    "runtime": "codex",
                    "median_tokens_per_second": 18.2,
                    "samples": 2,
                    "duration_basis": "model_estimate",
                },
            ],
            "bucket_seconds": 3600,
        },
        "reliability": {
            "subagents": {
                "completed": 221,
                "failed": 19,
                "running": 5,
                "stopped": 1,
            },
            "voice": {"entries": 12, "duration_sec": 193.2, "cost_usd": 0.0167},
            "task_linkage": {"linked": 12, "total": 17},
            "tool_errors": {
                "collector_ready": False,
                "recorded_rows": 0,
                "items": [],
            },
            "turn_usage": {
                "collector_ready": False,
                "recorded_rows": 0,
                "priced_rows": 0,
                "unaccounted_rows": 0,
                "observed_from": None,
            },
        },
    }


def _page(browser: Browser, width=1600, height=1000, *, payload=None) -> Page:
    page = browser.new_page(viewport={"width": width, "height": height})
    page.set_content(
        """
        <body data-currency="₽">
          <div id="analytics-modal" class="hidden">
            <div class="analytics-shell">
              <div id="analytics-periods"></div>
              <button id="analytics-close">×</button>
              <div id="analytics-view-tabs"></div>
              <div id="analytics-quality"></div>
              <div id="analytics-body"></div>
            </div>
          </div>
        </body>
        """
    )
    page.evaluate(
        """payload => {
            window.T = (key, values = {}) => Object.entries(values).reduce(
                (text, [name, value]) => text.replaceAll(`{${name}}`, value), key,
            );
            window.marked = {
                setOptions() {},
                parse(value) { return value; },
            };
            window.DOMPurify = { addHook() {} };
            window.MODEL_COST_CURRENCY = '$';
            window.analyticsCalls = [];
            window.analyticsChartConfigs = [];
            window.api = async url => {
                window.analyticsCalls.push(url);
                return structuredClone(payload);
            };
            window.Chart = class {
                constructor(_canvas, config) { this.destroyed = false; window.analyticsChartConfigs.push(config); }
                destroy() { this.destroyed = true; }
            };
        }""",
        _payload() if payload is None else payload,
    )
    page.add_style_tag(path=str(ROOT / "app/static/css/style.css"))
    page.add_script_tag(path=str(UTILS_JS.with_name("theme.js")))
    page.add_script_tag(path=str(UTILS_JS))
    page.add_script_tag(path=str(ANALYTICS_JS))
    return page


def test_template_uses_wide_analytics_shell_and_leaf_script():
    source = TEMPLATE.read_text()

    assert "analytics-shell" in source
    assert "max-w-3xl" not in source.split('id="analytics-modal"', 1)[1].split(
        "<!-- Agent activity modal -->", 1
    )[0]
    # Путь оборачивали уже дважды (#9 — static_url, #29 — g.asset), поэтому проверяем
    # факт подключения скриптом, а не форму вызова внутри {{ }}
    assert re.search(r'<script\s+src="\{\{[^}]*?\'js/analytics\.js\'', source)


def test_model_cost_and_task_money_have_separate_currency_sources(browser):
    utils = UTILS_JS.read_text()
    analytics = ANALYTICS_JS.read_text()
    app = APP_JS.read_text()
    usage = USAGE_JS.read_text()
    model_modal = app.split("async function _renderClientModal()", 1)[1].split(
        "async function _refreshModels", 1
    )[0]
    chat = CHAT_JS.read_text()
    task_start = chat.index("const _TASK_PRIORITY_META")
    task_end = chat.index("function _attachTaskRows", task_start)
    task_renderer = chat[task_start:task_end]

    assert "const CUR = document.body.dataset.currency || '₽';" in utils
    assert "const MODEL_COST_CURRENCY = '$';" in utils
    assert "dataset.currency" not in analytics
    assert "dataset.currency" not in app
    assert "dataset.currency" not in usage
    assert "MODEL_COST_CURRENCY" in model_modal
    assert not re.search(r"\bCUR\b", model_modal)
    assert "MODEL_COST_CURRENCY" not in task_renderer

    page = browser.new_page()
    page.set_content('<body data-currency="€"><div id="task-money"></div></body>')
    page.add_script_tag(content=utils)
    page.add_script_tag(content="window.T = (key, values = {}) => Object.entries(values).reduce((text, [name, value]) => text.replaceAll(`{${name}}`, value), key);")
    page.add_script_tag(content=task_renderer)
    page.evaluate(
        """() => {
            document.querySelector('#task-money').innerHTML = _taskCardBodyHtml({
                price_rub: 1200,
                paid_rub: 500,
                debt_rub: 700,
            });
        }"""
    )
    task_money = page.locator("#task-money").inner_text()
    assert "1,200 €" in task_money
    assert "$" not in task_money
    page.close()

    template = TEMPLATE.read_text()
    assert template.index("js/utils.js") < template.index(
        "js/usage.js"
    ) < template.index("js/analytics.js") < template.index(
        "js/app.js"
    )


def test_analytics_renders_usd_when_task_currency_is_rubles(browser):
    page = _page(browser)
    page.evaluate("openAnalyticsModal()")

    costs = page.locator(
        ".analytics-provider-head > strong, .analytics-kpi-grid > article:first-child strong"
    ).all_text_contents()
    assert costs
    assert all(value.startswith("$") for value in costs)
    assert all("₽" not in value for value in costs)
    page.close()


def test_overview_shows_estimated_claude_api_credit_balance_and_expiry(browser):
    page = _page(browser)
    page.evaluate("""() => {
        const original = window.api;
        window.api = async url => {
            const payload = await original(url);
            payload.claude_api_credits = {
                enabled: true, available: true, reason: 'available',
                remaining_usd: 199.674904, tracked_spend_usd: 0,
                baseline_at: '2026-10-08T09:23:30+00:00',
                expires_at: '2026-11-04T00:00:00+00:00',
            };
            return payload;
        };
    }""")
    page.evaluate("openAnalyticsModal()")

    credit_card = page.locator("[data-analytics-api-credits]")
    expect(credit_card).to_contain_text("$199.67")
    expect(credit_card).to_contain_text("Available for selected workflow tasks")
    expect(credit_card).to_contain_text("Nov 04")
    assert "sk-test" not in credit_card.inner_text()
    page.close()


def test_modal_uses_one_snapshot_request_and_tabs_do_not_refetch(browser):
    page = _page(browser)

    page.evaluate("openAnalyticsModal()")
    expect(page.locator("[data-analytics-provider]")).to_have_count(3)
    expect(page.locator('[data-analytics-provider="grok"]')).to_contain_text("10%")
    assert page.evaluate("analyticsCalls") == ["/api/usage/analytics?days=7"]

    page.locator('[data-analytics-period="month"]').click()
    expect(page.locator('[data-analytics-view="overview"]')).to_have_attribute(
        "aria-selected", "true"
    )
    assert page.evaluate("analyticsCalls") == [
        "/api/usage/analytics?days=7",
        "/api/usage/analytics?days=30",
    ]

    page.locator('[data-analytics-view="agents"]').click()
    expect(page.locator("#analytics-agent-table tr")).to_have_count(2)
    assert len(page.evaluate("analyticsCalls")) == 2
    page.close()


def test_provider_and_efficiency_cards_show_cache_metrics_without_ttl(browser):
    payload = _payload()
    payload["providers"]["codex"].update(
        cache_ttl_seconds=0, cache_ttl_approximate=False, cache_persistent=True,
    )
    payload["providers"]["antigravity"] = {
        "turns": 24, "priced_turns": 24, "cost_usd": 6.75,
        "comparable_turns": 18, "cold_starts": 3, "cache_hit_pct": 82,
        "cache_ttl_seconds": 3300, "cache_ttl_approximate": True,
    }
    page = _page(browser, payload=payload)
    removed_labels = re.compile(r"\bTTL\b|\b(?:30|55|60)\s+min\b|[∞♾]|Cache lifetime")
    try:
        page.evaluate("openAnalyticsModal()")
        body = page.locator("#analytics-body")
        agy = body.locator('[data-analytics-provider="antigravity"]')
        expect(agy).to_contain_text("$6.75")
        metrics = agy.locator(".analytics-provider-metrics")
        expect(metrics.locator("span")).to_have_text(["Turns", "Cache hit", "Cold starts"])
        expect(metrics.locator("strong")).to_have_text(["24", "82%", "3"])
        expect(body.locator('[data-analytics-provider="codex"]')).to_contain_text("71%")
        expect(body.locator(".analytics-signal", has_text="68 cold starts")).to_be_visible()
        expect(body).not_to_contain_text(removed_labels)

        page.locator('[data-analytics-view="efficiency"]').click()
        cards = body.locator(".analytics-cache-card")
        expect(cards.filter(has_text="82%")).to_contain_text("comparable turns: 18 · cold starts: 3")
        expect(cards.filter(has_text="71%")).to_contain_text("comparable turns: 133 · cold starts: 38")
        expect(body.get_by_text("Where work went")).to_be_visible()
        expect(body).not_to_contain_text(removed_labels)
    finally:
        page.close()


def test_model_speed_view_renders_current_values_and_history_chart(browser):
    page = _page(browser)
    page.evaluate("openAnalyticsModal()")
    page.locator('[data-analytics-view="speeds"]').click()

    expect(page.locator("[data-analytics-speed-model]")).to_have_count(2)
    expect(page.locator('[data-analytics-speed-model="claude-opus-5[1m]"]')).to_contain_text("62.5 tokens/s")
    expect(page.locator('[data-analytics-speed-model="claude-opus-5[1m]"]')).to_contain_text("API time")
    expect(page.locator('[data-analytics-speed-model="gpt-5.6-sol"]')).to_contain_text(
        "Estimated model time (tool intervals removed)"
    )
    assert page.evaluate("analyticsChartConfigs.at(-1).type") == "line"
    assert len(page.evaluate("analyticsChartConfigs.at(-1).data.datasets")) == 2
    page.close()


def test_wake_button_schedules_once_and_renders_post_decision(browser):
    page = _page(browser)
    page.evaluate(
        """() => {
            const analyticsPayload = structuredClone(window.analyticsFixture || {});
            const originalApi = window.api;
            window.api = async (url, options = {}) => {
                if (url === '/api/usage/wake-after-reset') {
                    window.analyticsCalls.push(url);
                    return {
                        candidate_count: 2,
                        scheduled: [{
                            provider: 'anthropic',
                            reason: 'base_reset',
                            reset_at: '2026-07-25T08:00:00Z',
                            agents: ['monthly-worker', 'timed-worker'],
                        }],
                        manual: [],
                        unavailable: [],
                        warnings: [],
                    };
                }
                return originalApi(url, options);
            };
        }"""
    )
    page.evaluate("openAnalyticsModal()")

    page.locator("[data-analytics-wake]").click()

    expect(page.locator("[data-analytics-wake-status]")).to_contain_text("anthropic")
    expect(page.locator("[data-analytics-wake-status]")).to_contain_text(
        "monthly-worker"
    )
    expect(page.locator("[data-analytics-wake-status]")).to_contain_text(
        "timed-worker"
    )
    assert page.evaluate("analyticsCalls").count("/api/usage/wake-after-reset") == 1
    page.close()


def test_monthly_limit_panel_requires_manual_action(browser):
    payload = _payload()
    payload["wake_after_reset"] = {
        "candidate_count": 1,
        "scheduled": [],
        "manual": [{
            "provider": "anthropic",
            "reason": "base capacity has no timed reset",
            "agents": ["monthly-worker"],
            "manual_action_url": "https://claude.ai/settings/usage",
        }],
        "unavailable": [],
        "warnings": [],
    }
    page = _page(browser)
    page.evaluate(
        """payload => {
            window.api = async url => {
                window.analyticsCalls.push(url);
                return structuredClone(payload);
            };
        }""",
        payload,
    )

    page.evaluate("openAnalyticsModal()")

    expect(page.locator("[data-analytics-wake-status]")).to_contain_text("monthly-worker")
    expect(page.locator("[data-analytics-wake-status] a")).to_have_attribute(
        "href", "https://claude.ai/settings/usage"
    )
    page.close()


def test_wake_panel_renders_all_decision_groups_together(browser):
    payload = _payload()
    payload["wake_after_reset"] = {
        "candidate_count": 4,
        "scheduled": [{
            "provider": "anthropic",
            "reason": "available_now",
            "reset_at": None,
            "agents": ["wake-now"],
        }],
        "manual": [{
            "provider": "anthropic",
            "reason": "base capacity has no timed reset",
            "agents": ["manual-worker"],
            "manual_action_url": "https://claude.ai/settings/usage",
        }],
        "unavailable": [{
            "provider": "codex",
            "reason": "fresh usage unavailable",
            "agents": ["unknown-worker"],
        }],
        "warnings": [{
            "provider": "grok",
            "reason": "refresh failed; existing timer does not cover current turn",
            "agents": ["changed-turn-worker"],
        }],
    }
    page = _page(browser)
    page.evaluate(
        """payload => {
            window.api = async url => {
                window.analyticsCalls.push(url);
                return structuredClone(payload);
            };
        }""",
        payload,
    )

    page.evaluate("openAnalyticsModal()")

    status = page.locator("[data-analytics-wake-status]")
    for name in (
        "wake-now",
        "manual-worker",
        "unknown-worker",
        "changed-turn-worker",
    ):
        expect(status).to_contain_text(name)
    expect(status.locator("a")).to_have_attribute(
        "href", "https://claude.ai/settings/usage"
    )
    page.close()


def test_wake_click_with_no_action_is_explicitly_acknowledged(browser):
    page = _page(browser)
    page.evaluate(
        """() => {
            const originalApi = window.api;
            window.api = async (url, options = {}) => {
                if (url === '/api/usage/wake-after-reset') {
                    window.analyticsCalls.push(url);
                    return {
                        candidate_count: 1,
                        scheduled: [],
                        manual: [],
                        unavailable: [],
                        warnings: [],
                    };
                }
                return originalApi(url, options);
            };
        }"""
    )
    page.evaluate("openAnalyticsModal()")

    status = page.locator("[data-analytics-wake-status]")
    page.locator("[data-analytics-wake]").click()
    expect(page.locator("[data-analytics-wake]")).to_be_enabled()
    assert page.evaluate("analyticsCalls").count("/api/usage/wake-after-reset") == 1
    assert status.text_content()
    page.close()


def test_period_change_ignores_stale_snapshot_response(browser):
    page = _page(browser)
    page.evaluate(
        """payload => {
            window.analyticsDeferred = {};
            window.analyticsFixture = payload;
            window.api = url => new Promise(resolve => {
                window.analyticsDeferred[url] = resolve;
            });
        }""",
        _payload(),
    )
    page.evaluate("openAnalyticsModal()")
    page.locator('[data-analytics-period="month"]').click()

    page.evaluate("""() => {
        const payload = structuredClone(window.analyticsFixture);
        payload.period.days = 30;
        window.analyticsDeferred['/api/usage/analytics?days=30'](payload);
    }""")
    page.wait_for_function("() => _analyticsPayload?.period?.days === 30")
    page.evaluate("""() => {
        const payload = structuredClone(window.analyticsFixture);
        payload.period.days = 7;
        window.analyticsDeferred['/api/usage/analytics?days=7'](payload);
    }""")
    page.wait_for_timeout(50)

    assert page.evaluate("_analyticsPayload.period.days") == 30
    page.close()


def test_agent_filters_drilldown_and_reliability_are_honest(browser):
    page = _page(browser)
    page.evaluate("openAnalyticsModal()")

    page.locator('[data-analytics-view="agents"]').click()
    page.locator('[data-analytics-agent-filter="anomaly"]').click()
    expect(page.locator("#analytics-agent-table tr")).to_have_count(1)
    page.locator("#analytics-agent-table tr").click()
    expect(page.locator("#analytics-agent-detail")).to_contain_text(
        "research-codex-cache"
    )

    page.locator('[data-analytics-view="reliability"]').click()
    expect(page.locator("#analytics-body .analytics-panel:nth-child(3) .analytics-collector-gap")).to_be_visible()
    expect(page.locator("#analytics-body .analytics-panel:nth-child(3) .analytics-error-list")).to_have_count(0)
    assert len(page.evaluate("analyticsCalls")) == 1
    page.close()


def test_partial_tool_error_coverage_does_not_claim_zero(browser):
    page = _page(browser)
    page.evaluate("""() => {
        const original = window.api;
        window.api = async url => {
            const payload = await original(url);
            payload.reliability.tool_errors = {
                collector_ready: true,
                coverage_complete: false,
                collector_started_at: '2026-07-25T07:00:00Z',
                recorded_rows: 0,
                items: [],
            };
            return payload;
        };
    }""")
    page.evaluate("openAnalyticsModal()")
    page.locator('[data-analytics-view="reliability"]').click()

    expect(page.locator("#analytics-body .analytics-panel:nth-child(3) .analytics-collector-gap")).to_be_visible()
    expect(page.locator("#analytics-body .analytics-panel:nth-child(3) .analytics-error-list")).to_have_count(0)
    page.close()


def test_partial_task_cost_coverage_does_not_show_exact_price(browser):
    page = _page(browser)
    page.evaluate("""() => {
        const original = window.api;
        window.api = async url => {
            const payload = await original(url);
            payload.summary.linked_completed_tasks = 1;
            payload.summary.fully_observed_linked_tasks = 0;
            payload.summary.fully_costed_linked_tasks = 0;
            payload.summary.task_cost_coverage_complete = false;
            payload.summary.cost_per_linked_task = null;
            return payload;
        };
    }""")
    page.evaluate("openAnalyticsModal()")

    task_cost = page.locator(".analytics-kpi-grid article").nth(1)
    expect(task_cost).to_contain_text("0 / 1")
    expect(task_cost).not_to_contain_text("$")
    page.close()


def test_unaccounted_cost_is_visible_and_never_rendered_as_zero(browser):
    payload = _payload()
    payload["summary"].update({
        "observed_cost_usd": None,
        "agent_turns": 1,
        "priced_turns": 0,
        "unaccounted_turns": 1,
    })
    payload["providers"] = {
        "codex": {
            "turns": 1,
            "priced_turns": 0,
            "unaccounted_turns": 1,
            "cost_usd": None,
        },
    }
    payload["daily"] = [{
        "day": "2026-07-25",
        "turns": 1,
        "priced_turns": 0,
        "unaccounted_turns": 1,
        "cost_usd": None,
        "providers": {
            "codex": {
                "turns": 1,
                "priced_turns": 0,
                "unaccounted_turns": 1,
                "cost_usd": None,
            },
        },
    }]
    payload["agents"] = [{
        "id": "unknown-cost",
        "name": "unknown-cost",
        "scope": "/scope",
        "model": "gpt-unpriced",
        "provider": "codex",
        "turns": 1,
        "priced_turns": 0,
        "unaccounted_turns": 1,
        "cost_usd": None,
        "cost_per_turn": None,
        "cost_per_priced_turn": None,
        "last_turn": "2026-07-25T07:52:00Z",
        "anomaly": False,
    }]
    payload["models"] = [{
        "model": "gpt-unpriced",
        "provider": "codex",
        "turns": 1,
        "priced_turns": 0,
        "unaccounted_turns": 1,
        "cost_usd": None,
        "cost_share_pct": None,
    }]
    payload["reliability"]["turn_usage"].update({
        "collector_ready": True,
        "priced_rows": 0,
        "unaccounted_rows": 1,
        "recorded_rows": 1,
    })
    page = _page(browser)
    page.evaluate(
        """payload => {
            window.api = async () => structuredClone(payload);
        }""",
        payload,
    )

    page.evaluate("openAnalyticsModal()")
    expect(page.locator(".analytics-kpi-grid > article:first-child")).not_to_contain_text("$0.00")
    expect(page.locator('[data-analytics-provider="codex"] .analytics-provider-head small')).to_have_count(1)

    page.locator('[data-analytics-view="agents"]').click()
    expect(page.locator("#analytics-agent-table tr td:nth-child(5) small")).to_have_count(1)
    expect(page.locator("#analytics-agent-table")).not_to_contain_text("$0.00")

    page.locator('[data-analytics-view="efficiency"]').click()
    expect(page.locator(".analytics-model-list .analytics-model-row")).to_have_count(1)
    expect(page.locator(".analytics-model-list")).not_to_contain_text("$0.00")
    expect(page.locator(".analytics-model-list")).not_to_contain_text("0.0%")

    page.locator('[data-analytics-view="reliability"]').click()
    expect(page.locator("#analytics-body .analytics-panel:nth-child(3) .analytics-error-list")).to_have_count(0)
    expect(page.locator("#analytics-body")).to_contain_text("priced: 0")
    page.close()


def test_new_frontend_remains_compatible_with_old_analytics_payload(browser):
    payload = _payload()
    payload.pop("model_speeds")
    for key in ("priced_turns", "unaccounted_turns"):
        payload["summary"].pop(key)
    payload["summary"].pop("fully_costed_linked_tasks")
    for provider in payload["providers"].values():
        provider.pop("priced_turns")
        provider.pop("unaccounted_turns")
    for agent in payload["agents"]:
        agent.pop("priced_turns")
        agent.pop("unaccounted_turns")
        agent.pop("cost_per_priced_turn")
    for model in payload["models"]:
        model.pop("priced_turns")
        model.pop("unaccounted_turns")
    payload["reliability"]["turn_usage"].pop("priced_rows")
    payload["reliability"]["turn_usage"].pop("unaccounted_rows")
    page = _page(browser)
    page.evaluate(
        "payload => { window.api = async () => structuredClone(payload); }",
        payload,
    )

    page.evaluate("openAnalyticsModal()")
    expect(page.locator(".analytics-kpi-grid > article:first-child")).to_contain_text(
        "716 priced turns"
    )

    page.locator('[data-analytics-view="agents"]').click()
    expect(page.locator("#analytics-agent-table")).to_contain_text("$1.74")

    page.locator('[data-analytics-view="efficiency"]').click()
    expect(page.locator(".analytics-model-list")).to_contain_text("60.8%")

    page.locator('[data-analytics-view="speeds"]').click()
    expect(page.locator("#analytics-body")).to_contain_text(
        "No timed model turns in this period."
    )
    expect(page.locator("#analytics-speed-chart")).to_have_count(0)
    page.close()


def test_modal_has_no_document_overflow_at_390px(browser):
    page = _page(browser, width=390, height=844)
    page.evaluate("openAnalyticsModal()")
    expect(page.locator("#analytics-modal")).to_be_visible()

    assert page.locator("body").evaluate("el => el.scrollWidth <= el.clientWidth")
    assert page.locator(".analytics-shell").evaluate(
        "el => el.getBoundingClientRect().right <= innerWidth"
    )
    page.locator('[data-analytics-view="speeds"]').click()
    assert page.locator("body").evaluate("el => el.scrollWidth <= el.clientWidth")
    assert page.locator(".analytics-shell").evaluate(
        "el => el.getBoundingClientRect().right <= innerWidth"
    )
    page.close()


def test_leaf_module_does_not_call_legacy_analytics_endpoints():
    source = ANALYTICS_JS.read_text()

    assert "/api/usage/analytics" in source
    assert "/api/usage/daily" not in source
    assert "/api/usage/daily/agents" not in source
    assert "/api/stats" not in source


def test_hub_pool_card_and_worker_badge_code_exist():
    """Usage tooltip has a Relay Hub card fed by the redacted endpoint; hub workers get a badge."""
    usage = USAGE_JS.read_text()
    assert "/api/usage/hub-pool" in usage
    assert 'data-usage-provider="hub"' in usage and "_loadHubPool(tip)" in usage
    assert "100 - used" in usage and "resets_at" in usage
    theme = UTILS_JS.with_name("theme.js").read_text()
    assert "startsWith('hub-')" in theme and "function hubBadge()" in theme
    assert "if (isHubModel(s.model)) meta.appendChild(hubBadge());" in APP_JS.read_text()


def test_gemini_web_is_removed_from_usage_bar_and_details(browser):
    page = _page(browser, width=390)
    page.evaluate("document.body.insertAdjacentHTML('afterbegin', '<div id=usage-bar></div>'); window.Connection={ownsErrors:()=>false}; window._o={}; window._showCost=true;")
    page.add_script_tag(path=str(USAGE_JS))
    page.evaluate("""() => {
        _usageData = {disabled_providers: [], gemini_web: {available:true,total:3,usable:2,accounts:[
            {slot:1,label:'acc…one@example.invalid',status:'ok',sessions:['chat-one'],last_model:'gemini-flash',requests_ok:4,requests_failed:0},
            {slot:2,label:'acc…two@example.invalid',status:'ready',sessions:[],requests_ok:0,requests_failed:0},
            {slot:3,label:'acc…thr@example.invalid',status:'error',sessions:[],last_error:'cookies_expired',requests_ok:1,requests_failed:1}
        ]}};
        renderUsageBar();
    }""")
    expect(page.locator('[data-usage-compact-provider="gemini-web"]')).to_have_count(0)
    expect(page.locator('#usage-bar')).not_to_contain_text('Gemini Web')
    page.evaluate("openUsageOverview()")
    expect(page.locator('[data-usage-provider="gemini-web"]')).to_have_count(0)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.close()


def test_speed_window_labels_and_tooltip_across_empty_bucket(browser):
    page = _page(browser)
    page.evaluate("""async () => {
        const payload = await window.api('fixture');
        const speed = payload.model_speeds;
        const point = speed.series[0];
        speed.current.last_day = [{...point, duration_basis: 'mixed', samples: 5, estimated_output_samples: 1}];
        speed.series.push({...point, bucket: '2026-07-25T09:00:00Z', duration_basis: 'turn', samples: 2});
        window.api = async () => payload;
        await openAnalyticsModal();
    }""")
    page.locator('[data-analytics-view="speeds"]').click()
    values = page.locator('[data-analytics-speed-model="claude-opus-5[1m]"] .analytics-speed-value')
    expect(values.first).to_contain_text("API time")
    expect(values.last).to_contain_text("Mixed duration basis")
    expect(values.last).to_contain_text("1 with estimated output")
    data, tooltip = page.evaluate("""() => {
        const config = analyticsChartConfigs.at(-1);
        const dataset = config.data.datasets[0];
        const text = config.options.plugins.tooltip.callbacks.label({dataset, dataIndex: 2, raw: dataset.data[2]});
        return [dataset.data, text];
    }""")
    assert data == [62.5, None, 62.5]
    assert "2 turns" in tooltip and "Turn time" in tooltip
    page.close()
