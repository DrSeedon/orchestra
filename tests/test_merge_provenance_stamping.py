"""Platform proof survives real squash publication and compact operation replay."""

import subprocess

import pytest

from app import merge_operations as ops, workspace
from app.mcp_stdio import _compact_merge_result
from tests.test_goal_merge import _seed, _submit, bound, goal, runtime
from tests.test_merge_contract_lifecycle import _head


async def _merge(request):
    request = dict(request, task_outcome="complete", merge_schema_version=2)
    queued, status = await ops.accept_merge_operation(**request)
    assert status == 202, queued
    operation = request["operation_id"]
    await ops._run_operation(operation)
    result = ops.get_operation_result(operation)
    assert result["operation_state"] == "SUCCEEDED", result
    repo = request["scope"]
    landed = _head(repo)
    assert await ops.accept_merge_operation(**request) == (result, 200)
    assert _head(repo) == landed
    message = subprocess.check_output(
        ["git", "show", "-s", "--format=%B", landed], cwd=repo, text=True,
    ).rstrip()
    assert message.endswith(f"\n\nOrchestra-Operation: {operation}")
    assert message.count("Orchestra-Operation:") == 1
    assert workspace._extract_task_refs(message.splitlines()) == ["42"]
    return message, _compact_merge_result(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["pinned red_green", "author_tested", "invariant", "declared"])
async def test_platform_proof_qualifies_acceptance_note(goal, runtime, monkeypatch, label):
    independent = label == "pinned red_green"
    if independent:
        _seed(runtime, required=True)
    elif label == "author_tested":
        _seed(runtime, absent_at_base=["tests/test_new.py"])
    elif label == "declared":
        _seed(runtime, command="", manifest_paths=[], pinned_inputs={})

    if label != "declared":
        provenance = "author_tested" if label == "author_tested" else "pinned"
        receipt = _submit(monkeypatch, provenance=provenance,
                          evidence="invariant" if label == "invariant" else "red_green")

    note = "verified red_green"
    message, result = await _merge(dict(goal, acceptance_note=note))
    compact = result["acceptance"]
    subject = message.splitlines()[0]
    assert subject.startswith(f"#42: [proof: {label}] ")
    assert (note in subject) is independent
    assert note in message
    assert compact["independent"] is independent
    if label != "declared":
        assert compact["provenance"] == provenance
        assert compact["receipt_id"] == receipt
    else:
        assert compact == {"check_status": "declared", "reason": "no_command", "independent": False}


@pytest.mark.asyncio
async def test_legacy_merge_keeps_original_subject_and_compact_shape(bound):
    message, compact = await _merge(bound)
    assert message.splitlines()[0] == "#42: " + bound["acceptance_note"]
    # Legacy gates without check_status have no compact acceptance block.
    assert "acceptance" not in compact


def test_compact_legacy_check_does_not_invent_proof():
    legacy = {"check_status": "passed", "reason": ""}
    assert _compact_merge_result({"acceptance": legacy})["acceptance"] == legacy
    assert "acceptance" not in _compact_merge_result({})


def test_stamped_subject_still_checks_scoped_task_refs():
    proof = dict(independent=False, check_status="invariant", provenance="pinned")
    messages = ["V-42: first", "#17: second"]
    message = workspace._validated_squash_message("worker", messages, ["V-42", "17"], "", proof=proof)
    assert workspace._extract_task_refs([message]) == ["V-42", "17"]
    with pytest.raises(ValueError, match="squash subject task refs changed"):
        workspace._validated_squash_message("worker", messages, ["V-42"], "", proof=proof)
