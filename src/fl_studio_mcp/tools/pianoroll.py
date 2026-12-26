"""Phase 2 MCP tool -- author notes into FL's piano roll.

The bridge generates a script and runs it using the Windows Tools menu
or the macOS run-last-script shortcut.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from threading import RLock
from typing import Annotated, List, Literal, Optional

from fastmcp import FastMCP
from pydantic import BaseModel, Field

from .. import protocol, safety
from ..connection import get_bridge
from ..pyscript_gen import quantize_notes


_note_lock = RLock()


@contextmanager
def _note_edit():
    if sys.platform == "win32":
        from ..windows_piano_roll import piano_edit_slot
        with piano_edit_slot() as granted:
            yield granted
    else:
        with _note_lock:
            yield True


def _busy():
    return {"ok": False, "code": "PIANO_ROLL_BUSY", "triggered": False,
            "error": "A piano roll edit is active or was interrupted. Check the target first."}


def select_checked(bridge, channel):
    """Only the rack selection is directly observable from this FL controller."""
    with _note_edit() as granted:
        if not granted:
            return _busy()
        reply = bridge.call(protocol.CMD_CHANNEL_SELECT, {"channel": channel})
    if (reply.get("ok") is not True or reply.get("channel") != channel
            or reply.get("selected") != channel):
        return {**reply, "ok": False, "code": "CHANNEL_MISMATCH",
                "error": reply.get("error") or "Channel Rack selection not confirmed",
                "requested_channel": channel}
    return {**reply, "rack_verified": True, "piano_roll_channel_verified": False}


def apply_checked(bridge, notes, mode, channel=None, expected_pattern=None,
                  expected_channel_name=None, **options):
    """Serialize target checks with the edit. This is not an atomic FL transaction."""
    if mode not in ("append", "replace"):
        return {"ok": False, "error": "Use replace or append"}
    if expected_channel_name is not None and channel is None:
        return {"ok": False, "error": "Provide channel with expected_channel_name"}
    with _note_edit() as granted:
        if not granted:
            return _busy()
        selection = None
        guarded = None
        if channel is not None or expected_pattern is not None:
            guarded = safety.guard_project(bridge)
            state = guarded.call(protocol.CMD_GET_PROJECT_STATE)
            pattern = state.get("pattern_number")
            if not isinstance(pattern, int) or pattern < 1 or (
                    expected_pattern is not None and pattern != expected_pattern):
                return {"ok": False, "code": "PATTERN_MISMATCH", "pattern": pattern,
                        "error": "Current pattern unavailable or different from expected pattern"}
            guarded.pattern = pattern
            if channel is not None:
                if not 0 <= channel < state.get("channel_count", 0):
                    return {"ok": False, "error": "Channel outside current Channel Rack"}
                info = guarded.call(protocol.CMD_CHANNEL_GET, {"index": channel})
                if info.get("i") != channel or (expected_channel_name is not None
                                                and info.get("name") != expected_channel_name):
                    return {"ok": False, "code": "CHANNEL_MISMATCH",
                            "error": "Channel index or name changed before selection"}
                selection = select_checked(guarded, channel)
                if not selection["ok"]:
                    return selection
                if (selection.get("name") != info.get("name")
                        or selection.get("piano_roll_retargeted") is not True):
                    return {"ok": False, "code": "TARGET_UNCONFIRMED",
                            "channel_selected": selection, "triggered": False,
                            "error": "Piano roll retarget unconfirmed. No note script dispatched."}
            # Also bind this last preflight to the same project and pattern in the controller.
            if guarded.call(protocol.CMD_GET_PROJECT_STATE).get("pattern_number") != pattern:
                return {"ok": False, "code": "PATTERN_MISMATCH", "error": "Pattern changed"}
        result = bridge.apply_notes(notes, mode, **options)
        if selection is not None:
            result["channel_selected"] = selection
        if guarded:
            result["pattern_before"] = pattern
            try:
                result["pattern_after"] = guarded.call(protocol.CMD_GET_PROJECT_STATE).get(
                    "pattern_number")
            except Exception as exc:
                result["target_check_error"] = str(exc)
            if result.get("pattern_after") != pattern:
                result.update(ok=False, confirmed=False, code="TARGET_CHANGED",
                              error="Project or pattern changed. Inspect before retrying.")
        return result


class PianoRollNote(BaseModel):
    pitch: int = Field(ge=0, le=127,
                       description="MIDI note (60 = middle C; FL displays it as C5).")
    time_bars: float = Field(0.0, ge=0.0,
                             description="Start, in bars from the pattern start.")
    length_bars: float = Field(1.0, gt=0.0, description="Duration in bars.")
    velocity: float = Field(100 / 127.0, ge=0.0, le=1.0,
                            description="0.0-1.0 (0.787 ~= MIDI velocity 100).")
    porta: bool = Field(False,
                        description="Native FL instrument portamento flag; inverts the channel's global portamento state for this note. No effect on VST instruments.")


def register(mcp: FastMCP) -> None:
    @mcp.tool(annotations={
        "title": "Write piano-roll notes",
        "readOnlyHint": False,
        "destructiveHint": True,   # mode='replace' clears existing notes
        "idempotentHint": False,
        "openWorldHint": True,
    })
    def fl_write_piano_roll_notes(
        notes: List[PianoRollNote],
        mode: Annotated[Literal["append", "replace"], Field(
            description="'replace' clears the pattern first; 'append' adds to it.",
        )] = "replace",
        quantize: Annotated[float, Field(ge=0, allow_inf_nan=False,
            description="Optional grid (bars) to snap note starts to before writing: 0.0625=1/16, 0.125=1/8, 0=off.",
        )] = 0.0,
        channel: Annotated[Optional[int], Field(ge=0)] = None,
        expected_channel_name: Optional[str] = None,
        expected_pattern: Annotated[Optional[int], Field(ge=1)] = None,
    ) -> dict:
        """Write notes into the currently-open FL Piano roll.

        Each note: {pitch (MIDI), time_bars, length_bars, velocity 0-1,
        porta (optional, slide into the note)}. Set
        quantize (grid in bars) to snap note starts to a grid before writing.
        Windows FL 2026: MCP opens the Piano roll and runs MCP Apply automatically.
        Optional channel selects and checks the rack and requires an already open
        Piano roll with a successful controller retarget. This cannot verify the
        editor channel directly. expected_pattern guards against a pattern switch.
        Check confirmed and notes_after before retrying. On macOS or FL 2025,
        run MCP Apply once per FL session. mode='replace' clears first.
        """
        arr = [n.model_dump() for n in notes]
        if quantize and quantize > 0:
            arr = quantize_notes(arr, float(quantize))
        preview = safety.preview_write(tool="write_piano_roll_notes",
                                       params={"notes": arr, "mode": mode, "quantize": quantize,
                                               "channel": channel, "expected_pattern": expected_pattern,
                                               "expected_channel_name": expected_channel_name})
        if preview is not None:
            return preview
        return apply_checked(get_bridge(), arr, mode, channel, expected_pattern,
                             expected_channel_name)

    @mcp.tool(annotations={
        "title": "Quantize piano-roll notes",
        "readOnlyHint": False, "destructiveHint": False,
        "idempotentHint": False, "openWorldHint": True,
    })
    def fl_quantize_pattern(
        grid_bars: Annotated[float, Field(gt=0, description="Snap grid in bars: 0.0625=1/16, 0.125=1/8, 0.25=1/4.")] = 0.0625,
        snap_ends: Annotated[bool, Field(description="Also snap note lengths to the grid.")] = False,
        expected_pattern: Annotated[Optional[int], Field(ge=1)] = None,
    ) -> dict:
        """Quantize the notes ALREADY in the open Piano roll: reads the score,
        snaps note starts (and optionally lengths) to the grid, rewrites -- via
        the same platform-specific script bridge as fl_write_piano_roll_notes."""
        preview = safety.preview_write(tool="quantize_pattern",
                                       params={"grid_bars": grid_bars, "snap_ends": snap_ends,
                                               "expected_pattern": expected_pattern})
        if preview is not None:
            return preview
        return apply_checked(get_bridge(), [], "replace", expected_pattern=expected_pattern,
                             trigger=True, quantize=float(grid_bars), snap_ends=snap_ends)
