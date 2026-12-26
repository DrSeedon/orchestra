"""Private pytest adapter for disposable exports. Run this file with -I -B -S.

The reporter shares a process with the tests. This separates evidence from
display output and accidental import collisions, not from hostile Python code.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import site
import sys
import sysconfig

_REPORT = "pytest.jsonl"
_MAX_BYTES = 16 * 1024 * 1024
_MAX_RECORDS = 100_000


def _dependencies() -> None:
    # -S skips both editable .pth entries and executable import finders. Before
    # Python 3.14 it also skips venv prefix detection. Keep the executable's
    # lexical path since resolving a symlink would select the base interpreter.
    prefix = Path(sys.executable).parent.parent
    config = prefix / "pyvenv.cfg"
    if config.is_file():
        sys.prefix = sys.exec_prefix = str(prefix)
        paths = sysconfig.get_paths("venv", vars={"base": str(prefix), "platbase": str(prefix)})
        sys.path.extend(dict.fromkeys([paths["purelib"], paths["platlib"]]))
        if "include-system-site-packages = true" not in config.read_text().lower():
            return
    sys.path.extend(site.getsitepackages([sys.base_prefix, sys.base_exec_prefix]))


def _project_modules_local(root: Path, sources: list[Path]) -> bool:
    # A previously imported dependency must not supply a project module.
    for source in sources:
        for path in source.iterdir():
            if path.suffix == ".py":
                name = path.stem
            elif (path / "__init__.py").is_file():
                name = path.name
            else:
                continue
            module = sys.modules.get(name)
            if module is not None:
                origin = getattr(module, "__file__", None)
                if not origin or not Path(origin).resolve().is_relative_to(root):
                    return False
    return True


class _Reporter:
    def __init__(self, stream, subtest_type=()):
        self.stream = stream
        self.subtest_type = subtest_type
        self.count = 0
        self.size = 0
        self.finished = None

    def write(self, **row):
        if self.size > _MAX_BYTES or self.count >= _MAX_RECORDS:
            return
        line = json.dumps(row) + "\n"
        self.size += len(line)
        if self.size <= _MAX_BYTES:
            self.stream.write(line)
            self.count += 1

    def _record(self, report, when):
        self.write(nodeid=report.nodeid, when=when, outcome=report.outcome,
                   fspath=report.fspath, xfail=hasattr(report, "wasxfail"),
                   subtest=bool(self.subtest_type and isinstance(report, self.subtest_type)))

    def pytest_collectreport(self, report):
        self._record(report, "collect")

    def pytest_runtest_logreport(self, report):
        self._record(report, report.when)

    def pytest_sessionfinish(self, session, exitstatus):
        self.finished = dict(exit_code=int(exitstatus), collected=session.testscollected,
                             failed=session.testsfailed, stopped=bool(session.shouldfail),
                             root=str(session.config.rootpath))


def _main() -> int:
    _dependencies()
    import pytest  # Also imports _pytest and pluggy, before any project path.

    root = Path.cwd()
    sources = [root]
    if (root / "src").is_dir():
        sources.append(root / "src")
    for source in sources:
        for name in ("pytest", "_pytest", "pluggy"):
            if (source / name).is_dir() or (source / f"{name}.py").exists():
                return 3

    # The parent directory is private to this run. No report hint in argv or
    # the environment survives into plugins, conftests or child processes.
    subtest_type = getattr(pytest, "SubtestReport", ())

    class _HookReporter(_Reporter):
        # Observe report.outcome before terminal plugins mutate a passing parent
        # report containing failed native subtests (matching session.testsfailed).
        @pytest.hookimpl(tryfirst=True)
        def pytest_runtest_logreport(self, report):
            super().pytest_runtest_logreport(report)

    fd = os.open(root.parent / _REPORT, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as stream:
        reporter = _HookReporter(stream, subtest_type=subtest_type)
        sys.path[:0] = map(str, sources)
        bindir = str(Path(sys.executable).parent)
        if os.environ["PATH"].split(os.pathsep, 1)[0] != bindir:
            os.environ["PATH"] = bindir + os.pathsep + os.environ["PATH"]
        args = [f"--rootdir={root}", f"--confcutdir={root}", *sys.argv[1:]]
        code = pytest.main(args, plugins=[reporter])
        if reporter.finished and _project_modules_local(root, sources):
            reporter.write(records=reporter.count, **reporter.finished)
        return int(code)


def read_report(root: Path, code: int | None) -> dict[str, set[str]] | None:
    """Only credit a complete session agreeing with the observed process exit."""
    if code not in (0, 1, 2, 4):
        return None
    try:
        path = root.parent / _REPORT
        if not path.is_file() or path.stat().st_size > _MAX_BYTES:
            return None
        with path.open(encoding="ascii") as stream:
            return _read(stream, root, code)
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        return None


def _read(stream, root, code):
    passed, failed, collection = set(), set(), set()
    active = {}
    finished = errors = 0
    for index, line in enumerate(stream):
        if index >= _MAX_RECORDS or not line.endswith("\n"):
            return None
        row = json.loads(line)
        if not isinstance(row, dict):
            return None
        if "records" in row:
            if (any(type(row[k]) is not int for k in ("records", "collected", "failed", "exit_code"))
                    or type(row["stopped"]) is not bool
                    or row["records"] != index or row["exit_code"] != code or active
                    or row["failed"] != errors or stream.read(1)
                    or finished > row["collected"]
                    or (code == 0 and (errors or row["collected"] != finished))
                    or (code == 1 and (not failed or collection or
                                       (row["collected"] != finished and not row["stopped"])))
                    or (code in (2, 4) and (not collection or finished))):
                return None
            prefix = Path(row["root"]).resolve().relative_to(root)
            relative = str(prefix) + "/" if prefix.parts else ""
            return {key: {relative + item for item in items} for key, items in (
                ("PASSED", passed), ("FAILED", failed), ("collection", collection),
            )}

        node, when, outcome, path = (row[k] for k in ("nodeid", "when", "outcome", "fspath"))
        subtest = row.get("subtest", False)
        if (not isinstance(node, str) or path != node.partition("::")[0]
                or Path(path).is_absolute() or ".." in Path(path).parts
                or outcome not in ("passed", "failed", "skipped")
                or type(row["xfail"]) is not bool
                or type(subtest) is not bool
                or (subtest and when != "call")):
            return None
        errors += outcome == "failed"
        if when == "collect":
            if outcome == "failed" and path:
                collection.add(path)
        elif when == "setup" and node not in active:
            active[node] = "call" if outcome == "passed" else "teardown"
        elif when == "call" and active.get(node) == "call":
            if subtest:
                if outcome == "failed":
                    failed.add(node)
            else:
                active[node] = "teardown"
                if outcome == "failed":
                    failed.add(node)
                elif outcome == "passed" and not row["xfail"] and node not in failed:
                    passed.add(node)
        elif when == "teardown" and active.pop(node, None) == "teardown":
            finished += 1
        else:
            return None
    return None


if __name__ == "__main__":
    raise SystemExit(_main())
