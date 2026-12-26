"""Runtime capability introspection.

Reports, in one place, what this install can do automatically vs. what still
needs a manual step -- per OS, transport, and note-bridge automation. Pure and
env-based (no bridge needed) so it always answers, even when FL is closed.
"""

from __future__ import annotations

import os
import sys


def _platform_name() -> str:
    if sys.platform == "win32":
        return "win32"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def describe_capabilities() -> dict:
    """Return a structured capability report. Pure (env + platform only)."""
    from .connection import _virtual_ports_enabled
    from .paths import find_piano_roll_scripts_dir

    plat = _platform_name()
    transport = os.environ.get("FLSTUDIO_MCP_TRANSPORT", "auto").lower()
    virtual = _virtual_ports_enabled()
    hotkey = {"win32": None, "darwin": "Cmd+Opt+Y"}.get(plat, "Ctrl+Alt+Y")

    # Note-bridge (piano-roll write) automation differs by OS.
    if plat == "win32":
        focus = "FL Studio 2026 Piano roll Tools menu with a per-request script receipt"
        focus_auto = True
        focus_note = "FL 2025 uses Ctrl+Alt+Y after running MCP Apply once per session."
    elif plat == "darwin":
        focus = "activate FL via AppleScript + Cmd+Opt+Y through System Events"
        focus_auto = True
        focus_note = ("keystroke send needs macOS Accessibility permission for "
                      "the process running the daemon/server")
    else:
        focus = "automatic note-script triggering is unsupported"
        focus_auto = False
        focus_note = "run MCP_Apply manually; Linux note-trigger automation is not implemented"

    return {
        "platform": plat,
        "transport": transport,          # 'auto' (default) | 'direct' | 'tcp' (= auto)
        "midi_ports": {
            "virtual_ports_enabled": virtual,
            "note": ("the server creates its own MIDI ports (one shared name, "
                     "'FLStudioMCP') and FL Studio links them by itself; an "
                     "existing FLStudioMCP RX/TX pair is used first"
                     if virtual else
                     "the two named ports must already exist (loopMIDI on Windows)"),
        },
        "note_bridge": {
            "hotkey": hotkey,
            "focus_method": focus,
            "focus_automated": focus_auto,
            "focus_note": focus_note,
            "one_time_setup": (None if plat == "win32" else
                               "Run MCP Apply from Piano roll Scripting once per FL session."),
            "piano_roll_scripts_dir": find_piano_roll_scripts_dir(),
        },
        "automated": _automated(plat),
        "offline": {"audio_check": "fl_audio_doctor", "stems": "fl_prepare_stems",
                    "project": "fl_inspect_project_file",
                    "midi": ["fl_read_midi", "fl_edit_midi", "fl_export_midi"],
                    "limits": "File operations only. Import prepared files manually."},
        "manual_steps": _manual_steps(plat, virtual),
        "fl_api_limits": [
            "cannot load new plugin/VST instances",
            "patterns: the next empty one can be named and selected, and one can "
            "be cloned; patterns cannot be deleted",
            "cannot place audio clips in the live Playlist or render a live project",
            "preset recall is walled off for some VSTs (e.g. Serum)",
        ],
    }


def _automated(plat: str) -> list[str]:
    base = [
        "transport (play/stop/tempo/position)",
        "mixer + channel read/write (volume/pan/mute/solo/name/color/routing)",
        "plugin parameter read/write (native + VST, by name or index)",
        "mixing/compression/reverb/delay intents (calibrated)",
        "mix diagnosis + gated, reversible fixes",
        "patterns (list/select/rename/length/new/clone) + arrangement markers",
        "playlist tracks (list/mute/solo/rename/colour)",
        "MIDI export to a .mid file",
    ]
    if plat == 'win32':
        base.append('piano-roll note writing (automatic Tools menu selection)')
    elif plat == 'darwin':
        base.append('piano-roll note writing (after one-time arm)')
    return base


def _manual_steps(plat: str, virtual: bool) -> list[str]:
    steps = []
    if virtual:
        # macOS / Linux: no MIDI step at all.
        steps.append("first time only: open FL Studio after the server is running "
                     "(or restart FL once) so it links the controller by itself")
        if plat == "linux":
            steps.append("Linux is untested: the ALSA virtual ports and FL under "
                         "Wine may need manual MIDI Settings")
    else:
        if plat == "win32":
            steps.append("create the two loopMIDI ports (FLStudioMCP RX / TX)")
        elif plat == "darwin":
            steps.append("virtual ports are turned off: create two IAC Driver buses "
                         "(FLStudioMCP RX / TX) or unset FLSTUDIO_MCP_VIRTUAL_PORTS")
        else:
            steps.append("configure and verify ALSA MIDI ports on the Linux host; "
                         "Linux FL integration is experimental")
        steps.append("in FL: enable FLStudioMCP RX (input, Controller type=FLStudioMCP) "
                     "and FLStudioMCP TX (output) with the SAME port number")
    if plat != "win32":
        steps.append("run 'MCP_Apply' once from the Piano roll Scripting menu each session")
    if plat == "darwin":
        steps.append("grant Accessibility permission so note-write hotkeys reach FL")
    steps.append("load plugins / audio files by hand (FL API can't); then Claude configures them")
    return steps
