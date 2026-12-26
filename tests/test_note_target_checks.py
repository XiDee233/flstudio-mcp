"""Exercise receipts without a real MIDI device, menu, script directory or FL."""

import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from fl_studio_mcp import pyscript_gen
from fl_studio_mcp.tools import compose, pianoroll


class Rack:
    def __init__(self, selected=1, retargeted=True):
        self.selected = selected
        self.retargeted = retargeted
        self.calls = []
        self.writes = 0
        self.pattern = 3

    def call(self, command, params):
        self.calls.append((command, params))
        if command == "get_project_state":
            return {
                "project_token": "session",
                "project_loading": False,
                "pattern_number": self.pattern,
                "channel_count": 2,
            }
        assert params["_project_token"] == "session" and params["_expected_pattern"] == 3
        if command == "channel_get":
            return {"i": 1, "name": "Current"}
        assert command == "channel_select"
        return {
            "ok": True,
            "channel": 1,
            "selected": self.selected,
            "name": "Current",
            "piano_roll_retargeted": self.retargeted,
        }

    def apply_notes(self, notes, mode, **options):
        self.writes += 1
        return {"ok": True, "confirmed": True}


@pytest.mark.parametrize(
    "selected,reopened,name,pattern,error",
    [
        (0, True, "Current", 3, "CHANNEL_MISMATCH"),
        (1, False, "Current", 3, "TARGET_UNCONFIRMED"),
        (1, True, "Other", 3, "CHANNEL_MISMATCH"),
        (1, True, "Current", 2, "PATTERN_MISMATCH"),
    ],
)
def test_guard_stops_before_dispatch(selected, reopened, name, pattern, error):
    rack = Rack(selected, reopened)
    result = pianoroll.apply_checked(rack, [], "append", 1, pattern, name)
    assert rack.writes == 0 and not result["ok"] and result["code"] == error
    wrapped = compose._receipt(result, 0, None, None, 1)
    assert not wrapped["ok"] and "wrote" not in wrapped


def test_receipt_scope_and_changed_project():
    rack = Rack()
    result = pianoroll.apply_checked(rack, [], "append", 1, 3, "Current")
    assert rack.writes == 1 and result["pattern_after"] == result["pattern_before"] == 3
    assert result["channel_selected"]["rack_verified"]
    assert not result["channel_selected"]["piano_roll_channel_verified"]

    def changed(*args, **kwargs):
        rack.pattern = 4
        return {"ok": True, "confirmed": True}

    rack.apply_notes = changed
    result = pianoroll.apply_checked(rack, [], "append", 1, 3)
    assert result["code"] == "TARGET_CHANGED" and not result["confirmed"]


def test_no_retry_after_partial_edit(monkeypatch):
    score = SimpleNamespace(undoSection=nullcontext, PPQ=96)
    monkeypatch.setitem(sys.modules, "flpianoroll", SimpleNamespace(score=score))
    calls = []

    def fail():
        calls.append(True)
        raise RuntimeError("interrupted")

    body = pyscript_gen.render_apply_script([], "append", entry_point="")
    ns = {}
    exec(body, ns)
    ns["_run"] = fail
    with pytest.raises(RuntimeError, match="interrupted"):
        ns["_go"]()
    assert calls == [True]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows receipt")
def test_count_mismatch_is_not_success(monkeypatch, tmp_path):
    from fl_studio_mcp import windows_piano_roll as win

    monkeypatch.setattr(pyscript_gen, "PIANO_ROLL_SCRIPTS_DIR", str(tmp_path))
    monkeypatch.setattr(win, "run_apply", lambda _: {"triggered": True})
    monkeypatch.setattr(win, "_wait_for_receipt", lambda _: (5, 4))
    result = win.apply_and_verify([], "append", None, False)
    assert result["script_completed"] and not result["confirmed"] and not result["ok"]
    assert result["notes_expected"] == 5 and result["code"] == "NOTE_COUNT_MISMATCH"
