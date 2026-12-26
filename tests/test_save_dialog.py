"""Only simulated dialogs. No live FL window or desktop access."""

import base64
import copy
import ctypes
import hashlib
import sys
from ctypes import wintypes as wt
from types import SimpleNamespace

import pytest

from fl_studio_mcp.tools import dialog


def example(custom=False):
    def row(i, cls, text, parent=2, id_=0):
        return dict(
            hwnd=i,
            parent=parent,
            direct=parent == 2,
            enabled=True,
            style=0,
            id=id_,
            text=text,
            **{"class": cls},
        )

    text = "是否保存对 Example.flp 的更改?"
    buttons = [
        row(i, "TQuickFocusBtn" if custom else "Button", label, 9 if custom else 2, bid)
        for i, label, bid in [(3, "是(Y)", 6), (4, "否(N)", 7), (5, "取消(C)", 2)]
    ]
    rows = (
        [
            row(6, "TNewCaption", "确认"),
            row(7, "TVectorPanel", ""),
            row(9, "TVectorPanel", ""),
            row(8, "TQuickMemo", text, 7),
        ]
        if custom
        else [row(8, "Static", text)]
    )
    modal = {
        "hwnd": 2,
        "title": "确认",
        "class": "TMsgForm" if custom else "#32770",
        "pid": 42,
        "visible": True,
        "active_popup": True,
        "owner": 1,
        "enabled": True,
        "complete": True,
        "buttons": buttons,
        "controls": rows + buttons,
        "text": [text],
    }
    return dict(
        main_enabled=False,
        main_hwnd=1,
        pid=42,
        main_title="Example - FL Studio 2026",
        executable=r"C:\FL\FL64.exe",
        created="time",
        dialogs=[modal],
    )


@pytest.fixture
def fake(monkeypatch):
    state = example()
    calls = []
    monkeypatch.setattr(dialog, "_scan", lambda: copy.deepcopy(state))
    monkeypatch.setattr(dialog, "_invoke", lambda state, button: calls.append(button["hwnd"]))
    monkeypatch.setattr(dialog, "_snapshot", None)
    monkeypatch.setattr(dialog.safety, "is_dry_run", lambda: False)
    return state, calls


def respond(result, action="save", pid=42, name="Example.flp"):
    return dialog.fl_respond_to_save_dialog(result["snapshot_id"], pid, name, action)


@pytest.mark.parametrize(("action", "expected"), [("save", 3), ("cancel", 5)])
def test_single_use(fake, action, expected):
    state, calls = fake
    old = dialog.fl_get_dialog_state()
    snap = dialog.fl_get_dialog_state()
    assert snap["allowed_actions"] == ["save", "cancel"]
    assert not respond(old)["dispatched"]
    snap["dialogs"][0]["buttons"][0]["hwnd"] = 4
    result = respond(snap, action)
    assert result["dispatched"] and not result["verified"]
    assert not respond(snap)["dispatched"]
    assert calls == [expected]


@pytest.mark.parametrize(
    "case",
    [
        "disabled",
        "owner",
        "pid",
        "exe",
        "inactive",
        "invisible",
        "duplicate",
        "overwrite",
        "save_as",
        "incomplete",
        "wrong_button",
        "extra",
        "enabled_main",
        "wrong_caption",
        "untitled",
        "no_dialog",
    ],
)
def test_reject_unknown(fake, case):
    s, calls = fake
    d = s["dialogs"][0]
    if case == "disabled":
        d["buttons"][1]["enabled"] = False
    if case == "owner":
        d["owner"] = 3
    if case == "pid":
        d["pid"] = 4
    if case == "exe":
        s["executable"] = "other.exe"
    if case == "inactive":
        d["active_popup"] = False
    if case == "invisible":
        d["visible"] = False
    if case == "duplicate":
        s["dialogs"].append(d)
    if case == "overwrite":
        d["text"] = ["是否覆盖 Example.flp?"]
    if case == "save_as":
        d["title"] = "另存为"
    if case == "incomplete":
        d["complete"] = False
    if case == "wrong_button":
        d["buttons"][0]["id"] = 7
    if case == "extra":
        d["controls"].append(d["controls"][0])
    if case == "enabled_main":
        s["main_enabled"] = True
    if case == "wrong_caption":
        s["main_title"] = "Other - FL Studio"
    if case == "untitled":
        s["main_title"] = "Untitled - FL Studio"
    if case == "no_dialog":
        s["dialogs"] = []
    snap = dialog.fl_get_dialog_state()
    assert not snap["allowed_actions"] and not respond(snap)["dispatched"]
    assert not calls


@pytest.mark.parametrize(
    "kwargs", [{"pid": 41}, {"name": "Other.flp"}, {"action": "discard"}, {"action": "overwrite"}]
)
def test_expected_target(fake, kwargs):
    assert not respond(dialog.fl_get_dialog_state(), **kwargs)["dispatched"]
    assert not fake[1]


def test_time_identity_and_preview_only(fake, monkeypatch):
    state, calls = fake
    r = dialog.fl_get_dialog_state()
    state["created"] = "reused pid"
    assert not respond(r)["dispatched"]
    r = dialog.fl_get_dialog_state()
    state["dialogs"][0]["buttons"][0]["hwnd"] = 101
    assert not respond(r)["dispatched"]
    monkeypatch.setattr(dialog, "_TTL", -1)
    assert not respond(dialog.fl_get_dialog_state())["dispatched"]
    monkeypatch.setattr(dialog, "_TTL", 30)
    monkeypatch.setattr(dialog.safety, "is_dry_run", lambda: True)
    assert respond(dialog.fl_get_dialog_state())["dry_run"]
    assert not calls


def test_preview_restricted(fake, monkeypatch):
    s, calls = fake
    s.update(example(True))
    paints = []

    def paint(state):
        paints.append(1)
        return b"private", "digest"

    monkeypatch.setattr(dialog, "_preview", paint)
    assert not dialog.fl_get_dialog_state()["allowed_actions"]
    for change in (
        {"visible": False},
        {"owner": 10},
        {"active_popup": False},
        {"pid": 3},
        {"enabled": False},
        {"class": "Other"},
    ):
        s.update(example(True))
        s["dialogs"][0].update(change)
        assert "preview" not in dialog.fl_get_dialog_state(True)
    s.update(example(True))
    s["main_enabled"] = True
    assert "preview" not in dialog.fl_get_dialog_state(True)
    s["main_enabled"] = False
    s["dialogs"].append(s["dialogs"][0])
    assert "preview" not in dialog.fl_get_dialog_state(True)
    assert not paints
    s.update(example(True))
    d = s["dialogs"][0]
    d.update(text=[], complete=False)
    for c in d["controls"]:
        c["text"] = ""
    snap = dialog.fl_get_dialog_state(True)
    assert snap["status"] == "unrecognized" and snap["allowed_actions"] == []
    assert base64.b64decode(snap["preview"]["base64"]) == b"private"
    assert not respond(snap)["dispatched"] and not calls
    assert paints == [1]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DIB")
def test_private_bitmap_and_revalidation(fake, monkeypatch):
    from fl_studio_mcp import windows_save_dialog as w

    s, calls = fake
    s.update(example(True))
    monkeypatch.setattr(w, "gui", SimpleNamespace(GetWindowRect=lambda h: (0, 0, 2, 2)))
    monkeypatch.setattr(w, "_still_modal", lambda state, d: None)
    pixel = ctypes.WinDLL("gdi32").SetPixel
    pixel.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]
    color = [0]

    def paint(hwnd, dc, flags):
        assert hwnd == 2 and flags == 2
        assert pixel(dc, 0, 0, color[0]) == color[0]
        return True

    monkeypatch.setattr(w, "_user", SimpleNamespace(PrintWindow=paint))
    assert dialog.fl_get_dialog_state(True)["status"] == "preview_unavailable"
    color[0] = 255
    snap = dialog.fl_get_dialog_state(True)
    data = base64.b64decode(snap["preview"]["base64"])
    assert data.startswith(b"\x89PNG")
    digest = hashlib.sha256(data).hexdigest()
    assert digest == snap["preview"]["sha256"]
    assert not snap["allowed_actions"] and not respond(snap)["dispatched"]
    color[0] = 1
    changed = dialog.fl_get_dialog_state(True)
    assert changed["preview"]["sha256"] != digest
    assert not respond(changed, action="cancel")["dispatched"]
    with pytest.raises(RuntimeError, match="Save confirmation changed"):
        w.invoke_save_button(s, s["dialogs"][0]["buttons"][0])
    assert not calls


@pytest.mark.asyncio
async def test_readable_custom_dialog_always_read_only_via_mcp(fake, monkeypatch):
    from fastmcp import Client, FastMCP

    state, calls = fake
    state.update(example(True))
    monkeypatch.setattr(dialog, "_preview", lambda _: (b"abc", "test"))
    mcp = FastMCP("mock-fl")
    dialog.register(mcp)
    async with Client(mcp) as client:
        default = (await client.call_tool("fl_get_dialog_state", {})).data
        assert "preview" not in default
        snap = (await client.call_tool("fl_get_dialog_state", {"include_preview": True})).data
        assert snap["preview"]["base64"] == "YWJj" and not snap["allowed_actions"]
        assert "TMsgForm" in snap["read_only_reason"]
        r = (
            await client.call_tool(
                "fl_respond_to_save_dialog",
                {
                    "expected_pid": 42,
                    "snapshot_id": snap["snapshot_id"],
                    "expected_project_name": "Example.flp",
                    "action": "save",
                },
            )
        ).data
        assert not r["dispatched"] and not calls
