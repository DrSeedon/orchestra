"""Case-insensitive publication rules, including rendered diagnostics."""

import gzip
import io
import subprocess
import zipfile

import pytest

from app import forbidden_strings as guard
from app import publication_secrets as secrets


@pytest.fixture
def rules(tmp_path):
    path = tmp_path / "forbidden-strings.txt"
    path.write_text("# comment\n ci:  acmeorg  \nci:  \nExactID\nci:a.b+\n")
    return guard.load_rules(path)


def test_literal_modes_do_not_change_credentials(rules):
    assert len(rules) == 3
    assert guard.scan_text("exactid axb+", "file", rules) == []
    assert guard.scan_text("ExactID", "file", rules) == ["file: forbidden-string line 4 of forbidden-strings.txt"]
    assert secrets.safe_text("A.B+ exactid ExactID", rules) == "[redacted] exactid [redacted]"
    assert guard.scan_text("value", "file", [("env", "ci:value")]) == []
    assert guard.scan_text("ci:value", "file", [("env", "ci:value")]) == ["file: env"]


@pytest.mark.parametrize("term", ["acmeorg", "AcmeOrg", "ACMEORG"])
def test_helpers_and_archives_redact_every_variant(rules, term):
    origin = f"{term}/notes"
    assert secrets.safe_text("AcmeOrg ACMEORG acmeorg", rules) == "[redacted] " * 2 + "[redacted]"
    assert secrets.content_findings(f"hello\n{term}", origin, rules, 7)[0].startswith("[redacted]/notes:8:")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(origin, gzip.compress(term.encode()))
    for findings in (
        secrets.findings(term, origin, rules),
        secrets.archive_findings(term, origin, rules),
        guard.scan_text(term, origin, rules),
        guard.scan_patch(f"+++ b/{origin}\n@@ -0,0 +1 @@\n+safe", rules),
        guard.scan_patch(f"+++ b/notes\n@@ -0,0 +1 @@\n+{term}", rules),
        guard.scan_archive(archive.getvalue(), origin, rules),
    ):
        assert findings and "forbidden-string line 2" in findings[0]
        assert "acmeorg" not in guard.block_message(findings).lower()
    assert guard.scan_patch(f"+++ b/notes\n@@ -1 +0,0 @@\n-{term}", rules) == []


@pytest.mark.parametrize("source", ["message", "path", "contents", "archive"])
@pytest.mark.parametrize("term", ["acmeorg", "AcmeOrg", "ACMEORG"])
def test_squash_and_range_reject_each_source(tmp_path, rules, source, term):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "test@example.invalid")
    git("commit", "--allow-empty", "-qm", "base")
    base = git("rev-parse", "HEAD")
    filename = term if source == "path" else "notes"
    payload = term.encode() if source == "contents" else b""
    if source == "archive":
        payload = gzip.compress(term.encode())
    (tmp_path / filename).write_bytes(payload)
    git("add", filename)
    message = term if source == "message" else "update"
    git("commit", "-qm", message)
    for findings in (
        guard.scan_tree(tmp_path, base, "HEAD", rules, message),
        guard.scan_range(tmp_path, base, "HEAD", rules),
    ):
        assert findings and "forbidden-string line 2" in findings[0]
        assert "acmeorg" not in guard.block_message(findings).lower()


def _init_git_repo(repo):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    repo.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "test@example.invalid")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "-qm", "base")
    return git


def test_two_layer_separation_and_public_list_ignored_by_literal_rules(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    git = _init_git_repo(repo)
    layer1 = tmp_path / "layer1.txt"
    layer1.write_text("ci:secret-token-alpha\n", encoding="utf-8")
    layer2 = tmp_path / "layer2.txt"
    layer2.write_text("ci:studio-demo\n", encoding="utf-8")
    monkeypatch.setenv(guard.ENV_VAR, str(layer1))
    monkeypatch.setenv(guard.PUBLIC_ENV_VAR, str(layer2))
    monkeypatch.delenv(guard.OVERLAY_ENV_VAR, raising=False)

    # Also ensure data/secrets/public-forbidden-strings.txt is not ingested as a raw credential literal.
    data_dir = tmp_path / "data"
    secrets_dir = data_dir / "secrets"
    secrets_dir.mkdir(parents=True)
    (secrets_dir / "public-forbidden-strings.txt").write_text("studio-demo-extra-long-literal\n", encoding="utf-8")
    raw_literals = [val for _, val in secrets.literal_rules(repo, data_dir=data_dir)]
    assert "studio-demo-extra-long-literal" not in raw_literals

    full_rules = guard.load_rules(guard.list_path(repo), include_public=True)
    secrets_only_rules = guard.load_rules(guard.list_path(repo), include_public=False)

    assert guard.scan_text("project studio-demo", "notes.md", full_rules)
    assert guard.scan_text("project studio-demo", "notes.md", secrets_only_rules) == []
    assert guard.scan_text("SECRET-TOKEN-ALPHA", "notes.md", secrets_only_rules)

    base = git("rev-parse", "HEAD")
    (repo / "notes.md").write_text("working on studio-demo\n", encoding="utf-8")
    git("add", "notes.md")
    git("commit", "-qm", "add notes")
    assert guard.scan_range(repo, base, "HEAD", [], include_public=True)
    assert guard.scan_range(repo, base, "HEAD", [], include_public=False) == []
    assert guard.scan_tree(repo, base, "HEAD", [], "update", include_public=True)
    assert guard.scan_tree(repo, base, "HEAD", [], "update", include_public=False) == []


def test_fail_closed_when_explicit_env_dictionaries_missing_or_empty(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    valid_l1 = tmp_path / "l1.txt"
    valid_l1.write_text("secret-one\n", encoding="utf-8")
    valid_l2 = tmp_path / "l2.txt"
    valid_l2.write_text("brand-one\n", encoding="utf-8")
    empty_file = tmp_path / "empty.txt"
    empty_file.write_text("# only comments\n   \n# ci:ignored\n", encoding="utf-8")

    # 1. Explicit Layer 1 missing or empty -> RuntimeError
    monkeypatch.setenv(guard.ENV_VAR, str(tmp_path / "missing-l1.txt"))
    monkeypatch.setenv(guard.PUBLIC_ENV_VAR, str(valid_l2))
    monkeypatch.delenv(guard.OVERLAY_ENV_VAR, raising=False)
    with pytest.raises(RuntimeError, match="not found"):
        guard.load_rules(guard.list_path(repo))
    with pytest.raises(RuntimeError, match="not found"):
        guard.load_rules(guard.list_path(repo), include_public=False)

    monkeypatch.setenv(guard.ENV_VAR, str(empty_file))
    with pytest.raises(RuntimeError, match="0 active rules"):
        guard.load_rules(guard.list_path(repo))

    # 2. Explicit Layer 2 missing or empty -> RuntimeError when include_public=True
    monkeypatch.setenv(guard.ENV_VAR, str(valid_l1))
    monkeypatch.setenv(guard.PUBLIC_ENV_VAR, str(tmp_path / "missing-l2.txt"))
    with pytest.raises(RuntimeError, match="not found"):
        guard.load_rules(guard.list_path(repo), include_public=True)
    # include_public=False skips Layer 2
    assert guard.load_rules(guard.list_path(repo), include_public=False)

    monkeypatch.setenv(guard.PUBLIC_ENV_VAR, str(empty_file))
    with pytest.raises(RuntimeError, match="0 active rules"):
        guard.load_rules(guard.list_path(repo), include_public=True)

    # 3. Explicit ORCHESTRA_OVERLAY_DIR missing dir, missing security list, or empty security list -> RuntimeError
    monkeypatch.setenv(guard.PUBLIC_ENV_VAR, str(valid_l2))
    monkeypatch.setenv(guard.OVERLAY_ENV_VAR, str(tmp_path / "no-such-overlay"))
    with pytest.raises(RuntimeError, match="directory not found"):
        guard.load_rules(guard.list_path(repo), include_public=True)

    overlay = tmp_path / "overlay"
    overlay.mkdir()
    monkeypatch.setenv(guard.OVERLAY_ENV_VAR, str(overlay))
    with pytest.raises(RuntimeError, match="not found"):
        guard.load_rules(guard.list_path(repo), include_public=True)

    sec = overlay / "security"
    sec.mkdir()
    (sec / "public-forbidden-strings.txt").write_text("# comment only\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="0 active rules"):
        guard.load_rules(guard.list_path(repo), include_public=True)

    # 4. Unset env vars in a clean clone (no data/secrets/*.txt) remain non-fatal.
    monkeypatch.delenv(guard.ENV_VAR, raising=False)
    monkeypatch.delenv(guard.PUBLIC_ENV_VAR, raising=False)
    monkeypatch.delenv(guard.OVERLAY_ENV_VAR, raising=False)
    assert guard.load_rules(guard.list_path(repo), include_public=True) == secrets.literal_rules(repo)


def test_overlay_auto_derived_dictionary_guards_length_word_boundaries_and_allowlist(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    l1 = tmp_path / "l1.txt"
    l1.write_text("layer1-secret-val\n", encoding="utf-8")
    monkeypatch.setenv(guard.ENV_VAR, str(l1))
    monkeypatch.delenv(guard.PUBLIC_ENV_VAR, raising=False)

    overlay = tmp_path / "overlay"
    (overlay / "security").mkdir(parents=True)
    (overlay / "security" / "public-forbidden-strings.txt").write_text(
        "ci:exactsubbrand\n", encoding="utf-8"
    )
    (overlay / "projects.yaml").write_text(
        "version: 1\n"
        "projects:\n"
        "  - tag: orchestra\n"
        "    name: Orchestra Default Studio\n"
        "    write_namespace: orchestra_server\n"
        "    namespaces:\n"
        "      orchestra_server: Default Media\n"
        "  - tag: acme\n"
        "    name: Northwind Portal\n"
        "    write_namespace: studio-demo\n"
        "    namespaces:\n"
        "      studio-demo: AcmeOrg Workspace\n",
        encoding="utf-8",
    )
    (overlay / "provider_accounts.json").write_text(
        '{"accounts": {'
        '"acme-claude": {"provider": "claude", "display_name": "Zirconium Team", "badge": "ZIRC"},'
        '"heliosops": {"provider": "codex", "display_name": "Default Server", "badge": "HELIOS"}'
        "}}",
        encoding="utf-8",
    )
    monkeypatch.setenv(guard.OVERLAY_ENV_VAR, str(overlay))

    rules = guard.load_rules(guard.list_path(repo), include_public=True)

    # Auto-derived terms >= 5 chars catch word-bounded hits (case-insensitive) without leaking values.
    for hit in (
        "see Northwind now",
        "path/acmeorg/notes.md",
        "foo_studio-demo_bar",
        "account=acme-claude",
        "using Zirconium today",
        "badge: helios",
        "run heliosops task",
    ):
        found = guard.scan_text(hit, "doc.md", rules)
        assert found, f"expected auto-derived match for: {hit!r}"
        msg = guard.block_message(found).lower()
        for sensitive in ("northwind", "acmeorg", "studio-demo", "zirconium", "helios"):
            assert sensitive not in msg

    # Word-boundary guard: auto-derived terms MUST NOT trigger inside unrelated longer words.
    for safe in (
        "supernorthwindx",
        "myacmeorg2",
        "xheliosops1",
        "prezirconium9",
    ):
        assert guard.scan_text(safe, "doc.md", rules) == [], f"false positive on {safe!r}"

    # Minimum length < 5 skipped ("acme" and "ZIRC" are 4 chars).
    assert guard.scan_text("acme and ZIRC are four chars", "doc.md", rules) == []

    # Common-word allowlist + allowlist-only compounds never trigger.
    assert guard.scan_text(
        "orchestra default claude codex gemini grok local media studio projects server client worker "
        "admin backup global public private overlay scripts tests shared alpha example orchestra_server",
        "doc.md",
        rules,
    ) == []

    # Explicit ci: entry in security/public-forbidden-strings.txt keeps substring matching!
    assert guard.scan_text("prefixExactSubBrandSuffix", "doc.md", rules)
