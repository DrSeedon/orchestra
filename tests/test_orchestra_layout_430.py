"""Frozen RED acceptance for task #430: project state moves under .orchestra/."""

# LEGACY_PATH_FIXTURE: old roots in this file are intentional negative controls.

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import shlex
import sqlite3
import subprocess
import sys
import uuid
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
FINAL_DOC_FILES = {
    "banner.png",
    "dashboard.png",
    "orchestrator-vps-onboarding.md",
    "telegram-bot-api.service.template",
    "tg-local-api-setup.md",
}
MOVE_PREFIXES = {
    "docs/kb/": ".orchestra/kb/",
    "docs/tasks/": ".orchestra/tasks/",
    "docs/workers/": ".orchestra/workers/",
    "docs/archive/": ".orchestra/archive/",
    "pipelines/": ".orchestra/pipelines/",
    "docs/artifacts/": ".orchestra/artifacts/",
    "docs/experiments/": ".orchestra/experiments/",
    "docs/research/": ".orchestra/research/",
    "docs/reviews/": ".orchestra/reviews/",
    "docs/tg-media/": ".orchestra/tg-media/",
}
MOVE_FILES = {
    "docs/codex-field-guide.md": ".orchestra/guides/codex-field-guide.md",
    "docs/grok-field-guide.md": ".orchestra/guides/grok-field-guide.md",
    "docs/measuring.md": ".orchestra/guides/measuring.md",
    "docs/team-structure.md": ".orchestra/guides/team-structure.md",
    "docs/HANDOFF-from-laptop.md": ".orchestra/archive/HANDOFF-from-laptop.md",
    "docs/codex-full-review.md": ".orchestra/reviews/codex-full-review.md",
    "docs/codex-subscription-usage-research-2026-07.md": ".orchestra/research/codex-subscription-usage-research-2026-07.md",
    "docs/fork-analysis.md": ".orchestra/research/fork-analysis.md",
    "docs/proxy-speed-benchmark.md": ".orchestra/research/proxy-speed-benchmark.md",
    "docs/research-context-bug.md": ".orchestra/research/research-context-bug.md",
    "docs/research-context-full.md": ".orchestra/research/research-context-full.md",
    "docs/research-deepgram.md": ".orchestra/research/research-deepgram.md",
    "docs/research-multiproject.md": ".orchestra/research/research-multiproject.md",
    "docs/architecture.png": ".orchestra/artifacts/architecture.png",
    "docs/fleet-looping.png": ".orchestra/artifacts/fleet-looping.png",
}
FROZEN_EVIDENCE_MANIFEST_SHA256 = "83559af2e573185f5d685f25cefeeb8b94083819f59e91a9b4881e06ddb5b289"


def _mainline_ref() -> str:
    """Имя, под которым mainline РЕАЛЬНО существует в этом чекауте.

    На GitHub-раннере локальной ветки `main` нет даже при `fetch-depth: 0`: checkout
    создаёт локально только выбранную ветку, а mainline остаётся удалённой
    (`origin/main`). Голое `git log main` там отвечает `fatal: bad revision 'main'` —
    то есть тест падал не по предмету, а по имени ссылки.
    """
    for candidate in ("main", "origin/main", "refs/remotes/origin/main"):
        probe = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"],
            capture_output=True, text=True,
        )
        if probe.returncode == 0 and probe.stdout.strip():
            return candidate
    raise AssertionError(
        "mainline не найден ни как `main`, ни как `origin/main` — чекаут без истории "
        "(`fetch-depth: 1`) не годится для проверки переезда"
    )


def _commit_that_added(path: str) -> str:
    """Самый ранний коммит mainline, добавивший путь. Якорь ищется в ИСТОРИИ, а не в файле.

    Записанный SHA протухает молча: ветки воркеров мержатся squash, и их коммиты в
    mainline не попадают вовсе. Производный якорь переживает squash и любую пересборку
    веток — пока в истории есть сам факт добавления пути.
    """
    out = subprocess.check_output(
        ["git", "-C", str(ROOT), "log", _mainline_ref(), "--diff-filter=A", "--format=%H",
         "--", path],
        text=True,
    ).split()
    assert out, f"в истории mainline нет коммита, добавившего {path}"
    return out[-1]


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=check,
    )


def _old_layout_repo(tmp_path: Path, name: str = "project") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "task430@example.invalid")
    _git(repo, "config", "user.name", "task430")
    (repo / ".gitignore").write_text("workers/\n", encoding="utf-8")
    for dirname in ("kb", "tasks", "workers", "archive"):
        destination = repo / "docs" / dirname
        destination.mkdir(parents=True)
        (destination / f"{dirname}.md").write_text(f"{dirname}\n", encoding="utf-8")
    (repo / "README.md").write_text("project\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "old layout")
    return repo


def _layout_module():
    module_path = ROOT / "app" / "orchestra_layout.py"
    assert module_path.is_file(), "T1 missing forced migration engine app/orchestra_layout.py"
    spec = importlib.util.spec_from_file_location("app.orchestra_layout", module_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(spec.name)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if previous is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = previous
    return module


def _assert_repair_message(error: BaseException, code: str, repo: Path) -> list[str]:
    message = str(error)
    assert code in message
    command = error.repair_command
    assert message.count(command) == 1
    tokens = shlex.split(command)
    assert tokens[-2:] == ["--repair", str(repo.resolve())]
    assert Path(tokens[-3]).name == "migrate_orchestra_layout.py"
    assert Path(tokens[-3]).is_absolute()
    return tokens


def test_t1_forced_project_migration_is_committed_and_idempotent(tmp_path: Path):
    layout = _layout_module()
    repo = _old_layout_repo(tmp_path)
    before = int(_git(repo, "rev-list", "--count", "HEAD").stdout)

    result = layout.migrate_project_layout(repo, repair=False)

    assert result["status"] == "migrated"
    assert int(_git(repo, "rev-list", "--count", "HEAD").stdout) == before + 1
    assert _git(repo, "status", "--porcelain").stdout == ""
    assert (repo / ".orchestra" / "layout.json").is_file()
    for dirname in ("kb", "tasks", "workers", "archive"):
        assert (repo / ".orchestra" / dirname / f"{dirname}.md").read_text() == f"{dirname}\n"
        assert not (repo / "docs" / dirname).exists()
    ignored = _git(
        repo, "check-ignore", ".orchestra/workers/workers.md", check=False
    )
    assert ignored.returncode == 1, ignored.stdout
    ignored_new_task = _git(
        repo, "check-ignore", "--no-index", ".orchestra/tasks/new-task/report.md", check=False
    )
    assert ignored_new_task.returncode == 0, ignored_new_task.stdout

    second = layout.migrate_project_layout(repo, repair=False)
    assert second["status"] == "already_current"
    assert int(_git(repo, "rev-list", "--count", "HEAD").stdout) == before + 1
    assert _git(repo, "status", "--porcelain").stdout == ""


def test_t1_partial_missing_and_dirty_states_are_loud_and_repairable(tmp_path: Path):
    layout = _layout_module()
    partial = _old_layout_repo(tmp_path, "partial")
    (partial / ".orchestra").mkdir()
    _git(partial, "mv", "docs/kb", ".orchestra/kb")
    _git(partial, "commit", "-qm", "simulate interrupted migration")

    with pytest.raises(layout.LayoutMigrationError) as partial_error:
        layout.migrate_project_layout(partial, repair=False)
    repair_command = _assert_repair_message(
        partial_error.value, "ORCHESTRA_LAYOUT_PARTIAL", partial
    )
    repaired = subprocess.run(repair_command, text=True, capture_output=True)
    assert repaired.returncode == 0, repaired.stdout + repaired.stderr
    assert json.loads(repaired.stdout)["status"] == "repaired"
    assert _git(partial, "status", "--porcelain").stdout == ""

    missing = tmp_path / "missing"
    missing.mkdir()
    _git(missing, "init", "-q")
    with pytest.raises(layout.LayoutMigrationError) as missing_error:
        layout.require_project_layout(missing)
    missing_command = _assert_repair_message(
        missing_error.value, "ORCHESTRA_LAYOUT_MISSING", missing
    )
    missing_repair = subprocess.run(missing_command, text=True, capture_output=True)
    assert missing_repair.returncode == 2
    missing_result = json.loads(missing_repair.stdout)
    assert missing_result["status"] == "failed"
    assert missing_result["code"] == "ORCHESTRA_LAYOUT_MISSING"
    assert shlex.split(missing_result["repair_command"])[-2:] == [
        "--repair", str(missing.resolve())
    ]

    dirty_root = _old_layout_repo(tmp_path, "dirty-root")
    (dirty_root / "README.md").write_text("uncommitted user work\n", encoding="utf-8")
    dirty_tracked = _old_layout_repo(tmp_path, "dirty-tracked")
    (dirty_tracked / "docs/kb/kb.md").write_text("changed knowledge\n", encoding="utf-8")
    dirty_untracked = _old_layout_repo(tmp_path, "dirty-untracked")
    (dirty_untracked / "docs/kb/untracked.md").write_text("new knowledge\n", encoding="utf-8")
    clean = _old_layout_repo(tmp_path, "clean")
    dirty_repos = {
        "dirty-root": dirty_root,
        "dirty-tracked": dirty_tracked,
        "dirty-untracked": dirty_untracked,
    }
    before_status = {
        name: _git(repo, "status", "--porcelain").stdout
        for name, repo in dirty_repos.items()
    }
    dirty_files = {
        "dirty-root": dirty_root / "README.md",
        "dirty-tracked": dirty_tracked / "docs/kb/kb.md",
        "dirty-untracked": dirty_untracked / "docs/kb/untracked.md",
    }
    before_bytes = {name: path.read_bytes() for name, path in dirty_files.items()}
    fleet = layout.migrate_registered_projects({"clean": clean, **dirty_repos})
    assert fleet["clean"]["status"] == "migrated"
    for name, repo in dirty_repos.items():
        assert fleet[name]["status"] == "failed"
        assert fleet[name]["code"] == "ORCHESTRA_LAYOUT_DIRTY"
        assert shlex.split(fleet[name]["repair_command"])[-2:] == [
            "--repair", str(repo.resolve())
        ]
        assert (repo / "docs/kb").is_dir()
        assert not (repo / ".orchestra").exists()
        assert _git(repo, "status", "--porcelain").stdout == before_status[name]
        assert dirty_files[name].read_bytes() == before_bytes[name]


def test_t146_mixed_state_repair_gives_manual_resolution_instead_of_loop(tmp_path: Path):
    repo = _old_layout_repo(tmp_path, "mixed")
    (repo / ".orchestra/tasks").mkdir(parents=True)
    (repo / ".orchestra/tasks/existing.md").write_text("new tree\n", encoding="utf-8")
    (repo / ".orchestra/layout.json").write_text(
        '{"schema_version":1,"layout":".orchestra",'
        '"managed_paths":["tasks"]}\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "mixed layout")

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/migrate_orchestra_layout.py"),
         "--repair", str(repo)],
        capture_output=True, text=True,
    )

    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["code"] == "ORCHESTRA_LAYOUT_PARTIAL"
    assert "automatic merge is unsafe" in payload["error"]
    assert "Manually move non-conflicting entries" in payload["repair_command"]
    assert "migrate_orchestra_layout.py" not in payload["repair_command"]
    assert (repo / "docs/tasks/tasks.md").read_text() == "tasks\n"
    assert (repo / ".orchestra/tasks/existing.md").read_text() == "new tree\n"


def test_t1_dirty_check_occurs_inside_repository_mutation_lock(tmp_path: Path, monkeypatch):
    layout = _layout_module()
    repo = _old_layout_repo(tmp_path, "race")

    @contextmanager
    def injecting_lock(_repo):
        (repo / "docs/kb/kb.md").write_text("raced after lock wait\n", encoding="utf-8")
        yield

    monkeypatch.setattr(layout, "repo_mutation_lock", injecting_lock)
    with pytest.raises(layout.LayoutMigrationError) as error:
        layout.migrate_project_layout(repo, repair=False)
    _assert_repair_message(error.value, "ORCHESTRA_LAYOUT_DIRTY", repo)
    assert (repo / "docs/kb/kb.md").read_text() == "raced after lock wait\n"
    assert not (repo / ".orchestra").exists()


def test_t4_startup_runs_layout_migration_before_task_runtime():
    tree = ast.parse((ROOT / "app" / "main.py").read_text(encoding="utf-8"))
    lifespan = next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "lifespan"
    )
    calls = []
    for node in ast.walk(lifespan):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            calls.append((node.func.id, node.lineno))
        elif isinstance(node.func, ast.Attribute):
            calls.append((node.func.attr, node.lineno))
    migration_lines = [line for name, line in calls if name == "migrate_registered_project_layouts"]
    knowledge_lines = [line for name, line in calls if name == "task_runtime_mode"]
    resume_lines = [line for name, line in calls if name == "auto_resume_all"]
    assert len(migration_lines) == 1, "T4 lifespan must invoke fleet migration exactly once"
    assert len(knowledge_lines) == 1
    assert len(resume_lines) == 1
    assert migration_lines[0] < knowledge_lines[0] < resume_lines[0]


def test_t3_pipeline_and_worker_memory_use_only_dot_orchestra(tmp_path: Path):
    from app import pipeline, prompting

    assert pipeline.PIPELINES_DIR == ROOT / ".orchestra" / "pipelines"
    repo = tmp_path / "repo"
    (repo / ".orchestra" / "workers").mkdir(parents=True)
    (repo / ".orchestra" / "layout.json").write_text("{}\n", encoding="utf-8")
    (repo / ".orchestra" / "workers" / "w.md").write_text("NEW\n", encoding="utf-8")
    (repo / "docs" / "workers").mkdir(parents=True)
    (repo / "docs" / "workers" / "w.md").write_text("OLD\n", encoding="utf-8")
    assert prompting.load_worker_memory("w", "worker", str(repo)) == "NEW"
    (repo / ".orchestra" / "layout.json").unlink()
    with pytest.raises(Exception, match="ORCHESTRA_LAYOUT_MISSING.*--repair"):
        prompting.load_worker_memory("w", "worker", str(repo))




def _map_moved_path(old_path: str) -> str:
    if old_path in MOVE_FILES:
        return MOVE_FILES[old_path]
    for old_prefix, new_prefix in MOVE_PREFIXES.items():
        if old_path.startswith(old_prefix):
            return new_prefix + old_path[len(old_prefix):]
    raise AssertionError(f"unmapped pre-move path: {old_path}")


def _assert_all_moved_files_match_before_ref(before_ref: str, location_commit: str) -> int:
    sources = [prefix.rstrip("/") for prefix in MOVE_PREFIXES] + sorted(MOVE_FILES)
    raw = subprocess.check_output(
        ["git", "-C", str(ROOT), "ls-tree", "-r", "-z", before_ref, "--", *sources]
    )
    before = {}
    for item in raw.split(b"\0"):
        if not item:
            continue
        metadata, raw_path = item.split(b"\t", 1)
        mode, object_type, blob = metadata.decode().split()
        assert object_type == "blob"
        before[raw_path.decode()] = (mode, blob)
    assert len(before) >= 16_000

    current_raw = subprocess.check_output(
        ["git", "-C", str(ROOT), "ls-tree", "-r", "-z", location_commit, "--", ".orchestra"]
    )
    location_tree = {}
    for item in current_raw.split(b"\0"):
        if not item:
            continue
        metadata, raw_path = item.split(b"\t", 1)
        mode, object_type, blob = metadata.decode().split()
        assert object_type == "blob"
        location_tree[raw_path.decode()] = (mode, blob)

    targets = [_map_moved_path(old_path) for old_path in before]
    for (old_path, (old_mode, old_blob)), target in zip(before.items(), targets, strict=True):
        assert location_tree.get(target) == (old_mode, old_blob), (old_path, target)

    for old_path in (
        "docs/kb/README.md",
        "docs/tasks/430/plan.md",
        "pipelines/default/prompts/roles/orchestrator.md",
    ):
        new_path = _map_moved_path(old_path)
        old_blob = before[old_path][1]
        old_bytes = subprocess.check_output(["git", "-C", str(ROOT), "cat-file", "blob", old_blob])
        new_bytes = subprocess.check_output(
            ["git", "-C", str(ROOT), "show", f"{location_commit}:{new_path}"]
        )
        assert len(new_bytes) == len(old_bytes)
        assert new_bytes.count(b"\n") == old_bytes.count(b"\n")
        assert hashlib.sha256(new_bytes).digest() == hashlib.sha256(old_bytes).digest()
    return len(before)


def test_t3_repository_move_has_content_receipt_and_no_old_roots():
    for path in (
        ".orchestra/kb/README.md",
        ".orchestra/pipelines/default/pipeline.yaml",
    ):
        assert (ROOT / path).exists(), f"T3 missing moved path: {path}"
    for path in ("docs/kb", "docs/tasks", "docs/workers", "docs/archive", "pipelines"):
        assert not (ROOT / path).exists(), f"T3 old root remains: {path}"

    receipt_ref = "68d32a4b4a6ad0130d08894791f68c5e84152c2c:.orchestra/tasks/430/move-receipt.json"
    has_tasks_history = subprocess.run(
        ["git", "-C", str(ROOT), "log", _mainline_ref(), "-n", "1", "--format=%H", "--", ".orchestra/tasks"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    probe = subprocess.run(
        ["git", "cat-file", "-e", receipt_ref],
        cwd=ROOT,
        capture_output=True,
    )
    if probe.returncode != 0 or not has_tasks_history:
        pytest.skip("Pre-rewrite .orchestra/tasks history not present on mainline")
    receipt = json.loads(subprocess.check_output(["git", "show", receipt_ref], cwd=ROOT))
    assert receipt["mismatches"] == []
    assert receipt["fields"] == ["mode", "lines", "bytes", "sha256"]

    # Якоря берутся из ИСТОРИИ, а не из квитанции: `before_ref` и
    # `location_runtime_commit` — SHA коммитов ВЕТКИ воркера, а мержи у нас squash, и
    # `git cat-file -t` отвечает ABSENT для обоих при 5792 коммитах в `--all`. Переезд
    # к тому же оказался СОСТАВНЫМ: `docs/kb|archive|tasks|workers` уехали в 498c0d14,
    # `pipelines` и остальные корни — в f8e00522, на 9 коммитов позже. Поэтому у каждого
    # корня своя пара ссылок, и каждая выводится из истории: коммит, впервые создавший
    # корень назначения, и есть коммит его переезда.
    moves: list[str] = []
    for old_prefix, new_prefix in sorted(MOVE_PREFIXES.items()):
        move = _commit_that_added(new_prefix.rstrip("/"))
        moves += ["--move", old_prefix.rstrip("/"), f"{move}^", move]
    verifier = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/verify_orchestra_move.py"),
            "--root", str(ROOT),
            *moves,
            "--json",
        ],
        text=True,
        capture_output=True,
    )
    assert verifier.stdout, verifier.stderr
    live_receipt = json.loads(verifier.stdout)

    # `missing` — файл не доехал по заявленному отображению путей: поломка переезда,
    # допустима ровно в нуле случаев на КАЖДОМ корне.
    for move in live_receipt["moves"]:
        assert move["missing"] == 0, (move["source_root"], move["mismatches"][:3])
    # `content` — доехал, но байты другие. Ноль везде, КРОМЕ `pipelines`: тот переезд по
    # замыслу правил содержимое, заменяя внутри промптов ссылки `docs/` на `.orchestra/`
    # (`git diff -M` даёт похожесть 83–99% у 16 файлов из 24).
    for move in live_receipt["moves"]:
        if move["source_root"] in {"pipelines"}:
            continue
        assert move["content"] == 0, (move["source_root"], move["mismatches"][:3])
    assert live_receipt["checked_files"] >= 16_000, live_receipt["checked_files"]
    assert live_receipt["artifact_reading_count"] == 2
    assert (
        ROOT / ".orchestra/pipelines/default/prompts/roles/orchestrator.md"
    ).read_text(encoding="utf-8").count("artifact-reading") == 2










def test_t5_classified_path_audit_is_clean_and_historical_evidence_resolves():
    checker = ROOT / "scripts" / "check_orchestra_paths.py"
    assert checker.is_file(), "T5 missing classified live/historical/negative path checker"
    result = subprocess.run(
        [sys.executable, str(checker), "--root", str(ROOT), "--json"],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads(result.stdout)
    assert summary["live_old_path_occurrences"] == 0
    assert summary["negative_guard_occurrences"] > 0
    assert summary["deferred_prompt_occurrences"] == 0
    assert summary["unclassified_old_path_occurrences"] == 0
