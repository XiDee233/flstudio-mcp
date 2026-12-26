"""Exercise registered offline tools. Integration inputs must be supplied existing recordings."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest
from fastmcp import Client

from fl_studio_mcp import safety
from fl_studio_mcp.server import build_server
from fl_studio_mcp.tools import audio, export
from fl_studio_mcp.utils import audio_runtime as runtime


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(export, "_EXPORT_DIR", str(tmp_path))
    monkeypatch.setattr(safety, "_dry_run", False)
    monkeypatch.setenv("FLSTUDIO_MCP_TRANSPORT", "daemon")
    return tmp_path


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_bad_tempo_has_recovery(value):
    with pytest.raises(runtime.TempoError) as caught:
        runtime.checked_bpm(value)
    report = runtime.audio_error(caught.value)
    assert report["code"] == "TEMPO_REQUIRED" and "bpm" in report["next"]
    assert "install_argv" not in report


@pytest.mark.asyncio
async def test_doctor_handles_broken_imports(sandbox, monkeypatch):
    def bad():
        raise ImportError("DLL not available")

    monkeypatch.setattr(runtime, "_check_librosa", bad)
    monkeypatch.setattr(runtime, "_check_chords", bad)
    monkeypatch.setattr(runtime, "_check_crepe", bad)
    async with Client(build_server()) as client:
        report = (await client.call_tool("fl_audio_doctor", {})).data
    assert report["python"] == sys.executable
    assert not report["ok"] and not any(report["ready"].values())
    plan = report["checks"]["chords"]["install_argv"]
    assert all(cmd[0] == sys.executable for cmd in plan)
    assert "--no-deps" in plan[1] and "basic-pitch==0.4.0" in plan[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,func",
    [
        ("fl_analyze_audio", "audio_analyze"),
        ("fl_extract_melody", "audio_extract_melody"),
        ("fl_extract_chords", "audio_extract_chords"),
        ("fl_extract_drums", "drum_report"),
    ],
)
async def test_missing_module_report(sandbox, monkeypatch, tool, func):
    from fl_studio_mcp.tools import drums

    def bad(*args, **kwargs):
        raise ModuleNotFoundError("No module named numpy", name="numpy")

    module = drums if tool == "fl_extract_drums" else audio
    monkeypatch.setattr(module, "check_audio_file", lambda _: None)
    monkeypatch.setattr(module, func, bad)
    async with Client(build_server()) as client:
        reply = (await client.call_tool(tool, {"path": "unopened.wav"})).data
    assert reply["code"] == "AUDIO_DEPENDENCY" and reply["module"] == "numpy"
    assert reply["install_argv"][0][0] == sys.executable
    assert not list(sandbox.iterdir())


@pytest.mark.asyncio
async def test_midi_non_overwrite_and_invalid_input(sandbox):
    path = sandbox / "taken.mid"
    path.write_bytes(b"existing")
    spec = {"tracks": [{"name": "Empty", "notes": []}], "output_path": str(path)}
    async with Client(build_server()) as client:
        conflict = (await client.call_tool("fl_export_midi", spec)).data
        invalid = (await client.call_tool("fl_read_midi", {"path": str(path)})).data
        spec["output_path"] = str(sandbox / "unrelated.flp")
        wrong = (await client.call_tool("fl_export_midi", spec)).data
    assert conflict["code"] == "OUTPUT_EXISTS"
    assert not invalid["ok"] and not wrong["ok"]
    assert list(sandbox.iterdir()) == [path] and path.read_bytes() == b"existing"


@pytest.mark.asyncio
async def test_dry_run_prevents_files_and_grid_writes(sandbox, monkeypatch):
    from fl_studio_mcp.tools import drums

    monkeypatch.setattr(safety, "_dry_run", True)
    for mod in (drums, audio):
        monkeypatch.setattr(mod, "check_audio_file", lambda _: None)
    monkeypatch.setattr(drums, "get_bridge", lambda: pytest.fail("Unexpected live access"))
    async with Client(build_server()) as client:
        for name, params in [
            ("fl_extract_drums", {"path": "unopened.wav", "to_channels": {"kick": 1}}),
            ("fl_extract_chords", {"path": "unopened.wav"}),
            ("fl_extract_melody", {"path": "unopened.wav", "save_midi": True}),
            ("fl_export_midi", {"tracks": [{"name": "Empty", "notes": []}]}),
        ]:
            reply = (await client.call_tool(name, params)).data
            assert reply["dry_run"]
    assert not list(sandbox.iterdir())


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_pyin_window():
    assert audio._pyin_window(22050, 65.4, 2093) == (2048, 512)
    assert audio._pyin_window(22050, 32.7, 130.8, hop_length=256) == (4096, 256)
    with pytest.raises(ValueError, match="Frame too short"):
        audio._pyin_window(22050, 27.5, 130.8, frame_length=1024)
    with pytest.raises(ValueError, match="fmin"):
        audio._pyin_window(22050, 130, 100)


def test_chord_extraction_with_broken_stderr(monkeypatch):
    """Reproduce a Windows stdio host closing its diagnostics pipe."""
    path = os.getenv("FLMCP_TEST_DRUMS")
    if not path:
        pytest.skip("Set FLMCP_TEST_DRUMS to a local source WAV")

    class BrokenPipe:
        def write(self, message):
            raise OSError(22, "Invalid argument")

        def flush(self):
            pass

    original = sys.stdout
    with monkeypatch.context() as isolated:
        isolated.setattr(sys, "stderr", BrokenPipe())
        result = audio.audio_extract_chords(path, bpm=124, include_notes=True)
        assert sys.stdout is original
    assert result["note_count"] > 0 and "midi_file" not in result


@pytest.mark.asyncio
async def test_existing_recordings_end_to_end(sandbox):
    """Opt in with paths to local recordings. No DAW, network, synth or playback."""
    lead, rhythm = os.getenv("FLMCP_TEST_LEAD"), os.getenv("FLMCP_TEST_DRUMS")
    if not lead or not rhythm:
        pytest.skip("Set FLMCP_TEST_LEAD and FLMCP_TEST_DRUMS to two existing same-rate WAVs")
    import numpy as np
    import soundfile as sf

    before = [_digest(lead), _digest(rhythm)]
    async with Client(build_server()) as client:

        async def run(name, **args):
            data = (await client.call_tool(name, args)).data
            assert data["ok"], data.get("error")
            return data

        assert (await run("fl_audio_doctor"))["ready"]["chords"]
        analysis = await run("fl_analyze_audio", path=rhythm)
        bpm = analysis["tempo_bpm"]
        melody = await run(
            "fl_extract_melody",
            path=lead,
            engine="pyin",
            bpm=bpm,
            max_notes=1,
            quantize_bars=0,
            save_midi=True,
        )
        assert melody["notes_truncated"] and len(melody["notes"]) == 1
        bass = await run(
            "fl_extract_melody",
            path=lead,
            engine="pyin",
            bpm=bpm,
            fmin_hz=32.7,
            fmax_note="C3",
            hop_length=256,
        )
        assert bass["filters"]["fmin_hz"] == 32.7
        assert bass["filters"]["frame_length"] == 4096
        assert bass["filters"]["hop_length"] == 256
        assert all(n["start_sec"] <= sf.info(lead).duration for n in bass["notes"])
        chords = await run("fl_extract_chords", path=lead, bpm=bpm, include_notes=True, max_notes=1)
        drums = await run("fl_extract_drums", path=rhythm, bpm=bpm)
        for event, count in [(melody, "kept_count"), (chords, "note_count"), (drums, "hits")]:
            report = await run("fl_read_midi", path=event["midi_file"], limit=1)
            assert report["note_count"] == event[count] > 0
            assert event["midi_receipt"]["sha256"] == report["sha256"]
            tempo = next(x["bpm"] for x in report["timeline"] if "bpm" in x)
            assert tempo == pytest.approx(bpm, abs=0.01)
        source = melody["midi_file"]
        orig = await run("fl_read_midi", path=source, track=1, limit=2)
        assert orig["next_offset"] == 2
        params = {"path": source, "edits": [{"index": 1, "shift_ticks": 12, "name": "录音"}]}
        conflict = (
            await client.call_tool("fl_edit_midi", {**params, "expected_sha256": "0" * 64})
        ).data
        assert conflict["code"] == "SOURCE_CHANGED"
        edited = await run("fl_edit_midi", **params, expected_sha256=orig["sha256"])
        result = await run("fl_read_midi", path=edited["path"], track=1, limit=2)
        assert result["tracks"][1]["name"] == "录音"
        assert result["notes"][0]["start_tick"] == orig["notes"][0]["start_tick"] + 12
        assert _digest(source) == orig["sha256"]
        track = {"name": "录音", "notes": melody["bridge_notes"]}
        saved = await run("fl_export_midi", tracks=[track], bpm=bpm)
        assert saved["verified"] and saved["note_count"] == 1

        folder = sandbox / "package"
        stems = [{"path": lead, "name": "原始录音"}, {"path": rhythm}]
        plan = await run("fl_prepare_stems", stems=stems, output_dir=str(folder), preview=True)
        assert plan["dry_run"] and not folder.exists()
        copied = await run("fl_prepare_stems", stems=stems, output_dir=str(folder))
        manifest = json.loads(Path(copied["manifest"]).read_text("utf8"))
        assert [row["sha256"] for row in manifest["stems"]] == before
        stems[0].update(start_frame=1, offset_frames=2)
        aligned = await run(
            "fl_prepare_stems", stems=stems, output_dir=str(sandbox / "align"), align=True
        )
        src, sr = sf.read(lead)
        dst, rate = sf.read(sandbox / "align" / aligned["stems"][0]["file"])
        assert sr == rate and not dst[:2].any() and np.array_equal(dst[2 : len(src) + 1], src[1:])
        assert not dst[len(src) + 1 :].any()
    assert before == [_digest(lead), _digest(rhythm)]
