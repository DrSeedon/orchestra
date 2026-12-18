"""Offline CLI contracts. Only synthetic projects and overlays are configured."""
import json
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from app import kb_index, overlay, pipeline, temp_rules
from app.manager import ROLE_SYSTEM_PROMPT
from scripts.check_instruction_contract import MAX_INSTRUCTION_BYTES

CORE = Path(__file__).resolve().parents[1]
SCRIPT = CORE / "scripts/prompt_audit.py"
MARKER = "synthetic-hidden-marker"


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


@pytest.fixture
def project(tmp_path):
    root = tmp_path / MARKER
    root.mkdir()
    return root


def layer(tmp_path, root):
    base = tmp_path / "overlay"
    write(base / "overlay.yaml", yaml.safe_dump({
        "overlay_schema_version": 1, "projects": {MARKER: {"scope": str(root)}},
    }))
    write(base / "temp-rules.yaml", "rules: []")
    return base


def cli(root, base, *, markdown=False, probe=False, fallback=False):
    env = {"HOME": str(root), "ORCHESTRA_ACP_OFFLINE": "1",
           "ORCHESTRA_DB_PATH": str(root / "test.db")}
    env[overlay.ENV_VAR] = str(base)
    cmd = [sys.executable, "-I"]
    if probe or fallback:
        cmd.extend(["-c", ISOLATE + (PROBE if probe else "") +
                    "\nrunpy.run_path(sys.argv[0], run_name='__main__')"])
    cmd.extend([str(SCRIPT), "--root", str(root)])
    if not markdown:
        cmd.extend(["--format", "json"])
    completed = subprocess.run(cmd, cwd=root, env=env, text=True, capture_output=True, timeout=20)
    assert completed.returncode == 0, completed.stderr
    assert not completed.stderr
    assert MARKER not in completed.stdout and str(root) not in completed.stdout
    return completed.stdout if markdown else json.loads(completed.stdout)


def kinds(report):
    return {item["kind"] for item in report["advisories"]}


def test_default_role_byte_parity_and_source_provenance(monkeypatch, tmp_path):
    monkeypatch.delenv(overlay.ENV_VAR, raising=False)
    report = cli(CORE, layer(tmp_path, CORE))
    assert report["roles"].keys() == pipeline.load_pipeline("default").roles.keys()
    for name, row in report["roles"].items():
        body = ROLE_SYSTEM_PROMPT("default", name, str(CORE))
        assert row["assembled"] == {"bytes": len(body.encode()), "chars": len(body)}
        assert row["pipeline"]["bytes"] == len(
            pipeline.build_system_prompt("default", name, str(CORE)).encode())
        assert row["kb_index"]["bytes"] == len(kb_index.kb_index_block(str(CORE)).encode())
        assert row["overlay"]["bytes"] == 0
    files = report["files"]
    assert files["KB README"]["bytes"] == (CORE / ".orchestra/kb/README.md").stat().st_size
    assert files["prompts/base.md"]["bytes"] == pipeline.prompt_path("default", "base.md").stat().st_size
    assert len(report["provenance"]["guides_kb_readme_default_pipeline_sha256"]) == 64


def test_workflow_skill_has_its_own_exclusive_budget(tmp_path):
    from scripts.prompt_audit import Audit

    name = "prompts/skills/orchestra-workflow.md"
    write(tmp_path / "prompts/skills/another.md", "x" * 6500)
    for length, expected in ((4915, []), (6110, ["above_80_percent"]), (6144, ["budget_exceeded"])):
        write(tmp_path / name, "x\n" * (length // 2) + "x" * (length % 2))
        audit = Audit(tmp_path)
        audit.inventory("pipeline file", tmp_path, public=True)
        assert audit.budgets == [dict(source=name, used=length, unit="bytes", limit=6144, exclusive=True)]
        assert [a["kind"] for a in audit.alerts if a["source"] == name] == expected


def test_alias_utf8_advisories_and_markdown(tmp_path, project):
    base = layer(tmp_path, project)
    body = "界" * 150 + "\r\n" + "界" * 151 + "\n[link](missing.md)\n`specialist`\n"
    body += "x" * (MAX_INSTRUCTION_BYTES - len(body.encode()))
    write(project / "AGENTS.md", body)
    (project / "CLAUDE.md").symlink_to("AGENTS.md")
    report = cli(project, base)
    assert report["guides"] == {"logical_bytes": 2 * MAX_INSTRUCTION_BYTES,
                                "deduplicated_bytes": MAX_INSTRUCTION_BYTES}
    assert report["files"]["CLAUDE.md"]["symlink"]
    assert report["files"]["CLAUDE.md"]["link_bytes"] == len(b"AGENTS.md")
    alerts = [a for a in report["advisories"] if a["source"] == "AGENTS.md"]
    assert [a["line"] for a in alerts if a["kind"] == "long_line"] == [2, 5]
    assert {"budget_exceeded", "possibly_broken_reference", "possibly_stale_identifier"} <= {
        a["kind"] for a in alerts}
    md = cli(project, base, markdown=True)
    assert "| worker |" in md and "deduplicated_bytes=" in md and "budget_exceeded" in md


def rule(key, text="界", **options):
    return dict({"id": key, "text": text, "author": MARKER, "reason": MARKER,
                 "targets": ["all"], "mode": "expires", "expires_at": "2099-01-01T00:00Z"},
                **options)


def test_temporary_visibility_validation_and_whole_rule_overflow(tmp_path, project):
    base = layer(tmp_path, project)
    global_rule = rule("a", "界" * 1200, project="*")
    write(base / "temp-rules.yaml", yaml.safe_dump({"rules": [
        global_rule, rule("ignored"), rule("past", project="*", mode="review",
                                         expires_at="2001-01-01T00:00Z"),
    ]}))
    legacy = rule("d", mode="permanent", expires_at=None)
    write(project / ".orchestra/temp-rules.yaml", yaml.safe_dump({"rules": [
        rule("b", targets=["orchestrators"]), rule("c", "a" * 400), legacy,
        rule("e", targets=["agent:hidden"]), rule("f", targets=["agent:hidden"]),
        rule("g"), rule("foreign", project="*"), rule("d"), rule("bad", expires_at="never"), {},
    ]}))
    report = cli(project, base)
    assert report["temporary"] == {"global": 1, "project": 6, "legacy_permanent": 1,
                                   "expired": 1, "invalid": 3, "out_of_scope": 2}
    assert {"source": "overlay temp-rules.yaml", "kind": "expired", "entry": 3} in report["advisories"]
    assert {"source": "project temp-rules.yaml", "kind": "legacy_permanent", "entry": 3} in report["advisories"]
    block = temp_rules._OPEN + "\n".join(map(temp_rules._prompt_line, [global_rule, legacy])) + temp_rules._CLOSE
    assert report["roles"]["worker"]["temporary"] == {
        "bytes": len(block.encode()), "chars": len(block), "delivered": 2, "skipped": 2,
    }
    assert len(block.encode()) > temp_rules.MAX_BLOCK > len(block)
    assert report["roles"]["orchestrator"]["temporary"]["delivered"] == 3
    assert {"rules_skipped", "above_80_percent", "budget_exceeded"} <= kinds(report)


def test_each_expired_project_entry_has_a_redacted_position(tmp_path, project):
    base = layer(tmp_path, project)
    write(project / ".orchestra/temp-rules.yaml", yaml.safe_dump({"rules": [
        rule(MARKER, expires_at="2001-01-01T00:00Z"), rule("active"),
        rule("review", mode="review", expires_at="2002-01-01T00:00Z"),
    ]}))
    report = cli(project, base)
    assert [a for a in report["advisories"] if a["kind"] == "expired"] == [
        {"source": "project temp-rules.yaml", "kind": "expired", "entry": i} for i in (1, 3)
    ]


@pytest.mark.parametrize("bad", ["rules: [", "rules: invalid", "- malformed"])
def test_malformed_and_missing_do_not_abort(tmp_path, project, bad):
    base = layer(tmp_path, project)
    write(project / ".orchestra/temp-rules.yaml", bad)
    report = cli(project, base)
    assert report["files"]["AGENTS.md"]["status"] == "missing"
    assert report["files"]["KB README"]["status"] == "missing"
    assert report["files"]["project temp-rules.yaml"]["status"] == "malformed"
    assert report["roles"]["worker"]["temporary"]["bytes"] == 0


def test_missing_rules_separate_guides_and_strict_threshold(tmp_path, project):
    base = layer(tmp_path, project)
    write(project / "AGENTS.md", "界" * 4500)
    write(project / "CLAUDE.md", "界" * 4500)
    write(base / "temp-rules.yaml", yaml.safe_dump({"rules": [
        rule("global", "界" * (4 * temp_rules.MAX_TEXT // 5), project="*"),
        rule("local"),
    ]}))
    report = cli(project, base)
    assert report["guides"] == {"logical_bytes": 27000, "deduplicated_bytes": 27000}
    assert report["files"]["project temp-rules.yaml"]["status"] == "missing"
    assert {"source": "AGENTS.md", "kind": "above_80_percent"} in report["advisories"]
    assert report["temporary"]["out_of_scope"] == 1
    assert not any(a["source"] == "longest active rule text (authoring)" for a in report["advisories"])
    assert report["roles"]["worker"]["temporary"]["delivered"] == 1


def test_overlay_scope_isolation_truncation_and_redaction(tmp_path, monkeypatch):
    base = layer(tmp_path, CORE)
    global_file = base / "global/rules.d" / (MARKER + ".md")
    write(global_file, "界" * 6000)
    local = base / "projects" / MARKER
    write(local / "prompts.d/instructions.md", MARKER)
    write(local / "kb.d/topic.md", "# " + MARKER)
    write(base / "projects/unrelated/prompts.d/other.md", MARKER)
    write(base / "pipelines/default/prompts/base.md", MARKER)
    report = cli(CORE, base)
    assert report["overlay"]["scope_matched"]
    assert report["files"]["global rules.d 1"]["bytes"] == global_file.stat().st_size
    assert "project prompts.d 2" not in report["files"]
    assert "budget_exceeded" in kinds(report)
    monkeypatch.setenv(overlay.ENV_VAR, str(base))
    for role, expected in (("orchestrator", True), ("worker", False)):
        row = report["roles"][role]
        assert bool(row["overlay"]["bytes"]) == expected
        assert row["assembled"]["bytes"] == len(ROLE_SYSTEM_PROMPT("default", role, str(CORE)).encode())
    cli(CORE, base, markdown=True)


def test_invalid_overlay_and_invalid_index_are_redacted(tmp_path, project):
    base = layer(tmp_path, project)
    write(base / "overlay.yaml", MARKER + ": [")
    write(project / ".orchestra/kb/README.md", f"- [topic]({MARKER}.md) — {MARKER}\n")
    report = cli(project, base, fallback=True)
    assert report["overlay"]["fallback"] == "base"
    assert report["roles"] == {}
    assert {"validation_failed", "invalid_index_or_unsafe_tree"} <= kinds(report)


def test_missing_layer_and_module_are_reported_independently(tmp_path, project):
    base = layer(tmp_path, project)
    prompts = base / "pipelines/default"
    cfg = yaml.safe_load((pipeline.PIPELINES_DIR / "default/pipeline.yaml").read_text())
    cfg["defaults"]["prompt_layers"]["worker"].append(MARKER + ".md")
    cfg["roles"]["worker"]["modules"].append(MARKER)
    write(prompts / "pipeline.yaml", yaml.safe_dump(cfg))
    report = cli(project, base)
    assert "worker" not in report["roles"] and "full-cycle" in report["roles"]
    assert {"missing_layer_or_module", "assembly_unavailable"} <= kinds(report)


# Invalid overlays fall back to the checkout. Keep untracked core rules out of tests.
ISOLATE = """
import os, runpy, sys
sys.argv = sys.argv[1:]
core = os.path.dirname(os.path.dirname(sys.argv[0]))
def isolate(event, args):
    if event == 'open' and args[0] == os.path.join(core, '.orchestra', 'temp-rules.yaml'):
        raise FileNotFoundError
sys.addaudithook(isolate)
"""

# Observe even failed attempts and effects outside the project. No application patching.
PROBE = """
def observe(event, args):
    if event == 'open':
        if not (args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)
                or 'forbidden-target' in str(args[0])):
            return
    elif not event.startswith(('subprocess.', 'sqlite3.connect', 'socket.', 'os.mkdir',
                               'os.remove', 'os.rename', 'os.system', 'os.symlink')):
        return
    print(event, file=sys.stderr)
    sys.exit(71)
def profile(frame, event, arg):
    if event == 'call' and frame.f_code.co_name in ('active_block', 'ensure_migrated', 'kv_get', '_conn'):
        sys.exit(72)
sys.addaudithook(observe)
sys.setprofile(profile)
"""


def test_no_effects_project_execution_or_link_escapes(tmp_path, project):
    base = layer(tmp_path, project)
    trap = write(tmp_path / "forbidden-target", MARKER)
    write(project / "app/__init__.py", "raise SystemExit(73)")
    write(project / "yaml.py", "raise SystemExit(74)")
    write(project / "AGENTS.md", "safe")
    (project / "CLAUDE.md").symlink_to(trap)
    (project / ".orchestra").mkdir()
    (project / ".orchestra/temp-rules.yaml").symlink_to(trap)
    (base / "global").symlink_to(tmp_path)
    report = cli(project, base, probe=True)
    assert report["files"]["CLAUDE.md"]["status"] == "invalid_or_unsafe"
    assert report["files"]["project temp-rules.yaml"]["status"] == "invalid_or_unsafe"
    assert not report["overlay"]["active"]
    assert "worker" in report["roles"]
