"""Pattern tools (E-2): list / select / rename / get length.

FL patterns are 1-based indexes; select/rename go through safe_write with a
`pattern:N` snapshot so both are single rollback steps. FL's API cannot
DELETE a pattern, so a rename rollback restores the old name -- and a created
pattern has to be cleaned up by hand (rename it to a TMP_ marker).
"""
from __future__ import annotations

import json
from typing import Annotated

from fastmcp import FastMCP
from pydantic import Field

from .. import protocol, safety
from ..connection import FLCommandFailed, fetch_all_pages, get_bridge
from .project_file import fl_inspect_project_file


def check_length(reply, saved_project_path=None):
    """Keep the controller's legacy fields and compare units without calibrating globally."""
    if not reply.get("ok"):
        return reply
    raw = reply.get("length_beats")
    ppq = reply.get("ppq")
    meter = reply.get("beats_per_bar")
    check = {
        "raw_value": raw, "status": "unverified", "matched_unit": None,
        "warning": ("Legacy length_beats, length_ticks and length_bars assume the documented "
                    "quarter-note unit. Some hosts appear to return sixteenth steps. "
                    "A Playlist clip can be trimmed or looped and is not proof of pattern length."),
    }
    result = {**reply, "length_check": check}
    if not all(isinstance(n, (float, int)) and n > 0 for n in (raw, ppq, meter)):
        check["status"] = "insufficient_data"
        return result
    candidates = {}
    for unit, ticks in (("quarter_notes", raw * ppq), ("sixteenth_steps", raw * ppq / 4),
                        ("ticks", raw)):
        candidates[unit] = {"ticks": ticks, "bars": round(ticks / (ppq * meter), 6)}
    check["candidates"] = candidates
    if not saved_project_path:
        return result
    saved = fl_inspect_project_file(saved_project_path)
    if not saved["ok"]:
        check.update(status="reference_unavailable", detail=saved.get("error") or saved["issues"])
        return result
    check["source_sha256"] = saved["flp_sha256"]
    pattern = next((p for p in saved["patterns"] if p["id"] == reply.get("index")), None)
    if (saved["ppq"] != ppq or not pattern or not pattern["name"]
            or pattern["name"] != reply.get("name")):
        check["status"] = "reference_mismatch"
        return result
    playlist = saved["playlist"]
    if playlist["clips_truncated"]:
        check["status"] = "reference_truncated"
        return result
    lengths = {c["length_ticks"] for c in playlist["clips"]
               if c.get("pattern_id") == pattern["id"]}
    check["observed_clip_ticks"] = sorted(lengths)
    if not lengths:
        check["status"] = "no_placement"
    elif len(lengths) > 1:
        check["status"] = "mixed_clip_lengths"
    else:
        matches = [unit for unit, value in candidates.items() if value["ticks"] in lengths]
        if len(matches) == 1:
            check.update(status="consistent_with_clip", matched_unit=matches[0])
        else:
            check["status"] = "inconclusive"
    return result


def _restore_select(before):
    """Rollback for select = jump back to the pattern that WAS selected."""
    if not before.get("ok") or "current" not in before:
        raise ValueError("pattern select: no usable snapshot to restore from"
                         + (f": {before['error']}" if before.get("error") else ""))
    return {"command": protocol.CMD_PATTERN_SELECT,
            "params": {"index": before["current"]}}


def _restore_rename(index):
    """Rollback for rename = put the snapshotted old name back."""
    def build(before):
        if not before.get("ok") or "name" not in before:
            raise ValueError("pattern rename: no usable snapshot to restore from"
                             + (f": {before['error']}" if before.get("error") else ""))
        return {"command": protocol.CMD_PATTERN_RENAME,
                "params": {"index": index, "name": before["name"]}}
    return build


def register(mcp: FastMCP) -> None:
    _RO = {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": True}
    _WR = {"readOnlyHint": False, "destructiveHint": False,
           "idempotentHint": True, "openWorldHint": True}

    @mcp.tool(annotations={"title": "List patterns", **_RO})
    def fl_pattern_list(
        start: Annotated[int, Field(ge=0, description="Page start (0-based).")] = 0,
        limit: Annotated[int | None,
                         Field(gt=0, description="Max items; omit for ALL pages.")] = None,
    ) -> dict:
        """List patterns: {total, patterns:[{pattern (1-based), name}]}.
        Paginated (600-byte pages); omit limit to walk every page."""
        bridge = get_bridge()
        if limit is None:
            return fetch_all_pages(bridge, protocol.CMD_PATTERN_LIST,
                                   "patterns", {"start": start}, max_pages=1000)
        out, cur = [], start
        total = None
        while len(out) < limit:
            page = bridge.call(protocol.CMD_PATTERN_LIST, {"start": cur})
            if page.get("ok") is False:
                raise FLCommandFailed(page.get("error") or "List page was rejected")
            total = page.get("total", total)
            chunk = page.get("patterns") or []
            out.extend(chunk[: limit - len(out)])
            nxt = page.get("next_start")
            if nxt is None or len(out) >= limit:
                break
            if int(nxt) <= cur or not chunk:
                raise FLCommandFailed("Pagination made no forward progress", code="invalid_page")
            cur = int(nxt)
        return {"total": total, "start": start, "patterns": out}

    @mcp.tool(annotations={"title": "Select a pattern", **_WR})
    def fl_pattern_select(
        index: Annotated[int, Field(ge=1, description="1-based pattern index.")],
    ) -> dict:
        """Make a pattern the current one (index must exist -- FL silently
        clamps out-of-range jumps, so we reject them). One rollback step:
        restores the previously selected pattern. Reports prev_index /
        prev_name."""
        bridge = get_bridge()
        result = safety.safe_write(
            bridge, tool="pattern_select", scope=f"pattern:{index}",
            command=protocol.CMD_PATTERN_SELECT, params={"index": index},
            build_restore=_restore_select, verify_state=("current", index))
        # The controller reply carries the previous selection, but safe_write
        # exposes only before/after; surface prev_index/prev_name from the
        # snapshot (and the controller's own echo is lost by design).
        if isinstance(result, dict):
            prev = (result.get("before") or {}).get("current")
            if isinstance(prev, int):
                result["prev_index"] = prev
                try:
                    meta = bridge.call(protocol.CMD_PATTERN_GET_LENGTH,
                                       {"index": prev})
                    if meta.get("ok"):
                        result["prev_name"] = meta.get("name")
                except Exception:
                    # Optional display metadata must not mask the write result
                    # or its already-persisted recovery record.
                    pass
            result["resolved_index"] = (result.get("after") or {}).get("current")
        return result

    @mcp.tool(annotations={"title": "Rename a pattern", **_WR})
    def fl_pattern_rename(
        index: Annotated[int, Field(ge=1, description="1-based pattern index.")],
        name: Annotated[str, Field(description="New pattern name.")],
    ) -> dict:
        """Rename a pattern. One rollback step: restores the old name."""
        params = {"index": index, "name": name}
        # Reject oversized requests locally; FL may never receive a large SysEx
        # and therefore cannot send its own bounded error. Match the controller's
        # conservative JSON budget, counting escapes rather than characters.
        request = protocol.make_request(protocol.CMD_PATTERN_RENAME, params)
        if len(json.dumps(request, ensure_ascii=True, separators=(",", ":"))) > 600:
            return {"ok": False, "code": "request_too_large",
                    "error": "Full pattern name exceeds the safe request budget"}
        return safety.safe_write(
            get_bridge(), tool="pattern_rename", scope=f"pattern:{index}",
            command=protocol.CMD_PATTERN_RENAME,
            params=params,
            build_restore=_restore_rename(index), verify_state=("name", name))

    @mcp.tool(annotations={"title": "Get pattern length", **_RO})
    def fl_pattern_get_length(
        index: Annotated[int, Field(ge=1, description="1-based pattern index.")],
        saved_project_path: str | None = None,
    ) -> dict:
        """Read raw pattern length with possible units. Legacy values assume beats.
        Supply a saved FLP/ZIP path to compare same-ID/name/PPQ pattern placements.
        Check length_check before using any derived length. Never changes the project."""
        reply = get_bridge().call(protocol.CMD_PATTERN_GET_LENGTH, {"index": index})
        return check_length(reply, saved_project_path)
