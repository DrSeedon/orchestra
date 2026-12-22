"""Deployment contract for the runner startup deadline."""

from configparser import ConfigParser
from pathlib import Path


def test_runner_has_five_minutes_to_report_readiness() -> None:
    unit_path = Path(__file__).resolve().parents[1] / "deploy" / "orchestra-runner.service"
    unit = ConfigParser(interpolation=None, strict=False)
    unit.read_string(unit_path.read_text(encoding="utf-8"))

    assert unit["Service"]["Type"] == "notify"
    assert unit["Service"].getint("TimeoutStartSec") == 300
