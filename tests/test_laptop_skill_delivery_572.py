"""Public pipeline skill delivery contract and exclusion of private host-local skills."""
import subprocess

import pytest

from app import pipeline, prompting


@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator"])
def test_operational_orchestrator_roles_discover_vps_deploy_skill(role):
    assert "vps-deploy" in pipeline.get_role("default", role).skills


def test_non_operational_specialist_does_not_receive_vps_deploy_skill():
    assert "vps-deploy" not in pipeline.get_role("default", "specialist").skills


@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator", "worker", "full-cycle", "specialist"])
def test_private_host_skills_excluded_from_public_default_pipeline(role):
    role_skills = set(pipeline.get_role("default", role).skills)
    assert "laptop-access" not in role_skills
    assert "edo-1c" not in role_skills


@pytest.mark.parametrize("home_dir", [".claude", ".codex"])
def test_native_delivery_preserves_canonical_skill(tmp_path, home_dir):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    result = prompting.inject_skills_to_worktree_report(["vps-deploy"], str(tmp_path), home_dir)
    canonical = pipeline.prompt_path("default", "skills/vps-deploy.md")
    delivered = tmp_path / home_dir / "skills/vps-deploy/SKILL.md"
    assert result.written == 1
    assert delivered.read_bytes() == canonical.read_bytes()
