"""Available models — single source of truth.

Hardcoded dicts are the fallback for dev mode. In enterprise (is_auth_enabled),
fetch_models_from_proxy() replaces them with proxy-only models.
"""

import contextlib
import json
import logging
import os
import re
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType

import httpx

from app.claude_profiles import (
    OPUS55_IDS, OPUS55_MODEL, OPUS56_MODEL,
    SONNET55_IDS, SONNET55_MODEL, SONNET56_MODEL, profile_family_upgrades,
)
from app.gemini_web_auth import MODELS as _GEMINI_WEB_MODELS

logger = logging.getLogger(__name__)

_proxy_connected: bool = False


@dataclass(frozen=True)
class ModelSpec:
    id: str
    name: str
    runtime: str
    provider: str
    context_length: int = 200000
    price_input: float | None = None
    price_output: float | None = None
    supported_parameters: tuple[str, ...] = ()
    input_modalities: tuple[str, ...] = ("text",)
    default_dashboard: bool = True
    default_agents: bool = True
    available: bool = True
    cache_read_multiplier: float = 0.1
    cache_write_5m_multiplier: float = 1.25
    cache_write_1h_multiplier: float = 2.0
    prompt_price_threshold: int | None = None
    prompt_over_threshold_multiplier: float = 1.0
    # Isolated Claude profile identity (app/claude_profiles.py). None for every
    # built-in route; set only on config-driven `<profile_id>/<underlying>` models.
    claude_profile: str | None = None
    # Model name passed to the provider CLI when the catalog id is namespaced.
    underlying_model: str | None = None
    # Unified isolated provider account (app/provider_accounts.py): set on every
    # config-driven `<account_id>/<underlying>` model (Claude profiles included).
    provider_account: str | None = None


@dataclass(frozen=True)
class ProviderMetadata:
    """Accounting/cache/UI metadata keyed by runtime bucket."""

    id: str
    title: str
    ui_provider: str
    cache_ttl_seconds: int
    cache_ttl_approximate: bool
    # Cache survives any idle gap (ChatGPT-login Codex); cache_ttl_seconds is then 0 and unused.
    cache_persistent: bool = False
    legacy_model_prefixes: tuple[str, ...] = ()
    model_providers: tuple[str, ...] = ()


# Models that owners may select for manual orchestrator sessions but agents cannot use.
RETIRED_SOL_ASTRA_IDS = frozenset({
    "gpt-6.1-sol", "gpt-6-sol", "gpt-6-astra", "hub-gpt-6.1-sol", "hub-gpt-6-astra",
})

MANUAL_ONLY_MODEL_IDS = frozenset({
    "gpt-6.1-terra", "gpt-6.2-sol", "claude-haiku-5-5", "hub-claude-haiku-5-5",
    "hub-gemini-4-carbon", "hub-gemini-4-argon",
})
RETIRED_SELECTABLE_MODEL_IDS = frozenset({
    "gpt-5.6-luna", "gpt-5.6-sol", "gpt-6-sol", "gpt-5.6-terra", "gpt-5.5",
    "grok-4.5", "claude-opus-5[1m]", "claude-sonnet-5[1m]", "claude-opus-4-6",
})

# Direct Hub reports the same token usage and cache tiers as local Claude.
_OPUS56 = ModelSpec(
    id=OPUS56_MODEL, name="Opus 5.6 (1M)",
    runtime="claude", provider="anthropic",
    context_length=1_000_000, price_input=4.0, price_output=20.0,
    cache_read_multiplier=0.05,
)
_SONNET56 = ModelSpec(
    id=SONNET56_MODEL, name="Sonnet 5.6 (1M)",
    runtime="claude", provider="anthropic",
    context_length=1_000_000, price_input=2.0, price_output=10.0,
    cache_read_multiplier=0.05,
)
HUB_OPUS55_MODEL = "hub-claude-opus-5-5"
HUB_OPUS56_MODEL = "hub-claude-opus-5-6"
HUB_OPUS_MODEL = HUB_OPUS56_MODEL
HUB_OPUS_MODELS = frozenset({HUB_OPUS55_MODEL, HUB_OPUS56_MODEL})
HUB_SONNET55_MODEL = "hub-claude-sonnet-5-5"
HUB_SONNET56_MODEL = "hub-claude-sonnet-5-6"
HUB_SONNET_MODEL = HUB_SONNET56_MODEL
LEGACY_CLAUDE55_IDS = OPUS55_IDS | SONNET55_IDS
HUB_CLAUDE56_MODELS = frozenset({HUB_OPUS56_MODEL, HUB_SONNET56_MODEL})
_CLAUDE_ALIASES = {
    "opus": OPUS56_MODEL,
    "opus5.5": OPUS55_MODEL,
    "claude-opus-5-5": OPUS55_MODEL,
    "hubopus": HUB_OPUS_MODEL,
    "hubopus55": HUB_OPUS55_MODEL,
    "opus5.6": _OPUS56.id,
    "claude-opus-5-6": _OPUS56.id,
    "sonnet": SONNET56_MODEL,
    "sonnet5.5": SONNET55_MODEL,
    "claude-sonnet-5-5": SONNET55_MODEL,
    "hub": HUB_SONNET_MODEL,
    "hubsonnet": HUB_SONNET_MODEL,
    "hubsonnet55": HUB_SONNET55_MODEL,
    "sonnet5.6": _SONNET56.id,
    "claude-sonnet-5-6": _SONNET56.id,
    "hubopus5.6": HUB_OPUS56_MODEL,
    "hubsonnet5.6": HUB_SONNET56_MODEL,
}

# Helium's public Hub ID is versioned, but the ACP family is not.
HUB_HELIUM_MODEL = "hub-gemini-4-helium"
HELIUM_FAMILY = "gemini-helium"
HELIUM_EFFORTS = ("low", "medium", "high")
ANTIGRAVITY_HELIUM_RAW_MODELS = tuple(f"{HELIUM_FAMILY}-{level}" for level in HELIUM_EFFORTS)
ANTIGRAVITY_HELIUM_TOKEN_PRICES = {"input": 1.5, "cached": 0.075, "output": 7.5}

# THE single place a selectable model is declared. Everything below —
# MODELS, CONTEXT_LIMITS, BACKENDS, MODEL_PROVIDERS, TOKEN_PRICES — is derived
# from this list, so adding a model means adding exactly one ModelSpec here.
# Prices are per million tokens; omit them for runtimes that price elsewhere
# (Codex in backend_codex.py, Grok in backend_grok.py).
SELECTABLE_MODEL_SPECS: tuple[ModelSpec, ...] = (
    ModelSpec(
        id="claude-fable-5-1[1m]", name="Fable 5.1 (1M)",
        runtime="claude", provider="anthropic",
        context_length=1000000, price_input=10.0, price_output=50.0,
        cache_read_multiplier=0.025,
    ),
    ModelSpec(
        id=OPUS55_MODEL, name="Opus 5.5 (1M)",
        default_dashboard=False, default_agents=False,
        runtime="claude", provider="anthropic",
        context_length=1000000, price_input=4.0, price_output=20.0,
        cache_read_multiplier=0.05,
    ),
    ModelSpec(
        id=SONNET55_MODEL, name="Sonnet 5.5 (1M)",
        default_dashboard=False, default_agents=False,
        runtime="claude", provider="anthropic",
        context_length=1000000, price_input=2.0, price_output=10.0,
        cache_read_multiplier=0.05,
    ),
    _OPUS56,
    _SONNET56,
    ModelSpec(
        id="claude-haiku-5-5", name="Haiku 5.5",
        runtime="claude", provider="anthropic",
        context_length=1000000, price_input=0.10, price_output=0.50,
        prompt_price_threshold=100000,
        prompt_over_threshold_multiplier=5.0,
        default_agents=False,
    ),
    # The plain id is retained for persisted-session recovery; only the [1m] id
    # remains in the selectable catalog.
    ModelSpec(
        id="claude-opus-4-6[1m]", name="Opus 4.6 (1M)",
        runtime="claude", provider="anthropic",
        context_length=1000000, price_input=5.0, price_output=25.0,
    ),
    # Effective ChatGPT-auth Codex runtime budget. Public API window is larger, but
    # Orchestra's GPT workers run through Codex CLI and must use its runtime contract.
    ModelSpec(
        id="gpt-5.3-codex-spark", name="GPT-5.3 Codex Spark",
        runtime="codex", provider="openai", context_length=128000,
    ),
    ModelSpec(
        id="gpt-6-luna", name="GPT-6 Luna",
        runtime="codex", provider="openai", context_length=258400,
    ),
    ModelSpec(id="gpt-6.2-sol", name="GPT-6.2 Sol", runtime="codex", provider="openai",
              context_length=500000, price_input=2.0, price_output=10.0,
              cache_read_multiplier=0.05, default_agents=False),
    ModelSpec(id="gpt-6.2-astra", name="GPT-6.2 Astra", runtime="codex", provider="openai",
              context_length=272000, price_input=8.0, price_output=40.0,
              cache_read_multiplier=0.05, default_agents=True),
    ModelSpec(id="gpt-6.3-astra", name="GPT-6.3 Astra", runtime="codex", provider="openai",
              context_length=272000, price_input=8.0, price_output=40.0,
              cache_read_multiplier=0.05, default_agents=True,
              input_modalities=("text", "image", "audio")),
    # Conservative Codex fallback, not the public API's 1.05M window. Native
    # catalog/config metadata and rollout telemetry remain the runtime authority.
    ModelSpec(
        id="gpt-6.1-terra", name="GPT-6.1 Terra",
        runtime="codex", provider="openai", context_length=258400,
        cache_read_multiplier=0.05, default_agents=False,
    ),
    # Reported by the Grok runtime itself (initialize + session/new agree). The bundled
    # vendor README disagrees with the runtime on other numbers, so the runtime wins.
    ModelSpec(
        id="grok-4.6", name="Grok 4.6",
        runtime="grok", provider="x-ai", context_length=500000,
    ),
    # Models served by the Relay Hub pool (runtime "hub"): the worker's files go to the hub
    # and back through the platform broker; nothing is billed to our subscriptions.
    ModelSpec(
        id="hub-claude-haiku-5-5", name="Hub: Haiku 5.5",
        runtime="hub", provider="hub", default_agents=False,
    ),
    ModelSpec(
        id=HUB_SONNET55_MODEL, name="Hub: Sonnet 5.5",
        runtime="hub", provider="hub", default_dashboard=False, default_agents=False,
    ),
    # Hub Opus and Sonnet default to high, including compatibility routes.
    ModelSpec(
        id=HUB_OPUS55_MODEL, name="Hub: Opus 5.5",
        runtime="hub", provider="hub", default_dashboard=False, default_agents=False,
    ),
    replace(_SONNET56, id=HUB_SONNET56_MODEL, name="Hub: Sonnet 5.6", runtime="hub", provider="hub"),
    replace(_OPUS56, id=HUB_OPUS56_MODEL, name="Hub: Opus 5.6", runtime="hub", provider="hub"),
    ModelSpec(
        id="hub-gpt-6.2-astra", name="Hub: GPT-6.2 Astra",
        runtime="hub", provider="hub", default_agents=True,
    ),
    ModelSpec(
        id="hub-gpt-6.3-astra", name="Hub: GPT-6.3 Astra",
        input_modalities=("text", "image", "audio"),
        runtime="hub", provider="hub", default_agents=True,
    ),
    ModelSpec(
        id="hub-gpt-6-luna", name="Hub: GPT-6 Luna",
        runtime="hub", provider="hub", default_agents=False,
    ),
    # Sol on the hub pool is not our Codex pool: the owner allowed it for agents (22.10.2026).
    # The native Sol 6.2 subscription is still manual-only.
    ModelSpec(
        id="hub-gpt-6.2-sol", name="Hub: GPT-6.2 Sol",
        runtime="hub", provider="hub", default_agents=True,
    ),
    # Hub Argon is retained for persisted records.
    ModelSpec(
        id="hub-gemini-4-argon", name="Hub: Gemini 4 Argon",
        runtime="hub", provider="hub", context_length=0, default_agents=False,
        input_modalities=(),
    ),
    ModelSpec(
        id="hub-gemini-4-neon", name="Hub: Gemini 4 Neon",
        runtime="hub", provider="hub", context_length=0, default_agents=True,
        input_modalities=(),
    ),
    ModelSpec(
        id="hub-gemini-4-carbon", name="Hub: Gemini 4 Carbon",
        runtime="hub", provider="hub", context_length=0, default_agents=False,
        input_modalities=(),
    ),
    ModelSpec(
        id="hub-gemini-4-hydrogen", name="Hub: Gemini 4 Hydrogen",
        runtime="hub", provider="hub", context_length=0, default_agents=True,
        input_modalities=(),
    ),
    ModelSpec(
        id=HUB_HELIUM_MODEL, name="Hub: Gemini 4 Helium",
        runtime="hub", provider="hub", context_length=1_000_000, default_agents=True,
        price_input=ANTIGRAVITY_HELIUM_TOKEN_PRICES["input"],
        price_output=ANTIGRAVITY_HELIUM_TOKEN_PRICES["output"],
        input_modalities=(),
    ),
    ModelSpec(
        id="hub-grok-4.7", name="Hub: Grok 4.7",
        runtime="hub", provider="hub", default_agents=True,
    ),
    ModelSpec(
        id="GigaChat-2", name="GigaChat 2",
        runtime="harness", provider="gigachat", context_length=128000,
        supported_parameters=("functions", "function_call"),
    ),
    ModelSpec(
        id="GigaChat-2-Max", name="GigaChat 2 Max",
        runtime="harness", provider="gigachat", context_length=128000,
        supported_parameters=("functions", "function_call"),
    ),
    ModelSpec(
        id="GigaChat-3-Ultra", name="GigaChat 3 Ultra",
        runtime="harness", provider="gigachat", context_length=128000,
        supported_parameters=("functions", "function_call"),
    ),
    ModelSpec(
        id="GigaChat-2-Pro", name="GigaChat 2 Pro",
        runtime="harness", provider="gigachat", context_length=128000,
        supported_parameters=("functions", "function_call"),
    ),
    ModelSpec(
        id="GigaChat-3-Lightning", name="GigaChat 3 Lightning",
        runtime="harness", provider="gigachat", context_length=128000,
        supported_parameters=("functions", "function_call"),
    ),
    ModelSpec(
        id="GigaChat-3-Pro", name="GigaChat 3 Pro",
        runtime="harness", provider="gigachat", context_length=128000,
        supported_parameters=("functions", "function_call"),
    ),
    # Harness (OpenRouter) routes are NOT declared here: they come from the live
    # provider catalog via app.model_catalog. A hardcoded copy of someone else's
    # catalog goes stale silently — both entries kept here until 17.09.2026 were
    # dead (#V-581), and our record still claimed tools and a 256k window.
)

# Owner-authorized web subscription routes, independent of the enterprise proxy.
SELECTABLE_MODEL_SPECS += tuple(
    ModelSpec(id=f"gemini-web/{raw}", name=f"Gemini Web: {display}",
              runtime="harness", provider="gemini-web", context_length=0,
              price_input=0.0, price_output=0.0, supported_parameters=("tools",))
    for raw, display in _GEMINI_WEB_MODELS.items()
)

# Derived views. They stay plain dicts with the same contract because callers
# import them by name and fetch_models_from_proxy() mutates them in place;
# _rebuild_derived_views() below is the only writer at import time.
# Owner 2026-11-18: exact local g1-pro Gemini worker routes. A shared source
# owns catalog defaults AND the native subscription dispatch exception.
ANTIGRAVITY_NEON_RAW_MODELS = (
    "gemini-4-neon-high",
    "gemini-4-neon-medium", "gemini-4-neon-low",
    "gemini-pro-orchestrator-neon",
)
ANTIGRAVITY_NEON_MODEL_IDS = frozenset("antigravity/" + raw for raw in ANTIGRAVITY_NEON_RAW_MODELS)
RETIRED_ANTIGRAVITY_XHIGH_IDS = frozenset({
    "gemini-4-neon-xhigh", "antigravity/gemini-4-neon-xhigh", "agy-neon-xhigh",
    "gemini-4-hydrogen-xhigh", "antigravity/gemini-4-hydrogen-xhigh", "agy-hydrogen-xhigh",
    "gemini-helium-xhigh", "antigravity/gemini-helium-xhigh", "agy-helium-xhigh",
    "gemini-4-carbon-xhigh", "antigravity/gemini-4-carbon-xhigh",
    "gemini-4-argon-xhigh", "antigravity/gemini-4-argon-xhigh",
    "claude-opus-5-5-xhigh", "antigravity/claude-opus-5-5-xhigh",
    "claude-sonnet-5-5-xhigh", "antigravity/claude-sonnet-5-5-xhigh",
})
ANTIGRAVITY_NEON_TOKEN_PRICES = {"input": 3.0, "cached": 0.15, "output": 15.0}
ANTIGRAVITY_CATALOG_PRICES = {
    **dict.fromkeys(ANTIGRAVITY_NEON_RAW_MODELS, ANTIGRAVITY_NEON_TOKEN_PRICES),
    **dict.fromkeys(ANTIGRAVITY_HELIUM_RAW_MODELS, ANTIGRAVITY_HELIUM_TOKEN_PRICES),
}

ANTIGRAVITY_G1_GEMINI_AGENT_MODELS = frozenset(
    "antigravity/" + raw for raw in (
        *ANTIGRAVITY_NEON_RAW_MODELS,
        "gemini-4-carbon-high", "gemini-4-carbon-medium", "gemini-4-carbon-low",
        "gemini-pro-orchestrator",
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-medium", "gemini-4-hydrogen-low",
        *ANTIGRAVITY_HELIUM_RAW_MODELS,
        "gemini-4-argon-high", "gemini-4-argon-medium", "gemini-4-argon-low",
        "gemini-pro-orchestrator-g1-pro", "gemini-pro-orchestrator-argon",
        "gemini-3.8-flash-high", "gemini-3.8-flash-medium", "gemini-3.8-flash-low",
    )
)
# Owner clarification: these routes spend OUR Antigravity third bucket (Claude 5.5 + GPT-OSS 120B),
# not the Hub Claude pool or direct Anthropic API/CLI.
ANTIGRAVITY_G1_CLAUDE_AGENT_MODELS = frozenset(
    "antigravity/" + raw for raw in (
        "claude-opus-5-5-low", "claude-opus-5-5-medium", "claude-opus-5-5-high",
        "claude-sonnet-5-5-low", "claude-sonnet-5-5-medium", "claude-sonnet-5-5-high",
    )
)
ANTIGRAVITY_G1_3P_AGENT_MODELS = frozenset({"antigravity/gpt-oss-120b-medium"})
ANTIGRAVITY_G1_AGENT_MODELS = (
    ANTIGRAVITY_G1_GEMINI_AGENT_MODELS
    | ANTIGRAVITY_G1_CLAUDE_AGENT_MODELS
    | ANTIGRAVITY_G1_3P_AGENT_MODELS
)
ANTIGRAVITY_RAW_MODELS = (
    *ANTIGRAVITY_NEON_RAW_MODELS,
    "gemini-4-carbon-medium", "gemini-4-carbon-high", "gemini-4-carbon-low",
    "gemini-4-hydrogen-high", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-low",
    *ANTIGRAVITY_HELIUM_RAW_MODELS,
    "gemini-4-argon-medium", "gemini-4-argon-high", "gemini-4-argon-low",
    "gemini-pro-orchestrator", "gemini-pro-orchestrator-g1-pro", "gemini-pro-orchestrator-argon",
    "gemini-3.8-flash-high", "gemini-3.8-flash-medium", "gemini-3.8-flash-low",
    "claude-opus-5-5-high", "claude-opus-5-5-medium", "claude-opus-5-5-low",
    "claude-sonnet-5-5-high", "claude-sonnet-5-5-medium", "claude-sonnet-5-5-low",
    "gpt-oss-120b-medium",
    "gemini-3.6-flash-high", "gemini-3.6-flash-medium", "gemini-3.6-flash-low",
    "gemini-3.5-flash-high", "gemini-3.5-flash-medium", "gemini-3.5-flash-low",
    "gemini-3.1-pro-high", "gemini-3.1-pro-low", "claude-sonnet-4-6",
    "claude-opus-4-6-thinking",
)
ANTIGRAVITY_DISPLAY_NAMES = {
    "gemini-4-neon-high": "Antigravity: Gemini 4 Neon (High)",
    "gemini-4-neon-medium": "Antigravity: Gemini 4 Neon (Medium)",
    "gemini-4-neon-low": "Antigravity: Gemini 4 Neon (Low)",
    "gemini-pro-orchestrator-neon": "Antigravity: Orchestrator (Neon)",
    "gemini-4-carbon-medium": "Antigravity: Gemini 4 Carbon (Medium)",
    "gemini-4-carbon-high": "Antigravity: Gemini 4 Carbon (High)",
    "gemini-4-carbon-low": "Antigravity: Gemini 4 Carbon (Low)",
    "gemini-4-hydrogen-high": "Antigravity: Gemini 4 Hydrogen (High)",
    "gemini-4-hydrogen-medium": "Antigravity: Gemini 4 Hydrogen (Medium)",
    "gemini-4-hydrogen-low": "Antigravity: Gemini 4 Hydrogen (Low)",
    **{f"{HELIUM_FAMILY}-{level}": f"Antigravity: Gemini Helium ({level.title()})" for level in HELIUM_EFFORTS},
    "gemini-4-argon-medium": "Antigravity: Gemini 4 Argon (Medium)",
    "gemini-4-argon-high": "Antigravity: Gemini 4 Argon (High)",
    "gemini-4-argon-low": "Antigravity: Gemini 4 Argon (Low)",
    "gemini-pro-orchestrator-g1-pro": "Antigravity: Orchestrator (Argon · G1 Pro)",
    "gemini-pro-orchestrator": "Antigravity: Orchestrator (Carbon)",
    "gemini-pro-orchestrator-argon": "Antigravity: Orchestrator (Argon)",
    "gemini-3.8-flash-high": "Antigravity: Gemini 3.8 Flash (High)",
    "gemini-3.8-flash-medium": "Antigravity: Gemini 3.8 Flash (Medium)",
    "gemini-3.8-flash-low": "Antigravity: Gemini 3.8 Flash (Low)",
    "claude-opus-5-5-high": "Antigravity: Claude Opus 5.5 (High)",
    "claude-opus-5-5-medium": "Antigravity: Claude Opus 5.5 (Medium)",
    "claude-opus-5-5-low": "Antigravity: Claude Opus 5.5 (Low)",
    "claude-sonnet-5-5-high": "Antigravity: Claude Sonnet 5.5 (High)",
    "claude-sonnet-5-5-medium": "Antigravity: Claude Sonnet 5.5 (Medium)",
    "claude-sonnet-5-5-low": "Antigravity: Claude Sonnet 5.5 (Low)",
    "gpt-oss-120b-medium": "Antigravity: GPT-OSS 120B (Medium)",
}
# 128 000 is the conservative default; these routes serve long contexts (owner 09–13.11.2026)
# and a too-small window compacted them several times earlier than needed.
ANTIGRAVITY_CONTEXT_LENGTHS = {
    **dict.fromkeys(ANTIGRAVITY_NEON_RAW_MODELS, 1_000_000),
    **dict.fromkeys(ANTIGRAVITY_HELIUM_RAW_MODELS, 1_000_000),
    "gemini-4-carbon-high": 1_000_000,
    "gemini-4-carbon-medium": 1_000_000,
    "gemini-4-carbon-low": 1_000_000,
    "gemini-4-hydrogen-high": 1_000_000,
    "gemini-4-hydrogen-medium": 1_000_000,
    "gemini-4-hydrogen-low": 1_000_000,
    "gemini-4-argon-high": 1_000_000,
    "gemini-4-argon-medium": 1_000_000,
    "gemini-4-argon-low": 1_000_000,
    "gemini-pro-orchestrator-g1-pro": 1_000_000,
    "gemini-pro-orchestrator": 1_000_000,
    "gemini-pro-orchestrator-argon": 1_000_000,
    "gemini-3.8-flash-high": 1_000_000,
    "gemini-3.8-flash-medium": 1_000_000,
    "gemini-3.8-flash-low": 1_000_000,
    "claude-opus-5-5-high": 1_000_000,
    "claude-opus-5-5-medium": 1_000_000,
    "claude-opus-5-5-low": 1_000_000,
    "claude-sonnet-5-5-high": 1_000_000,
    "claude-sonnet-5-5-medium": 1_000_000,
    "claude-sonnet-5-5-low": 1_000_000,
    "claude-opus-4-6-thinking": 1_000_000,
}
SELECTABLE_MODEL_SPECS += tuple(
    ModelSpec(id=f"antigravity/{raw}",
              name=ANTIGRAVITY_DISPLAY_NAMES.get(raw, f"Antigravity {raw}"),
              runtime="antigravity", provider="google-antigravity",
              context_length=ANTIGRAVITY_CONTEXT_LENGTHS.get(raw, 128_000),
              price_input=ANTIGRAVITY_CATALOG_PRICES.get(raw, {}).get("input"),
              price_output=ANTIGRAVITY_CATALOG_PRICES.get(raw, {}).get("output"),
              default_dashboard=raw in ANTIGRAVITY_DISPLAY_NAMES,
              default_agents=f"antigravity/{raw}" in ANTIGRAVITY_G1_AGENT_MODELS)
    for raw in ANTIGRAVITY_RAW_MODELS
)
SELECTABLE_MODEL_SPECS += (
    ModelSpec(
        id="opencode/subq-savant-1.4-free",
        name="SubQ Savant 1.4 (4M Free)",
        runtime="opencode",
        provider="opencode",
        context_length=4_000_000,
        price_input=0.0,
        price_output=0.0,
        input_modalities=("text", "image"),
    ),
    ModelSpec(
        id="opencode/deepseek-v4.1-flash-free",
        name="DeepSeek V4.1 Flash (OpenCode Free)",
        runtime="opencode",
        provider="opencode",
        context_length=128_000,
        price_input=0.0,
        price_output=0.0,
    ),
    ModelSpec(
        id="opencode/hy4-flash-free",
        name="Hy4 Flash (OpenCode Free)",
        runtime="opencode",
        provider="opencode",
        context_length=128_000,
        price_input=0.0,
        price_output=0.0,
    ),
)

MODELS: dict[str, str] = {}
CONTEXT_LIMITS: dict[str, int] = {}

# Short aliases let agents use "opus", "sonnet" etc. in spawn_worker without
# knowing the exact versioned model ID — reduces prompt brittleness on model upgrades
ALIASES = {
    "agy-flash": "antigravity/gemini-3.8-flash-medium",
    "agy-pro": "antigravity/gemini-3.1-pro-low",
    "agy-sonnet": "antigravity/claude-sonnet-5-5-medium",
    "agy-opus": "antigravity/claude-opus-5-5-medium",
    "agy-opus-high": "antigravity/claude-opus-5-5-high",
    "agy-sonnet-high": "antigravity/claude-sonnet-5-5-high",
    "agy-gptoss": "antigravity/gpt-oss-120b-medium",
    "agy-argon": "antigravity/gemini-4-argon-medium",
    "agy-argon-high": "antigravity/gemini-4-argon-high",
    "agy-flash-high": "antigravity/gemini-3.8-flash-high",
    "agy-carbon": "antigravity/gemini-4-carbon-medium",
    "agy-neon": "antigravity/gemini-4-neon-medium",
    "agy-neon-high": "antigravity/gemini-4-neon-high",
    "agy-neon-medium": "antigravity/gemini-4-neon-medium",
    "agy-neon-low": "antigravity/gemini-4-neon-low",
    "agy-neon-orch": "antigravity/gemini-pro-orchestrator-neon",
    "agy-hydrogen": "antigravity/gemini-4-hydrogen-high",
    "agy-hydrogen-med": "antigravity/gemini-4-hydrogen-medium",
    "agy-helium": "antigravity/gemini-helium-high",
    **{f"agy-helium-{level}": f"antigravity/{HELIUM_FAMILY}-{level}" for level in HELIUM_EFFORTS},
    "fable": "claude-fable-5-1[1m]",
    "fable5": "claude-fable-5-1[1m]",
    "fable5.1": "claude-fable-5-1[1m]",
    "claude-fable-5-1": "claude-fable-5-1[1m]",
    "claude-fable-5-1-1m": "claude-fable-5-1[1m]",
    "mythos": "claude-fable-5-1[1m]",
    **_CLAUDE_ALIASES,
    "claude-opus-4-8[1m]": "claude-opus-5-5[1m]",
    "claude-opus-4-8": "claude-opus-5-5[1m]",
    # Only the 1M Opus 4.6 model remains selectable.
    "claude-opus-4-6[1m]": "claude-opus-4-6[1m]",
    "claude-sonnet-5-1m": SONNET55_MODEL,
    "sonnet5": SONNET55_MODEL,
    "claude-sonnet-4-6": SONNET55_MODEL,
    "claude-sonnet-4-5": SONNET55_MODEL,
    "haiku": "claude-haiku-5-5",
    "spark": "gpt-5.3-codex-spark",
    "codexspark": "gpt-5.3-codex-spark",
    "gpt5.3spark": "gpt-5.3-codex-spark",
    "sol": "gpt-6.2-sol",
    "sol62": "gpt-6.2-sol",
    "sol61": "gpt-6.1-sol",
    "gpt61sol": "gpt-6.1-sol",
    "astra6": "gpt-6-astra",
    "astra62": "gpt-6.2-astra",
    "astra63": "gpt-6.3-astra",
    "terra": "gpt-6.1-terra",
    "gpt6.1terra": "gpt-6.1-terra",
    "astra": "gpt-6.3-astra",
    "gpt6astra": "gpt-6-astra",
    # 23.09.2026 владелец перевёл рабочую лошадку на GPT-6 после замера V-616…V-620.
    "luna": "gpt-6-luna",
    "gpt6luna": "gpt-6-luna",
    "gpt6sol": "gpt-6.1-sol",
    "codex": "gpt-6.2-sol",
    "grok": "grok-4.6",
    "grok4.6": "grok-4.6",
    "hubhaiku": "hub-claude-haiku-5-5",
    "hubluna": "hub-gpt-6-luna",
    "hubsol": "hub-gpt-6.2-sol",
    "hubastra": "hub-gpt-6.3-astra",
    "hubastra62": "hub-gpt-6.2-astra",
    "hubastra63": "hub-gpt-6.3-astra",
    "hubargon": "hub-gemini-4-argon",
    "hubneon": "hub-gemini-4-neon",
    "hubcarbon": "hub-gemini-4-carbon",
    "hubhydrogen": "hub-gemini-4-hydrogen",
    "hubhelium": HUB_HELIUM_MODEL,
    "hubgrok": "hub-grok-4.7",
    "savant": "opencode/subq-savant-1.4-free",
    "opencode-savant": "opencode/subq-savant-1.4-free",
    "opencode-deepseek": "opencode/deepseek-v4.1-flash-free",
    "opencode-hy4": "opencode/hy4-flash-free",
}
_GIGACHAT_ALIASES = {
    "gigachat": "GigaChat-2",
    "gigachat-2": "GigaChat-2",
    "gigachat-2-max": "GigaChat-2-Max",
    "gigachat-2-pro": "GigaChat-2-Pro",
    "gigachat-3-lightning": "GigaChat-3-Lightning",
    "gigachat-3-pro": "GigaChat-3-Pro",
    "gigachat-3-ultra": "GigaChat-3-Ultra",
}
ALIASES.update(_GIGACHAT_ALIASES)
_GEMINI_WEB_ALIASES = {
    "gweb-argon": "gemini-web/gemini-argon",
    "gemini-web-argon": "gemini-web/gemini-argon",
    "gweb-pro": "gemini-web/gemini-pro",
    "gweb-flash": "gemini-web/gemini-flash",
    "gweb-flash-lite": "gemini-web/gemini-flash-lite",
}
ALIASES.update(_GEMINI_WEB_ALIASES)

# Two-contour $0 Free Worker Pool (Contour 1: Local Contabo Qwen3.5-35B-A3B-Heretic;
# Contour 2: FreeWorkerRouter + Cerebras / Groq / AI Studio / Mistral / OpenRouter :free).
# Declared outside SELECTABLE_MODEL_SPECS so frozen native-subscription refusal tests
# iterating over SELECTABLE_MODEL_SPECS stay untouched while agents & dashboard can use
# the $0 pool directly.
FREE_POOL_MODEL_SPECS: tuple[ModelSpec, ...] = (
    ModelSpec(
        id="local/qwen3.5-35b-a3b-heretic:free",
        name="Local Contabo: Qwen 3.5 35B-A3B Heretic-v2 (IQ3_M, Uncensored)",
        runtime="harness",
        provider="openrouter",
        context_length=65536,  # 65536 total KV context dedicated to a single slot (--parallel 1).
        price_input=0.0,
        price_output=0.0,
        supported_parameters=("tools", "tool_choice"),
        available=False,
        default_dashboard=False,
        default_agents=False,
    ),
    ModelSpec(
        id="free/auto:free",
        name="Free Pool Router (Auto Cascade + Local Fallback)",
        runtime="harness",
        provider="openrouter",
        # The 65 536 cap existed for the local Heretic fallback, removed by owner decision
        # 09.11.2026; cloud routes too small for a request fail over to the next route.
        context_length=131072,
        price_input=0.0,
        price_output=0.0,
        supported_parameters=("tools", "tool_choice", "reasoning"),
    ),
    ModelSpec(
        id="cerebras/qwen-3-32b:free",
        name="Cerebras Free: Qwen 3 32B",
        runtime="harness",
        provider="openrouter",
        context_length=32768,
        price_input=0.0,
        price_output=0.0,
        supported_parameters=("tools", "tool_choice"),
    ),
    ModelSpec(
        id="cerebras/llama-3.3-70b:free",
        name="Cerebras Free: Llama 3.3 70B",
        runtime="harness",
        provider="openrouter",
        context_length=65536,
        price_input=0.0,
        price_output=0.0,
        supported_parameters=("tools", "tool_choice"),
    ),
    ModelSpec(
        id="groq/llama-3.3-70b-versatile:free",
        name="Groq Free: Llama 3.3 70B",
        runtime="harness",
        provider="openrouter",
        context_length=128000,
        price_input=0.0,
        price_output=0.0,
        supported_parameters=("tools", "tool_choice"),
    ),
    ModelSpec(
        id="groq/qwen-qwq-32b:free",
        name="Groq Free: Qwen QwQ 32B",
        runtime="harness",
        provider="openrouter",
        context_length=128000,
        price_input=0.0,
        price_output=0.0,
        supported_parameters=("tools", "tool_choice"),
    ),
    ModelSpec(
        id="aistudio/gemini-2.5-flash:free",
        name="AI Studio Free: Gemini 2.5 Flash",
        runtime="harness",
        provider="openrouter",
        context_length=1000000,
        price_input=0.0,
        price_output=0.0,
        supported_parameters=("tools", "tool_choice"),
    ),
    ModelSpec(
        id="mistral/codestral-latest:free",
        name="Mistral Free: Codestral",
        runtime="harness",
        provider="openrouter",
        context_length=256000,
        price_input=0.0,
        price_output=0.0,
        supported_parameters=("tools", "tool_choice"),
    ),
    ModelSpec(
        id="mistral/mistral-small-latest:free",
        name="Mistral Free: Mistral Small",
        runtime="harness",
        provider="openrouter",
        context_length=128000,
        price_input=0.0,
        price_output=0.0,
        supported_parameters=("tools", "tool_choice"),
    ),
)
FREE_POOL_MODEL_IDS: frozenset[str] = frozenset(spec.id for spec in FREE_POOL_MODEL_SPECS)
_FREE_POOL_ALIASES = {
    "local": "local/qwen3.5-35b-a3b-heretic:free",
    "local-heretic": "local/qwen3.5-35b-a3b-heretic:free",
    "heretic": "local/qwen3.5-35b-a3b-heretic:free",
    "free-local": "local/qwen3.5-35b-a3b-heretic:free",
    "local-35b": "local/qwen3.5-35b-a3b-heretic:free",
    "qwen3.5-35b-a3b-heretic": "local/qwen3.5-35b-a3b-heretic:free",
    "qwen3.5-35b-a3b": "local/qwen3.5-35b-a3b-heretic:free",
    "free": "free/auto:free",
    "free-auto": "free/auto:free",
    "free-router": "free/auto:free",
    "free-pool": "free/auto:free",
    "cerebras": "cerebras/qwen-3-32b:free",
    "cerebras-llama": "cerebras/llama-3.3-70b:free",
    "groq": "groq/llama-3.3-70b-versatile:free",
    "groq-qwen": "groq/qwen-qwq-32b:free",
    "aistudio": "aistudio/gemini-2.5-flash:free",
    "aistudio-flash": "aistudio/gemini-2.5-flash:free",
    "codestral": "mistral/codestral-latest:free",
    "mistral-free": "mistral/mistral-small-latest:free",
}
ALIASES.update(_FREE_POOL_ALIASES)

BACKENDS: dict[str, str] = {}

MODEL_PROVIDERS: dict[str, str] = {}

# Runtime ids double as the accounting buckets emitted by usage analytics. The
# explicit `unknown` bucket is intentionally conservative: absence of evidence
# about a cache window must never acquire Claude's exact one-hour policy.
PROVIDER_METADATA: dict[str, ProviderMetadata] = {
    "antigravity": ProviderMetadata(
        id="antigravity", title="Antigravity", ui_provider="google-antigravity",
        cache_ttl_seconds=3300, cache_ttl_approximate=True,
        model_providers=("google-antigravity",),
    ),
    "claude": ProviderMetadata(
        id="claude",
        title="Claude Max",
        ui_provider="anthropic",
        cache_ttl_seconds=3600,
        cache_ttl_approximate=False,
        legacy_model_prefixes=("claude-",),
        model_providers=("anthropic",),
    ),
    "codex": ProviderMetadata(
        id="codex",
        title="Codex Pro",
        ui_provider="openai",
        cache_ttl_seconds=0,
        cache_ttl_approximate=False,
        cache_persistent=True,
        legacy_model_prefixes=("gpt-",),
        model_providers=("openai",),
    ),
    "grok": ProviderMetadata(
        id="grok",
        title="Grok",
        ui_provider="x-ai",
        cache_ttl_seconds=3600,
        cache_ttl_approximate=True,
        legacy_model_prefixes=("grok-",),
        model_providers=("x-ai",),
    ),
    "harness": ProviderMetadata(
        id="harness",
        title="Harness",
        ui_provider="openrouter",
        cache_ttl_seconds=0,
        cache_ttl_approximate=True,
        model_providers=("openrouter", "gigachat", "gemini-web"),
    ),
    "hub": ProviderMetadata(
        id="hub",
        title="Relay Hub",
        ui_provider="hub",
        cache_ttl_seconds=0,
        cache_ttl_approximate=True,
        model_providers=("hub",),
    ),
    "opencode": ProviderMetadata(
        id="opencode",
        title="OpenCode",
        ui_provider="opencode",
        cache_ttl_seconds=0,
        cache_ttl_approximate=True,
        legacy_model_prefixes=("opencode/",),
        model_providers=("opencode",),
    ),
    "unknown": ProviderMetadata(
        id="unknown",
        title="Unknown",
        ui_provider="unknown",
        cache_ttl_seconds=0,
        cache_ttl_approximate=True,
        model_providers=("unknown",),
    ),
}


def cache_policy_for_runtime(runtime: str) -> dict[str, int | bool]:
    """Return cache-window metadata exposed to dashboard and MCP consumers."""
    metadata = PROVIDER_METADATA.get(runtime, PROVIDER_METADATA["unknown"])
    return {
        "cache_ttl_seconds": metadata.cache_ttl_seconds,
        "cache_ttl_approximate": metadata.cache_ttl_approximate,
        "cache_persistent": metadata.cache_persistent,
    }


# TOKEN_PRICES is for internal cost tracking only (subscription plan, not real API billing)
# Codex and Grok models intentionally absent — a spec without prices stays out of
# this view, and their prices live in backend_codex.py / backend_grok.py.
TOKEN_PRICES: dict[str, dict[str, float]] = {}


def calculate_cached_cost_usd(
    model_id: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_5m_tokens: int,
    cache_write_1h_tokens: int,
    apply_prompt_tier: bool = True,
) -> float | None:
    prices = TOKEN_PRICES.get(model_id)
    if not prices or "cache_read_multiplier" not in prices:
        return None

    prompt_tokens = (
        input_tokens + cache_read_tokens + cache_write_5m_tokens + cache_write_1h_tokens
    )
    threshold = prices["prompt_price_threshold"]
    tier = (
        prices["prompt_over_threshold_multiplier"]
        if apply_prompt_tier and threshold and prompt_tokens > threshold
        else 1.0
    )
    input_price = prices["input"]
    return tier * (
        input_tokens * input_price
        + cache_read_tokens * input_price * prices["cache_read_multiplier"]
        + cache_write_5m_tokens * input_price * prices["cache_write_5m_multiplier"]
        + cache_write_1h_tokens * input_price * prices["cache_write_1h_multiplier"]
        + output_tokens * prices["output"]
    ) / 1_000_000


def _token_prices_for(spec: ModelSpec) -> dict[str, float]:
    prices = {
        "input": float(spec.price_input or 0),
        "output": float(spec.price_output or 0),
    }
    if spec.runtime == "claude" or spec.id in HUB_CLAUDE56_MODELS:
        prices.update({
            "cache_read_multiplier": spec.cache_read_multiplier,
            "cache_write_5m_multiplier": spec.cache_write_5m_multiplier,
            "cache_write_1h_multiplier": spec.cache_write_1h_multiplier,
            "prompt_price_threshold": float(spec.prompt_price_threshold or 0),
            "prompt_over_threshold_multiplier": spec.prompt_over_threshold_multiplier,
        })
    return prices

DEFAULT_MODEL = SONNET56_MODEL
MODEL_SPECS: dict[str, ModelSpec] = {}

# These exact ids occur in persisted sessions but are no longer selectable.
# Keeping them outside MODELS prevents retired models from returning to the UI
# while making resume deterministic without any prefix inference.
COMPAT_MODEL_SPECS: dict[str, ModelSpec] = {
    "antigravity/gemini-4-neon-xhigh": ModelSpec(
        id="antigravity/gemini-4-neon-xhigh",
        name="Antigravity: Gemini 4 Neon (XHigh, retired)",
        runtime="antigravity",
        provider="google-antigravity",
        context_length=1_000_000,
        price_input=ANTIGRAVITY_NEON_TOKEN_PRICES["input"],
        price_output=ANTIGRAVITY_NEON_TOKEN_PRICES["output"],
        default_dashboard=False,
        default_agents=False,
    ),
    "antigravity/gemini-4-hydrogen-xhigh": ModelSpec(
        id="antigravity/gemini-4-hydrogen-xhigh",
        name="Antigravity: Gemini 4 Hydrogen (XHigh, retired)",
        runtime="antigravity",
        provider="google-antigravity",
        context_length=1_000_000,
        default_dashboard=False,
        default_agents=False,
    ),
    "hub-gpt-6-astra": ModelSpec(
        id="hub-gpt-6-astra", name="hub-gpt-6-astra (legacy)", runtime="hub", provider="hub",
    ),
    "hub-gpt-6.1-sol": ModelSpec(
        id="hub-gpt-6.1-sol", name="hub-gpt-6.1-sol (legacy)", runtime="hub", provider="hub",
    ),
    "gpt-6-astra": ModelSpec(
        id="gpt-6-astra", name="GPT-6 Astra",
        runtime="codex", provider="openai", context_length=258400,
        default_agents=False,
    ),

    "gpt-6.1-sol": ModelSpec(
        id="gpt-6.1-sol", name="GPT-6.1 Sol",
        runtime="codex", provider="openai", context_length=258400,
        cache_read_multiplier=0.05, default_agents=False,
    ),

    "claude-opus-5[1m]": ModelSpec(
        id="claude-opus-5[1m]", name="Opus 5 (legacy, 1M)", runtime="claude",
        provider="anthropic", context_length=1000000, price_input=5.0,
        price_output=25.0,
    ),
    "claude-sonnet-5[1m]": ModelSpec(
        id="claude-sonnet-5[1m]", name="Sonnet 5 (legacy, 1M)", runtime="claude",
        provider="anthropic", context_length=1000000,
    ),
    "claude-opus-4-6": ModelSpec(
        id="claude-opus-4-6", name="Opus 4.6 (legacy)", runtime="claude",
        provider="anthropic", context_length=200000, price_input=5.0,
        price_output=25.0,
    ),
    "gpt-5.6-luna": ModelSpec(
        id="gpt-5.6-luna", name="GPT-5.6 Luna (legacy)", runtime="codex",
        provider="openai", context_length=258400,
    ),
    "gpt-5.6-sol": ModelSpec(
        id="gpt-5.6-sol", name="GPT-5.6 Sol (legacy)", runtime="codex",
        provider="openai", context_length=258400,
    ),
    "gpt-6-sol": ModelSpec(
        id="gpt-6-sol", name="GPT-6 Sol (legacy)", runtime="codex",
        provider="openai", context_length=258400,
    ),
    "gpt-5.6-terra": ModelSpec(
        id="gpt-5.6-terra", name="GPT-5.6 Terra (legacy)", runtime="codex",
        provider="openai", context_length=258400,
    ),
    "gpt-5.5": ModelSpec(
        id="gpt-5.5", name="GPT-5.5 (legacy)", runtime="codex",
        provider="openai", context_length=258400,
    ),
    "grok-4.5": ModelSpec(
        id="grok-4.5", name="Grok 4.5 (legacy)", runtime="grok",
        provider="x-ai", context_length=500000,
    ),
    "claude-sonnet-4-6": ModelSpec(
        id="claude-sonnet-4-6",
        name="Sonnet 4.6 (legacy)",
        runtime="claude",
        provider="anthropic",
        context_length=200000,
        price_input=3.0,
        price_output=15.0,
    ),
    "claude-sonnet-4-5": ModelSpec(
        id="claude-sonnet-4-5",
        name="Sonnet 4.5 (legacy)",
        runtime="claude",
        provider="anthropic",
        context_length=200000,
    ),
    "claude-opus-4-8[1m]": ModelSpec(
        id="claude-opus-4-8[1m]",
        name="Opus 4.8 (legacy, 1M)",
        runtime="claude",
        provider="anthropic",
        context_length=1000000,
        price_input=15.0,
        price_output=75.0,
    ),
    "claude-opus-4-8": ModelSpec(
        id="claude-opus-4-8",
        name="Opus 4.8 (legacy)",
        runtime="claude",
        provider="anthropic",
        context_length=1000000,
    ),
}

# The only proxy models observed on a registered deployment that omit both
# runtime and provider. Exact ids make this a reviewed compatibility contract,
# not another family-wide catch-all.
_REVIEWED_PROXY_ROUTES: dict[str, tuple[str, str]] = {
    **{spec.id: (spec.runtime, spec.provider) for spec in SELECTABLE_MODEL_SPECS},
}

_VERSION_RE = re.compile(r"[-.]v?\d[\d.]*$")


def _generate_aliases(model_id: str) -> list[str]:
    """Auto-generate short alias candidates for a model ID."""
    aliases = []
    if "/" in model_id:
        tail = model_id.rsplit("/", 1)[1]
        aliases.append(tail)
        stripped = _VERSION_RE.sub("", tail)
        if stripped and stripped != tail:
            aliases.append(stripped)
    return aliases


def _apply_derived_views(spec: ModelSpec) -> None:
    """Project one spec onto the five legacy dict views — the only writer of them."""
    MODELS[spec.id] = spec.name
    CONTEXT_LIMITS[spec.id] = spec.context_length
    BACKENDS[spec.id] = spec.runtime
    MODEL_PROVIDERS[spec.id] = spec.provider
    if spec.price_input is not None or spec.price_output is not None:
        TOKEN_PRICES[spec.id] = _token_prices_for(spec)


def register_model(spec: ModelSpec, *, replace: bool = False) -> None:
    """Register one explicit provider/model/runtime route and legacy lookup views."""
    if not spec.id:
        raise ValueError("model id must not be empty")
    if spec.id in RETIRED_SELECTABLE_MODEL_IDS:
        raise ValueError(f"model '{spec.id}' is retired and cannot be registered for selection")
    if not spec.provider or spec.provider == "unknown":
        raise ValueError(f"model '{spec.id}' must declare an explicit provider")
    from app.runtime_registry import get_runtime
    get_runtime(spec.runtime)
    if spec.runtime not in PROVIDER_METADATA:
        raise ValueError(
            f"model '{spec.id}' uses runtime '{spec.runtime}' without provider metadata"
        )
    if spec.provider not in PROVIDER_METADATA[spec.runtime].model_providers:
        allowed = ", ".join(PROVIDER_METADATA[spec.runtime].model_providers) or "(none)"
        raise ValueError(
            f"model '{spec.id}' provider '{spec.provider}' is not registered for "
            f"runtime '{spec.runtime}'; registered providers: {allowed}"
        )
    if spec.id in MODEL_SPECS and not replace:
        raise ValueError(f"model '{spec.id}' is already registered")
    MODEL_SPECS[spec.id] = spec
    _apply_derived_views(spec)


# Маршруты, отказавшие в НАШЕЙ пробе (#V-581, повторный прогон 17.09.2026): каталог
# провайдера продолжает обещать инструменты, но воркер на них не работает. Каждая строка —
# наблюдение, а не мнение; появится противоположный замер — снимать по одной, не списком.
BLOCKED_HARNESS_ROUTES: dict[str, str] = {
    "local/qwen3.5-35b-a3b-heretic:free": "отключено решением владельца (09.11.2026)",
    "thinkingmachines/inkling:free": "HTTP 403: маршрут открыт только в харнесах провайдера",
    "thinkingmachines/inkling-small:free": "HTTP 403: маршрут открыт только в харнесах провайдера",
    "poolside/laguna-s-2.1:free": "HTTP 429 в обоих прогонах пробы",
    "poolside/laguna-xs-2.1:free": "HTTP 429 в обоих прогонах пробы",
    "google/gemma-4-31b-it:free": "HTTP 429 в обоих прогонах пробы",
    "nex-agi/nex-n2.5-mini:free": "таймаут чтения 90 с в обоих прогонах",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free": "инструмент не вызывается вовсе",
    "inclusionai/ling-3.0-flash-vl:free": "вызывает инструмент и игнорирует его результат",
}


# Платные маршруты OpenRouter, открытые владельцем поимённо: деньги за них списываются с
# баланса OpenRouter, а не с подписки. Каждый новый маршрут — только по его слову
# («да эту модель отпусти», 01.10.2026: DeepSeek V4.1 Flash для экспериментов с оркестраторами).
PAID_HARNESS_ROUTES: frozenset[str] = frozenset({
    "deepseek/deepseek-v4.1-flash",
    "deepseek/deepseek-v4.1-flash-1017",
    "deepseek/deepseek-v4.1-flash-1214",
    "z-ai/glm-5.3",
    "z-ai/glm-5.3-flash",
})


def harness_route_allowed(model_id: str) -> bool:
    return model_id.endswith(":free") or model_id in PAID_HARNESS_ROUTES


def validate_harness_model_spec(spec: ModelSpec) -> None:
    """Production admission for Orchestra's OpenRouter runtime.

    Decided on the provider's own catalog record, never on our copy of it: a route that
    lost tool support or vanished upstream must be refused even while our spec still
    claims otherwise, or the staleness is only discovered by a burnt worker turn (#V-581).
    Zero token prices are not proof of a free route: request/song/image prices can live
    outside those fields. The `:free` suffix is the provider's explicit routing contract.
    Tool support is mandatory because Harness is an agent runtime, not a chat wrapper.
    """
    if spec.runtime != "harness":
        raise ValueError(f"model '{spec.id}' is not a harness model")
    if spec.provider == "gemini-web":
        from app.gemini_web_auth import gemini_web_readiness
        if spec.id not in {f"gemini-web/{raw}" for raw in _GEMINI_WEB_MODELS}:
            raise ValueError("Unsupported Gemini Web model")
        readiness = gemini_web_readiness()
        if not readiness["ready"]:
            raise ValueError(readiness["reason"])
        return
    if spec.provider == "gigachat":
        if spec.id not in {"GigaChat-2", "GigaChat-2-Pro", "GigaChat-2-Max", "GigaChat-3-Lightning", "GigaChat-3-Pro", "GigaChat-3-Ultra"}:
            raise ValueError(f"unsupported GigaChat model '{spec.id}'")
        return
    if spec.id in BLOCKED_HARNESS_ROUTES:
        raise ValueError(
            f"harness model '{spec.id}' заблокирован по результатам нашей пробы: "
            f"{BLOCKED_HARNESS_ROUTES[spec.id]}"
        )
    if spec.id in FREE_POOL_MODEL_IDS:
        from app.harness.free_pool import CLOUD_FREE_PROVIDERS, cloud_provider_api_key, upstream_model_name

        prefix, _ = upstream_model_name(spec.id)
        if prefix in CLOUD_FREE_PROVIDERS and not cloud_provider_api_key(prefix):
            raise ValueError(
                f"free cloud model '{spec.id}' requires API key ({CLOUD_FREE_PROVIDERS[prefix]['key_envs']})"
            )
        return
    if not harness_route_allowed(spec.id):
        raise ValueError(
            f"harness model '{spec.id}' is not an exact :free route; "
            "unsuffixed previews and paid routes are blocked unless the owner listed them "
            "in PAID_HARNESS_ROUTES"
        )
    from app.model_catalog import harness_capable, live_catalog_entry

    live = live_catalog_entry(spec.id)
    if live is None:
        raise ValueError(
            f"harness model '{spec.id}' is not in the OpenRouter catalog we fetched; "
            "refresh the Models catalog screen"
        )
    if not harness_capable(live):
        raise ValueError(
            f"harness model '{spec.id}' does not advertise tool support "
            "in OpenRouter's own catalog"
        )
    if not live.get("available", True):
        raise ValueError(f"harness model '{spec.id}' is no longer available on OpenRouter")


def unregister_model(model_id: str) -> None:
    MODEL_SPECS.pop(model_id, None)
    MODELS.pop(model_id, None)
    CONTEXT_LIMITS.pop(model_id, None)
    BACKENDS.pop(model_id, None)
    MODEL_PROVIDERS.pop(model_id, None)
    TOKEN_PRICES.pop(model_id, None)


def get_model_spec(model_id: str) -> ModelSpec:
    """Return an explicit selectable or persisted-session compatibility route."""
    if model_id in MODEL_SPECS:
        return MODEL_SPECS[model_id]
    if model_id in COMPAT_MODEL_SPECS:
        return COMPAT_MODEL_SPECS[model_id]
    registered = ", ".join(sorted(MODEL_SPECS)) or "(none)"
    compatibility = ", ".join(sorted(COMPAT_MODEL_SPECS))
    raise ValueError(
        f"unknown model '{model_id}'; registered models: {registered}; "
        f"persisted-session compatibility routes: {compatibility}"
    )


# ── Availability flags (two levels, #366) ──────────────────────────────────────
# Overlay over the registry: flags only gate entry points (dashboard list, agent
# spawn, change-model). They NEVER unregister a model, so a live session on a
# disabled model keeps resolving, resuming, and costing correctly.

MODEL_FLAGS_KV_KEY = "model_flags"
DISABLED_PROVIDERS_KV_KEY = "disabled_providers"


def normalize_provider_key(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    return {
        "claude": "claude", "anthropic": "claude", "anthropic_fable": "claude",
        "codex": "codex", "openai": "codex", "codex_spark": "codex",
        "grok": "grok", "xai": "grok",
        "antigravity": "antigravity", "agy": "antigravity",
        "google-antigravity": "antigravity",
        "antigravity_gemini": "antigravity", "antigravity_3p": "antigravity",
        "harness": "harness", "openrouter": "harness", "hub": "hub",
    }.get(value.strip().lower())


def _disabled_providers_file() -> Path:
    from app import db

    override = os.environ.get("ORCHESTRA_DISABLED_PROVIDERS_FILE")
    return Path(override) if override else db.DB_PATH.parent / "disabled_providers.json"


def list_disabled_providers() -> list[str]:
    from app.db import kv_get

    values = os.environ.get("ORCHESTRA_DISABLED_PROVIDERS", "").split(",")
    path = _disabled_providers_file()
    stored: object = []
    loaded_from_file = False
    if path.exists():
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                stored = stored.get(DISABLED_PROVIDERS_KV_KEY, [])
            loaded_from_file = isinstance(stored, list)
        except (OSError, ValueError):
            stored = []
    if not loaded_from_file:
        try:
            kv_stored = json.loads(kv_get(DISABLED_PROVIDERS_KV_KEY, "[]"))
            if isinstance(kv_stored, list):
                stored = kv_stored
        except (OSError, ValueError, sqlite3.OperationalError):
            stored = []
    if isinstance(stored, list):
        values.extend(stored)
    return sorted({key for value in values if (key := normalize_provider_key(value))})


_DISABLED_PROVIDERS_LOCK = threading.RLock()


@contextlib.contextmanager
def _disabled_state_lock():
    """Process + inter-process lock shared by every disabled/ban latch file."""
    import fcntl

    with _DISABLED_PROVIDERS_LOCK:
        path = _disabled_providers_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_suffix(path.suffix + ".lock")
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)


def _atomic_write_json(path: Path, payload: object) -> None:
    import tempfile

    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def set_provider_disabled(provider: str, disabled: bool) -> list[str]:
    from app.db import kv_set

    key = normalize_provider_key(provider)
    if key is None:
        raise ValueError(f"unknown provider {provider!r}")
    with _disabled_state_lock():
        path = _disabled_providers_file()
        current = set(list_disabled_providers())
        if disabled:
            current.add(key)
        else:
            current.discard(key)
        updated = sorted(current)
        _atomic_write_json(path, {DISABLED_PROVIDERS_KV_KEY: updated})
        try:
            kv_set(DISABLED_PROVIDERS_KV_KEY, json.dumps(updated))
        except sqlite3.OperationalError:
            pass
        return updated


# Isolated Claude profile latches (`claude-profile:<id>`) live in a sibling file of
# disabled_providers.json, written under the same lock with the same atomic
# fsync+replace discipline. A separate file keeps the personal provider list and its
# frozen format untouched: a profile ban can never re-enable or disable personal Claude.
DISABLED_CLAUDE_PROFILES_KV_KEY = "disabled_claude_profiles"
_CLAUDE_PROFILE_LATCH_RE = re.compile(r"^claude-profile:[a-z0-9][a-z0-9_-]{0,31}$")


def _claude_profile_latches_file() -> Path:
    return _disabled_providers_file().with_name("disabled_claude_profiles.json")


def _persisted_claude_profile_latches() -> tuple[set[str], bool]:
    return _persisted_latches(
        _claude_profile_latches_file(), DISABLED_CLAUDE_PROFILES_KV_KEY, _CLAUDE_PROFILE_LATCH_RE,
    )


def _persisted_latches(path: Path, kv_key: str, pattern: re.Pattern) -> tuple[set[str], bool]:
    """File first (authoritative when valid), then the SQLite mirror.

    A corrupt file with no readable mirror is reported unreadable so callers fail closed.
    An absent mirror row is "no mirror", not "mirror says nothing is latched".
    """
    from app.db import kv_get

    stored: object = None
    file_corrupt = False
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            stored = data.get(kv_key) if isinstance(data, dict) else None
            if not isinstance(stored, list):
                stored, file_corrupt = None, True
        except (OSError, ValueError):
            file_corrupt = True
    if stored is None:
        try:
            raw = kv_get(kv_key, "")
            if not raw and not file_corrupt:
                raw = "[]"
            kv_stored = json.loads(raw) if raw else None
            stored = kv_stored if isinstance(kv_stored, list) else None
        except (OSError, ValueError, sqlite3.OperationalError):
            stored = None
        if stored is None:
            if file_corrupt:
                return set(), False
            stored = []
    return {item for item in stored if isinstance(item, str) and pattern.fullmatch(item)}, True


def list_claude_profile_latches() -> tuple[list[str], bool]:
    """Return (latch keys, readable). Env `ORCHESTRA_DISABLED_CLAUDE_PROFILES=a,b` adds latches."""
    keys, readable = _persisted_claude_profile_latches()
    for raw in os.environ.get("ORCHESTRA_DISABLED_CLAUDE_PROFILES", "").split(","):
        token = raw.strip().lower()
        if token:
            key = token if token.startswith("claude-profile:") else f"claude-profile:{token}"
            if _CLAUDE_PROFILE_LATCH_RE.fullmatch(key):
                keys.add(key)
    return sorted(keys), readable


def set_claude_profile_latch(latch_key: str, disabled: bool) -> list[str]:
    from app.db import kv_set

    if not isinstance(latch_key, str) or not _CLAUDE_PROFILE_LATCH_RE.fullmatch(latch_key):
        raise ValueError("invalid isolated Claude profile latch key")
    with _disabled_state_lock():
        path = _claude_profile_latches_file()
        persisted, _readable = _persisted_claude_profile_latches()
        if disabled:
            persisted.add(latch_key)
        else:
            persisted.discard(latch_key)
        updated = sorted(persisted)
        _atomic_write_json(path, {DISABLED_CLAUDE_PROFILES_KV_KEY: updated})
        try:
            kv_set(DISABLED_CLAUDE_PROFILES_KV_KEY, json.dumps(updated))
        except sqlite3.OperationalError:
            pass
        return updated


# Isolated provider-account latches (`account:<id>`, app/provider_accounts.py) use a
# third sibling file under the same lock and atomic write discipline. Each account also
# gets a spawner latch `account-latches/<id>.json` in the `disabled_providers` format so
# the Antigravity IPC launcher enforces that account's ban without reading (or
# writing) the personal provider list.
DISABLED_PROVIDER_ACCOUNTS_KV_KEY = "disabled_provider_accounts"
_PROVIDER_ACCOUNT_LATCH_RE = re.compile(r"^account:[a-z0-9][a-z0-9_-]{0,31}$")


def _provider_account_latches_file() -> Path:
    return _disabled_providers_file().with_name("disabled_provider_accounts.json")


def list_provider_account_latches() -> tuple[list[str], bool]:
    """Return (latch keys, readable). Env `ORCHESTRA_DISABLED_PROVIDER_ACCOUNTS=a,b` adds latches."""
    keys, readable = _persisted_latches(
        _provider_account_latches_file(), DISABLED_PROVIDER_ACCOUNTS_KV_KEY, _PROVIDER_ACCOUNT_LATCH_RE,
    )
    for raw in os.environ.get("ORCHESTRA_DISABLED_PROVIDER_ACCOUNTS", "").split(","):
        token = raw.strip().lower()
        if token:
            key = token if token.startswith("account:") else f"account:{token}"
            if _PROVIDER_ACCOUNT_LATCH_RE.fullmatch(key):
                keys.add(key)
    return sorted(keys), readable


def write_account_spawner_latch(account_id: str, provider: str, disabled: bool) -> Path:
    """Atomically write `account-latches/<id>.json` (0600 file in a 0700 directory)."""
    from app.provider_accounts import account_latch_file

    path = account_latch_file(account_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    if path.is_symlink():
        raise ValueError("account spawner latch must not be a symlink")
    items = [provider] if disabled else []
    _atomic_write_json(path, {DISABLED_PROVIDERS_KV_KEY: items})
    return path


def set_provider_account_latch(latch_key: str, disabled: bool) -> list[str]:
    from app.db import kv_set

    if not isinstance(latch_key, str) or not _PROVIDER_ACCOUNT_LATCH_RE.fullmatch(latch_key):
        raise ValueError("invalid isolated provider account latch key")
    account_id = latch_key.removeprefix("account:")
    with _disabled_state_lock():
        path = _provider_account_latches_file()
        persisted, _readable = _persisted_latches(
            path, DISABLED_PROVIDER_ACCOUNTS_KV_KEY, _PROVIDER_ACCOUNT_LATCH_RE,
        )
        if disabled:
            persisted.add(latch_key)
        else:
            persisted.discard(latch_key)
        updated = sorted(persisted)
        _atomic_write_json(path, {DISABLED_PROVIDER_ACCOUNTS_KV_KEY: updated})
        try:
            kv_set(DISABLED_PROVIDER_ACCOUNTS_KV_KEY, json.dumps(updated))
        except sqlite3.OperationalError:
            pass
    try:
        from app.provider_accounts import get_provider_account

        account = get_provider_account(account_id)
        write_account_spawner_latch(
            account_id, account.provider if account is not None else "antigravity", disabled,
        )
    except (OSError, ValueError) as exc:
        # The authoritative latch above is written; every spawn re-syncs this file and
        # refuses to start when it cannot.
        logger.error("Account spawner latch write failed for %s: %s", latch_key, type(exc).__name__)
    return updated


def is_provider_disabled(provider_or_runtime: str | None) -> bool:
    key = normalize_provider_key(provider_or_runtime)
    return key is not None and key in list_disabled_providers()


def _load_model_flags() -> dict:
    from app.db import kv_get

    try:
        data = json.loads(kv_get(MODEL_FLAGS_KV_KEY, "{}"))
    except json.JSONDecodeError:
        return {}
    except sqlite3.OperationalError:
        # No kv table (e.g. a test DB created before init_db) = no stored state
        # = pure defaults; never let availability checks hard-fail on it.
        return {}
    return data if isinstance(data, dict) else {}


def get_model_flags(model_id: str, *, scope: str | None = None) -> dict[str, bool]:
    """Dashboard/agents visibility; manifest models default to both-true, catalog
    models registered later default to both-false until the user enables them.

    With ``scope``, a provider-account scope pin (`scope_policies`) that refuses the
    route turns both levels off for that scope; without it nothing changes.
    """
    flags = _model_flags(model_id)
    spec = MODEL_SPECS.get(model_id)
    if scope and spec and spec.provider_account and spec.runtime == "codex":
        from app.provider_accounts import account_scope_allowed, get_provider_account

        account = get_provider_account(spec.provider_account)
        if account is None or not account_scope_allowed(account, scope):
            return {"dashboard": False, "agents": False}
    if scope and (flags["dashboard"] or flags["agents"]) and scope_policy_refusal(model_id, scope):
        return {"dashboard": False, "agents": False}
    return flags


def _is_legacy_claude55(model_id: str) -> bool:
    """Keep 5.5 registered for recovery and accounting, including isolated profiles."""
    model_id = ALIASES.get(model_id, model_id)
    spec = MODEL_SPECS.get(model_id)
    if spec is not None and spec.claude_profile is not None:
        return spec.underlying_model in LEGACY_CLAUDE55_IDS
    return model_id in {HUB_OPUS55_MODEL, HUB_SONNET55_MODEL} or model_id in LEGACY_CLAUDE55_IDS


@dataclass(frozen=True)
class DisplayProviders:
    disabled: tuple[str, ...]
    disabled_profiles: frozenset[str]
    disabled_accounts: frozenset[str]


@dataclass(frozen=True)
class ModelDisplaySnapshot:
    """Effective unscoped flags for one list response. Never used for admission."""

    flags: Mapping[str, Mapping[str, bool]]
    providers: DisplayProviders


def model_display_snapshot() -> ModelDisplaySnapshot:
    from app.claude_profiles import is_claude_profile_disabled
    from app.provider_accounts import is_provider_account_disabled

    stored = _load_model_flags()
    # Read each isolated latch through its owner, including process bans and
    # fail-closed handling. Claude profiles also carry a provider account ID.
    profiles = {s.claude_profile for s in MODEL_SPECS.values() if s.claude_profile is not None}
    accounts = {
        s.provider_account for s in MODEL_SPECS.values()
        if s.claude_profile is None and s.provider_account is not None
    }
    providers = DisplayProviders(
        disabled=tuple(list_disabled_providers()),
        disabled_profiles=frozenset(pid for pid in profiles if is_claude_profile_disabled(pid)),
        disabled_accounts=frozenset(aid for aid in accounts if is_provider_account_disabled(aid)),
    )
    flags = {
        mid: MappingProxyType(_model_flags(mid, stored_flags=stored, providers=providers))
        for mid in MODEL_SPECS
    }
    return ModelDisplaySnapshot(MappingProxyType(flags), providers)


def model_provider_disabled(spec: ModelSpec, providers: DisplayProviders | None = None) -> bool:
    """Isolated accounts answer to their own latch, never the personal provider one."""
    if spec.claude_profile is not None:
        if providers is not None:
            return spec.claude_profile in providers.disabled_profiles
        from app.claude_profiles import is_claude_profile_disabled

        return is_claude_profile_disabled(spec.claude_profile)
    if spec.provider_account is not None:
        if providers is not None:
            return spec.provider_account in providers.disabled_accounts
        from app.provider_accounts import is_provider_account_disabled

        return is_provider_account_disabled(spec.provider_account)
    if providers is not None:
        return any(normalize_provider_key(key) in providers.disabled for key in (spec.runtime, spec.provider))
    return is_provider_disabled(spec.runtime) or is_provider_disabled(spec.provider)


def _model_flags(
    model_id: str, *, stored_flags: dict | None = None, providers: DisplayProviders | None = None,
) -> dict[str, bool]:
    # A persisted opt-in cannot restore a historical model to new selections.
    if _is_legacy_claude55(model_id):
        return {"dashboard": False, "agents": False}
    spec = MODEL_SPECS.get(model_id)
    manifest = next(
        (spec for spec in (*SELECTABLE_MODEL_SPECS, *FREE_POOL_MODEL_SPECS) if spec.id == model_id),
        None,
    )
    if stored_flags is None:
        stored_flags = _load_model_flags()
    stored = stored_flags.get(model_id) or {}
    if spec is not None and spec.claude_profile is not None:
        # Isolated profiles are governed by their own latch and config ceiling, never
        # by the personal `claude` provider latch; stored flags can only narrow them.
        from app.claude_profiles import get_claude_profile

        profile = get_claude_profile(spec.claude_profile)
        if profile is None or model_provider_disabled(spec, providers):
            return {"dashboard": False, "agents": False}
        return {
            "dashboard": profile.allow_dashboard and bool(stored.get("dashboard", True)),
            "agents": (
                profile.allow_agents
                and model_id not in MANUAL_ONLY_MODEL_IDS
                and bool(stored.get("agents", True))
            ),
        }
    if spec is not None and spec.provider_account is not None:
        # Isolated provider account (e.g. Antigravity): own latch and config ceiling,
        # never the personal `antigravity` provider latch; stored flags only narrow.
        from app.provider_accounts import get_provider_account

        account = get_provider_account(spec.provider_account)
        if (account is None or not account.runtime_supported
                or model_provider_disabled(spec, providers)):
            return {"dashboard": False, "agents": False}
        return {
            "dashboard": account.allow_dashboard and bool(stored.get("dashboard", True)),
            "agents": (
                account.allow_agents
                and model_id not in MANUAL_ONLY_MODEL_IDS
                and bool(stored.get("agents", True))
            ),
        }
    if model_id in BLOCKED_HARNESS_ROUTES or (
        spec is not None and model_provider_disabled(spec, providers)
    ):
        return {"dashboard": False, "agents": False}
    return {
        "dashboard": bool(stored.get(
            "dashboard", manifest.default_dashboard if manifest is not None else False
        )),
        "agents": model_id not in MANUAL_ONLY_MODEL_IDS and bool(stored.get(
            "agents", manifest.default_agents if manifest is not None else False
        )),
    }


def set_model_flags(
    model_id: str, *, dashboard: bool | None = None, agents: bool | None = None
) -> dict[str, bool]:
    if model_id not in MODEL_SPECS:
        raise ValueError(f"unknown model '{model_id}'")
    from app.db import kv_set

    flags_store = _load_model_flags()
    entry = flags_store.get(model_id) or {}
    if _is_legacy_claude55(model_id):
        entry = {"dashboard": False, "agents": False}
    else:
        if dashboard is not None:
            entry["dashboard"] = bool(dashboard)
        if agents is not None:
            entry["agents"] = bool(agents) and model_id not in MANUAL_ONLY_MODEL_IDS
    flags_store[model_id] = entry
    kv_set(MODEL_FLAGS_KV_KEY, json.dumps(flags_store))
    return get_model_flags(model_id)


_HUB_CLAUDE_HINT = (
    "Both model='hubopus' (high effort) and model='hubsonnet' (high) require a designated studio "
    "project. Direct owner orders and Triplet/Quartet councils "
    "cannot override studio scope, deny_hub, Direct Relay or quota checks. "
    "Reserve Hub Opus for specialist tasks. Keep routine work on ordinary routes. "
)


def hub_alternative_hint(model_id: str | None = None) -> str:
    """Hint for orchestrators whose spawn/delivery is held by a quota gate: the hub pool
    has its own quota. Empty when the hub is not configured here or the model is not gated."""
    from app.backend_hub import hub_configured

    if hub_configured() is not None:
        return ""
    if model_id:
        try:
            runtime = get_model_spec(resolve_model(model_id)).runtime
        except ValueError:
            return ""
        if runtime not in ("claude", "codex", "antigravity"):
            return ""
    return ("The Relay Hub pool has its own quota: ordinary workers may use "
            "model='hubneon', model='hubhelium', model='hubsol' or model='hubastra' (high). "
            f"{_HUB_CLAUDE_HINT}"
            "Select the route explicitly; if unavailable, report the blocker or wait; "
            "no automatic model or API fallback.")


AGENT_HUB_ROUTE_RULE = "agent_workers_require_hub"
LOCAL_LUNA_MODEL = "gpt-6-luna"
HUB_SOL_ONLY_RULE = "hub_workers_require_sol"
HUB_ORCHESTRATOR_DIRECT_REQUIRED_RULE = "hub_orchestrator_requires_direct_relay"
HUB_SOL_MODEL = "hub-gpt-6.2-sol"
HUB_NEON_MODEL = "hub-gemini-4-neon"
HUB_NEON_XHIGH = "gemini-4-neon-xhigh"
HUB_HYDROGEN_MODEL = "hub-gemini-4-hydrogen"
_STUDIO_HUB_MODELS = HUB_OPUS_MODELS | {HUB_SONNET55_MODEL, HUB_SONNET56_MODEL}
HUB_ASTRA_MODEL = "hub-gpt-6.3-astra"
HUB_ASTRA62_MODEL = "hub-gpt-6.2-astra"
HUB_ASTRA63_MODEL = HUB_ASTRA_MODEL
HUB_LUNA_MODEL = "hub-gpt-6-luna"
HUB_GROK_MODEL = "hub-grok-4.7"
NATIVE_CODEX_AGENT_MODELS = frozenset({
    "gpt-6.2-astra",
    "gpt-6.3-astra",
    "gpt-6-luna",
    "gpt-5.3-codex-spark",
})
ALLOWED_HUB_WORKER_MODELS = frozenset({
    *HUB_CLAUDE56_MODELS,
    HUB_OPUS55_MODEL, HUB_SONNET55_MODEL, HUB_NEON_MODEL, HUB_HYDROGEN_MODEL, HUB_HELIUM_MODEL,
    HUB_SOL_MODEL, HUB_ASTRA_MODEL, HUB_ASTRA62_MODEL, HUB_GROK_MODEL,
})
HUB_SPECIALIST_ROLE = "specialist"


def hub_worker_context(worker) -> dict:
    """Read existing session identity; text, names and reasons grant no admission."""
    keys = ("role", "pipeline", "scope", "task_id")
    if isinstance(worker, Mapping):
        return {key: worker.get(key, "") for key in keys}
    return {key: getattr(worker, key, "") for key in keys}


def studio_path_tokens() -> frozenset[str]:
    """Operator-configured path components, read afresh for each admission."""
    raw = os.environ.get("ORCHESTRA_STUDIO_PATH_TOKENS", "")
    tokens = (part.strip().lower() for part in raw.split(","))
    return frozenset(token for token in tokens if token not in {"", ".", "..", "*", "/"})


def is_studio_scope(scope: str) -> bool:
    """Require a complete path component or an explicit boolean on this project."""
    if not scope or not str(scope).strip():
        return False
    try:
        path = Path(os.path.realpath(scope))
    except (OSError, ValueError, TypeError):
        return False
    tokens = studio_path_tokens()
    if any(part.lower() in tokens for part in path.parts):
        return True
    from app.hub_workspace import project_entry

    entry = project_entry(str(path))
    return entry.get("studio") is True or entry.get("allow_hub_claude") is True


def _check_project_model_paths(model: str, scope: str, repo_path: str) -> str:
    """Enforce retirement and account policies on both paths, including in stdio."""
    _ensure_model_not_retired(model)
    normalized = model.lower().strip()
    model_id = ALIASES.get(normalized, normalized)
    spec = MODEL_SPECS.get(model_id)
    paths = (repo_path, scope) if repo_path and repo_path != scope else (scope,)
    for path in paths:
        enforce_scope_policy(model, path)
        if spec and spec.provider_account and spec.runtime == "codex":
            ensure_provider_account_admitted(spec, surface="project", scope=path)
    return model_id


def _check_project_runtime(model_id: str, scope: str) -> None:
    if model_id in _STUDIO_HUB_MODELS and not is_studio_scope(scope):
        raise ValueError(f"{model_id} requires a designated studio project")
    if model_id in HUB_CLAUDE56_MODELS:
        execution_backend_for_model(model_id)  # Reject before allocating a worker or changing models.


def ensure_project_model_allowed(model: str, scope: str, *, repo_path: str = "") -> None:
    """Check studio membership on the project and account policies on both paths."""
    model_id = _check_project_model_paths(model, scope, repo_path)
    _check_project_runtime(model_id, scope)


def ensure_hub_orchestrator_allowed(
    model: str, *, is_orchestrator: bool = False, role: str = "",
) -> None:
    """Orchestrators may use hub-* models only when direct relay is enabled for that provider.

    Without direct relay, hub-* executes on the remote T3 HubBackend without native Orchestra
    MCP tools, so orchestrators remain forbidden. When `is_hub_direct_enabled(model_id)` is True,
    the orchestrator runs locally against the relay with native MCP tools and hub-* quota.
    """
    from app.prompting import is_orchestrator_role

    if not (is_orchestrator or is_orchestrator_role(role)):
        return
    normalized = model.lower().strip()
    model_id = ALIASES.get(normalized, model.strip())
    spec = MODEL_SPECS.get(model_id) or COMPAT_MODEL_SPECS.get(model_id)
    if spec is None:
        spec = MODEL_SPECS.get(normalized) or COMPAT_MODEL_SPECS.get(normalized)
        if spec is not None:
            model_id = spec.id
    is_hub = normalized.startswith("hub-") or model_id.lower().startswith("hub-") or (
        spec is not None and spec.runtime == "hub"
    )
    if not is_hub:
        return
    from app.hub_relay import is_hub_direct_enabled

    if not is_hub_direct_enabled(model_id):
        raise ValueError(
            f"{HUB_ORCHESTRATOR_DIRECT_REQUIRED_RULE}: orchestrator model '{model}' "
            "requires direct relay to be enabled for its provider "
            "(ORCHESTRA_HUB_DIRECT_PROVIDERS)"
        )


def ensure_hub_worker_allowed(
    model: str, *, role: str = "", pipeline: str = "", scope: str = "", task_id: str = "",
    repo_path: str = "",
) -> None:
    """Canonical hub routing admission, including old rows and backend recovery.

    Owner decision 2026-12-01 forbids Hub Luna and any Hub Terra routes: among Codex
    models on Relay Hub, only Sol and Astra are admitted alongside Hub Gemini and
    Hub Claude routes in ALLOWED_HUB_WORKER_MODELS. Other Hub routes stay closed
    regardless of catalog flags or reasons. Native routing, manual native orchestrators
    and explicitly local Luna keep their own guards.
    This pure check never rewrites a model, thread, queue or recovery latch.
    """
    ensure_project_model_allowed(model, scope, repo_path=repo_path)
    _check_hub_worker_allowlist(model)


def _check_hub_worker_allowlist(model: str) -> None:
    normalized = model.lower().strip()
    model_id = ALIASES.get(normalized, model.strip())
    # Registry validity for native/opaque runtime identities belongs to their
    # existing admission/runtime owners, not this Hub-only policy. Unknown Hub
    # identities still fail closed; a future Hub spec need not use the prefix.
    spec = MODEL_SPECS.get(model_id) or COMPAT_MODEL_SPECS.get(model_id)
    if spec is None:
        spec = MODEL_SPECS.get(normalized) or COMPAT_MODEL_SPECS.get(normalized)
        if spec is not None:
            model_id = spec.id
    is_hub = normalized.startswith("hub-") or model_id.lower().startswith("hub-") or (
        spec is not None and spec.runtime == "hub"
    )
    if is_hub and model_id not in ALLOWED_HUB_WORKER_MODELS:
        raise ValueError(
            f"{HUB_SOL_ONLY_RULE}: hub worker model '{model}' is forbidden in every scope; "
            f"use hubneon, hubhelium, hubsol, hubastra or hubgrok. {_HUB_CLAUDE_HINT}"
            "model_reason and catalog flags do not grant an exception. If the selected "
            "route is at capacity or unavailable, report the blocker or wait; do not "
            "automatically fall back to another model, native workers or API credits. "
            "Existing work and history are retained; model changes require explicit action."
        )


def ensure_spawn_allowed(
    model_id: str, *, billing: str = "subscription", model_reason: str = "",
    role: str = "", pipeline: str = "", scope: str = "", task_id: str = "",
) -> None:
    """Gate agent dispatch; explicit Claude API-credit tasks retain their own admission.

    Owner routing decision, 2026-10-29: ordinary workers use the hub. This is
    independent of stored catalog flags and keeps native manual selection intact.
    The Hub allowlist guard also applies before persisted hub recovery submits work.
    Billing is supplied only by opt-in eval callers;
    worker spawn and agent model changes use the subscription default.

    Owner decision, 2026-10-31: the one native exception is local GPT-6 Luna for
    explicitly local work. It is admitted only with a
    non-empty model_reason naming the local-processing constraint; every other native
    route stays refused and the catalog flag, quota and role guards still apply.
    Owner decision, 2026-11-04: company records and KB, including Seedon, are
    authorized Hub inputs and do not require this native exception.
    Owner decision, 2026-11-18: the sixteen exact local g1-pro Gemini IDs and six
    local Claude 5.5 IDs may serve event-driven workers in all VPS projects. Catalog flags and all provider/project/quota/
    provenance guards remain independent; no other native route is admitted.
    """
    _ensure_model_not_retired(model_id)
    spec = get_model_spec(model_id)
    enforce_scope_policy(spec.id, scope)
    if spec.provider_account is not None and spec.claude_profile is None:
        # Isolated provider account: own latch, allow_agents/allowed_scopes policy,
        # admitted without AGENT_HUB_ROUTE_RULE (it is not the personal subscription)
        # and never with API-credit billing.
        ensure_provider_account_admitted(spec, surface="agents", scope=scope)
        if billing != "subscription":
            raise ValueError(
                f"model {model_id!r} belongs to an isolated provider account; "
                "billing must be 'subscription'"
            )
        ensure_hub_worker_allowed(model_id, role=role, pipeline=pipeline, scope=scope, task_id=task_id)
        if not get_model_flags(model_id)["agents"]:
            raise ValueError(
                f"model '{model_id}' is disabled for agents — re-enable it in the "
                "Models catalog screen"
            )
        return
    if spec.claude_profile is not None:
        # Isolated profile: own latch, own allow_agents/allowed_scopes policy. It is
        # admitted without AGENT_HUB_ROUTE_RULE (it is not the personal subscription)
        # and never with API-credit billing.
        ensure_claude_profile_admitted(spec, surface="agents", scope=scope)
        if billing != "subscription":
            raise ValueError(
                f"model {model_id!r} belongs to an isolated Claude profile; "
                "billing must be 'subscription'"
            )
        ensure_hub_worker_allowed(model_id, role=role, pipeline=pipeline, scope=scope, task_id=task_id)
        if not get_model_flags(model_id)["agents"]:
            raise ValueError(
                f"model '{model_id}' is disabled for agents — re-enable it in the "
                "Models catalog screen"
            )
        return
    if is_provider_disabled(spec.runtime) or is_provider_disabled(spec.provider):
        raise ValueError(
            f"model {model_id!r} is disabled because provider {spec.runtime!r} "
            "is locally disabled (dashboard / agents)"
        )
    ensure_hub_worker_allowed(model_id, role=role, pipeline=pipeline, scope=scope, task_id=task_id)
    if not isinstance(billing, str) or billing not in {"subscription", "api_credit"}:
        raise ValueError("billing must be 'subscription' or 'api_credit'")
    if billing == "api_credit":
        if spec.runtime != "claude":
            raise ValueError("billing='api_credit' requires a Claude model")
    elif (
        spec.runtime != "hub"
        and model_id not in FREE_POOL_MODEL_IDS
        and model_id not in PAID_HARNESS_ROUTES
        and model_id not in ANTIGRAVITY_G1_AGENT_MODELS
        and model_id not in NATIVE_CODEX_AGENT_MODELS
        and not (
            model_id == LOCAL_LUNA_MODEL and isinstance(model_reason, str) and model_reason.strip()
        )
    ):
        raise ValueError(
            f"{AGENT_HUB_ROUTE_RULE}: model '{model_id}' is disabled for agents on "
            "subscription routes; use hubsol, hubastra, hubneon or hubhelium for Hub work. "
            "Native exceptions include the exact g1-pro worker allowlist "
            "(e.g. agy-helium-medium, agy-helium, agy-flash and local Claude 5.5 routes) and model='luna' for explicitly local "
            "work with a non-empty model_reason "
            "naming the local-processing constraint. If neither is possible (or this process "
            "predates the route and needs the owner's idle restart), report the "
            "blocker; do not retry the spawn, run the work yourself or fall back to "
            "another native subscription."
        )
    if model_id in FREE_POOL_MODEL_IDS or model_id in PAID_HARNESS_ROUTES:
        validate_harness_model_spec(spec)
    if spec.runtime == "hub" and execution_backend_for_model(model_id) == "hub":
        from app.backend_hub import hub_configured

        problem = hub_configured()
        if problem:
            raise ValueError(problem)
    if not get_model_flags(model_id)["agents"]:
        raise ValueError(
            f"model '{model_id}' is disabled for agents — re-enable it in the "
            "Models catalog screen"
        )


def ensure_claude_profile_admitted(spec: ModelSpec, *, surface: str, scope: str | None = None) -> None:
    """Fail-closed admission for an isolated Claude profile model.

    Checks, in order: profile configured and valid, profile not disabled in config or
    latched (`claude-profile:<id>`), the surface (`dashboard`/`agents`) allowed by the
    profile, and `allowed_scopes` (an unknown caller scope is refused when the list
    is non-empty). The personal `claude` provider latch is not consulted.
    """
    from app.claude_profiles import get_claude_profile, is_claude_profile_disabled, profile_scope_allowed

    profile_id = spec.claude_profile
    profile = get_claude_profile(profile_id)
    if profile is None:
        raise ValueError(
            f"model {spec.id!r} belongs to isolated Claude profile {profile_id!r}, "
            "which is not configured or failed validation"
        )
    if is_claude_profile_disabled(profile_id):
        raise ValueError(
            f"model {spec.id!r} is disabled because isolated Claude profile {profile_id!r} "
            "is disabled (config flag or ban latch)"
        )
    if surface == "dashboard" and not profile.allow_dashboard:
        raise ValueError(f"isolated Claude profile {profile_id!r} is not allowed on the dashboard")
    if surface == "agents" and not profile.allow_agents:
        raise ValueError(f"isolated Claude profile {profile_id!r} is not allowed for agents")
    if not profile_scope_allowed(profile, scope):
        raise ValueError(
            f"isolated Claude profile {profile_id!r} is not allowed in scope {scope or '(unknown)'!r}"
        )


def ensure_provider_account_admitted(spec: ModelSpec, *, surface: str, scope: str | None = None) -> None:
    """Fail-closed admission for an isolated (non-Claude) provider account model.

    Checks, in order: account configured, valid and runnable, its provider matches the
    model runtime, not disabled in config or latched (`account:<id>`), the surface
    allowed, and `allowed_scopes` (an unknown scope is refused when the list is
    non-empty). The personal provider latch is not consulted.
    """
    from app.provider_accounts import account_scope_allowed, get_provider_account, is_provider_account_disabled

    account_id = spec.provider_account
    account = get_provider_account(account_id)
    if account is None:
        raise ValueError(
            f"model {spec.id!r} belongs to isolated provider account {account_id!r}, "
            "which is not configured or failed validation"
        )
    if (not account.runtime_supported or account.provider != spec.runtime
            or not account.model_for_underlying(spec.underlying_model or "")):
        raise ValueError(
            f"isolated provider account {account_id!r} ({account.provider}) cannot run model {spec.id!r}"
        )
    if is_provider_account_disabled(account_id):
        raise ValueError(
            f"model {spec.id!r} is disabled because isolated provider account {account_id!r} "
            "is disabled (config flag or ban latch)"
        )
    if surface == "dashboard" and not account.allow_dashboard:
        raise ValueError(f"isolated provider account {account_id!r} is not allowed on the dashboard")
    if surface == "agents" and not account.allow_agents:
        raise ValueError(f"isolated provider account {account_id!r} is not allowed for agents")
    if not account_scope_allowed(account, scope):
        raise ValueError(
            f"isolated provider account {account_id!r} is not allowed in scope {scope or '(unknown)'!r}"
        )


def scope_policy_refusal(model_id: str, scope: str | None) -> str | None:
    """Refusal reason when a provider-account scope pin forbids ``model_id`` in ``scope``."""
    if not scope:
        return None
    from app.provider_accounts import scope_policy_for, scope_policy_violation

    if scope_policy_for(scope) is None:
        return None
    normalized = model_id.lower().strip()
    resolved = ALIASES.get(normalized, model_id.strip())
    spec = MODEL_SPECS.get(resolved) or COMPAT_MODEL_SPECS.get(resolved)
    is_hub = resolved.lower().startswith("hub-") or (spec is not None and spec.runtime == "hub")
    return scope_policy_violation(
        account_id=provider_account_for_model(resolved), is_hub=is_hub, scope=scope,
    )


def enforce_scope_policy(model_id: str, scope: str | None) -> None:
    """Fail-closed project pin: a pinned scope admits only its accounts (and, unless
    denied, personal/Hub routes). Applies to dashboard, agent and change-model gates."""
    reason = scope_policy_refusal(model_id, scope)
    if reason:
        raise ValueError(f"scope_pinned: model {model_id!r} is refused — {reason}")


def scope_gate_kwargs(model_id: str, scope: str | None) -> dict:
    """`{"scope": scope}` when required for a studio, isolated account or pinned scope.

    Other routes keep the established one-argument gate signature.
    """
    if not scope:
        return {}
    if model_id in _STUDIO_HUB_MODELS or provider_account_for_model(model_id):
        return {"scope": scope}
    from app.provider_accounts import scope_policy_for

    return {"scope": scope} if scope_policy_for(scope) is not None else {}


def ensure_dashboard_visible(model_id: str, *, scope: str | None = None) -> None:
    """Hard gate for user-side actions (UI session creation, change-model from UI)."""
    _ensure_model_not_retired(model_id)
    spec = get_model_spec(model_id)
    if spec.id in HUB_CLAUDE56_MODELS:
        ensure_project_model_allowed(spec.id, scope or "")
    else:
        enforce_scope_policy(spec.id, scope)
    if spec.provider_account is not None and spec.claude_profile is None:
        ensure_provider_account_admitted(spec, surface="dashboard", scope=scope)
        if not get_model_flags(model_id)["dashboard"]:
            raise ValueError(
                f"model '{model_id}' is hidden from the dashboard — re-enable it in "
                "the Models catalog screen"
            )
        return
    if spec.claude_profile is not None:
        ensure_claude_profile_admitted(spec, surface="dashboard", scope=scope)
        if not get_model_flags(model_id)["dashboard"]:
            raise ValueError(
                f"model '{model_id}' is hidden from the dashboard — re-enable it in "
                "the Models catalog screen"
            )
        return
    if is_provider_disabled(spec.runtime) or is_provider_disabled(spec.provider):
        raise ValueError(
            f"model {model_id!r} is disabled because provider {spec.runtime!r} "
            "is locally disabled (dashboard / agents)"
        )
    if spec.runtime == "harness":
        validate_harness_model_spec(spec)
    if not get_model_flags(model_id)["dashboard"]:
        raise ValueError(
            f"model '{model_id}' is hidden from the dashboard — re-enable it in "
            "the Models catalog screen"
        )


def _seed_model_specs() -> None:
    """Populate MODEL_SPECS and every derived view from SELECTABLE_MODEL_SPECS."""
    for spec in (*SELECTABLE_MODEL_SPECS, *FREE_POOL_MODEL_SPECS):
        if spec.id in MODEL_SPECS:
            raise ValueError(f"model '{spec.id}' is declared twice in SELECTABLE_MODEL_SPECS")
        if spec.id in COMPAT_MODEL_SPECS:
            raise ValueError(
                f"model '{spec.id}' is both selectable and a compatibility route"
            )
        MODEL_SPECS[spec.id] = spec
        _apply_derived_views(spec)
    _restore_compatibility_prices()


def _restore_compatibility_prices() -> None:
    for spec in COMPAT_MODEL_SPECS.values():
        if spec.price_input is not None or spec.price_output is not None:
            TOKEN_PRICES[spec.id] = _token_prices_for(spec)


_seed_model_specs()


# ── Isolated Claude profiles (config-driven, app/claude_profiles.py) ───────────
# Registered outside SELECTABLE_MODEL_SPECS (like FREE_POOL_MODEL_SPECS) so frozen
# tests iterating the manifest stay untouched. Canonical id `<profile_id>/<underlying>`,
# aliases `<profile_id>` → default model and `<profile_id>-<suffix>`.
CLAUDE_PROFILE_MODEL_SPECS: tuple[ModelSpec, ...] = ()
_CLAUDE_PROFILE_ALIASES: dict[str, str] = {}
CLAUDE_PROFILE_LOAD_ERRORS: tuple[str, ...] = ()


def _base_claude_spec(underlying: str) -> ModelSpec | None:
    target = ALIASES.get(underlying, underlying)
    for candidate in (underlying, target):
        for spec in (*SELECTABLE_MODEL_SPECS, *COMPAT_MODEL_SPECS.values()):
            if spec.id == candidate and spec.runtime == "claude":
                return spec
    return None


def _claude_profile_model_spec(profile, model) -> ModelSpec:
    base = _base_claude_spec(model.underlying)
    pricing = {}
    if base is not None:
        pricing = {
            "context_length": base.context_length,
            "price_input": base.price_input,
            "price_output": base.price_output,
            "cache_read_multiplier": base.cache_read_multiplier,
            "cache_write_5m_multiplier": base.cache_write_5m_multiplier,
            "cache_write_1h_multiplier": base.cache_write_1h_multiplier,
            "prompt_price_threshold": base.prompt_price_threshold,
            "prompt_over_threshold_multiplier": base.prompt_over_threshold_multiplier,
        }
    label = model.name if model.name != model.underlying or base is None else base.name
    return ModelSpec(
        id=f"{profile.profile_id}/{model.underlying}",
        name=f"{profile.display_name} · {label}",
        runtime="claude",
        provider="anthropic",
        default_dashboard=profile.allow_dashboard and model.underlying not in LEGACY_CLAUDE55_IDS,
        default_agents=profile.allow_agents and model.underlying not in LEGACY_CLAUDE55_IDS,
        claude_profile=profile.profile_id,
        underlying_model=model.underlying,
        provider_account=profile.profile_id,
        **pricing,
    )


def _claude_profile_registry_conflicts(profile, specs: list[ModelSpec], aliases: dict[str, str]) -> list[str]:
    return _account_registry_conflicts(profile.profile_id, specs, aliases, label="profile")


def _account_registry_conflicts(
    account_id: str, specs: list[ModelSpec], aliases: dict[str, str], *, label: str = "account",
) -> list[str]:
    taken_ids = set(MODEL_SPECS) | set(COMPAT_MODEL_SPECS)
    taken_prefixes = {mid.split("/", 1)[0].lower() for mid in taken_ids if "/" in mid}
    conflicts = []
    if account_id in taken_prefixes:
        conflicts.append(f"{label} id {account_id!r} collides with an existing model namespace")
    for spec in specs:
        if spec.id in taken_ids:
            conflicts.append(f"model id {spec.id!r} already registered")
    for alias in aliases:
        if alias in ALIASES or alias in taken_ids:
            conflicts.append(f"alias {alias!r} already in use")
    return conflicts


def _register_claude_profile_specs() -> None:
    for spec in CLAUDE_PROFILE_MODEL_SPECS:
        MODEL_SPECS[spec.id] = spec
        _apply_derived_views(spec)
    ALIASES.update(_CLAUDE_PROFILE_ALIASES)


def reload_claude_profile_models() -> dict:
    """(Re)load `data/claude_profiles.json` into the registry; returns a sanitized summary.

    A missing/empty file registers nothing. Invalid profiles and registry collisions
    are skipped with an error (fail-closed); they never break the built-in catalog.
    """
    global CLAUDE_PROFILE_MODEL_SPECS, _CLAUDE_PROFILE_ALIASES, CLAUDE_PROFILE_LOAD_ERRORS
    from app.claude_profiles import load_claude_profiles

    for spec in CLAUDE_PROFILE_MODEL_SPECS:
        if MODEL_SPECS.get(spec.id) is spec:
            unregister_model(spec.id)
    for alias, target in _CLAUDE_PROFILE_ALIASES.items():
        if ALIASES.get(alias) == target:
            del ALIASES[alias]
    CLAUDE_PROFILE_MODEL_SPECS = ()
    _CLAUDE_PROFILE_ALIASES = {}

    try:
        snapshot = load_claude_profiles()
        errors = list(snapshot.errors)
        profiles = snapshot.profiles
    except Exception as exc:  # never let operator config break model registry import
        logger.error("Isolated Claude profiles unavailable: %s", type(exc).__name__)
        errors, profiles = [f"profiles unavailable: {type(exc).__name__}"], {}

    registered: list[ModelSpec] = []
    configured_count = 0
    aliases: dict[str, str] = {}
    for profile_id in sorted(profiles):
        profile = profiles[profile_id]
        specs = [_claude_profile_model_spec(profile, model) for model in profile.models]
        # Reuse the isolated pricing and admission path without creating a
        # new alias or counting the recovery ID as a configured model.
        if profile.recovery_model is not None:
            specs.append(_claude_profile_model_spec(profile, profile.recovery_model))
        profile_aliases = {f"{profile_id}-{model.suffix}": f"{profile_id}/{model.underlying}"
                           for model in profile.models}
        profile_aliases[profile_id] = f"{profile_id}/{profile.default_model}"
        upgrades = profile_family_upgrades({model.underlying for model in profile.models})
        for family, (legacy, current) in upgrades.items():
            alias = f"{profile_id}-{family}"
            if alias not in profile_aliases or profile_aliases[alias].partition("/")[2] in legacy:
                profile_aliases[alias] = f"{profile_id}/{current}"
        conflicts = _claude_profile_registry_conflicts(profile, specs, profile_aliases)
        if conflicts:
            message = f"profile {profile_id}: " + "; ".join(conflicts)
            logger.error("Isolated Claude profile not registered: %s", message)
            errors.append(message)
            continue
        registered.extend(specs)
        configured_count += len(profile.models)
        aliases.update(profile_aliases)

    CLAUDE_PROFILE_MODEL_SPECS = tuple(registered)
    _CLAUDE_PROFILE_ALIASES = aliases
    CLAUDE_PROFILE_LOAD_ERRORS = tuple(errors)
    _register_claude_profile_specs()
    return {
        "profiles": len({spec.claude_profile for spec in registered}),
        "models": configured_count,
        "errors": list(errors),
    }


def claude_profile_for_model(model_id: str | None) -> str | None:
    """Isolated profile id owning a model id/alias, else None (personal/other routes).

    An unregistered id shaped `<profile_id>/claude-*` (profile removed or not yet
    loaded) still reports its profile so session boundary checks stay fail-closed.
    """
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    raw = model_id.strip()
    spec = MODEL_SPECS.get(raw) or COMPAT_MODEL_SPECS.get(raw)
    if spec is None:
        low = raw.lower()
        spec = MODEL_SPECS.get(ALIASES.get(low, low))
    if spec is not None:
        return spec.claude_profile
    from app.claude_profiles import PROFILE_ID_RE, UNDERLYING_MODEL_RE, is_reserved_profile_id

    prefix, sep, rest = raw.lower().partition("/")
    if sep and PROFILE_ID_RE.fullmatch(prefix) and not is_reserved_profile_id(prefix) \
            and UNDERLYING_MODEL_RE.fullmatch(rest):
        return prefix
    return None


reload_claude_profile_models()


# ── Isolated provider accounts (config-driven, app/provider_accounts.py) ───────
# Non-Claude accounts registered like Claude profiles: outside
# SELECTABLE_MODEL_SPECS, canonical id `<account_id>/<underlying>`, aliases
# `<account_id>` → default model and `<account_id>-<suffix>`.
PROVIDER_ACCOUNT_MODEL_SPECS: tuple[ModelSpec, ...] = ()
_PROVIDER_ACCOUNT_ALIASES: dict[str, str] = {}
PROVIDER_ACCOUNT_LOAD_ERRORS: tuple[str, ...] = ()


def _base_antigravity_spec(underlying: str) -> ModelSpec | None:
    target = f"antigravity/{underlying}"
    if target in RETIRED_ANTIGRAVITY_XHIGH_IDS or underlying in RETIRED_ANTIGRAVITY_XHIGH_IDS:
        return None
    return next((spec for spec in SELECTABLE_MODEL_SPECS if spec.id == target), None)


def _antigravity_account_model_spec(account, model, base: ModelSpec) -> ModelSpec:
    label = model.name if model.name != model.underlying else base.name.removeprefix("Antigravity: ")
    return ModelSpec(
        id=f"{account.account_id}/{model.underlying}",
        name=f"{account.display_name} · {label}",
        runtime="antigravity",
        provider=base.provider,
        context_length=base.context_length,
        price_input=base.price_input,
        price_output=base.price_output,
        input_modalities=base.input_modalities,
        default_dashboard=account.allow_dashboard,
        default_agents=account.allow_agents,
        cache_read_multiplier=base.cache_read_multiplier,
        cache_write_5m_multiplier=base.cache_write_5m_multiplier,
        cache_write_1h_multiplier=base.cache_write_1h_multiplier,
        underlying_model=model.underlying,
        provider_account=account.account_id,
    )


def _register_provider_account_specs() -> None:
    for spec in PROVIDER_ACCOUNT_MODEL_SPECS:
        MODEL_SPECS[spec.id] = spec
        _apply_derived_views(spec)
    ALIASES.update(_PROVIDER_ACCOUNT_ALIASES)


def reload_provider_account_models() -> dict:
    """(Re)load non-Claude accounts from `data/provider_accounts.json`; sanitized summary.

    Claude accounts register through `reload_claude_profile_models()`. Unknown
    models, invalid accounts and registry collisions are skipped (fail-closed).
    """
    global PROVIDER_ACCOUNT_MODEL_SPECS, _PROVIDER_ACCOUNT_ALIASES, PROVIDER_ACCOUNT_LOAD_ERRORS
    from app.provider_accounts import load_provider_accounts

    for spec in PROVIDER_ACCOUNT_MODEL_SPECS:
        if MODEL_SPECS.get(spec.id) is spec:
            unregister_model(spec.id)
    for alias, target in _PROVIDER_ACCOUNT_ALIASES.items():
        if ALIASES.get(alias) == target:
            del ALIASES[alias]
    PROVIDER_ACCOUNT_MODEL_SPECS = ()
    _PROVIDER_ACCOUNT_ALIASES = {}

    try:
        snapshot = load_provider_accounts()
        errors = [e for e in snapshot.errors]
        accounts = snapshot.accounts
    except Exception as exc:  # never let operator config break model registry import
        logger.error("Isolated provider accounts unavailable: %s", type(exc).__name__)
        errors, accounts = [f"accounts unavailable: {type(exc).__name__}"], {}

    registered: list[ModelSpec] = []
    aliases: dict[str, str] = {}
    for account_id in sorted(accounts):
        account = accounts[account_id]
        if account.provider == "claude" or not account.runtime_supported:
            continue
        specs: list[ModelSpec] = []
        problems: list[str] = []
        for model in account.models:
            if account.provider == "codex":
                base = next((s for s in SELECTABLE_MODEL_SPECS
                             if s.runtime == "codex" and s.id == model.underlying), None)
                if base is None:
                    problems.append(f"unknown or retired Codex model {model.underlying!r}")
                    continue
                label = model.name if model.name != model.underlying else base.name
                specs.append(replace(
                    base, id=f"{account_id}/{model.underlying}", provider="codex",
                    name=f"{account.display_name} · {label}", provider_account=account_id,
                    underlying_model=model.underlying, default_dashboard=account.allow_dashboard,
                    default_agents=account.allow_agents,
                ))
                continue
            base = _base_antigravity_spec(model.underlying)
            if base is None:
                problems.append(f"unknown or retired Antigravity model {model.underlying!r}")
                continue
            specs.append(_antigravity_account_model_spec(account, model, base))
        account_aliases = {f"{account_id}-{model.suffix}": f"{account_id}/{model.underlying}"
                           for model in account.models}
        account_aliases[account_id] = f"{account_id}/{account.default_model}"
        problems.extend(_account_registry_conflicts(account_id, specs, account_aliases))
        for alias in sorted(account_aliases.keys() & aliases.keys()):
            problems.append(f"alias {alias!r} already in use")
        if problems:
            message = f"account {account_id}: " + "; ".join(problems)
            logger.error("Isolated provider account not registered: %s", message)
            errors.append(message)
            continue
        registered.extend(specs)
        aliases.update(account_aliases)

    PROVIDER_ACCOUNT_MODEL_SPECS = tuple(registered)
    _PROVIDER_ACCOUNT_ALIASES = aliases
    PROVIDER_ACCOUNT_LOAD_ERRORS = tuple(errors)
    _register_provider_account_specs()
    return {
        "accounts": len({spec.provider_account for spec in registered}),
        "models": len(registered),
        "errors": list(errors),
    }


def provider_account_for_model(model_id: str | None) -> str | None:
    """Isolated account id owning a model id/alias (any provider), else None.

    An unregistered id shaped `<account_id>/<provider model>` (account removed or not
    yet loaded) still reports its account so session boundary checks stay fail-closed.
    """
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    raw = model_id.strip()
    spec = MODEL_SPECS.get(raw) or COMPAT_MODEL_SPECS.get(raw)
    if spec is None:
        low = raw.lower()
        spec = MODEL_SPECS.get(ALIASES.get(low, low))
    if spec is not None:
        return spec.provider_account or spec.claude_profile
    from app.claude_profiles import PROFILE_ID_RE, UNDERLYING_MODEL_RE, is_reserved_profile_id
    from app.provider_accounts import ANTIGRAVITY_UNDERLYING_RE, CODEX_UNDERLYING_RE

    prefix, sep, rest = raw.lower().partition("/")
    if sep and PROFILE_ID_RE.fullmatch(prefix) and not is_reserved_profile_id(prefix) and (
        UNDERLYING_MODEL_RE.fullmatch(rest) or ANTIGRAVITY_UNDERLYING_RE.fullmatch(rest)
        or CODEX_UNDERLYING_RE.fullmatch(rest)
    ):
        return prefix
    return None


def account_underlying_model(model_id: str) -> str:
    """Provider model id behind a registered isolated-account model; ValueError otherwise."""
    resolved = resolve_model(model_id)
    spec = MODEL_SPECS.get(resolved)
    if spec is None or spec.provider_account is None or not spec.underlying_model:
        raise ValueError(f"{model_id!r} is not a registered isolated provider account model")
    return spec.underlying_model


def antigravity_account_for_model(model_id: str | None) -> str | None:
    """Isolated Antigravity account owning `model_id`, else None (Claude accounts excluded)."""
    account_id = provider_account_for_model(model_id)
    if account_id is None:
        return None
    raw = str(model_id).strip()
    spec = MODEL_SPECS.get(raw) or MODEL_SPECS.get(ALIASES.get(raw.lower(), raw.lower()))
    if spec is not None:
        return account_id if spec.runtime == "antigravity" else None
    from app.provider_accounts import get_provider_account

    account = get_provider_account(account_id)
    return account_id if account is not None and account.provider == "antigravity" else None


reload_provider_account_models()


def validate_model_registry() -> None:
    """Fail if model, runtime, provider, or legacy lookup views disagree."""
    from app.runtime_registry import get_runtime

    errors: list[str] = []
    for model_id, spec in {**COMPAT_MODEL_SPECS, **MODEL_SPECS}.items():
        if spec.id != model_id:
            errors.append(f"{model_id}: spec.id is '{spec.id}'")
        try:
            get_runtime(spec.runtime)
        except ValueError as exc:
            errors.append(f"{model_id}: {exc}")
        if spec.runtime not in PROVIDER_METADATA:
            errors.append(
                f"{model_id}: runtime '{spec.runtime}' has no provider metadata"
            )
        if not spec.provider or spec.provider == "unknown":
            errors.append(f"{model_id}: provider must be explicit")
        elif (
            spec.runtime in PROVIDER_METADATA
            and spec.provider not in PROVIDER_METADATA[spec.runtime].model_providers
            and not (spec.provider_account and spec.runtime == spec.provider == "codex")
        ):
            errors.append(
                f"{model_id}: provider '{spec.provider}' is not registered for "
                f"runtime '{spec.runtime}'"
            )
        unknown_context_allowed = (spec.runtime == "hub" or
                                   (spec.runtime == "harness" and spec.provider == "gemini-web"))
        if spec.context_length < 0 or (spec.context_length == 0 and not unknown_context_allowed):
            errors.append(f"{model_id}: context_length must be positive (zero means unknown on Hub/Gemini Web)")
        if spec.claude_profile is not None:
            if spec.runtime != "claude" or spec.provider != "anthropic":
                errors.append(f"{model_id}: isolated Claude profile models must use runtime claude/anthropic")
            if not spec.underlying_model or spec.id != f"{spec.claude_profile}/{spec.underlying_model}":
                errors.append(f"{model_id}: isolated Claude profile id must be <profile>/<underlying_model>")
            if spec.provider_account not in (None, spec.claude_profile):
                errors.append(f"{model_id}: provider_account must equal claude_profile")
        elif spec.provider_account is not None:
            if spec.runtime == "codex":
                if spec.provider != "codex":
                    errors.append(f"{model_id}: isolated Codex account must use provider codex")
            elif spec.runtime != "antigravity" or spec.provider not in PROVIDER_METADATA["antigravity"].model_providers:
                errors.append(f"{model_id}: isolated Antigravity account models must use runtime antigravity")
            if not spec.underlying_model or spec.id != f"{spec.provider_account}/{spec.underlying_model}":
                errors.append(f"{model_id}: isolated account id must be <account>/<underlying_model>")
        elif spec.underlying_model is not None:
            errors.append(f"{model_id}: underlying_model is reserved for isolated account models")

    for alias, target in _CLAUDE_PROFILE_ALIASES.items():
        target_spec = MODEL_SPECS.get(target)
        if ALIASES.get(alias) != target or target_spec is None or target_spec.claude_profile is None:
            errors.append(f"alias {alias!r}: isolated Claude profile alias does not resolve to its model")
    for alias, target in _PROVIDER_ACCOUNT_ALIASES.items():
        target_spec = MODEL_SPECS.get(target)
        if ALIASES.get(alias) != target or target_spec is None or target_spec.provider_account is None:
            errors.append(f"alias {alias!r}: isolated provider account alias does not resolve to its model")

    for model_id, spec in MODEL_SPECS.items():
        if MODELS.get(model_id) != spec.name:
            errors.append(f"{model_id}: MODELS view differs from ModelSpec")
        if BACKENDS.get(model_id) != spec.runtime:
            errors.append(f"{model_id}: BACKENDS view differs from ModelSpec")
        if CONTEXT_LIMITS.get(model_id) != spec.context_length:
            errors.append(f"{model_id}: CONTEXT_LIMITS view differs from ModelSpec")
        if MODEL_PROVIDERS.get(model_id) != spec.provider:
            errors.append(f"{model_id}: MODEL_PROVIDERS view differs from ModelSpec")

    for provider_id, metadata in PROVIDER_METADATA.items():
        if provider_id != metadata.id:
            errors.append(
                f"provider metadata key '{provider_id}' differs from id '{metadata.id}'"
            )

    if errors:
        raise ValueError("invalid model/runtime/provider registry:\n- " + "\n- ".join(errors))


def provider_metadata_payload() -> dict[str, dict]:
    return {
        provider_id: {
            "id": metadata.id,
            "title": metadata.title,
            "ui_provider": metadata.ui_provider,
            "cache_ttl_seconds": metadata.cache_ttl_seconds,
            "cache_ttl_approximate": metadata.cache_ttl_approximate,
            "cache_persistent": metadata.cache_persistent,
            "model_providers": list(metadata.model_providers),
        }
        for provider_id, metadata in PROVIDER_METADATA.items()
    }


def is_proxy_connected() -> bool:
    return _proxy_connected


def _clear_selectable_models() -> None:
    MODELS.clear()
    CONTEXT_LIMITS.clear()
    TOKEN_PRICES.clear()
    BACKENDS.clear()
    MODEL_PROVIDERS.clear()
    MODEL_SPECS.clear()
    _restore_compatibility_prices()
    ALIASES.clear()
    # Direct providers are independent of the enterprise proxy catalog. Keep the
    # Russian GigaChat routes available when proxy-backed models are reloaded.
    for spec in SELECTABLE_MODEL_SPECS:
        if spec.provider in {"gigachat", "gemini-web"}:
            MODEL_SPECS[spec.id] = spec
            _apply_derived_views(spec)
    for spec in FREE_POOL_MODEL_SPECS:
        MODEL_SPECS[spec.id] = spec
        _apply_derived_views(spec)
    ALIASES.update(_GIGACHAT_ALIASES)
    ALIASES.update(_GEMINI_WEB_ALIASES)
    ALIASES.update(_FREE_POOL_ALIASES)
    # Isolated Claude profiles / provider accounts are operator config, independent of
    # the proxy catalog.
    _register_claude_profile_specs()
    _register_provider_account_specs()


def _proxy_model_spec(raw: dict) -> ModelSpec | None:
    model_id = str(raw.get("id") or "").strip()
    # Provider refreshes must not promote these retired IDs back into selection.
    if not model_id or model_id.lower() in (RETIRED_SELECTABLE_MODEL_IDS | RETIRED_SOL_ASTRA_IDS):
        return None

    reviewed = _REVIEWED_PROXY_ROUTES.get(model_id)
    runtime = str(raw.get("runtime") or raw.get("backend") or "").strip()
    provider = str(raw.get("provider") or "").strip()
    if not runtime and reviewed:
        runtime = reviewed[0]
    if not provider and reviewed:
        provider = reviewed[1]
    if not runtime:
        raise ValueError(
            f"proxy model '{model_id}' must declare runtime/backend or have a "
            "reviewed exact route"
        )
    if not provider:
        raise ValueError(
            f"proxy model '{model_id}' must declare provider or have a reviewed exact route"
        )

    from app.runtime_registry import get_runtime
    get_runtime(runtime)
    if runtime not in PROVIDER_METADATA:
        raise ValueError(
            f"proxy model '{model_id}' uses runtime '{runtime}' without provider metadata"
        )
    if provider not in PROVIDER_METADATA[runtime].model_providers:
        allowed = ", ".join(PROVIDER_METADATA[runtime].model_providers) or "(none)"
        raise ValueError(
            f"proxy model '{model_id}' provider '{provider}' is not registered for "
            f"runtime '{runtime}'; registered providers: {allowed}"
        )

    context_length = int(raw.get("context_length") or 200000)
    if context_length <= 0:
        raise ValueError(
            f"proxy model '{model_id}' has invalid context_length={context_length}"
        )
    pricing = raw.get("pricing") or {}
    prompt_price = float(pricing.get("prompt", "0")) * 1_000_000
    completion_price = float(pricing.get("completion", "0")) * 1_000_000
    pricing_spec = next(
        (spec for spec in SELECTABLE_MODEL_SPECS if spec.id == model_id), None
    )
    cache_pricing = {}
    if runtime == "claude" and pricing_spec is not None:
        cache_pricing = {
            "cache_read_multiplier": pricing_spec.cache_read_multiplier,
            "cache_write_5m_multiplier": pricing_spec.cache_write_5m_multiplier,
            "cache_write_1h_multiplier": pricing_spec.cache_write_1h_multiplier,
            "prompt_price_threshold": pricing_spec.prompt_price_threshold,
            "prompt_over_threshold_multiplier": pricing_spec.prompt_over_threshold_multiplier,
        }
    if "/" in model_id:
        default_name = model_id.rsplit("/", 1)[1].replace("-", " ").title()
    else:
        default_name = model_id.replace("-", " ").title()
    return ModelSpec(
        id=model_id,
        name=str(raw.get("name") or default_name),
        runtime=runtime,
        provider=provider,
        context_length=context_length,
        price_input=round(prompt_price, 4) if prompt_price else None,
        price_output=round(completion_price, 4) if completion_price else None,
        **cache_pricing,
        supported_parameters=tuple(sorted({
            str(item) for item in (raw.get("supported_parameters") or []) if item
        })),
        available=bool(raw.get("available", True)),
    )


async def fetch_models_from_proxy(enterprise_mode: bool = False) -> bool:
    """Fetch model list from upstream proxy and populate module-level dicts.

    enterprise_mode=True: CLEAR hardcoded models first, keep only proxy results.
    enterprise_mode=False: MERGE with existing hardcoded models (dev fallback).
    """
    global _proxy_connected
    base_url = os.environ.get("ANTHROPIC_BASE_URL", os.environ.get("UPSTREAM_API", "https://api.anthropic.com"))
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    url = f"{base_url.rstrip('/')}/v1/models"

    proxy_url = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    try:
        async with httpx.AsyncClient(timeout=10, proxy=proxy_url) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
    except Exception as e:
        logger.warning(f"fetch_models_from_proxy failed: {e}")
        _proxy_connected = False
        if enterprise_mode:
            _clear_selectable_models()
        return False

    models_list = data.get("data", [])
    if not models_list:
        logger.warning("fetch_models_from_proxy: empty model list")
        _proxy_connected = False
        if enterprise_mode:
            _clear_selectable_models()
        return False

    try:
        discovered = [
            spec for raw in models_list
            if (spec := _proxy_model_spec(raw)) is not None
        ]
    except (TypeError, ValueError, OverflowError) as exc:
        _proxy_connected = False
        raise ValueError(f"invalid proxy model registry: {exc}") from exc
    if not discovered:
        _proxy_connected = False
        raise ValueError("invalid proxy model registry: no model has a non-empty id")

    if enterprise_mode:
        _clear_selectable_models()

    added = 0
    for spec in discovered:
        if spec.id not in MODEL_SPECS:
            register_model(spec)
            added += 1
        for alias in _generate_aliases(spec.id):
            if alias not in ALIASES and alias != spec.id:
                ALIASES[alias] = spec.id

    _generate_semantic_aliases()
    # #366: the enterprise/dev reload above may have cleared the registry — the
    # catalog is re-applied HERE, inside the rebuild path, so ordering can never
    # silently drop it.
    from app.model_catalog import apply_model_catalog

    apply_model_catalog()
    validate_model_registry()
    _proxy_connected = True
    mode_label = "enterprise (proxy-only)" if enterprise_mode else "dev (merged)"
    logger.info(f"Loaded {len(discovered)} models from proxy ({added} new, {mode_label})")
    return True


# Semantic alias patterns: short name → match first model containing substring
_SEMANTIC_PATTERNS = [
    ("haiku", "haiku"),
    ("fable", "fable"),
    ("gemini", "gemini"),
    ("gemini-flash", "gemini-2.5-flash"),
    ("llama", "llama"),
    ("mistral", "mistral"),
    ("gpt-mini", "gpt-4o-mini"),
]


def _generate_semantic_aliases():
    """Generate standard short aliases (opus, sonnet, etc.) from loaded models."""
    # Restore version-pinned aliases independently of proxy listing order.
    for alias, target in _CLAUDE_ALIASES.items():
        if target in MODEL_SPECS:
            ALIASES[alias] = target
    for alias, pattern in _SEMANTIC_PATTERNS:
        if alias in ALIASES:
            continue
        for mid in MODELS:
            if mid in _CLAUDE_ALIASES.values():
                continue
            spec = MODEL_SPECS.get(mid)
            if spec is not None and (spec.claude_profile is not None or spec.provider_account is not None):
                # A generic alias such as `opus`/`gemini` must never land on an isolated account.
                continue
            if pattern in mid:
                ALIASES[alias] = mid
                break


async def refresh_models() -> None:
    """Startup helper — fetch models, enterprise-aware."""
    from app.model_catalog import apply_model_catalog

    apply_model_catalog()
    reload_claude_profile_models()
    reload_provider_account_models()
    from app.auth import is_auth_enabled
    enterprise = is_auth_enabled()
    # HTTPS_PROXY is only transport. Treating it as a model-registry endpoint makes a
    # normal proxied laptop call Anthropic's `/v1/models` without API auth on every startup.
    has_proxy = bool(os.environ.get("ANTHROPIC_BASE_URL") or os.environ.get("UPSTREAM_API"))
    if not has_proxy:
        validate_model_registry()
        logger.info(f"No proxy configured, using {len(MODELS)} hardcoded models")
        return
    ok = await fetch_models_from_proxy(enterprise_mode=enterprise)
    if ok:
        logger.info(f"Models ready: {len(MODELS)} total (proxy_connected=True)")
    else:
        if enterprise:
            logger.warning(f"Proxy unreachable in enterprise mode — 0 models available")
        else:
            logger.warning(f"Proxy unreachable, using {len(MODELS)} hardcoded models")
    validate_model_registry()


def resolve_model(model: str) -> str:
    m = model.lower().strip()
    _ensure_model_not_retired(m)
    if m in ALIASES:
        resolved = ALIASES[m]
        if resolved in MODEL_SPECS:
            return resolved
    if m in MODELS:
        return m
    registered = ", ".join(sorted(MODELS)) or "(none)"
    raise ValueError(f"unknown model '{model}'; registered models: {registered}")


def recommend_task_route(task_text: str, role: str, current_model: str, *, scope: str = "",
                         model_reason: str = "") -> dict:
    """Advisory only: keep the selected model and leave quota admission to quota_gate.

    Favor false negatives: a short coding/debugging instruction is still complex.
    Never offer a new provider as a fallback, opt into billing or mutate settings.
    """
    task = task_text.casefold().strip()
    complex_task = bool(re.search(
        r"code|cod(e|ing)|implement|architect|debug|bug|fix|refactor|algorithm|"
        r"security|review|test|deploy|python|javascript|sql|"
        r"код|реализ|архитект|отлад|баг|исправ|рефактор|алгоритм|тест|депло|ревью", task))
    mechanical = bool(re.search(
        r"\b(list|count|sort|format|extract|lookup|rename|deduplicate|convert)\b|"
        r"список|перечисл|посчитай|подсч[её]т|отсорт|форматир|извле|переимен|"
        r"найди (файл|путь|строк)|сколько", task))
    simple = bool(task) and len(task) <= 1200 and mechanical and not complex_task
    result = {"current_model": current_model, "selected_model": current_model,
              "recommended_model": current_model, "classification": "simple" if simple else "complex",
              "reason": "retain_selected_route", "advisory_only": True,
              "quota_check_required": True}
    try:
        current = resolve_model(current_model)
        runtime = get_model_spec(current).runtime
    except ValueError:
        return result
    try:
        ensure_hub_worker_allowed(current, scope=scope)
    except ValueError:
        result.update(recommended_model=None, reason="route_not_admitted")
        return result
    if current in MANUAL_ONLY_MODEL_IDS or _is_legacy_claude55(current):
        result.update(recommended_model=None, reason="route_not_admitted")
        return result
    if provider_account_for_model(current) or not simple or role in {"orchestrator", "sub-orchestrator"}:
        return result
    aliases = ("hubsonnet",) if runtime == "hub" else ("luna",) if runtime == "codex" else ()
    for alias in aliases:
        try:
            candidate = resolve_model(alias)
            spec = get_model_spec(candidate)
            if not spec.available:
                continue
            ensure_spawn_allowed(candidate, role=role, model_reason=model_reason, scope=scope)
        except ValueError:
            continue
        result.update(recommended_model=current_model if candidate == current else candidate,
                      reason="simple_mechanical_task")
        break
    return result


def backend_for_model(model: str) -> str:
    return get_model_spec(model).runtime


def execution_backend_for_model(model: str) -> str:
    """Actual harness; the catalog runtime remains authoritative for admission."""
    from app.hub_relay import direct_backend_type

    runtime = backend_for_model(model)
    direct = direct_backend_type(model) if runtime == "hub" else None
    if model in HUB_CLAUDE56_MODELS and direct != "claude":
        raise ValueError(f"{model} requires direct Claude relay (ORCHESTRA_HUB_DIRECT_PROVIDERS)")
    return direct if direct in {"codex", "claude", "grok", "antigravity"} else runtime


def runtime_for_record(record: dict) -> str:
    """Resolve legacy rows without treating missing or invalid data as Claude."""
    runtime = record.get("backend_type") or record.get("runtime") or record.get("backend")
    if runtime:
        from app.runtime_registry import get_runtime

        try:
            get_runtime(str(runtime))
            return str(runtime)
        except ValueError:
            pass
    model = record.get("model")
    if model:
        try:
            return backend_for_model(str(model))
        except ValueError:
            pass
    return "unknown"


def _ensure_model_not_retired(model: str) -> None:
    normalized = model.lower().strip()
    resolved = ALIASES.get(normalized, normalized)
    if resolved in RETIRED_SOL_ASTRA_IDS:
        raise ValueError(f"model {model!r} is retired; select Sol 6.2 or Astra 6.3")
    if resolved in RETIRED_ANTIGRAVITY_XHIGH_IDS:
        raise ValueError(f"model {model!r} is retired; Antigravity xhigh is disabled (use high or medium)")


def validate_helium_effort(model: str, effort: str | None) -> None:
    """Enforce the supported subset even if a peer advertises more levels."""
    model = ALIASES.get(model, model)
    if model == HUB_HELIUM_MODEL or model.removeprefix("antigravity/") in ANTIGRAVITY_HELIUM_RAW_MODELS:
        if effort is not None and effort not in HELIUM_EFFORTS:
            raise ValueError(f"model '{model}' does not support effort '{effort}'")


HUB_DEFAULT_EFFORT = "high"
# The dashboard offers one opt-in level per model.
HUB_EFFORT_OVERRIDES = {
    **dict.fromkeys(HUB_OPUS_MODELS, "max"),
    HUB_ASTRA_MODEL: "max",
    HUB_NEON_MODEL: "xhigh",
}


def is_effort_override(model: str, effort: str | None) -> bool:
    """Model-scoped choices pinned at spawn. Persistent mode has separate admission."""
    if effort is None:
        return False
    model = model.lower().strip()
    model = ALIASES.get(model, model)
    return HUB_EFFORT_OVERRIDES.get(model) == effort or (model in HUB_OPUS_MODELS and effort == "xhigh")


def validate_model_change_effort(model: str, effort: str | None) -> None:
    """Only Hub Opus 5.6 supports an explicit effort on an existing session."""
    if not isinstance(model, str):
        raise ValueError("model must be a string")
    if effort is None:
        return
    if isinstance(effort, str):
        target = resolve_model(model)
        if target == HUB_OPUS56_MODEL and is_effort_override(target, effort):
            return
    raise ValueError("model changes only support effort 'xhigh' or 'max' on hubopus (Opus 5.6)")


def validate_model_effort(model: str, effort: str | None) -> None:
    """Check policy before a backend strips the Hub billing identity."""
    model = model.lower().strip()
    model = ALIASES.get(model, model)
    validate_helium_effort(model, effort)
    if effort in (None, "low", "medium", "high"):
        return
    if model == HUB_SONNET56_MODEL:
        raise ValueError(f"model '{model}' does not support effort '{effort}'")
    if model in HUB_EFFORT_OVERRIDES:
        # Astra also accepts xhigh in manifests and persistent with separate admission.
        if is_effort_override(model, effort) or (model == HUB_ASTRA_MODEL and effort in ("xhigh", "persistent")):
            return
        raise ValueError(f"model '{model}' does not support effort '{effort}'")
    if model.removeprefix("antigravity/") in ANTIGRAVITY_NEON_RAW_MODELS and effort in ("max", "xhigh"):
        raise ValueError(f"model '{model}' does not support effort '{effort}'")


def validate_effort_override(model: str, effort: str, *, standalone: bool = False) -> None:
    model = model.lower().strip()
    model = ALIASES.get(model, model)
    if is_effort_override(model, effort):
        return
    if standalone and backend_for_model(model) == "codex" and effort in ("low", "medium", "high", "xhigh"):
        return
    raise ValueError(f"model '{model}' does not support effort override '{effort}'")


def validate_model_reason(model: str, reason: str = "", **context) -> str:
    ensure_hub_worker_allowed(model, **context)
    return _normalized_model_reason(model, reason)


def preflight_mcp_worker_model(model: str, reason: str, *, scope: str, repo_path: str = "") -> str:
    """Check the request locally. Only the server can admit a worker.

    The sanitized stdio process lacks the server's studio and relay configuration
    for direct-only Claude routes. Keep all other routes' existing local checks.
    """
    model_id = _check_project_model_paths(model, scope, repo_path)
    if model_id not in HUB_CLAUDE56_MODELS:
        _check_project_runtime(model_id, scope)
    _check_hub_worker_allowlist(model)
    return _normalized_model_reason(model, reason)


def _normalized_model_reason(model: str, reason: str) -> str:
    try:
        local_luna = resolve_model(model) == LOCAL_LUNA_MODEL
    except (ValueError, AttributeError):
        local_luna = False
    if local_luna:
        # Optional metadata here: ensure_spawn_allowed refuses an agent route without
        # it, while manual selection keeps working without a reason.
        return reason.strip() if isinstance(reason, str) else ""
    return ""


class PersistentModeError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def require_persistent_worker(model: str, *, is_orchestrator: bool, role: str = "worker",
                              name: str = "") -> None:
    """Check the canonical billing identity before stripping the relay prefix."""
    if model != HUB_ASTRA_MODEL:
        raise PersistentModeError(f"persistent effort requires {HUB_ASTRA_MODEL}", 403)
    if is_orchestrator or role != "worker" or re.search(r"(?:^|[._-])(?:cron|watch)", name, re.I):
        raise PersistentModeError("persistent effort is restricted to regular workers", 403)


HUB_NATIVE_AUDIO_MODELS = frozenset({HUB_NEON_MODEL, HUB_HYDROGEN_MODEL, HUB_HELIUM_MODEL})
# Verified with codex-cli 0.177.3 both locally and over the Hub relay.
NATIVE_CODEX_AUDIO_MODELS = frozenset({"gpt-6.3-astra", HUB_ASTRA_MODEL})


def supports_native_audio_input(target: object) -> bool:
    """Return True for models with empirically verified native audio input."""
    if target is None:
        return False
    if isinstance(target, str):
        raw = target
    elif isinstance(target, Mapping):
        raw = str(target.get("model") or "")
    else:
        raw = str(getattr(target, "model", "") or "")
    m = raw.lower().strip()
    if not m:
        return False
    try:
        resolved = resolve_model(m)
    except ValueError:
        resolved = ALIASES.get(m, m)
    spec = MODEL_SPECS.get(resolved)
    if spec and spec.runtime == "codex" and spec.provider_account:
        return spec.underlying_model in NATIVE_CODEX_AUDIO_MODELS
    if (spec is not None and spec.provider_account is not None and spec.runtime == "antigravity"
            and str(spec.underlying_model or "").startswith("gemini-")):
        return True
    if resolved.startswith(("antigravity/gemini-helium", "antigravity/gemini-4-helium")):
        return resolved.removeprefix("antigravity/") in ANTIGRAVITY_HELIUM_RAW_MODELS
    return (
        resolved.startswith("antigravity/gemini-")
        or resolved in HUB_NATIVE_AUDIO_MODELS
        or resolved in NATIVE_CODEX_AUDIO_MODELS
    )
