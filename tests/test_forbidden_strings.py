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
