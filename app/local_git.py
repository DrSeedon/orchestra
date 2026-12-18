"""Git commands for repositories Orchestra creates from scratch."""

import os
import subprocess
from pathlib import Path


def run_local_git(workspace: Path, *args: str) -> str:
    """Use only the new repository's configuration and disable external hooks."""
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(workspace),
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "",
    }
    try:
        result = subprocess.run(
            ["git", "-c", f"core.hooksPath={os.devnull}", *args], cwd=workspace,
            env=env, check=True, capture_output=True, text=True, timeout=10,
        )
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() or f"exit status {exc.returncode}"
        raise RuntimeError(f"git {args[0]} failed in {workspace}: {detail}") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"git {args[0]} failed in {workspace}: {exc}") from exc
    return result.stdout


def init_local_git(workspace: Path) -> None:
    run_local_git(workspace, "init", "--initial-branch=main", "--template=")
    run_local_git(workspace, "config", "--local", "user.name", "Orchestra")
    run_local_git(workspace, "config", "--local", "user.email", "orchestra@example.invalid")
