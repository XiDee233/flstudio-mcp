"""Invoke MCP Apply through the FL Studio 2026 piano-roll Tools menu.

Only post messages to FL controls. The shortcut for the last script can point
at a different script, even after it worked earlier in the same session.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
import time

import win32api
import win32con as key
import win32event
import win32gui as gui
import win32process

from . import paths, pyscript_gen


_write_lock = Lock()
_EDITOR_MUTEX = r"Local\FLStudioMCP.PianoRoll"


@contextmanager
def piano_edit_slot():
    """Guard selection through receipt across clients, even with a shared MIDI owner.

    A Windows mutex permits nested selection by the requesting thread. Never
    replay a queued edit after the first client changes the current target.
    """
    with closing(win32event.CreateMutex(None, False, _EDITOR_MUTEX)) as handle:
        state = win32event.WaitForSingleObject(handle, 0)
        if state == win32event.WAIT_TIMEOUT:
            yield False
            return
        if state not in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED):
            raise RuntimeError("Cannot verify exclusive piano roll access")
        try:
            # Ownership is granted even on abandonment. Release it, but refuse
            # this request since the previous edit may have been interrupted.
            yield state == win32event.WAIT_OBJECT_0
        finally:
            win32event.ReleaseMutex(handle)

# A request has its own receipt. Only run a staged edit once, even if the
# menu is invoked again later, after the client has already returned.
_ENTRY_POINT = """
def _apply_once():
    try:
        receipt = open({path!a}, "r+")
    except OSError:
        return
    with receipt:
        if receipt.read() != "pending":
            return
        receipt.write(":started:")
        receipt.flush()
        before = flp.score.noteCount
        _go()
        receipt.write(str(before) + ":" + str(flp.score.noteCount) + ":done")

_apply_once()
"""


def _windows(parent=None):
    handles = []
    if parent is None:
        gui.EnumWindows(lambda hwnd, _: handles.append(hwnd), None)
    else:
        gui.EnumChildWindows(parent, lambda hwnd, _: handles.append(hwnd), None)
    return [hwnd for hwnd in handles if gui.IsWindowVisible(hwnd)]


def _pid(hwnd):
    return win32process.GetWindowThreadProcessId(hwnd)[1]


def _check_crash_logs(folder: Path, started: float):
    # Closing FL's error dialog can re-enable the editor and leave the
    # heartbeat alive. A new process must not inherit the previous crash.
    for report in folder.glob("Crash *.log"):
        try:
            info = report.stat()
        except FileNotFoundError:
            continue
        if info.st_mtime >= started and getattr(info, "st_birthtime", info.st_ctime) >= started:
            raise RuntimeError(
                f"FL reported a crash since launch ({report.name}). No piano roll script "
                "dispatched. Save recovery work separately and restart FL Studio."
            )


def check_editor():
    """Check before a MIDI command can change the channel or open the roll."""
    mains = [hwnd for hwnd in _windows()
             if gui.GetClassName(hwnd) == "TFruityLoopsMainForm"]
    if len(mains) != 1 or not gui.IsWindowEnabled(mains[0]):
        raise RuntimeError("Expected one enabled FL Studio window")
    main = mains[0]
    pid = _pid(main)
    with closing(win32api.OpenProcess(
            key.PROCESS_QUERY_INFORMATION | key.PROCESS_VM_READ, False, pid)) as handle:
        install = Path(win32process.GetModuleFileNameEx(handle, 0)).parent
        started = win32process.GetProcessTimes(handle)["CreationTime"].timestamp()
    _check_crash_logs(paths.fl_settings_dir().parent / "Support" / "Logs" / "Crash", started)
    return main, pid, install


def _target():
    main, pid, install = check_editor()
    captions = []
    for hwnd in _windows(main) + _windows():
        if gui.GetClassName(hwnd) != "TEventEditForm" or _pid(hwnd) != pid:
            continue
        if not gui.GetWindowText(hwnd).casefold().startswith(("piano roll", "钢琴卷帘")):
            continue
        captions.extend(child for child in _windows(hwnd)
                        if gui.GetClassName(child) == "TNewCaption" and gui.GetParent(child) == hwnd)
    if len(captions) != 1:
        raise RuntimeError("Could not identify a unique Piano roll toolbar")
    return pid, install, captions[0]


def _popups(pid):
    return [hwnd for hwnd in _windows()
            if gui.GetClassName(hwnd) == "TQuickPopupMenuWindow" and _pid(hwnd) == pid]


def _menu_key(menu, vk):
    scan = win32api.MapVirtualKey(vk, 0) << 16
    gui.PostMessage(menu, key.WM_KEYDOWN, vk, scan | 1)
    time.sleep(0.035)
    gui.PostMessage(menu, key.WM_KEYUP, vk, scan | 0xC0000001)
    time.sleep(0.05)


def run_apply(script: Path):
    """Open the Piano roll Tools menu and run MCP_Apply via its M mnemonic key.

    Keyboard-only menu selection: popup menus resolve PostMessage mouse clicks
    against the physical cursor position, which misfires whenever the user's real
    cursor sits outside or elsewhere on the menu. 'M' uniquely matches MCP_Apply
    in this menu; apply_and_verify's receipt file then proves it was our script
    that executed. Works regardless of window size or screen position.
    """
    pid, _install, caption = _target()
    deadline = time.monotonic() + 1.5
    while _popups(pid):
        if time.monotonic() >= deadline:
            raise RuntimeError("A menu is already open in FL Studio")
        time.sleep(0.04)
    # The wrench is the second button. Use FL's toolbar scale, not desktop DPI.
    height = gui.GetClientRect(caption)[3]
    point = win32api.MAKELONG(round(33 * height / 23), height // 2)
    gui.PostMessage(caption, key.WM_MOUSEMOVE, 0, point)
    gui.PostMessage(caption, key.WM_LBUTTONDOWN, key.MK_LBUTTON, point)
    gui.PostMessage(caption, key.WM_LBUTTONUP, 0, point)
    menus = []
    deadline = time.monotonic() + 1.2
    while time.monotonic() < deadline:
        time.sleep(0.03)
        menus = _popups(pid)
        if menus:
            break
    if len(menus) != 1:
        raise RuntimeError("The Piano roll Tools menu did not open unambiguously")
    menu = menus[0]
    try:
        _menu_key(menu, ord("M"))
        if gui.IsWindow(menu):
            _menu_key(menu, key.VK_RETURN)
        time.sleep(0.1)
        for leftover in _popups(pid):
            _menu_key(leftover, key.VK_ESCAPE)
    except Exception:
        for popup in _popups(pid):
            _menu_key(popup, key.VK_ESCAPE)
        raise
    return {"triggered": True, "method": "tools_menu_mnemonic"}


def _wait_for_receipt(receipt: Path):
    deadline = time.monotonic() + 7
    while time.monotonic() < deadline:
        time.sleep(0.05)
        try:
            fields = receipt.read_text(encoding="ascii").split(":")
        except PermissionError:
            continue
        if len(fields) == 5 and fields[-1] == "done":
            return int(fields[2]), int(fields[3])
    raise RuntimeError("MCP Apply did not confirm the edit. Check the Piano roll before retrying.")


def apply_and_verify(notes, mode, quantize, snap_ends):
    """Serialize the script shared by direct MCP calls and the bridge daemon."""
    folder = Path(pyscript_gen.PIANO_ROLL_SCRIPTS_DIR)
    script = folder / pyscript_gen.APPLY_SCRIPT_NAME
    with _write_lock:
        with NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False) as pending:
            receipt = Path(pending.name)
            pending.write(b"pending")
        try:
            entry = _ENTRY_POINT.format(path=str(receipt))
            if quantize is None:
                source = pyscript_gen.render_apply_script(notes, mode, entry_point=entry)
                details = {"count": len(notes), "mode": mode}
            else:
                source = pyscript_gen.render_quantize_script(quantize, snap_ends, entry_point=entry)
                details = {"action": "quantize", "grid_bars": float(quantize),
                           "snap_ends": bool(snap_ends)}
            staged = receipt.with_suffix(".stage")
            try:
                staged.write_text(source, encoding="ascii")
                staged.replace(script)
            finally:
                staged.unlink(missing_ok=True)
            trigger = run_apply(script)
            before, after = _wait_for_receipt(receipt)
            expected = before if quantize is not None else len(notes)
            if quantize is None and mode == "append":
                expected += before
            matched = after == expected
            result = {"ok": matched, "script": str(script), "confirmed": matched,
                      "script_completed": True, "notes_expected": expected,
                      "verification": "note count only", "notes_before": before,
                      "notes_after": after, **details, **trigger}
            if not matched:
                result.update(code="NOTE_COUNT_MISMATCH",
                              error="Unexpected note count. Inspect the Piano roll before retrying.")
            return result
        finally:
            for attempt in range(20):
                try:
                    receipt.unlink(missing_ok=True)
                    break
                except PermissionError:
                    if attempt == 19:
                        raise
                    time.sleep(0.05)
