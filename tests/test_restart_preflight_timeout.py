import subprocess
import sys

from app import restart_preflight


def test_schema_preflight_fails_closed_after_15_seconds(monkeypatch):
    calls = []

    def time_out(command, *, timeout, **kwargs):
        calls.append((command, timeout))
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(subprocess, "run", time_out)
    diagnostic = restart_preflight._check_on_disk()

    assert calls == [([sys.executable, "-B", "-m", "app.gemini_schema"], 15.0)]
    assert diagnostic == "app.gemini_schema timed out after 15s"
