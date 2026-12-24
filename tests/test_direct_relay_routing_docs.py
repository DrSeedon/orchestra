"""V-1872: offline contract tests for Direct Relay local-execution routing docs."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from app import models, pipeline
from scripts import check_instruction_contract, check_public_boundary

REPO = Path(__file__).resolve().parents[1]
AGENTS_DOC = REPO / "AGENTS.md"
ROUTING_DOC = REPO / ".orchestra/pipelines/default/prompts/modules/model-routing.md"
ORCHESTRATOR_DOC = REPO / ".orchestra/pipelines/default/prompts/roles/orchestrator.md"
DOCS = (AGENTS_DOC, ROUTING_DOC, ORCHESTRATOR_DOC)

DIRECT_RELAY_TERMS = (
    "Direct Relay",
    "HTTP proxy",
    "hub-*",
    "worktree",
    "Orchestra MCP",
    "backend_hub",
    'backend_type == "hub"',
    "outside direct mode",
)


def _norm(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_routing_docs_omit_stale_local_vps_work_terms(path: Path):
    text = _norm(path).lower()
    for stale in (
        "for local vps work",
        "requires local files or credentials",
        "without vps secrets",
        "local vps oauth neon",
        "local vps native video/voice",
        "rare local worker",
    ):
        assert stale not in text, f"{path.name} retained outdated phrase {stale!r}"


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_routing_docs_pass_strict_public_content_hygiene(path: Path):
    rel = str(path.relative_to(REPO))
    text = path.read_text(encoding="utf-8")
    assert check_public_boundary.scan_content_hygiene(text, rel, strict=True) == []


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_routing_docs_cover_direct_relay_and_legacy_hub_terms(path: Path):
    text = _norm(path)
    for term in DIRECT_RELAY_TERMS:
        assert term in text, f"{path.name} missing routing term {term!r}"
    for policy_term in ("deny_hub", "3p < 70%"):
        assert policy_term in text, f"{path.name} missing policy term {policy_term!r}"


@pytest.mark.parametrize("role", ("orchestrator", "sub-orchestrator", "full-cycle"))
def test_assembled_spawning_roles_receive_direct_relay_routing_semantics(role: str):
    assembled = " ".join(pipeline.build_system_prompt("default", role).split())
    for term in (*DIRECT_RELAY_TERMS, "deny_hub", "3p < 70%", "hub-projects.json"):
        assert term in assembled, (role, term)


def test_worker_role_excludes_model_routing_and_direct_relay_guidance():
    assembled = " ".join(pipeline.build_system_prompt("default", "worker").split())
    assert "<model-routing>" not in assembled
    assert "Direct Relay" not in assembled


def test_instruction_contract_and_agents_budget_hold():
    assert AGENTS_DOC.stat().st_size < check_instruction_contract.MAX_INSTRUCTION_BYTES
    link = REPO / "CLAUDE.md"
    assert link.is_symlink() and os.readlink(link) == "AGENTS.md"
    check_instruction_contract.check(REPO)


@pytest.mark.parametrize(
    "model_id,provider",
    [
        ("hub-gpt-6.2-sol", "codex"),
        ("hub-gpt-6.3-astra", "codex"),
        ("hub-gemini-4-neon", "antigravity"),
        ("hub-grok-4.7", "grok"),
        ("hub-claude-opus-5-6", "claude"),
        ("hub-claude-sonnet-5-6", "claude"),
    ],
)
def test_code_truth_direct_relay_maps_hub_models_to_local_native_backends(
    monkeypatch, model_id: str, provider: str,
):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", provider)
    assert models.backend_for_model(model_id) == "hub"
    assert models.execution_backend_for_model(model_id) == provider
    models.ensure_hub_orchestrator_allowed(model_id, is_orchestrator=True, role="orchestrator")


@pytest.mark.parametrize(
    "model_id",
    ["hub-gpt-6.2-sol", "hub-gpt-6.3-astra", "hub-gemini-4-neon", "hub-grok-4.7"],
)
def test_code_truth_without_direct_relay_uses_legacy_hub_backend_and_blocks_orchestrator(
    monkeypatch, model_id: str,
):
    monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", raising=False)
    assert models.execution_backend_for_model(model_id) == "hub"
    with pytest.raises(ValueError, match="hub_orchestrator_requires_direct_relay"):
        models.ensure_hub_orchestrator_allowed(model_id, is_orchestrator=True, role="orchestrator")


@pytest.mark.parametrize("model_id", ["hub-claude-opus-5-6", "hub-claude-sonnet-5-6"])
def test_code_truth_claude56_hub_models_never_fall_back_to_legacy_hub_backend(
    monkeypatch, model_id: str,
):
    monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", raising=False)
    with pytest.raises(ValueError, match="requires direct Claude relay"):
        models.execution_backend_for_model(model_id)
