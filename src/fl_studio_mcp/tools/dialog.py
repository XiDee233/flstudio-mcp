"""FL dialog metadata and optional private rendering. No desktop or input control."""

from __future__ import annotations

import base64
import copy
import hashlib
import re
import secrets
import sys
import time
from pathlib import PureWindowsPath
from threading import Lock
from typing import Literal

from fastmcp import FastMCP

from .. import safety

_lock = Lock()
_snapshot = None
_TTL = 30.0


def _scan():
    if sys.platform != "win32":
        raise RuntimeError("Only Windows FL64.exe is supported")
    from ..windows_save_dialog import scan

    return scan()


def _modal(state):
    if (
        len(state["dialogs"]) != 1
        or state["main_enabled"]
        or PureWindowsPath(state["executable"]).name.casefold() != "fl64.exe"
    ):
        return None
    d = state["dialogs"][0]
    if (
        d["owner"] == state["main_hwnd"]
        and d["visible"]
        and d["active_popup"]
        and d["enabled"]
        and d["pid"] == state["pid"]
    ):
        return d
    return None


def preview_target(state):
    d = _modal(state)
    return d if d and d["class"] == "TMsgForm" else None


def _preview(state):
    from ..windows_save_dialog import preview_message

    image = preview_message(state)
    if len(image) > 1500000 or _scan() != state:
        raise RuntimeError("Dialog changed or preview too large")
    return image, hashlib.sha256(image).hexdigest()


def _recognize(state):
    d = _modal(state)
    if (
        not d
        or d["class"] != "#32770"
        or not d["complete"]
        or d["title"] not in ("确认", "Confirm", "FL Studio")
    ):
        return None
    title = re.fullmatch(
        r'([^\\/:*?"<>|\r\n]{1,160}) - FL Studio(?: [0-9.]+)?', state["main_title"]
    )
    if not title:
        return None
    project = title[1].removesuffix(".flp") + ".flp"
    if project.casefold() in ("untitled.flp", "未命名.flp", ".flp"):
        return None
    prompts = (
        f"是否保存对 {project} 的更改?",
        f"是否保存对 {project} 的更改？",
        f"Save changes to {project}?",
        f"Do you want to save changes to {project}?",
    )
    if len(d["text"]) != 1 or d["text"][0] not in prompts:
        return None
    buttons = d["buttons"]
    if len(buttons) != 3 or not all(b["enabled"] for b in buttons):
        return None
    labels = {b["text"]: b for b in buttons}
    layouts = (
        ("是(Y)", "否(N)", "取消(C)"),
        ("是(&Y)", "否(&N)", "取消"),
        ("是", "否", "取消"),
        ("保存", "不保存", "取消"),
        ("Yes", "No", "Cancel"),
        ("&Yes", "&No", "Cancel"),
        ("Save", "Don't Save", "Cancel"),
    )
    choices = next((layout for layout in layouts if set(layout) == set(labels)), None)
    if not choices:
        return None
    yes, no, cancel = [labels[x] for x in choices]
    if (
        len(d["controls"]) != 4
        or not all(c["direct"] for c in d["controls"])
        or not all(b["class"] == "Button" and b["style"] & 15 in (0, 1) for b in buttons)
        or (yes["id"], no["id"], cancel["id"]) != (6, 7, 2)
        or not any(c["class"] == "Static" and c["text"] == d["text"][0] for c in d["controls"])
    ):
        return None
    return project, {"save": yes, "cancel": cancel}


def fl_get_dialog_state(include_preview: bool = False) -> dict:
    """Read visible FL64 dialog titles, readable static text and buttons. Opaque or
    custom dialogs are unverified. Optional preview returns a base64 PNG of the
    sole active owned TMsgForm via PrintWindow. No desktop capture or disk files.
    A snapshot is valid only in this server process for 30 seconds."""
    global _snapshot
    with _lock:
        _snapshot = None
        try:
            state = _scan()
        except Exception as exc:
            return {"ok": False, "status": "unavailable", "error": str(exc), "allowed_actions": []}
        extra = {}
        if include_preview:
            if not preview_target(state):
                extra["preview_error"] = "Requires one active, visible, owned FL TMsgForm"
            else:
                try:
                    image, digest = _preview(state)
                    extra["preview"] = {
                        "mime_type": "image/png",
                        "sha256": digest,
                        "base64": base64.b64encode(image).decode("ascii"),
                    }
                except Exception as exc:
                    return {
                        "ok": False,
                        "status": "preview_unavailable",
                        "error": str(exc),
                        **state,
                        "allowed_actions": [],
                    }
        token = secrets.token_urlsafe(32)
        _snapshot = (token, time.monotonic(), copy.deepcopy(state))
        status = "none" if state["main_enabled"] and not state["dialogs"] else "unrecognized"
        match = _recognize(state)
        if any(d["class"] == "TMsgForm" for d in state["dialogs"]):
            extra["read_only_reason"] = "FL TMsgForm is preview-only. No responses permitted."
        if match:
            status = "save_confirmation"
            extra["project_name"] = match[0]
        return {
            "ok": True,
            "status": status,
            **state,
            "snapshot_id": token,
            "expires_in_seconds": _TTL,
            "allowed_actions": list(match[1]) if match else [],
            **extra,
        }


def _invoke(state, button):
    from ..windows_save_dialog import invoke_save_button

    invoke_save_button(state, button)


def fl_respond_to_save_dialog(
    snapshot_id: str,
    expected_pid: int,
    expected_project_name: str,
    action: Literal["save", "cancel"],
) -> dict:
    """Only respond to a verified FL save prompt with explicit user authorization.
    Requires the latest single-use snapshot, exact .flp name and PID. Only standard
    Win32 #32770 prompts can receive a response. TMsgForm is always read-only.
    Never discard or handle Save As or overwrite dialogs. No automatic retries."""
    global _snapshot

    def refused(reason):
        return {"ok": False, "dispatched": False, "error": reason}

    with _lock:
        snap = _snapshot
        if (
            not snap
            or not snapshot_id.isascii()
            or not secrets.compare_digest(snapshot_id, snap[0])
        ):
            return refused("Unknown or consumed snapshot")
        _snapshot = None
        _, when, state = snap
        if action not in ("save", "cancel") or expected_pid != state["pid"]:
            return refused("Action or PID mismatch")
        match = _recognize(state)
        if not match or expected_project_name != match[0]:
            return refused("Unverified prompt or project name")
        if time.monotonic() - when > _TTL:
            return refused("Snapshot expired")
        try:
            fresh = _scan()
            if fresh != state or _recognize(fresh) != match:
                return refused("Dialog changed")
            if time.monotonic() - when > _TTL:
                return refused("Snapshot expired")
        except Exception as exc:
            return refused(str(exc))
        if safety.is_dry_run():
            return {"ok": True, "dry_run": True, "dispatched": False, "planned": {"action": action}}
        try:
            _invoke(fresh, match[1][action])
        except Exception as exc:
            return {
                "ok": False,
                "dispatched": None,
                "verified": False,
                "error": str(exc),
                "next": "Recheck dialog state before any further action.",
            }
        return {
            "ok": True,
            "dispatched": True,
            "action": action,
            "verified": False,
            "note": "Message delivered once. No assertion that saving completed.",
        }


def register(mcp: FastMCP) -> None:
    mcp.tool(
        annotations={
            "title": "Read FL Studio dialog state",
            "readOnlyHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        }
    )(fl_get_dialog_state)
    mcp.tool(
        annotations={
            "title": "Respond to verified FL save prompt",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        }
    )(fl_respond_to_save_dialog)
