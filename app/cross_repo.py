"""Shared wire format for the warning appended to the initial worker task."""

import os


def cross_repo_note(scope: str, mapping: dict) -> str:
    """Предупреждение, когда воркер заведён в РЕПОЗИТОРИИ, отличном от проекта родителя.

    Сравнение идёт по git common dir, а не по строкам путей: worktree всегда лежит внутри
    каталога Orchestra, поэтому сравнение `worktree_path` со `scope` даёт ложные
    срабатывания на каждом обычном воркере.
    """
    if not scope:
        return ""
    common = str(mapping.get("git_common_dir") or "")
    if not common:
        return ""
    scope_git = os.path.join(scope.rstrip("/"), ".git")
    try:
        same = os.path.realpath(common) == os.path.realpath(scope_git)
    except OSError:
        same = common.rstrip("/") == scope_git
    if same:
        return ""
    return (
        f"⚠️ ДРУГОЙ РЕПОЗИТОРИЙ: воркер коммитит в {mapping.get('repo_path')}, "
        f"а проект этой сессии — {scope}. Это законно для портфеля из нескольких "
        "проектов, но помни: задачи и их номера остаются в проекте родителя, а "
        "merge_worker сливает ветку в main ТОГО репозитория, где воркер работает. "
        "Не сливай сюда чужую работу и не ищи её в проекте родителя."
    )
