#!/usr/bin/env python3
"""Гейт на попадание секрета в git — единственный владелец списка ФОРМ (#453).

Список форм в проекте до этого жил только прозой (`CLAUDE.md`, `.orchestra/kb/repo-ops.md`)
и в замороженных однократных скриптах задач (`.orchestra/tasks/*/verify.py`). Прозу
исполнить нельзя, замороженные артефакты никто не зовёт — поэтому владелец заводится здесь,
а хуки остаются тонкими шимами без собственных шаблонов.

Правило отделения ЗНАЧЕНИЯ от УПОМИНАНИЯ — по НАГРУЗКЕ, а не по префиксу: совпадением
считается точная длина и алфавит формата провайдера. `CLAUDE.md` пишет `y0_`, `AIza`,
`gh[pousr]_` без нагрузки; регулярка в чужом скрипте пишет `y0_[A-Za-z0-9_-]+` — после
префикса стоит `[`, которого в алфавите нагрузки нет. Слой заглушек (`example`, `test`, …)
применяется ТОЛЬКО к двум правилам без собственного формата — `bearer` и телу PEM. К форматам
с провайдерским префиксом он не применяется намеренно: `ghp_<36 base62, содержащих "test">` —
валидный токен, и глушить его словом внутри нагрузки нельзя (найдено ревью Luna, #453).

Отбор по ПУТИ (пропускать `tests/`, `.orchestra/tasks/`) сознательно НЕ применяется:
единственная реальная утечка проекта, `docs/tasks/sol-efficiency/calls_strict.tsv`  (LEGACY_PATH_HISTORY)
(12.08.2026, два боевых OAuth-токена в публичном origin), лежала ровно в каталоге задач —
путевой аллоулист пропустил бы её.
"""

import argparse
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import forbidden_strings  # noqa: E402  (stdlib-only module; V-1014 publish guard)

_ZERO = "0" * 40
_GITLINK = "160000"

# Разделители внутри нагрузки: настоящий пробельный символ ИЛИ его JSON-экранирование.
# Ключ Google service-account живёт в JSON именно так: `-----BEGIN PRIVATE KEY-----\nMIIE…`,
# где `\n` — два символа, и правило на настоящий перевод строки его не видит (ревью Luna).
_SEP = re.compile(r"\s|\\[nrt]")

# Одно правило = формат одного провайдера ЦЕЛИКОМ; `mentions` = применять ли слой заглушек.
# Границы (?<!…)/(?!…) делают длину точной: значение на символ длиннее — уже не ключ.
RULES: tuple[tuple[str, re.Pattern[str], int, bool], ...] = tuple(
    (name, re.compile(pattern), group, mentions)
    for name, pattern, group, mentions in (
        ("yandex-oauth", r"(?<![A-Za-z0-9_-])y0_[A-Za-z0-9_-]{40,}", 0, False),
        ("openrouter", r"(?<![A-Za-z0-9-])sk-or-v1-([0-9a-f]{64})(?![0-9a-f])", 1, False),
        ("anthropic", r"(?<![A-Za-z0-9-])sk-ant-(?:api|oat)[0-9]{2}-([A-Za-z0-9_-]{80,})", 1, False),
        ("google-oauth", r"(?<![A-Za-z0-9_-])ya29\.([A-Za-z0-9_-]{50,})", 1, False),
        ("github", r"(?<![A-Za-z0-9_])gh[pousr]_([A-Za-z0-9]{36})(?![A-Za-z0-9])", 1, False),
        ("github-pat", r"(?<![A-Za-z0-9_])github_pat_([A-Za-z0-9_]{70,})", 1, False),
        ("google-api-key", r"(?<![A-Za-z0-9_-])AIza([0-9A-Za-z_-]{35})(?![0-9A-Za-z_-])", 1, False),
        # Telegram-бот: числовой id бота + ':' + ровно 35 знаков base64url. Префикс `bot` перед
        # id допустим (так токен стоит в URL API), поэтому граница слева — только цифра.
        ("telegram-bot", r"(?<![0-9])[0-9]{8,10}:([A-Za-z0-9_-]{35})(?![A-Za-z0-9_-])", 1, False),
        ("bearer", r"(?i:bearer)\s+([A-Za-z0-9._~+/=-]{25,})", 1, True),
        # Заголовок PEM без тела — упоминание: так он и написан в `tests/test_secret_mask.py`
        # и в `app/runtime_history.py`. Значение обязано нести тело base64.
        (
            "pem-private-key",
            r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----((?:[A-Za-z0-9+/=]|\\[nrt]|\s){40,})",
            1,
            True,
        ),
    )
)

# Слово-заглушка внутри нагрузки означает, что значение написано рукой как пример.
_PLACEHOLDERS = (
    "example", "placeholder", "your", "fake", "dummy", "redacted",
    "secret", "sample", "changeme", "notreal", "test", "xxxx",
)


def _is_mention(core: str) -> bool:
    """Нагрузка написана как пример, а не выдана провайдером."""
    low = core.lower()
    if any(word in low for word in _PLACEHOLDERS):
        return True
    # `AAAA…`, `xxxx…`, `0000…`: у выданного ключа алфавит богаче.
    return len(set(core)) < 8


def scan_text(text: str, origin: str) -> list[str]:
    """Список находок вида `<файл>:<строка>: <правило> (N символов)`. Значение НЕ печатаем."""
    findings = []
    for name, pattern, group, mentions in RULES:
        for m in pattern.finditer(text):
            core = _SEP.sub("", m.group(group))
            if len(core) < 20:
                continue
            if mentions and _is_mention(core):
                continue
            line = text.count("\n", 0, m.start()) + 1
            findings.append(f"{origin}:{line}: {name} ({len(core)} символов)")
    return findings


def _git(*args: str) -> str:
    return _git_bytes(*args).decode("utf-8", "replace")


def _git_bytes(*args: str) -> bytes:
    return subprocess.run(("git", *args), check=True, capture_output=True).stdout


def _safe_diagnostic(text: str, rules: list[tuple[str, str]]) -> str:
    # A path or archive member can match a different rule than its payload.
    for _, pattern, _, _ in RULES:
        text = pattern.sub("[redacted]", text)
    return forbidden_strings.publication_secrets.archive_safe_text(text, rules)


def _scan_text(text: str, origin: str, rules: list[tuple[str, str]]) -> list[str]:
    return scan_text(text, origin) + forbidden_strings.scan_text(text, origin, rules)


def _scan_file(path: str, data: bytes | None, rules: list[tuple[str, str]], suffix: str = "") -> list[str]:
    found = _scan_text(path, path + " (path)", rules)
    if data is not None:
        found += _scan_text(data.decode("utf-8", "replace"), path, rules)
        found += forbidden_strings.scan_archive(data, path, rules, scan_extra=scan_text)
    return [_safe_diagnostic(item + suffix, rules) for item in found]


def _scan_blob(sha: str, path: str, rules: list[tuple[str, str]], suffix: str = "") -> list[str]:
    data = _git_bytes("cat-file", "blob", sha) if sha else None
    return _scan_file(path, data, rules, suffix)


def _raw_entries(*diff_args: str) -> list[tuple[str, str]]:
    """`(blob_sha, путь)` из `--raw`: только добавленное/изменённое, для gitlink только путь.

    `--diff-filter=d` (строчная = «всё, кроме удалённого») вместо перечисления `ACM`:
    смена типа файла (`T`, симлинк с токеном в цели) и переименование в перечень не входили.
    `--no-renames` разворачивает `R` в пару D+A, поэтому новый путь сканируется как добавленный.
    """
    fields = _git_bytes(
        "diff", *diff_args, "--raw", "--no-abbrev", "-z", "--no-renames", "--diff-filter=d"
    ).split(b"\0")
    entries = []
    for i in range(0, len(fields) - 1, 2):
        meta = fields[i].decode("utf-8", "replace").split()
        if len(meta) < 5:
            continue
        dst_mode, dst_sha = meta[1], meta[3]
        # gitlink: блоба не существует, `cat-file` упал бы и заблокировал честный коммит.
        if set(dst_sha) == {"0"}:
            continue
        entries.append(("" if dst_mode == _GITLINK else dst_sha, fields[i + 1].decode("utf-8", "replace")))
    return entries


def _staged(*, include_public: bool = True) -> list[str]:
    rules = _forbidden_rules(include_public=include_public)
    return [f for sha, path in _raw_entries("--cached") for f in _scan_blob(sha, path, rules)]


def _all_files(*, include_public: bool = True) -> list[str]:
    """Check all index entries, plus unstaged changes. Never dereference a tracked symlink."""
    rules = _forbidden_rules(include_public=include_public)
    findings = []
    root = _git_bytes("rev-parse", "--show-toplevel").removesuffix(b"\n")
    modified = set(_git_bytes("diff-files", "--name-only", "-z", "--", ":/").split(b"\0"))
    for record in _git_bytes("ls-files", "-z", "--stage", "--full-name", "--", ":/").split(b"\0"):
        if not record:
            continue
        meta, raw_path = record.split(b"\t", 1)
        mode, sha, _ = meta.decode("ascii").split()
        path = raw_path.decode("utf-8", "replace")
        if mode == _GITLINK:
            findings += _scan_file(path, None, rules)
            continue
        findings += _scan_blob(sha, path, rules)
        if raw_path not in modified:
            continue
        local = os.path.join(root, raw_path)
        if os.path.islink(local):
            findings += _scan_file(path, os.readlink(local), rules)
        elif os.path.isfile(local):
            with open(local, "rb") as fh:
                findings += _scan_file(path, fh.read(), rules)
    return findings


def _forbidden_rules(*, include_public: bool = True) -> list[tuple[str, str]]:
    return forbidden_strings.load_rules(
        forbidden_strings.list_path(os.getcwd()),
        include_public=include_public,
    )


def _pre_push(*, include_public: bool = True) -> list[str]:
    """stdin: `<local ref> <local sha> <remote ref> <remote sha>` — контракт git.

    Идём по КАЖДОМУ публикуемому коммиту, а не по итоговому диффу диапазона: суммарный дифф
    не содержит файла, добавленного одним коммитом и удалённого следующим, и не содержит
    сообщений коммитов — а они публикуются наравне с содержимым (ревью Luna, #453).
    """
    findings = []
    rules = _forbidden_rules(include_public=include_public)
    for raw in sys.stdin.read().splitlines():
        parts = raw.split()
        if len(parts) != 4:
            continue
        local_sha, remote_sha = parts[1], parts[3]
        if local_sha == _ZERO:
            continue  # удаление ветки — содержимого не публикует
        if remote_sha != _ZERO:
            rev_args = (f"{remote_sha}..{local_sha}",)
        else:
            rev_args = (local_sha, "--not", "--remotes")  # новая ветка: что ещё не опубликовано
        for commit in _git("rev-list", "--reverse", *rev_args).split():
            short = commit[:8]
            message = _git("log", "-1", "--format=%B", commit)
            findings += [_safe_diagnostic(item, rules)
                         for item in _scan_text(message, f"commit {short} message", rules)]
            parents = _git("rev-list", "--parents", "-n", "1", commit).split()[1:]
            base = parents[0] if parents else _git("hash-object", "-t", "tree", "/dev/null").strip()
            for sha, path in _raw_entries(base, commit):
                findings += _scan_blob(sha, path, rules, f" @{short}")
    return findings


def _include_public() -> bool:
    # Direct CLI invocations can explicitly request a public scan with a
    # dictionary override. Hooks inherit service settings: Git exports
    # GIT_PREFIX, and the squash pre-commit hook uses an isolated index.
    hook = any(key in os.environ for key in ("GIT_PREFIX", "GIT_INDEX_FILE", "GIT_DIR"))
    if not hook and os.environ.get(forbidden_strings.PUBLIC_ENV_VAR):
        return True
    return forbidden_strings.is_public_repository(os.getcwd())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--all-files", action="store_true", help="все отслеживаемые файлы")
    ap.add_argument("--staged", action="store_true", help="проиндексированные файлы (pre-commit)")
    ap.add_argument("--pre-push", action="store_true", help="публикуемые коммиты (pre-push)")
    ap.add_argument("--commit-msg", help="файл с сообщением коммита (commit-msg)")
    scope = ap.add_mutually_exclusive_group()
    scope.add_argument("--public", action="store_true", help="enforce both layers for public publication")
    scope.add_argument(
        "--secrets-only",
        action="store_true",
        help="только секреты/PII (Layer 1 + regexes), без Layer 2 public-boundary имён (для приватного task_repo)",
    )
    ap.add_argument("paths", nargs="*", help="файлы на диске")
    args = ap.parse_args()
    include_public = False
    if not args.secrets_only and (
        args.all_files or args.staged or args.pre_push or args.commit_msg or args.paths
    ):
        include_public = args.public or _include_public()

    findings: list[str] = []
    if args.all_files:
        findings += _all_files(include_public=include_public)
    if args.staged:
        findings += _staged(include_public=include_public)
    if args.pre_push:
        findings += _pre_push(include_public=include_public)
    if args.commit_msg:
        with open(args.commit_msg, "rb") as fh:
            rules = _forbidden_rules(include_public=include_public)
            message = fh.read().decode("utf-8", "replace")
            findings += [_safe_diagnostic(item, rules)
                         for item in _scan_text(message, "commit message", rules)]
    if args.paths:
        rules = _forbidden_rules(include_public=include_public)
        for path in args.paths:
            with open(path, "rb") as fh:
                data = fh.read()
            found = _scan_text(data.decode("utf-8", "replace"), path, rules)
            found += forbidden_strings.scan_archive(data, path, rules, scan_extra=scan_text)
            findings += [_safe_diagnostic(item, rules) for item in found]

    if not findings:
        return 0
    print("СЕКРЕТ В ГИТ НЕ ПОПАДЁТ. Найдено:", file=sys.stderr)
    for item in findings:
        print(f"  {item}", file=sys.stderr)
    if include_public:
        scope_note = "Репозиторий публичный, история необратима."
    elif args.all_files or args.staged or args.pre_push or args.commit_msg:
        scope_note = (
            "Репозиторий приватный (или режим --secrets-only): "
            "проверены только секреты/Layer 1 (без public-only Layer 2), история необратима."
        )
    elif args.secrets_only:
        scope_note = (
            "Режим --secrets-only: "
            "проверены только секреты/Layer 1 (без public-only Layer 2)."
        )
    else:
        scope_note = "Проверьте значение перед коммитом или публикацией."
    print(
        f"\nУбери значение из файла. {scope_note}\n"
        "Ложное срабатывание чинится ФОРМАТОМ в scripts/secret_scan.py, а не обходом гейта.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as exc:
        # Fail-closed: не смогли прочитать правила или репозиторий — не пропускаем.
        print(f"secret_scan: cannot read repository, rules or input: {exc}", file=sys.stderr)
        sys.exit(2)
    except (subprocess.CalledProcessError, OSError, UnicodeError):
        # Fail-closed: не смогли прочитать — не пропускаем.
        print("secret_scan: cannot read repository, rules or input", file=sys.stderr)
        sys.exit(2)
