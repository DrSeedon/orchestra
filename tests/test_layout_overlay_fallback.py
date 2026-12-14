"""Regression tests for V-1525: .orchestra/layout.json fallback via overlay & gitignored public core."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from app import orchestra_layout as layout
from app import overlay, private_folder, prompting


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")


def _make_overlay(root: Path, *, with_layout: bool = True) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "overlay.yaml").write_text("overlay_schema_version: 1\n", encoding="utf-8")
    if with_layout:
        (root / "layout.json").write_text(
            json.dumps({"schema_version": 1, "layout": ".orchestra", "managed_paths": ["archive", "kb", "tasks", "workers"]}) + "\n",
            encoding="utf-8",
        )
    return root


def _make_public_core_repo(repo: Path) -> Path:
    _init_repo(repo)
    (repo / ".gitignore").write_text(
        ".orchestra/*\n!.orchestra/pipelines/\n!.orchestra/pipelines/**\n!.orchestra/kb/\n!.orchestra/kb/**\n",
        encoding="utf-8",
    )
    (repo / ".orchestra" / "pipelines" / "default").mkdir(parents=True, exist_ok=True)
    (repo / ".orchestra" / "pipelines" / "default" / "pipeline.yaml").write_text("name: default\n", encoding="utf-8")
    (repo / ".orchestra" / "kb").mkdir(parents=True, exist_ok=True)
    (repo / ".orchestra" / "kb" / "README.md").write_text("# KB\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", ".orchestra/pipelines/default/pipeline.yaml", ".orchestra/kb/README.md")
    _git(repo, "commit", "-m", "initial public core")
    return repo


def test_overlay_layout_resolves_core_repo_and_linked_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    core = _make_public_core_repo(tmp_path / "core")
    wt = tmp_path / "wt-worker"
    _git(core, "worktree", "add", "-q", "-b", "task-1/worker", str(wt), "main")

    ov = _make_overlay(tmp_path / "overlay", with_layout=True)
    monkeypatch.setattr(overlay, "_THIS_CHECKOUT_ROOT", core)
    monkeypatch.setenv("ORCHESTRA_OVERLAY_DIR", str(ov))
    overlay.reset_cache()

    assert overlay.overlay_layout_file(core) == ov.resolve() / "layout.json"
    assert overlay.overlay_layout_file(wt) == ov.resolve() / "layout.json"
    assert layout.has_effective_layout(core) is True
    assert layout.has_effective_layout(wt) is True
    assert layout._layout_state(core)[0] == "current"
    assert layout._layout_state(wt)[0] == "current"

    # Worker memory loads cleanly without ORCHESTRA_LAYOUT_MISSING on both main and linked worktree.
    assert prompting.load_worker_memory("orchestrator", "orchestrator", str(core)) == ""
    assert prompting.load_worker_memory("worker", "worker", str(core), repository_path=str(wt)) == ""

    # ensure_main_private also recognizes overlay layout.
    priv = private_folder.ensure_main_private(core)
    assert priv is not None and priv.is_dir()


def test_fresh_public_core_clone_without_overlay_has_effective_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    core = _make_public_core_repo(tmp_path / "public-clone")
    wt = tmp_path / "public-clone-wt"
    _git(core, "worktree", "add", "-q", "-b", "task-2/worker", str(wt), "main")

    monkeypatch.delenv("ORCHESTRA_OVERLAY_DIR", raising=False)
    overlay.reset_cache()

    assert not (core / ".orchestra" / "layout.json").exists()
    assert not (wt / ".orchestra" / "layout.json").exists()
    assert layout.has_effective_layout(core) is True
    assert layout.has_effective_layout(wt) is True
    assert layout._layout_state(core)[0] == "current"
    assert layout._layout_state(wt)[0] == "current"
    assert prompting.load_worker_memory("worker", "worker", str(core), repository_path=str(wt)) == ""


def test_gitignored_base_layout_resolves_for_linked_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "project"
    _init_repo(repo)
    (repo / ".gitignore").write_text(".orchestra/layout.json\n", encoding="utf-8")
    (repo / ".orchestra" / "kb").mkdir(parents=True, exist_ok=True)
    (repo / ".orchestra" / "kb" / "README.md").write_text("# KB\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", ".orchestra/kb/README.md")
    _git(repo, "commit", "-m", "init")
    # Local gitignored layout.json present only in main checkout.
    (repo / ".orchestra" / "layout.json").write_text(
        json.dumps({"schema_version": 1, "layout": ".orchestra", "managed_paths": ["kb"]}) + "\n",
        encoding="utf-8",
    )
    wt = tmp_path / "project-wt"
    _git(repo, "worktree", "add", "-q", "-b", "task-3/worker", str(wt), "main")

    monkeypatch.delenv("ORCHESTRA_OVERLAY_DIR", raising=False)
    overlay.reset_cache()

    assert not (wt / ".orchestra" / "layout.json").exists()
    assert layout.resolve_layout_file(wt) == repo / ".orchestra" / "layout.json"
    assert layout.has_effective_layout(wt) is True
    assert prompting.load_worker_memory("worker", "worker", str(repo), repository_path=str(wt)) == ""


def test_unrelated_unmigrated_repo_still_raises_even_with_overlay_or_nested_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    core = _make_public_core_repo(tmp_path / "core")
    ov = _make_overlay(tmp_path / "overlay", with_layout=True)
    monkeypatch.setattr(overlay, "_THIS_CHECKOUT_ROOT", core)
    monkeypatch.setenv("ORCHESTRA_OVERLAY_DIR", str(ov))
    overlay.reset_cache()

    # Unrelated repo missing .orchestra/layout.json (and even a worktree nested inside core/worktrees/).
    other = tmp_path / "third-party"
    _init_repo(other)
    (other / ".orchestra" / "kb").mkdir(parents=True, exist_ok=True)
    (other / ".orchestra" / "kb" / "README.md").write_text("# Other\n", encoding="utf-8")
    _git(other, "add", ".orchestra/kb/README.md")
    _git(other, "commit", "-m", "other init")
    nested_wt = core / "worktrees" / "other-slug" / "worker"
    nested_wt.parent.mkdir(parents=True, exist_ok=True)
    _git(other, "worktree", "add", "-q", "-b", "task-other/w", str(nested_wt), "main")

    assert overlay.overlay_layout_file(other) is None
    assert overlay.overlay_layout_file(nested_wt) is None
    assert layout.has_effective_layout(other) is False
    assert layout.has_effective_layout(nested_wt) is False
    with pytest.raises(layout.LayoutMigrationError) as exc_other:
        prompting.load_worker_memory("w", "worker", str(other))
    assert exc_other.value.code == "ORCHESTRA_LAYOUT_MISSING"
    with pytest.raises(layout.LayoutMigrationError) as exc_nested:
        prompting.load_worker_memory("w", "worker", str(other), repository_path=str(nested_wt))
    assert exc_nested.value.code == "ORCHESTRA_LAYOUT_MISSING"


def test_legacy_old_layout_branch_on_core_repo_never_masked_by_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    core = _make_public_core_repo(tmp_path / "core")
    wt = tmp_path / "wt-old"
    _git(core, "worktree", "add", "-q", "-b", "legacy/branch", str(wt), "main")
    (wt / "docs" / "tasks").mkdir(parents=True, exist_ok=True)
    (wt / "docs" / "tasks" / "note.md").write_text("legacy\n", encoding="utf-8")

    ov = _make_overlay(tmp_path / "overlay", with_layout=True)
    monkeypatch.setattr(overlay, "_THIS_CHECKOUT_ROOT", core)
    monkeypatch.setenv("ORCHESTRA_OVERLAY_DIR", str(ov))
    overlay.reset_cache()

    assert layout.resolve_layout_file(wt) is None
    assert layout.has_effective_layout(wt) is False
