"""Run the rich chat Node regressions in the ordinary test suite."""

from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(shutil.which('node') is None, reason='Node.js is required')
def test_chat_rich_live_node():
    result = subprocess.run(
        ['node', '--test', str(Path(__file__).with_name('chat_rich_live_node.cjs'))],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
