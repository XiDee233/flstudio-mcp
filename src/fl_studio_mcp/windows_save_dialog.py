"""Small Win32 reader for visible dialogs belonging to the single FL64 main window."""

from __future__ import annotations

import ctypes
import struct
import time
import zlib
from contextlib import closing
from ctypes import wintypes as wt
from pathlib import PureWindowsPath

import win32api
import win32con
import win32gui as gui
import win32process

_user = ctypes.WinDLL("user32", use_last_error=True)
_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_image = _kernel.QueryFullProcessImageNameW
_image.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
_image.restype = wt.BOOL
_active = _user.GetLastActivePopup
_active.argtypes = [wt.HWND]
_active.restype = wt.HWND
_send = _user.SendMessageTimeoutW
_send.argtypes = [
    wt.HWND,
    wt.UINT,
    wt.WPARAM,
    wt.LPARAM,
    wt.UINT,
    wt.UINT,
    ctypes.POINTER(ctypes.c_size_t),
]
_send.restype = ctypes.c_ssize_t


def _pid(hwnd):
    return win32process.GetWindowThreadProcessId(hwnd)[1]


def _identity(main):
    pid = _pid(main)
    with closing(win32api.OpenProcess(0x1000, False, pid)) as handle:
        name = ctypes.create_unicode_buffer(32768)
        length = wt.DWORD(len(name))
        if not _image(int(handle), 0, name, ctypes.byref(length)):
            raise ctypes.WinError(ctypes.get_last_error())
        if PureWindowsPath(name.value).name.casefold() != "fl64.exe":
            raise RuntimeError("Main window does not belong to FL64.exe")
        created = win32process.GetProcessTimes(handle)["CreationTime"].isoformat()
    return {"pid": pid, "executable": name.value, "created": created}


def _caption(hwnd, pid):
    if _pid(hwnd) != pid:
        raise RuntimeError("Window ownership changed")
    buf = ctypes.create_unicode_buffer(4096)
    n = ctypes.c_size_t()
    if (
        not _send(
            hwnd,
            win32con.WM_GETTEXT,
            len(buf),
            ctypes.addressof(buf),
            0x2 | 0x20,
            65,
            ctypes.byref(n),
        )
        or n.value >= len(buf) - 1
    ):
        return None
    return buf.value


def _msaa_labels(child, client=True):
    """MSAA only on the named control. Never enumerate an accessibility tree."""
    import uuid

    import pythoncom

    acc = ctypes.WinDLL("oleacc").AccessibleObjectFromWindow
    acc.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    acc.restype = ctypes.c_long
    iid = uuid.UUID("618736e0-3c3d-11cf-810c-00aa00389b71").bytes_le
    ptr = ctypes.c_void_p()
    if acc(child, 0xFFFFFFFC if client else 0, iid, ctypes.byref(ptr)) != 0 or not ptr:
        return {"msaa_status": "no_client"}
    # IAccessible derives from IDispatch. Pywin32 takes an additional reference.
    try:
        obj = pythoncom.ObjectFromAddress(ptr.value, pythoncom.IID_IDispatch)
    finally:
        table = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        ctypes.WINFUNCTYPE(wt.ULONG, ctypes.c_void_p)(table[2])(ptr)
    fields = {}
    for dispatch_id, name in (
        (-5003, "msaa_name"),
        (-5004, "msaa_value"),
        (-5005, "msaa_description"),
        (-5001, "msaa_child_count"),
    ):
        args = () if dispatch_id == -5001 else (0,)
        try:
            value = obj.Invoke(dispatch_id, 0, pythoncom.DISPATCH_PROPERTYGET, True, *args)
        except pythoncom.com_error as exc:
            fields[name + "_error"] = exc.hresult
            continue
        if (
            isinstance(value, str)
            and 0 < len(value) < 4096
            or name == "msaa_child_count"
            and isinstance(value, int)
        ):
            fields[name] = value
    return fields


def _fl_message_text(dialog, child, pid):
    """Read only Name/Value and accessible descriptions of FL's own message controls."""
    if (
        gui.GetClassName(dialog) != "TMsgForm"
        or _pid(dialog) != pid
        or _pid(child) != pid
        or not gui.IsChild(dialog, child)
        or gui.GetClassName(child) not in ("TQuickFocusBtn", "TQuickMemo")
        or not gui.IsWindowVisible(child)
    ):
        return {}
    import pythoncom

    # VARIANT has an 8-byte tag and room for two pointers (VT_RECORD).
    class Variant(ctypes.Structure):
        _fields_ = [
            ("tag", ctypes.c_uint64),
            ("value", ctypes.c_void_p),
            ("extra", ctypes.c_void_p),
        ]

    uia = ctypes.WinDLL("UIAutomationCore")
    clear = ctypes.OleDLL("oleaut32").VariantClear
    clear.argtypes = [ctypes.POINTER(Variant)]
    uia.UiaNodeFromHandle.argtypes = [wt.HWND, ctypes.POINTER(ctypes.c_void_p)]
    uia.UiaGetPropertyValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(Variant)]
    uia.UiaNodeRelease.argtypes = [ctypes.c_void_p]
    node = ctypes.c_void_p()
    fields = {}
    initialized = False
    try:
        pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
        initialized = True
    except pythoncom.com_error as exc:
        if exc.hresult != -2147417850:
            raise
    try:
        fields.update(_msaa_labels(child))
        fields.update({"window_" + k: v for k, v in _msaa_labels(child, False).items()})
        if uia.UiaNodeFromHandle(child, ctypes.byref(node)) != 0 or not node:
            return dict(fields, uia_status="no_node")
        for prop, label in (
            (30002, "pid"),
            (30005, "name"),
            (30045, "value"),
            (30013, "help"),
            (30092, "legacy_name"),
            (30093, "legacy_value"),
            (30094, "description"),
        ):
            result = Variant()
            try:
                code = uia.UiaGetPropertyValue(node, prop, ctypes.byref(result))
                vt = result.tag & 65535
                if prop == 30002 and (code or vt != 3 or result.value != pid):
                    return dict(fields, uia_status="pid_unverified")
                if code == 0 and vt == 8 and result.value:
                    length = ctypes.c_uint32.from_address(result.value - 4).value // 2
                    if 0 < length < 4096:
                        fields[label] = ctypes.wstring_at(result.value, length)
            finally:
                clear(ctypes.byref(result))
        return dict(fields, uia_status="read")
    finally:
        if node:
            uia.UiaNodeRelease(node)
        if initialized:
            pythoncom.CoUninitialize()


def _controls(dialog, pid):
    fl_message = gui.GetClassName(dialog) == "TMsgForm"
    children = []
    gui.EnumChildWindows(dialog, lambda h, _: children.append(h), None)
    deadline = time.monotonic() + 0.5
    rows = []
    complete = True
    for child in children:
        if not gui.IsWindowVisible(child):
            continue
        if len(rows) >= 100 or time.monotonic() > deadline:
            complete = False
            break
        if _pid(child) != pid or not gui.IsChild(dialog, child):
            complete = False
            continue
        cls = gui.GetClassName(child)
        label = cls.casefold()
        # Never read edit fields, file pickers, passwords, or arbitrary plugin controls.
        if fl_message and cls == "TQuickFocusBtn":
            role = "button"
        elif fl_message and cls == "TQuickMemo":
            role = "message"
        elif fl_message and cls in {"TNewCaption", "TVectorPanel"}:
            role = "container"
        elif label in {"button", "tbutton", "tbitbtn", "tflbutton", "tnewbutton"}:
            role = "button"
        elif label in {"static", "tstatictext", "tlabel", "tfllabel"}:
            role = "text"
        else:
            role = "unknown"
        style = gui.GetWindowLong(child, win32con.GWL_STYLE)
        # Some Static controls return an icon handle instead of text.
        if label == "static" and style & 31 not in (0, 1, 2, 11, 12):
            role = "unknown"
        text = _caption(child, pid) if role != "unknown" else None
        accessible = {}
        if not text and fl_message and role in ("message", "button"):
            try:
                accessible = _fl_message_text(dialog, child, pid)
                labels = {
                    s
                    for k, s in accessible.items()
                    if k
                    in (
                        "name",
                        "value",
                        "legacy_name",
                        "legacy_value",
                        "msaa_name",
                        "msaa_value",
                        "window_msaa_name",
                        "window_msaa_value",
                    )
                }
                if len(labels) == 1:
                    text = labels.pop()
            except Exception as exc:
                accessible = {"unavailable": str(exc)}
        if text is None or (not text and role in {"button", "message"}):
            complete = False
        rows.append(
            {
                "hwnd": child,
                "class": cls,
                "role": role,
                "text": text,
                "id": gui.GetDlgCtrlID(child),
                "enabled": bool(gui.IsWindowEnabled(child)),
                "style": style,
                "parent": gui.GetParent(child),
                "direct": gui.GetParent(child) == dialog,
                "accessibility": accessible,
            }
        )
    return rows, complete


def scan():
    visible = []
    gui.EnumWindows(lambda h, _: visible.append(h) if gui.IsWindowVisible(h) else None, None)
    mains = [h for h in visible if gui.GetClassName(h) == "TFruityLoopsMainForm"]
    if len(mains) != 1:
        raise RuntimeError("Expected one visible FL Studio main window")
    main = mains[0]
    identity = _identity(main)
    pid = identity["pid"]
    enabled = bool(gui.IsWindowEnabled(main))
    popup = _active(main)
    dialogs = []
    for hwnd in visible:
        if hwnd == main or _pid(hwnd) != pid:
            continue
        cls = gui.GetClassName(hwnd)
        owner = gui.GetWindow(hwnd, win32con.GW_OWNER)
        if (
            cls != "#32770"
            and not any(
                k in cls.casefold() for k in ("dialog", "msg", "message", "confirm", "prompt")
            )
            and not (hwnd == popup and not enabled)
        ):
            continue
        if len(dialogs) >= 8:
            raise RuntimeError("Too many FL dialog candidates")
        rows, complete = _controls(hwnd, pid)
        title = _caption(hwnd, pid)
        dialogs.append(
            {
                "hwnd": hwnd,
                "owner": owner,
                "title": title,
                "class": cls,
                "visible": bool(gui.IsWindowVisible(hwnd)),
                "pid": _pid(hwnd),
                "active_popup": hwnd == popup,
                "enabled": bool(gui.IsWindowEnabled(hwnd)),
                "complete": complete and title is not None,
                "controls": rows,
                "text": [c["text"] for c in rows if c["role"] in {"text", "message"} and c["text"]],
                "buttons": [c for c in rows if c["role"] == "button"],
            }
        )
    if _identity(main) != identity:
        raise RuntimeError("FL process changed during inspection")
    return {
        **identity,
        "main_hwnd": main,
        "main_title": gui.GetWindowText(main),
        "main_enabled": enabled,
        "dialogs": dialogs,
    }


def _still_modal(state, dialog):
    main, hwnd = state["main_hwnd"], dialog["hwnd"]
    identity = _identity(main)
    children = []
    gui.EnumChildWindows(hwnd, lambda h, _: children.append(h), None)
    if {h for h in children if gui.IsWindowVisible(h)} != {c["hwnd"] for c in dialog["controls"]}:
        raise RuntimeError("Visible dialog controls changed")
    if any(_pid(h) != state["pid"] for h in children):
        raise RuntimeError("Unexpected child process")
    if (
        any(state[k] != v for k, v in identity.items())
        or gui.GetClassName(main) != "TFruityLoopsMainForm"
        or not gui.IsWindowVisible(main)
        or gui.IsWindowEnabled(main)
        or gui.GetWindowText(main) != state["main_title"]
        or _pid(hwnd) != state["pid"]
        or gui.GetWindow(hwnd, win32con.GW_OWNER) != main
        or _active(main) != hwnd
        or not gui.IsWindowVisible(hwnd)
        or gui.GetClassName(hwnd) != dialog["class"]
        or not gui.IsWindowEnabled(hwnd)
        or _caption(hwnd, state["pid"]) != dialog["title"]
    ):
        raise RuntimeError("FL modal identity changed")


def _png(width, height, bgra):
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    rgb = bytearray(width * height * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = bgra[2::4], bgra[1::4], bgra[0::4]
    if rgb.count(rgb[:3]) == width * height:
        raise RuntimeError("No visible content returned")
    stride = width * 3
    rows = b"".join(b"\0" + rgb[i : i + stride] for i in range(0, len(rgb), stride))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def preview_message(state):
    """Request a paint from one FL TMsgForm into a private memory DIB only."""
    from .tools.dialog import preview_target

    dialog = preview_target(state)
    if not dialog:
        raise RuntimeError("No unique active FL message box")
    _still_modal(state, dialog)
    hwnd = dialog["hwnd"]
    left, top, right, bottom = gui.GetWindowRect(hwnd)
    width, height = right - left, bottom - top
    if not (0 < width <= 2048 and 0 < height <= 1536 and width * height <= 1500000):
        raise RuntimeError("Unexpected message box dimensions")
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    ptr = ctypes.c_void_p
    gdi.CreateCompatibleDC.argtypes = [ptr]
    gdi.CreateCompatibleDC.restype = ptr
    gdi.CreateDIBSection.argtypes = [ptr, ptr, wt.UINT, ctypes.POINTER(ptr), ptr, wt.DWORD]
    gdi.CreateDIBSection.restype = ptr
    gdi.SelectObject.argtypes = [ptr, ptr]
    gdi.SelectObject.restype = ptr
    gdi.DeleteDC.argtypes = [ptr]
    gdi.DeleteObject.argtypes = [ptr]
    _user.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
    _user.PrintWindow.restype = wt.BOOL
    info = struct.pack("<IiiHH6I", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
    pixels = ptr()
    dc = gdi.CreateCompatibleDC(None)
    if not dc:
        raise RuntimeError("Memory DC unavailable")
    bitmap = original = None
    try:
        bitmap = gdi.CreateDIBSection(dc, info, 0, ctypes.byref(pixels), None, 0)
        if not bitmap or not pixels:
            raise RuntimeError("Unable to allocate dialog bitmap")
        original = gdi.SelectObject(dc, bitmap)
        if not original:
            raise RuntimeError("Unable to select dialog bitmap")
        ctypes.memset(pixels, 0, width * height * 4)
        _still_modal(state, dialog)
        if not _user.PrintWindow(hwnd, dc, 2):
            raise RuntimeError("FL declined PrintWindow")
        gdi.GdiFlush()
        _still_modal(state, dialog)
        return _png(width, height, ctypes.string_at(pixels, width * height * 4))
    finally:
        if original:
            gdi.SelectObject(dc, original)
        if bitmap:
            gdi.DeleteObject(bitmap)
        gdi.DeleteDC(dc)


def invoke_save_button(state, button):
    """One synchronous standard button message to the re-identified FL child only."""
    dialog = state["dialogs"][0]
    target = button["hwnd"]
    if (
        dialog["class"] != "#32770"
        or button["class"] != "Button"
        or button["id"] not in (6, 2)
        or button not in dialog["buttons"]
        or button["text"]
        not in ("是(Y)", "是(&Y)", "是", "保存", "Yes", "&Yes", "Save", "取消(C)", "取消", "Cancel")
        or scan() != state
    ):
        raise RuntimeError("Save confirmation changed")
    _still_modal(state, dialog)
    if (
        not gui.IsChild(dialog["hwnd"], target)
        or _pid(target) != state["pid"]
        or not gui.IsWindowEnabled(target)
        or not gui.IsWindowVisible(target)
        or gui.GetParent(target) != button["parent"]
        or gui.GetClassName(target) != button["class"]
        or gui.GetDlgCtrlID(target) != button["id"]
        or _caption(target, state["pid"]) != button["text"]
    ):
        raise RuntimeError("Button identity changed")
    result = ctypes.c_size_t()
    if not _send(target, 0x00F5, 0, 0, 0x2 | 0x20, 500, ctypes.byref(result)):  # BM_CLICK
        raise RuntimeError("Button delivery uncertain. Do not retry automatically.")
