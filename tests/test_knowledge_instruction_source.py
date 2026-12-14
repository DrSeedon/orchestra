"""Instruction ownership and lossless historical evidence, not prose style checks."""
from pathlib import Path
import hashlib
import subprocess


ROOT = Path(__file__).parents[1]


def test_original_rules_are_preserved_byte_for_byte():
    # Frozen snapshot reachable from main after history sanitization; works in shallow CI clones too.
    assert hashlib.sha256(subprocess.check_output(["git", "show", "66658713104ff865d8a051bc9bea92f1dc21b5d8:.orchestra/archive/instructions/2026-09-05-CLAUDE.md"], cwd=ROOT)).hexdigest() == (
        "d92b8b50592784c13ec2bc08999e0d373dc2403af850fbe395ce44ee3a60b6da"
    )


def test_both_clients_get_the_same_bounded_rules_and_current_topic_index():
    from scripts.check_instruction_contract import check
    subprocess.run(["git", "ls-files", "--error-unmatch", "AGENTS.md", "CLAUDE.md"], cwd=ROOT, check=True)
    check(ROOT)


def test_historical_source_snapshot_remains_reachable():
    subprocess.run(['git', 'merge-base', '--is-ancestor', '66658713104ff865d8a051bc9bea92f1dc21b5d8', 'HEAD'], cwd=ROOT, check=True)
    for path in ['.orchestra/workers/frontend.md',
                 '.orchestra/archive/knowledge-20260909/manifest.json']:
        assert subprocess.check_output(['git', 'show', '66658713104ff865d8a051bc9bea92f1dc21b5d8:'+path], cwd=ROOT)
