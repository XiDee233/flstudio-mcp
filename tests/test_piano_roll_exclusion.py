"""No input devices or changes to an open FL Studio instance."""
import subprocess
import sys
import uuid
from types import SimpleNamespace

import pytest

from fl_studio_mcp import connection, protocol
from fl_studio_mcp.tools import pianoroll

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows editor guard")


def test_interprocess_lock_and_nested_selection(monkeypatch):
    from fl_studio_mcp import windows_piano_roll as win

    name = "Local\\FLTest-" + uuid.uuid4().hex
    monkeypatch.setattr(win, "_EDITOR_MUTEX", name)
    allowed = SimpleNamespace(call=lambda *a: {"ok": True, "channel": 1, "selected": 1})
    with win.piano_edit_slot() as granted:
        assert granted and pianoroll.select_checked(allowed, 1)["ok"]
        other = """
import sys
import win32event
m = win32event.CreateMutex(None, False, sys.argv[1])
assert win32event.WaitForSingleObject(m, 0) == win32event.WAIT_TIMEOUT
"""
        subprocess.run([sys.executable, "-c", other, name], check=True, timeout=10)
    with win.piano_edit_slot() as granted:
        assert granted


def test_other_process_blocks_even_target_selection(monkeypatch):
    from fl_studio_mcp import windows_piano_roll as win

    name = "Local\\FLTest-" + uuid.uuid4().hex
    monkeypatch.setattr(win, "_EDITOR_MUTEX", name)
    other = """
import sys
import win32event
m = win32event.CreateMutex(None, True, sys.argv[1])
print("ready", flush=True)
sys.stdin.readline()
win32event.ReleaseMutex(m)
"""
    with subprocess.Popen([sys.executable, "-c", other, name], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as process:
        try:
            assert process.stdout.readline().strip() == "ready"
            for reply in (pianoroll.select_checked(None, 0),
                          pianoroll.apply_checked(None, [], "append", channel=0),
                          pianoroll.apply_checked(None, [], "replace", quantize=0.25)):
                assert not reply["ok"] and not reply["triggered"]
                assert reply["code"] == "PIANO_ROLL_BUSY"
        finally:
            process.communicate(input="done\n", timeout=10)
    assert process.returncode == 0
    with win.piano_edit_slot() as granted:
        assert granted


def test_check_before_piano_midi_commands(monkeypatch):
    from fl_studio_mcp import windows_piano_roll as win

    def crashed():
        raise RuntimeError("crash in this session")

    monkeypatch.setattr(win, "check_editor", crashed)
    sent = []
    fake = SimpleNamespace(check_alive=lambda: None, _confirm_request_path=lambda: None,
                           _send=lambda cmd, *_: sent.append(cmd), default_timeout=1)
    for command in (protocol.CMD_ENSURE_PIANO_ROLL, protocol.CMD_CHANNEL_SELECT):
        with pytest.raises(connection.FLBridgeError, match="blocked before dispatch"):
            connection.FLBridge.call(fake, command)
    connection.FLBridge.call(fake, protocol.CMD_GET_PROJECT_STATE)
    assert sent == [protocol.CMD_GET_PROJECT_STATE]
