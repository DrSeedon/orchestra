"""V-1380: one tier of sub-orchestrators, without recursive delegation."""
import pytest
from app.pipeline import validate_spawn, load_pipeline


@pytest.mark.parametrize("parent", sorted(set(load_pipeline("default").roles) - {"orchestrator"}))
def test_other_roles_cannot_spawn_a_sub_orchestrator(parent):
    with pytest.raises(ValueError):
        validate_spawn("default", parent, "sub-orchestrator")


def test_ordinary_roles_are_still_spawnable():
    for child in ("worker", "full-cycle", "specialist"):
        validate_spawn("default", "orchestrator", child)
        validate_spawn("default", "full-cycle", child)


def test_role_stays_in_the_manifest_for_the_living_agent():
    """Удалить роль нельзя: живой bench-master без неё не соберёт системный промпт."""
    assert "sub-orchestrator" in load_pipeline("default").roles
