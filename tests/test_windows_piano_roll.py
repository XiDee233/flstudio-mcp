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


def test_script_position_and_ambiguous_names(menu, tmp_path):
    factory = tmp_path / "System" / "Config" / "Piano roll scripts"
    factory.mkdir(parents=True)
    user = tmp_path / "Profile" / "Settings" / "Piano roll scripts"
    user.mkdir(parents=True)
    script = user / pyscript_gen.APPLY_SCRIPT_NAME
    script.touch()
    for name in ("Arpeggiator", "Humanize", "Note repeater", "Select"):
        (factory / f"{name}.pyscript").touch()
    assert menu._menu_position(script, tmp_path) == 3
    group = user / "Extra"
    group.mkdir()
    (group / "Transpose.pyscript").touch()
    assert menu._menu_position(script, tmp_path) == 4
    (factory / script.name).touch()
    with pytest.raises(RuntimeError, match="duplicate"):
        menu._menu_position(script, tmp_path)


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
