"""Load plugins on Windows via FL's native Plugin Picker (TPlugListForm).

Flow (no physical cursor movement, works at any window position/size):
1. Main-thread controller opens FL's Plugin Picker (ui.showPicker(0)); for mixer FX
   it first selects the target mixer track via mixer.setTrackNumber.
2. Click the generator/effect category tab via PostMessage to the picker form
   (normal form window -> uses lParam client coordinates, not GetCursorPos).
3. Clear search field with backspace WM_CHARs, type plugin name via WM_CHAR, press Return.
4. Verify ground truth through FL's controller bridge (new channel's plugin name,
   or new effect slot on target mixer track). Close picker & any auto-opened new
   plugin editor window on completion or failure so FL's UI is left clean.
"""
from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

import win32gui

user32 = ctypes.windll.user32

WM_CHAR = 0x0102
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_CLOSE = 0x0010
VK_RETURN = 0x0D
VK_ESCAPE = 0x1B
VK_BACK = 0x08

# Tab label positions in FL's TPlugListForm top bar as fractions of client width.
_TAB_RATIO = {"generator": 0.305, "effect": 0.714}


def _pid_of(hwnd: int) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _class(hwnd: int) -> str:
    b = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, b, 256)
    return b.value


def _enum_top_of_pid(fl_pid: int, cls_names: tuple[str, ...], visible_only: bool = True) -> list[int]:
    found = []
    cb_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(h, l):
        if _pid_of(h) == fl_pid and _class(h) in cls_names:
            if not visible_only or user32.IsWindowVisible(h):
                found.append(h)
        return True

    user32.EnumWindows(cb_t(cb), 0)
    return found


def _find_picker(fl_pid: int) -> int:
    hs = _enum_top_of_pid(fl_pid, ("TPlugListForm",), True)
    return hs[0] if hs else 0


def _post_key(hwnd: int, vk: int) -> None:
    scan = user32.MapVirtualKeyW(vk, 0) << 16
    user32.PostMessageW(hwnd, WM_KEYDOWN, vk, scan | 1)
    time.sleep(0.02)
    user32.PostMessageW(hwnd, WM_KEYUP, vk, scan | 0xC0000001)


def _post_char(hwnd: int, ch: str) -> None:
    user32.PostMessageW(hwnd, WM_CHAR, ord(ch), 1)


def _click_tab(hwnd: int, ratio_x: float) -> None:
    r = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(r))
    cw = r.right - r.left
    scale = 1.0
    try:
        dpi = user32.GetDpiForWindow(hwnd)
        if dpi:
            scale = dpi / 96.0
    except Exception:
        pass
    cx = int(cw * ratio_x)
    cy = int(42 * scale)
    lp = (cy << 16) | (cx & 0xFFFF)
    user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lp)
    time.sleep(0.02)
    user32.PostMessageW(hwnd, WM_LBUTTONDOWN, 1, lp)
    time.sleep(0.03)
    if user32.IsWindow(hwnd):
        user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lp)


def _norm(s: str | None) -> str:
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


def _names_match(want: str, got: str | None) -> bool:
    nw, ng = _norm(want), _norm(got)
    return bool(nw and ng) and (nw in ng or ng in nw)


def _all_channels(bridge) -> list[dict]:
    out, start = [], 0
    while True:
        r = bridge.call("channel_list", {"start": start}, timeout=8)
        chs = r.get("channels") or []
        out.extend(chs)
        nxt = r.get("next_start")
        if nxt is None or not chs:
            break
        start = nxt
    return out


def _fx_slots(bridge, track: int) -> list[dict]:
    return bridge.call("plugin_list", {"track": track}, timeout=8).get("slots") or []


def load_plugin(bridge, name: str, as_generator: bool = True, track: int | None = None,
                timeout: float = 12.0) -> dict:
    name = (name or "").strip()
    if not name:
        return {"ok": False, "loaded": False, "error": "Plugin name is empty"}
    if not as_generator and track is not None and (track < 0 or track > 500):
        return {"ok": False, "loaded": False, "error": f"Mixer track out of range: {track}"}

    from .windows_piano_roll import check_editor

    try:
        main_hwnd, fl_pid, _install = check_editor()
    except Exception as e:
        return {"ok": False, "loaded": False, "error": f"FL main window not ready: {e}"}

    before_plugin_hwnds = set(_enum_top_of_pid(fl_pid, ("TPluginForm",), True))
    tr: int | None = None
    before_channels: list[dict] = []
    before_ch_indices: set[int] = set()
    before_fx: list[dict] = []

    def _cleanup_picker() -> bool:
        ph = _find_picker(fl_pid)
        if ph:
            _post_key(ph, VK_ESCAPE)
            time.sleep(0.25)
        try:
            bridge.call("ui_picker", {"op": "close"}, timeout=5)
        except Exception:
            pass
        time.sleep(0.3)
        return not bool(_find_picker(fl_pid))

    def _cleanup_new_editors() -> int:
        closed = 0
        for h in _enum_top_of_pid(fl_pid, ("TPluginForm",), True):
            if h not in before_plugin_hwnds:
                user32.PostMessageW(h, WM_CLOSE, 0, 0)
                closed += 1
        if closed:
            time.sleep(0.2)
        return closed

    try:
        # Pre-snapshots & mixer track selection
        if as_generator:
            before_channels = _all_channels(bridge)
            before_ch_indices = {int(c["i"]) for c in before_channels}
        else:
            if track is None:
                st = bridge.call("ui_picker", {"op": "selected_track"}, timeout=8)
                sel = st.get("selected") or []
                tn = st.get("track_number")
                tr = int(sel[-1]) if sel else int(tn if tn is not None else 1)
            else:
                tr = int(track)
            before_fx = _fx_slots(bridge, tr)
            if len(before_fx) >= 10:
                return {"ok": False, "loaded": False, "track": tr,
                        "error": f"Mixer track {tr} already has 10 FX slots filled"}

        # Open picker via main-thread controller (0 = Plugin Picker)
        open_params: dict = {"op": "open", "kind": 0}
        if tr is not None:
            open_params["track"] = tr
        res = bridge.call("ui_picker", open_params, timeout=10)
        if not res.get("ok"):
            return {"ok": False, "loaded": False, "error": f"Could not open Plugin Picker: {res}"}
        if tr is not None:
            tn_after = res.get("track_number_after")
            sel_after = res.get("selected_after")
            ok_track = (tn_after == tr) if tn_after is not None else (sel_after is not None and list(sel_after) == [tr])
            if not ok_track:
                return {"ok": False, "loaded": False, "track": tr,
                        "error": (f"Active mixer track mismatch: wanted {tr}, "
                                  f"FL trackNumber={tn_after}, selected={sel_after}")}

        # Wait for TPlugListForm visible
        t0 = time.time()
        ph = 0
        while time.time() - t0 < 4.0:
            ph = _find_picker(fl_pid)
            if ph:
                break
            time.sleep(0.06)
        if not ph:
            return {"ok": False, "loaded": False, "error": "Plugin Picker window (TPlugListForm) did not appear"}
        time.sleep(0.25)

        # Generator picker opens directly on the Generators tab with an empty
        # search box (typing immediately filters). Effects picker needs the
        # "效果" tab click. Never send backspaces on an empty field -- it steals
        # focus away from the search box in FL's picker.
        if not as_generator:
            _click_tab(ph, _TAB_RATIO["effect"])
            time.sleep(0.35)
        for ch in name:
            if ord(ch) > 0xFFFF:
                return {"ok": False, "loaded": False, "error": f"Unsupported non-BMP char in plugin name: {ch!r}"}
            _post_char(ph, ch)
            time.sleep(0.035)
        time.sleep(0.4)
        if user32.IsWindow(ph):
            _post_key(ph, VK_RETURN)

        # Poll bridge readback verification
        deadline = time.time() + timeout
        last_seen = None
        while time.time() < deadline:
            time.sleep(0.4)
            try:
                if as_generator:
                    after_ch = _all_channels(bridge)
                    new_ones = [c for c in after_ch if int(c["i"]) not in before_ch_indices]
                    if new_ones:
                        for cand in new_ones:
                            ci = int(cand["i"])
                            info = bridge.call("ui_picker", {"op": "channel_plugin", "channel": ci}, timeout=6)
                            pname = info.get("plugin_name") or cand.get("name")
                            last_seen = {"channel_index": ci, "channel_name": cand.get("name"), "plugin_name": pname}
                            if _names_match(name, pname) or _names_match(name, cand.get("name")):
                                picker_closed = _cleanup_picker()
                                closed_editors = _cleanup_new_editors()
                                return {
                                    "ok": True, "loaded": True, "supported": True,
                                    "requested": name, "as_generator": True,
                                    "channel_index": ci, "channel_name": cand.get("name"),
                                    "plugin_name": pname, "picker_closed": picker_closed,
                                    "closed_new_editor_windows": closed_editors,
                                    "verified_by": "bridge_plugin_name",
                                }
                else:
                    after_fx = _fx_slots(bridge, tr)
                    before_slot_ids = {s["slot"] for s in before_fx}
                    new_slots = [s for s in after_fx if s["slot"] not in before_slot_ids]
                    if new_slots:
                        for s in new_slots:
                            last_seen = {"track": tr, "slot": s["slot"], "plugin_name": s["name"]}
                            if _names_match(name, s["name"]):
                                picker_closed = _cleanup_picker()
                                closed_editors = _cleanup_new_editors()
                                return {
                                    "ok": True, "loaded": True, "supported": True,
                                    "requested": name, "as_generator": False, "track": tr,
                                    "slot": s["slot"], "plugin_name": s["name"],
                                    "picker_closed": picker_closed,
                                    "closed_new_editor_windows": closed_editors,
                                    "verified_by": "bridge_fx_slot",
                                }
            except Exception as poll_err:
                last_seen = {"poll_exception": str(poll_err)[:200]}

        picker_closed = _cleanup_picker()
        _cleanup_new_editors()
        return {
            "ok": False, "loaded": False, "as_generator": as_generator, "track": tr,
            "requested": name, "last_observed": last_seen, "picker_closed": picker_closed,
            "main_window_enabled": bool(user32.IsWindowEnabled(main_hwnd)),
            "error": (f"Plugin Picker did not confirm loading {name!r} within {timeout:.0f}s "
                      "(search text or category tab may not match this FL language/build). Picker closed cleanly."),
        }
    except Exception as e:
        picker_closed = _cleanup_picker()
        _cleanup_new_editors()
        return {"ok": False, "loaded": False, "error": f"{type(e).__name__}: {e}", "picker_closed": picker_closed}
