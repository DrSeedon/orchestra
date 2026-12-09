"""Shared dependencies for routers — avoids importing from main."""

import fnmatch
import hashlib
import os
import stat
from functools import lru_cache
from pathlib import Path

from app.manager import SessionManager

manager = SessionManager()

_APP_DIR = Path(__file__).parent
_DEFAULT_STATIC_DIR = _APP_DIR / "static"
_DEFAULT_TEMPLATE_DIR = _APP_DIR / "templates"

_STATIC_DIR = _DEFAULT_STATIC_DIR
_TEMPLATE_DIR = _DEFAULT_TEMPLATE_DIR


def static_url(path: str) -> str:
    """Ссылка на статику с версией в query — только так браузер узнаёт о правке.

    Версия = mtime файла: изменился файл → изменился URL → браузер идёт за новым
    и без Ctrl-Shift-R. Не изменился → берёт из кеша вообще без запроса (immutable
    в main.py). Плата за mtime вместо хеша содержимого: git checkout, вернувший тот
    же байт-в-байт файл, всё равно обновит время и стоит одной лишней загрузки.
    Файла нет → отдаём путь как есть: видимый 404 честнее тихой подмены.
    """
    try:
        return f"/static/{path}?v={(_STATIC_DIR / path).stat().st_mtime_ns:x}"
    except OSError:
        return f"/static/{path}"


# First-party static assets served live from disk (plus our built tailwind.css).
# Third-party vendored libraries under css/vendor/* remain intentionally excluded.
_BUILD_GLOBS: tuple[str, ...] = (
    "js/*.js",
    "css/*.css",
    "css/vendor/tailwind.css",
    "favicon.svg",
)
_TEMPLATE_BUILD_GLOBS: tuple[str, ...] = ("*.html",)


def _resolve_template_dir() -> Path:
    if _TEMPLATE_DIR != _DEFAULT_TEMPLATE_DIR:
        return _TEMPLATE_DIR
    if _STATIC_DIR != _DEFAULT_STATIC_DIR:
        return _STATIC_DIR.parent / "templates"
    return _TEMPLATE_DIR


def _collect_pattern_stats(
    prefix: str,
    root: Path,
    pattern: str,
    entries: dict[str, tuple[int, int]],
) -> None:
    """Fast os.stat / os.scandir collector for a single relative glob pattern."""
    has_wildcard = any(ch in pattern for ch in ("*", "?", "["))
    if not has_wildcard:
        target = root / pattern
        try:
            st = os.stat(target)
        except OSError:
            return
        if stat.S_ISREG(st.st_mode):
            entries[f"{prefix}/{pattern}"] = (st.st_mtime_ns, st.st_size)
        return

    parent_rel, sep, name_pat = pattern.rpartition("/")
    if "**" not in pattern and not any(ch in parent_rel for ch in ("*", "?", "[")):
        scan_dir = root / parent_rel if sep else root
        rel_prefix = f"{prefix}/{parent_rel}/" if sep else f"{prefix}/"
        try:
            with os.scandir(scan_dir) as it:
                for entry in it:
                    if not fnmatch.fnmatchcase(entry.name, name_pat):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    if stat.S_ISREG(st.st_mode):
                        entries[f"{rel_prefix}{entry.name}"] = (st.st_mtime_ns, st.st_size)
        except OSError:
            return
        return

    try:
        matches = root.glob(pattern)
    except OSError:
        return
    for path in matches:
        try:
            st = path.stat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        try:
            rel = f"{prefix}/{path.relative_to(root).as_posix()}"
        except ValueError:
            rel = f"{prefix}/{path.name}"
        entries[rel] = (st.st_mtime_ns, st.st_size)


def build_id() -> str:
    """Версия фронта целиком — mtime и размер всех first-party ассетов и шаблонов.

    Нужна, чтобы страница поняла, что бэкенд уехал вперёд, и сказала об этом вслух.
    Считается на КАЖДЫЙ вызов, а не кешируется на импорте: сценарий, ради которого
    она существует, — мерж без рестарта, когда файл на диске сменился, а процесс живой.
    С кешем сигнал промолчал бы ровно в единственном случае, где он нужен. Цена —
    stat ~20 файлов (субмиллисекундно, без чтения содержимого).

    Вендорные библиотеки (marked/highlight/chart и т.п.) не берём, кроме нашего
    собранного `css/vendor/tailwind.css`.

    Хеш от троек `(относительный путь, st_mtime_ns, st_size)` по всем статическим
    ассетам и шаблонам: ловит правку (включая одинаковый mtime при смене размера),
    добавление и удаление файла, и не коллидирует по basename между каталогами.
    """
    entries: dict[str, tuple[int, int]] = {}
    roots = (
        ("static", _STATIC_DIR, _BUILD_GLOBS),
        ("templates", _resolve_template_dir(), _TEMPLATE_BUILD_GLOBS),
    )
    for prefix, root, patterns in roots:
        for pattern in patterns:
            _collect_pattern_stats(prefix, root, pattern, entries)
    if not entries:
        return "0"
    payload = "|".join(
        f"{rel}:{mtime_ns}:{size}" for rel, (mtime_ns, size) in sorted(entries.items())
    )
    return hashlib.blake2s(payload.encode("utf-8"), digest_size=8).hexdigest()


@lru_cache(maxsize=1)
def _get_templates():
    # Only HTML routes need Jinja; API clients and agents can begin serving without it.
    from fastapi.templating import Jinja2Templates

    result = Jinja2Templates(directory="app/templates")
    result.env.globals.update(static_url=static_url, build_id=build_id)
    return result


class _DeferredTemplates:
    def __getattr__(self, name):
        return getattr(_get_templates(), name)


templates = _DeferredTemplates()
