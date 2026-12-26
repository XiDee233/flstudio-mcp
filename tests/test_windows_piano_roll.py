"""Exercise Windows menu selection and FL script receipts without a live DAW."""

import sys
from types import SimpleNamespace

import pytest

from fl_studio_mcp import pianoroll, pyscript_gen


@pytest.fixture
def menu(monkeypatch, tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows menu bridge")
    from fl_studio_mcp import windows_piano_roll

    monkeypatch.setattr(pyscript_gen, "PIANO_ROLL_SCRIPTS_DIR", str(tmp_path))
    return windows_piano_roll


def test_run_apply_uses_mnemonic_keyboard_not_arrow_count(menu, monkeypatch, tmp_path):
    script = tmp_path / pyscript_gen.APPLY_SCRIPT_NAME
    script.touch()
    monkeypatch.setattr(menu, "_target", lambda: (123, tmp_path, 999))
    state = {"opened": False}
    monkeypatch.setattr(menu, "_popups", lambda pid: [777] if state["opened"] else [])
    monkeypatch.setattr(menu.gui, "GetClientRect", lambda h: (0, 0, 23, 23))
    monkeypatch.setattr(menu.gui, "IsWindow", lambda h: True)
    posted = []

    def fake_post(hwnd, msg, wp, lp):
        posted.append((hwnd, msg, wp, lp))
        if hwnd == 999 and msg == menu.key.WM_LBUTTONDOWN:
            state["opened"] = True
        if hwnd == 777 and msg == menu.key.WM_KEYDOWN and wp in (menu.key.VK_RETURN, menu.key.VK_ESCAPE):
            state["opened"] = False

    monkeypatch.setattr(menu.gui, "PostMessage", fake_post)
    monkeypatch.setattr(menu.time, "sleep", lambda s: None)

    out = menu.run_apply(script)
    keydowns = [a[2] for a in posted if a[0] == 777 and a[1] == menu.key.WM_KEYDOWN]
    assert out["triggered"] is True and out["method"] == "tools_menu_mnemonic"
    assert keydowns == [ord("M"), menu.key.VK_RETURN]
    assert menu.key.VK_UP not in keydowns and menu.key.VK_DOWN not in keydowns


def test_script_runs_once_and_acknowledges_the_edit(menu, monkeypatch, tmp_path):
    score = SimpleNamespace(PPQ=96, noteCount=0)

    def add_note(note):
        score.noteCount += 1

    score.addNote = add_note
    monkeypatch.setitem(sys.modules, "flpianoroll", SimpleNamespace(score=score, Note=SimpleNamespace))

    def run_twice(script):
        source = script.read_text(encoding="ascii")
        exec(source, {})
        exec(source, {})
        return {"triggered": True}

    monkeypatch.setattr(menu, "run_apply", run_twice)
    result = pianoroll.apply_notes([{"pitch": 60}], "append")
    assert result["confirmed"] is True
    assert (result["notes_before"], result["notes_after"]) == (0, 1)
    assert score.noteCount == 1
    script = tmp_path / pyscript_gen.APPLY_SCRIPT_NAME
    assert list(tmp_path.iterdir()) == [script]
    exec(script.read_text(encoding="ascii"), {})
    assert score.noteCount == 1


def test_timeout_cancels_late_script(menu, monkeypatch, tmp_path):
    monkeypatch.setattr(menu, "run_apply", lambda _: {"triggered": True})
    times = iter((0, 10))
    monkeypatch.setattr(menu, "time", SimpleNamespace(monotonic=lambda: next(times)))
    with pytest.raises(RuntimeError, match="did not confirm"):
        pianoroll.apply_notes([], "append", quantize=0.25)
    script = tmp_path / pyscript_gen.APPLY_SCRIPT_NAME
    assert list(tmp_path.iterdir()) == [script]
    monkeypatch.setitem(sys.modules, "flpianoroll", SimpleNamespace())
    exec(script.read_text(encoding="ascii"), {})


def test_legacy_fl_keeps_the_armed_shortcut(menu, monkeypatch):
    from fl_studio_mcp import pyscript_trigger

    monkeypatch.setattr(pyscript_trigger, "trigger_run_last_script",
                        lambda: {"sent_hotkey": True, "focused": True})
    monkeypatch.setattr(menu, "run_apply", lambda _: pytest.fail("Unexpected menu call"))
    result = pianoroll.apply_notes([], "append", fl_version="Producer Edition v25.2.5")
    assert result["triggered"] and result["focused"]
