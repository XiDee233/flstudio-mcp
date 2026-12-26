"""No real DAW, MIDI ports, or UI required."""
import subprocess
import sys

import pytest

from fl_studio_mcp import setup_cli

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows FL checks")


@pytest.mark.parametrize("output,expected", [
    (None, None), (b"", None),
    (b'"FL64.exe","1234","\xd6\xd0\xce\xc4"', True),
    (b'"FL64.exe.bak","1234"', False),
    (b'\xd0\xc5\xcf\xa2: no tasks', False),
])
def test_non_utf8_process_list(monkeypatch, output, expected):
    def fake(*args, **kwargs):
        assert not kwargs.get("text")
        return subprocess.CompletedProcess([], 0, output)

    monkeypatch.setattr(setup_cli.subprocess, "run", fake)
    assert setup_cli.fl_is_running() is expected


def test_crash_blocks_only_current_session(tmp_path):
    from fl_studio_mcp.windows_piano_roll import _check_crash_logs

    _check_crash_logs(tmp_path, 0)
    log = tmp_path / "Crash 2026-12-26_061707.log"
    log.write_text("crash", encoding="ascii")
    with pytest.raises(RuntimeError, match="No piano roll script"):
        _check_crash_logs(tmp_path, log.stat().st_mtime - 10)
    _check_crash_logs(tmp_path, log.stat().st_mtime + 10)
