"""Invoke MCP Apply through the FL Studio 2026 piano-roll Tools menu.

Only post messages to FL controls. The shortcut for the last script can point
at a different script, even after it worked earlier in the same session.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
import time

import win32api
import win32con as key
import win32gui as gui
import win32process

from . import pyscript_gen


_write_lock = Lock()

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


def _target():
    mains = [hwnd for hwnd in _windows()
             if gui.GetClassName(hwnd) == "TFruityLoopsMainForm"]
    if len(mains) != 1 or not gui.IsWindowEnabled(mains[0]):
        raise RuntimeError("Expected one enabled FL Studio window")
    main = mains[0]
    pid = _pid(main)
    with closing(win32api.OpenProcess(
            key.PROCESS_QUERY_INFORMATION | key.PROCESS_VM_READ, False, pid)) as handle:
        install = Path(win32process.GetModuleFileNameEx(handle, 0)).parent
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


def _menu_position(script: Path, install: Path) -> int:
    """FL lists loose scripts alphabetically after any category submenus."""
    factory = install / "System" / "Config" / "Piano roll scripts"
    if not factory.is_dir() or not script.is_file():
        raise RuntimeError("Cannot locate FL's piano-roll script folders")
    downloads = script.parent.parent.parent / "Downloads" / "Piano roll scripts"
    names = []
    for folder in (factory, script.parent, downloads):
        if not folder.exists():
            continue
        for item in folder.iterdir():
            if item.is_dir():
                # FL 26 promotes a folder's sole direct entry into the main list.
                children = list(item.rglob("*.pyscript"))
                if len(children) == 1 and children[0].parent == item:
                    names.append(children[0].stem.casefold())
            elif item.suffix.casefold() == ".pyscript":
                names.append(item.stem.casefold())
    target = script.stem.casefold()
    if len(set(names)) != len(names) or target not in names:
        raise RuntimeError("Ambiguous FL script list, check for duplicate script names")
    return 1 + sum(name > target for name in names)


def _popups(pid):
    return [hwnd for hwnd in _windows()
            if gui.GetClassName(hwnd) == "TQuickPopupMenuWindow" and _pid(hwnd) == pid]


def _menu_key(menu, vk):
    scan = win32api.MapVirtualKey(vk, 0) << 16
    gui.PostMessage(menu, key.WM_KEYDOWN, vk, scan | 1)
    gui.PostMessage(menu, key.WM_KEYUP, vk, scan | 0xC0000001)
    time.sleep(0.045)


def run_apply(script: Path):
    """Open the Tools menu and dispatch only to the newly opened FL popup."""
    pid, install, caption = _target()
    steps = _menu_position(script, install)
    # The previous script can finish before its popup is destroyed.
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
    for _ in range(steps):
        if _popups(pid) != [menu]:
            raise RuntimeError("FL Studio's menu changed during script selection")
        _menu_key(menu, key.VK_UP)
    if _popups(pid) != [menu]:
        raise RuntimeError("Could not confirm the original Tools menu")
    _menu_key(menu, key.VK_RETURN)
    return {"triggered": True, "method": "tools_menu", "menu_steps": steps}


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
            return {"ok": True, "script": str(script), "confirmed": True,
                    "notes_before": before, "notes_after": after, **details, **trigger}
        finally:
            for attempt in range(20):
                try:
                    receipt.unlink(missing_ok=True)
                    break
                except PermissionError:
                    if attempt == 19:
                        raise
                    time.sleep(0.05)
