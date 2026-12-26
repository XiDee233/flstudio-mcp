"""Plugin loading -- Windows uses FL's native Plugin Picker via posted keyboard input.

FL's scripting API cannot instantiate a plugin directly, so on Windows we drive
FL's own Plugin Picker (ui.showPicker) by typing the plugin name into its filter
and pressing Return, then verify via bridge readback (channel plugin name / mixer
FX slot). On other platforms it explains the limitation and alternatives.
"""
from __future__ import annotations

import sys
from typing import Annotated, Optional

from fastmcp import FastMCP
from pydantic import Field

from ..connection import get_bridge


def describe_load_limitation(name: str, as_generator: bool) -> dict:
    """Structured explanation of the load limitation + safe alternatives. PURE."""
    where = ("channel rack (a generator/instrument)" if as_generator
             else "a mixer insert slot (an effect)")
    return {
        "ok": False,
        "supported": False,
        "requested": {"name": name, "as_generator": as_generator},
        "reason": ("FL Studio's MIDI Controller Scripting API exposes NO function "
                   "to instantiate a plugin or add a channel/mixer insert "
                   "(verified on this build: channels/mixer/general expose zero "
                   "add/load/create/insert functions)."),
        "drawbacks_of_ui_automation": [
            "Brittle: simulating clicks/keystrokes to drive FL's plugin picker "
            "depends on window layout, FL version, theme, and current screen "
            "state -- it can misfire and load the WRONG plugin or nothing.",
            "Not verifiable: the bridge can't confirm what actually got loaded.",
            "Needs macOS Accessibility permission and FL frontmost.",
            "So it is intentionally NOT performed automatically here.",
        ],
        "recommended": [
            "Load '%s' manually into %s, then control it fully via the plugin "
            "tools." % (name, where),
            "Or keep a TEMPLATE project with your go-to instruments/effects "
            "pre-loaded; the server controls everything in it immediately.",
        ],
        "after_loading": (
            "Once loaded, confirm with fl_plugin_list(track) for an effect, or "
            "fl_plugin_get_params(track=<channel>, slot=-1) for a generator; then "
            "shape it with fl_plugin_overview / fl_plugin_calibrate_param / "
            "fl_plugin_set_param_value / fl_plugin_intent (all reversible)."),
    }


def register(mcp: FastMCP) -> None:
    @mcp.tool(annotations={
        "title": "Load a plugin (Windows: FL Plugin Picker + keyboard, verified)",
        "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
        "openWorldHint": True,
    })
    def fl_load_plugin(
        name: Annotated[str, Field(description="Plugin name to load, e.g. 'Sytrus', '3x Osc', 'Fruity Delay 3'.")],
        as_generator: Annotated[bool, Field(
            description="True = instrument on a new channel rack channel; False = effect on a mixer insert slot.")] = True,
        track: Annotated[Optional[int], Field(
            ge=0, description="Target mixer track index (0-based, same as fl_plugin_list track) for effects. "
                              "Default = currently selected mixer track.")] = None,
        attempt_focus: Annotated[bool, Field(
            description="Legacy flag kept for compatibility; Windows loading never steals foreground.")] = False,
    ) -> dict:
        """Load a plugin into FL Studio via FL's native Plugin Picker.

        Windows: opens the Plugin Picker on FL's main thread, selects generator
        or effect tab, types the plugin name into the picker filter, presses
        Return, and confirms via bridge readback. Never steals foreground or
        moves the physical mouse; closes picker and new editor windows on
        finish or failure. Pass track (0-based) to choose the mixer insert track
        for effects. If verification fails, returns loaded=False and cleans up."""
        if sys.platform == "win32":
            from ..windows_plugin_loader import load_plugin as _load_win
            return _load_win(get_bridge(), name, as_generator=as_generator, track=track)
        result = describe_load_limitation(name, as_generator)
        if attempt_focus:
            import subprocess
            try:
                if sys.platform == "darwin":
                    subprocess.run(
                        ["osascript", "-e", 'tell application "FL Studio" to activate'],
                        check=True, capture_output=True, timeout=3)
                    result["focus_attempt"] = {"focused": True, "method": "AppleScript activate"}
                else:
                    result["focus_attempt"] = {
                        "focused": False,
                        "note": "focus attempt implemented for macOS only; bring FL forward manually",
                    }
            except Exception as e:
                result["focus_attempt"] = {"focused": False, "note": "%s: %s" % (type(e).__name__, e)}
        return result
