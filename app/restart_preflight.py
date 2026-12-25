"""Check the on-disk MCP catalogs in a fresh interpreter before a restart."""

import asyncio
import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[1]
_TIMEOUT_S = 15.0
_DIAGNOSTIC_LIMIT = 512
_SUCCESS = b"ORCHESTRA_MCP_SCHEMA_OK_V1\n"

# Python loads sitecustomize before resolving -m. Limit source-only imports to
# the checkout's app package so installed dependencies keep their normal caches.
_SOURCE_BOOTSTRAP = '''\
import sys
from importlib.machinery import PathFinder, SourceFileLoader
from pathlib import Path

app_root = (Path.cwd() / "app").resolve()


class AppSourceLoader(SourceFileLoader):
    def get_code(self, fullname):
        return self.source_to_code(self.get_data(self.path), self.path)


class AppSourceFinder:
    def find_spec(self, fullname, path=None, target=None):
        if fullname != "app" and not fullname.startswith("app."):
            return None
        spec = PathFinder.find_spec(fullname, path, target)
        if spec is None:
            raise ModuleNotFoundError(f"No module named {fullname}", name=fullname)
        if (
            not isinstance(spec.loader, SourceFileLoader)
            or not Path(spec.origin).resolve().is_relative_to(app_root)
        ):
            raise ImportError(f"Expected checkout source for {fullname}")
        spec.loader = AppSourceLoader(fullname, spec.origin)
        return spec


if any(name == "app" or name.startswith("app.") for name in sys.modules):
    raise ImportError("app was imported before source isolation")
sys.meta_path.insert(0, AppSourceFinder())
Path(__file__).with_name("source-ready").touch()
'''


def _check_on_disk() -> str | None:
    try:
        with tempfile.TemporaryDirectory(prefix="orchestra-restart-check-") as temp_dir:
            scratch = Path(temp_dir)
            (scratch / "sitecustomize.py").write_text(_SOURCE_BOOTSTRAP, encoding="utf-8")
            env = {
                "HOME": temp_dir,
                "TMPDIR": temp_dir,
                "ORCHESTRA_DB_PATH": str(scratch / "orchestra.db"),
                "PYTHONNOUSERSITE": "1",
                "PYTHONPATH": temp_dir,
                "PYTHON_DOTENV_DISABLED": "1",
            }
            with tempfile.TemporaryFile(dir=scratch) as stdout, tempfile.TemporaryFile(dir=scratch) as stderr:
                result = subprocess.run(
                    [sys.executable, "-B", "-m", "app.gemini_schema"],
                    cwd=_REPO_ROOT,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=stderr,
                    timeout=_TIMEOUT_S,
                    check=False,
                )
                stderr.seek(max(0, stderr.seek(0, os.SEEK_END) - _DIAGNOSTIC_LIMIT))
                output = stderr.read(_DIAGNOSTIC_LIMIT).decode(errors="replace")
                stdout.seek(0)
                attestation = stdout.read(len(_SUCCESS) + 1)
            if not (scratch / "source-ready").is_file():
                return "could not initialize source-only imports for app.gemini_schema"
    except subprocess.TimeoutExpired:
        return f"app.gemini_schema timed out after {_TIMEOUT_S:g}s"
    except OSError as error:
        return f"could not run app.gemini_schema ({type(error).__name__})"

    if result.returncode == 0:
        return None if attestation == _SUCCESS else "app.gemini_schema did not confirm successful validation"
    error = f"app.gemini_schema exited with status {result.returncode}"
    # Only the validator's diagnostic contract is public. Python tracebacks
    # can include local paths and source excerpts, including credential values.
    for line in output.splitlines():
        if line.startswith(("Gemini MCP schema: ", "Gemini MCP catalog load failed (")):
            return f"{error}. {line}"
    if "No module named app.gemini_schema" in output:
        return f"{error}. Validator module missing from the checkout"
    exception = output.strip().split("\n")[-1].partition(":")[0]
    if exception in {"SyntaxError", "IndentationError", "TabError", "ImportError", "ModuleNotFoundError"}:
        return f"{error}. Python reported {exception} while loading the validator"
    return error


class RestartReadinessError(RuntimeError):
    pass


def _checkout_stamp() -> bytes:
    """Fingerprint source bytes, including edits that preserve size and mtime."""
    digest = hashlib.sha256()
    app_root = _REPO_ROOT / "app"
    try:
        for path in sorted(app_root.rglob("*.py")):
            if path.is_symlink() and not path.resolve().is_relative_to(app_root):
                raise RestartReadinessError("app Python source links outside the checkout package")
            digest.update(str(path.relative_to(_REPO_ROOT)).encode())
            digest.update(b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    except OSError as error:
        raise RestartReadinessError(f"could not read checkout source ({type(error).__name__})") from error
    return digest.digest()


_inflight_check: tuple[bytes, asyncio.Task[str | None]] | None = None


async def check_restart_readiness(previous: bytes | None = None) -> bytes:
    """Reuse a verdict only within one attempt and while checkout source is unchanged."""
    global _inflight_check
    stamp = await asyncio.to_thread(_checkout_stamp)
    if stamp == previous:
        return stamp
    if _inflight_check is None or _inflight_check[0] != stamp or _inflight_check[1].done():
        _inflight_check = (stamp, asyncio.create_task(asyncio.to_thread(_check_on_disk)))
    error = await asyncio.shield(_inflight_check[1])
    if error is not None:
        raise RestartReadinessError(error)
    if stamp != await asyncio.to_thread(_checkout_stamp):
        raise RestartReadinessError("checkout source changed while validating app.gemini_schema")
    return stamp
