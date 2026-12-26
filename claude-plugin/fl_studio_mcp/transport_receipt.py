"""One transport command followed by bounded read-only confirmation in the MCP worker."""

from __future__ import annotations

import math
import time
from threading import Lock

from . import protocol as p
from .connection import TRANSPORT_WRITES, FLBridgeError, FLCommandFailed, FLTimeout

_lock = Lock()
_POLL_WINDOW = 0.35
_DELAYS = (0.020, 0.045, 0.050, 0.060, 0.070)


def _playback(data):
    result = {k: data.get(k) for k in ("playing", "recording")}
    if not all(isinstance(v, bool) for v in result.values()):
        raise FLBridgeError("Controller did not report playing and recording")
    return result


def _before(bridge):
    try:
        info = bridge.call(p.CMD_GET_PROJECT_STATE)
    except FLCommandFailed as exc:
        if exc.code != "unknown_command":
            raise
        info = {}
    if info.get("project_loading"):
        raise FLBridgeError("Project loading. No transport command sent.")
    token = info.get("project_token")
    if not token and not {"playing", "recording"} <= info.keys():
        info = bridge.call(p.CMD_GET_PLAY_STATE)
    return token, _playback(info)


def _seek_matches(data, target, elapsed):
    beats, bpm = data["position_beats"], data["bpm"]
    if not (math.isfinite(beats) and math.isfinite(bpm) and bpm > 0):
        raise FLBridgeError("Invalid controller position or tempo")
    # The device uses integer milliseconds. During playback allow only forward
    # travel since dispatch, capped to the short observation window.
    delta = (beats - target) * 60 / bpm
    travel = min(elapsed, _POLL_WINDOW) if data["playing"] else 0
    return -0.002 <= delta <= travel + 0.002


def dispatch_once(bridge, command, params=None):
    """Serialize only local transport writes. Never trust the immediate device reply."""
    if command not in TRANSPORT_WRITES:
        raise ValueError("Unknown transport write")
    with _lock:
        result = {
            "ok": False,
            "dispatched": False,
            "applied": False,
            "verified": False,
            "readbacks": 0,
            "command": command,
        }
        try:
            token, before = _before(bridge)
            guard = {"_project_token": token} if token else {}
            result["project_guarded"] = bool(token)
            seek = command == p.CMD_SET_SONG_POS
            if seek:
                key, target = "position_beats", params["beats"]
                if not math.isfinite(target) or target < 0:
                    raise ValueError("Invalid seek position")
            elif command == p.CMD_RECORD:
                key, target = "recording", not before["recording"]
            elif command == p.CMD_TOGGLE_PLAY:
                key, target = "playing", not before["playing"]
            else:
                key, target = "playing", command == p.CMD_PLAY
            result["requested"] = {key: target}
            result.update(dispatched=None, applied=None)
            sent = time.monotonic()
            bridge.call(command, {**(params or {}), **guard})
            result["dispatched"] = True
            deadline = time.monotonic() + _POLL_WINDOW

            def read(cmd):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FLTimeout("Transport confirmation window elapsed")
                return bridge.call(cmd, guard or None, timeout=remaining)

            stable = 0
            for delay in _DELAYS:
                if time.monotonic() + delay >= deadline:
                    break
                time.sleep(delay)
                position = read(p.CMD_GET_SONG_POS) if seek else {}
                info = read(p.CMD_GET_PROJECT_STATE if token else p.CMD_GET_PLAY_STATE)
                if info.get("project_loading") or (token and token != info.get("project_token")):
                    raise FLBridgeError("Project changed during confirmation")
                measured = _playback(info)
                if seek:
                    measured.update(
                        {
                            k: position[k]
                            for k in ("position_ms", "position_beats", "position_ticks", "bpm")
                            if k in position
                        }
                    )
                if time.monotonic() > deadline:
                    break
                result.update(measured)
                result["readbacks"] += 1
                if command != p.CMD_RECORD and measured["recording"] != before["recording"]:
                    raise FLBridgeError("Recording state changed during confirmation")
                matched = (
                    _seek_matches(measured, target, time.monotonic() - sent)
                    if seek
                    else measured[key] == target
                )
                stable = stable + 1 if matched else 0
                if stable >= 2:
                    return dict(result, ok=True, applied=True, verified=True)
            result["error"] = "Target not confirmed by two consecutive observations"
        except (FLBridgeError, OSError, KeyError, AttributeError, TypeError, ValueError) as exc:
            result["error"] = str(exc)
        result["next"] = (
            "Read current state before deciding what to do. Do not retry automatically."
        )
        return result
