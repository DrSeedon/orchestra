"""PR-1A tests: hot-reload build_id(), pure deploy classifier, and CLI diff checker."""

from __future__ import annotations

import ast
import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECK_SCRIPT = REPO_ROOT / "scripts" / "check_restart_needed.py"


def _seed_frontend_tree(root: Path) -> tuple[Path, Path]:
    static = root / "static"
    templates = root / "templates"
    (static / "js").mkdir(parents=True)
    (static / "css" / "vendor").mkdir(parents=True)
    templates.mkdir(parents=True)

    (static / "js" / "app.js").write_text("console.log('app');\n", encoding="utf-8")
    (static / "css" / "style.css").write_text("body { color: #111; }\n", encoding="utf-8")
    (static / "css" / "chat-t3.css").write_text(".t3 { gap: 4px; }\n", encoding="utf-8")
    (static / "css" / "vendor" / "tailwind.css").write_text(".flex{display:flex}\n", encoding="utf-8")
    (static / "css" / "vendor" / "marked.min.js").write_text("/* vendor */\n", encoding="utf-8")
    (static / "favicon.svg").write_text("<svg></svg>\n", encoding="utf-8")

    (templates / "dashboard.html").write_text("<html><body>dash</body></html>\n", encoding="utf-8")
    (templates / "login.html").write_text("<html><body>login</body></html>\n", encoding="utf-8")
    (templates / "_globals.html").write_text("{% macro x() %}{% endmacro %}\n", encoding="utf-8")
    return static, templates


def _bump_mtime(path: Path, delta_ns: int = 10_000_000_000) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + delta_ns))


class TestHotReloadBuildId:
    @pytest.mark.parametrize(
        "rel_root,rel_path",
        [
            ("static", "css/chat-t3.css"),
            ("static", "css/vendor/tailwind.css"),
            ("static", "favicon.svg"),
            ("static", "js/app.js"),
            ("templates", "dashboard.html"),
            ("templates", "login.html"),
            ("templates", "_globals.html"),
        ],
    )
    def test_modifying_served_asset_or_template_flips_build_id(
        self, tmp_path, monkeypatch, rel_root, rel_path
    ):
        import app.deps as deps

        static, templates = _seed_frontend_tree(tmp_path)
        monkeypatch.setattr(deps, "_STATIC_DIR", static)
        monkeypatch.setattr(deps, "_TEMPLATE_DIR", templates)

        before = deps.build_id()
        target = (static if rel_root == "static" else templates) / rel_path
        target.write_text(target.read_text(encoding="utf-8") + "/* edit */\n", encoding="utf-8")
        _bump_mtime(target)
        after = deps.build_id()

        assert after != before
        assert deps.build_id() == after

    def test_adding_and_removing_new_css_file_flips_build_id(self, tmp_path, monkeypatch):
        import app.deps as deps

        static, templates = _seed_frontend_tree(tmp_path)
        monkeypatch.setattr(deps, "_STATIC_DIR", static)
        monkeypatch.setattr(deps, "_TEMPLATE_DIR", templates)

        initial = deps.build_id()
        new_css = static / "css" / "foo.css"
        new_css.write_text(".foo { display: block; }\n", encoding="utf-8")
        added = deps.build_id()
        assert added != initial

        new_css.unlink()
        removed = deps.build_id()
        assert removed == initial

    def test_same_mtime_different_size_still_flips_build_id(self, tmp_path, monkeypatch):
        import app.deps as deps

        static, templates = _seed_frontend_tree(tmp_path)
        monkeypatch.setattr(deps, "_STATIC_DIR", static)
        monkeypatch.setattr(deps, "_TEMPLATE_DIR", templates)

        target = static / "css" / "chat-t3.css"
        orig_st = target.stat()
        before = deps.build_id()

        target.write_text(".t3 { gap: 4px; padding: 12px; }\n", encoding="utf-8")
        os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        after = deps.build_id()

        assert target.stat().st_mtime_ns == orig_st.st_mtime_ns
        assert target.stat().st_size != orig_st.st_size
        assert after != before

    def test_third_party_vendor_and_unrelated_files_ignored(self, tmp_path, monkeypatch):
        import app.deps as deps

        static, templates = _seed_frontend_tree(tmp_path)
        monkeypatch.setattr(deps, "_STATIC_DIR", static)
        monkeypatch.setattr(deps, "_TEMPLATE_DIR", templates)

        before = deps.build_id()
        vendor = static / "css" / "vendor" / "marked.min.js"
        vendor.write_text("/* touched vendor */\n", encoding="utf-8")
        _bump_mtime(vendor)
        (tmp_path / "README.md").write_text("docs\n", encoding="utf-8")

        assert deps.build_id() == before

    def test_missing_dirs_and_broken_symlink_handled_cleanly(self, tmp_path, monkeypatch):
        import app.deps as deps

        monkeypatch.setattr(deps, "_STATIC_DIR", tmp_path / "missing-static")
        monkeypatch.setattr(deps, "_TEMPLATE_DIR", tmp_path / "missing-templates")
        assert deps.build_id() == "0"

        static, templates = _seed_frontend_tree(tmp_path)
        monkeypatch.setattr(deps, "_STATIC_DIR", static)
        monkeypatch.setattr(deps, "_TEMPLATE_DIR", templates)
        broken = static / "css" / "dangling.css"
        broken.symlink_to(tmp_path / "does-not-exist.css")

        val = deps.build_id()
        assert val != "0" and len(val) == 16

    def test_x_orchestra_build_header_updates_live_without_restart(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        import app.deps as deps
        from app.db import init_db

        static, templates = _seed_frontend_tree(tmp_path)
        monkeypatch.setattr(deps, "_STATIC_DIR", static)
        monkeypatch.setattr(deps, "_TEMPLATE_DIR", templates)
        monkeypatch.setattr("app.db.DB_PATH", tmp_path / "test.db")
        init_db()

        from app.main import app

        with TestClient(app) as client:
            monkeypatch.delenv("DASHBOARD_USER", raising=False)
            monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)

            r1 = client.head("/api/models")
            assert r1.status_code == 200
            b1 = r1.headers["X-Orchestra-Build"]

            css = static / "css" / "chat-t3.css"
            css.write_text(".t3 { gap: 8px; }\n", encoding="utf-8")
            _bump_mtime(css)
            r2 = client.head("/api/models")
            b2 = r2.headers["X-Orchestra-Build"]
            assert b2 != b1

            dash = templates / "dashboard.html"
            dash.write_text("<html><body>dash v2</body></html>\n", encoding="utf-8")
            _bump_mtime(dash)
            r3 = client.get("/api/models")
            b3 = r3.headers["X-Orchestra-Build"]
            assert b3 != b2


class TestDeployClassifier:
    def test_module_has_zero_app_imports(self):
        src = (REPO_ROOT / "app" / "deploy_classifier.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("app"), f"forbidden import: {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("app"), f"forbidden import from: {mod}"

    def test_static_only_is_hot_reload_only(self):
        from app.deploy_classifier import classify_changed_paths

        res = classify_changed_paths([
            "app/static/css/chat-t3.css",
            "app/static/css/vendor/tailwind.css",
            "app/static/js/connection.js",
            "app/static/favicon.svg",
        ])
        assert res["requires_web_restart"] is False
        assert res["requires_mux_restart"] is False
        assert res["hot_reload_only"] is True
        assert res["restart_triggers"] == []
        assert res["mux_triggers"] == []
        assert res["unknown_paths"] == []
        assert len(res["hot_reload_paths"]) == 4

    def test_template_pipeline_kb_docs_tests_no_restart(self):
        from app.deploy_classifier import classify_changed_paths

        paths = [
            "app/templates/dashboard.html",
            ".orchestra/pipelines/default/manifest.yaml",
            ".orchestra/pipelines/default/prompts/role-worker.md",
            ".orchestra/kb/rules-platform.md",
            ".orchestra/tasks/V-1414/report.md",
            "docs/architecture.md",
            "tests/test_hot_reload_build_id.py",
            "AGENTS.md",
            "CLAUDE.md",
            "README.md",
            "README.ru.md",
            "CHANGELOG.md",
            "TODO.md",
        ]
        res = classify_changed_paths(paths)
        assert res["requires_web_restart"] is False
        assert res["requires_mux_restart"] is False
        assert res["hot_reload_only"] is True
        assert res["restart_triggers"] == []
        assert res["unknown_paths"] == []
        assert res["hot_reload_paths"] == sorted(paths)

    def test_python_route_forces_web_restart_only(self):
        from app.deploy_classifier import classify_changed_paths

        res = classify_changed_paths(["app/routes/system.py", "app/static/js/app.js"])
        assert res["requires_web_restart"] is True
        assert res["requires_mux_restart"] is False
        assert res["hot_reload_only"] is False
        assert res["restart_triggers"] == ["app/routes/system.py"]
        assert res["mux_triggers"] == []
        assert res["hot_reload_paths"] == ["app/static/js/app.js"]
        assert res["unknown_paths"] == []

    @pytest.mark.parametrize(
        "mux_path",
        [
            "app/acp_mux.py",
            "app/acp_mux_client.py",
            "app/acp_mux_policy.py",
            "app/antigravity_acp.py",
            "app/agy_acp_mux_daemon.py",
            "app/native_requests.py",
        ],
    )
    def test_mux_python_triggers_both_web_and_mux_restart(self, mux_path):
        from app.deploy_classifier import classify_changed_paths

        res = classify_changed_paths([mux_path])
        assert res["requires_web_restart"] is True
        assert res["requires_mux_restart"] is True
        assert res["hot_reload_only"] is False
        assert res["restart_triggers"] == [mux_path]
        assert res["mux_triggers"] == [mux_path]
        assert res["unknown_paths"] == []

    def test_deploy_agy_unit_triggers_mux_only(self):
        from app.deploy_classifier import classify_changed_paths

        res = classify_changed_paths(["deploy/agy-acp-mux.service"])
        assert res["requires_web_restart"] is False
        assert res["requires_mux_restart"] is True
        assert res["hot_reload_only"] is False
        assert res["mux_triggers"] == ["deploy/agy-acp-mux.service"]
        assert res["restart_triggers"] == ["deploy/agy-acp-mux.service"]
        assert res["unknown_paths"] == []

    @pytest.mark.parametrize(
        "path",
        ["deploy/orchestra.service", "pyproject.toml", "uv.lock", "app/schema.sql", ".env.example"],
    )
    def test_packaging_schema_and_web_deploy_force_web_restart(self, path):
        from app.deploy_classifier import classify_changed_paths

        res = classify_changed_paths([path])
        assert res["requires_web_restart"] is True
        assert res["hot_reload_only"] is False
        assert path in res["restart_triggers"]
        assert res["unknown_paths"] == []

    def test_unknown_top_level_py_fails_closed(self):
        from app.deploy_classifier import classify_changed_paths

        res = classify_changed_paths(["top_level_helper.py"])
        assert res["requires_web_restart"] is True
        assert res["requires_mux_restart"] is False
        assert res["hot_reload_only"] is False
        assert res["unknown_paths"] == ["top_level_helper.py"]
        assert res["restart_triggers"] == ["top_level_helper.py"]

    def test_python_file_under_static_never_hot_reloads(self):
        from app.deploy_classifier import classify_changed_paths

        res = classify_changed_paths(["app/static/sneaky.py"])
        assert res["requires_web_restart"] is True
        assert res["hot_reload_only"] is False
        assert res["hot_reload_paths"] == []

    def test_empty_and_normalized_paths(self):
        from app.deploy_classifier import classify_changed_paths

        empty = classify_changed_paths([])
        assert empty == {
            "requires_web_restart": False,
            "requires_mux_restart": False,
            "hot_reload_only": True,
            "restart_triggers": [],
            "mux_triggers": [],
            "hot_reload_paths": [],
            "unknown_paths": [],
        }

        norm = classify_changed_paths([
            "./app/static/js/app.js",
            "app\\static\\js\\app.js",
            "   ",
        ])
        assert norm["hot_reload_only"] is True
        assert norm["hot_reload_paths"] == ["app/static/js/app.js"]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_temp_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app" / "static" / "css").mkdir(parents=True)
    (repo / "app" / "routes").mkdir(parents=True)
    (repo / "app" / "static" / "css" / "chat-t3.css").write_text("/* v1 */\n", encoding="utf-8")
    (repo / "app" / "routes" / "system.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


class TestCheckRestartNeededCLI:
    def test_cli_json_static_only_and_python_commits(self, tmp_path):
        repo = tmp_path / "repo"
        c1 = _init_temp_git_repo(repo)

        # Commit 2: static-only change
        (repo / "app" / "static" / "css" / "chat-t3.css").write_text("/* v2 */\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "css tweak")
        c2 = _git(repo, "rev-parse", "HEAD")

        proc_static = subprocess.run(
            [sys.executable, str(CHECK_SCRIPT), "--base", c1, "--head", c2, "--json", "--no-live"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_static.returncode == 0, proc_static.stderr
        data_static = json.loads(proc_static.stdout)
        assert data_static["base"] == c1
        assert data_static["base_source"] == "arg"
        assert data_static["head"] == c2
        assert data_static["requires_web_restart"] is False
        assert data_static["requires_mux_restart"] is False
        assert data_static["hot_reload_only"] is True
        assert data_static["hot_reload_paths"] == ["app/static/css/chat-t3.css"]

        # Commit 3: Python + mux change
        (repo / "app" / "acp_mux.py").write_text("V = 2\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "mux change")
        c3 = _git(repo, "rev-parse", "HEAD")

        proc_mux = subprocess.run(
            [sys.executable, str(CHECK_SCRIPT), "--base", c2, "--head", c3, "--json", "--no-live"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_mux.returncode == 0, proc_mux.stderr
        data_mux = json.loads(proc_mux.stdout)
        assert data_mux["requires_web_restart"] is True
        assert data_mux["requires_mux_restart"] is True
        assert data_mux["hot_reload_only"] is False
        assert data_mux["mux_triggers"] == ["app/acp_mux.py"]

    def test_cli_default_base_prefers_live_then_last_known_good_then_head_parent(self, tmp_path):
        repo = tmp_path / "repo"
        c1 = _init_temp_git_repo(repo)

        # Commit 2: Python change
        (repo / "app" / "routes" / "system.py").write_text("X = 2\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "py change")

        # Commit 3: CSS-only change on top
        (repo / "app" / "static" / "css" / "chat-t3.css").write_text("/* v3 */\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "css change")

        # Without last-known-good tag and without live server: falls back to HEAD~1 (css-only)
        proc_parent = subprocess.run(
            [sys.executable, str(CHECK_SCRIPT), "--json", "--no-live"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_parent.returncode == 0, proc_parent.stderr
        d_parent = json.loads(proc_parent.stdout)
        assert d_parent["base_source"] == "HEAD~1"
        assert d_parent["hot_reload_only"] is True

        # With last-known-good pointing at c1: catches commit 2's Python change!
        _git(repo, "tag", "last-known-good", c1)
        proc_lkg = subprocess.run(
            [sys.executable, str(CHECK_SCRIPT), "--json", "--no-live"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_lkg.returncode == 0, proc_lkg.stderr
        d_lkg = json.loads(proc_lkg.stdout)
        assert d_lkg["base"] == c1
        assert d_lkg["base_source"] == "last-known-good"
        assert d_lkg["requires_web_restart"] is True
        assert d_lkg["restart_triggers"] == ["app/routes/system.py"]

        # With live HTTP stub returning process.code_rev = c1, live_code_rev wins!
        payload = json.dumps({"pending": False, "process": {"code_rev": c1}}).encode("utf-8")

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            proc_live = subprocess.run(
                [
                    sys.executable,
                    str(CHECK_SCRIPT),
                    "--json",
                    "--status-url",
                    f"http://127.0.0.1:{port}/api/restart/pending",
                ],
                cwd=repo,
                capture_output=True,
                text=True,
                check=False,
            )
        finally:
            server.shutdown()
            server.server_close()

        assert proc_live.returncode == 0, proc_live.stderr
        d_live = json.loads(proc_live.stdout)
        assert d_live["base"] == c1
        assert d_live["base_source"] == "live_code_rev"
        assert d_live["requires_web_restart"] is True

    def test_cli_rename_out_of_app_still_requires_restart_and_human_output_works(self, tmp_path):
        repo = tmp_path / "repo"
        c1 = _init_temp_git_repo(repo)
        (repo / "docs").mkdir(parents=True)
        _git(repo, "mv", "app/routes/system.py", "docs/archived_system.md")
        _git(repo, "commit", "-m", "move py to docs")

        proc = subprocess.run(
            [sys.executable, str(CHECK_SCRIPT), "--base", c1, "--head", "HEAD", "--json", "--no-live"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["requires_web_restart"] is True
        assert "app/routes/system.py" in data["restart_triggers"]

        # Human-readable output also exits 0 cleanly.
        proc_human = subprocess.run(
            [sys.executable, str(CHECK_SCRIPT), "--base", c1, "--head", "HEAD", "--no-live"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_human.returncode == 0, proc_human.stderr
        assert "RESTART_REQUIRED" in proc_human.stdout

    def test_cli_invalid_base_exits_nonzero(self, tmp_path):
        repo = tmp_path / "repo"
        _init_temp_git_repo(repo)
        proc = subprocess.run(
            [sys.executable, str(CHECK_SCRIPT), "--base", "no-such-rev", "--json", "--no-live"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        assert "Invalid --base" in proc.stderr
