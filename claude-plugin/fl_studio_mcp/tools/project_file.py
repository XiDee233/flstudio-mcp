"""Inspect saved FLP metadata. No bridge, plugin execution, audio decoding or disk writes."""

from __future__ import annotations

import hashlib
import re
import struct
import zipfile
import zlib
from collections import Counter

from fastmcp import FastMCP

from ..utils.project_files import read_project

_PPQ = {24, 48, 72, 96, 120, 144, 168, 192, 384, 768, 960}
_HEADER = struct.Struct("<4sIHHH4sI")
_MAX_ROWS = 20000
_MAX_CLIPS = 1000


def _events(data):
    pos = _HEADER.size
    for _ in range(1_000_000):
        if pos == len(data):
            return
        start = pos
        key = data[pos]
        pos += 1
        kind = key >> 6
        if key == 172:
            if pos + 4 > len(data):
                raise ValueError(f"Truncated extended event at {start}")
            key = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            if key < 256 or key >> 28 not in (0, 4, 8, 12):
                raise ValueError(f"Unsupported extended event at {start}")
            kind = key >> 30
        if kind < 3:
            size = 1 << kind
        else:
            size = 0
            for shift in range(0, 35, 7):
                if pos >= len(data):
                    raise ValueError(f"Truncated event size at {start}")
                b = data[pos]
                pos += 1
                size |= (b & 127) << shift
                if b < 128:
                    break
            else:
                raise ValueError(f"Oversized event length at {start}")
        if size > len(data) - pos:
            raise ValueError(f"Event {key} overruns FLdt at {start}")
        yield key, data[pos : pos + size]
        pos += size
    raise ValueError("Event limit exceeded")


def _playlist_width(version, flags):
    if not (8, 1, 0) <= version < (27, 0, 0):
        return None
    if version < (20, 99, 1):
        return 32
    if flags is not None:
        return 60 if not flags & 2 else (88 if flags & 8 else 80)
    return {21: 60, 24: 80, 25: 80, 26: 88}.get(version[0])


def _clips(blocks, version, flags, channels, patterns, issues):
    width = _playlist_width(version, flags)
    max_track = 499 if version >= (12, 9, 1) else 198
    counts = Counter()
    clips = []
    end_tick = 0
    rejected = []
    for arrangement, block in blocks:
        if not block:
            continue
        if (
            not width
            or len(block) % width
            or any(
                struct.unpack_from("<H", block, i + 4)[0] != 20480
                or struct.unpack_from("<H", block, i + 12)[0] > max_track
                for i in range(0, len(block), width)
            )
        ):
            rejected.append({"arrangement": arrangement, "bytes": len(block)})
            issues.add("Unsupported playlist layout or inconsistent clip fields")
            continue
        for i in range(0, len(block), width):
            start, base, item, length, track, group, mask, lo, hi = struct.unpack_from(
                "<IHHIHH2xH4xII", block, i
            )
            if item > base:
                ref = item - base
                kind = "pattern"
                target = patterns.get(ref)
            else:
                ref = item
                target = channels.get(ref)
                channel_type = (target or {}).get("type")
                kind = {4: "audio", 5: "automation"}.get(channel_type, "channel")
            if target is None:
                issues.add("Unresolved playlist reference")
            if kind == "channel":
                issues.add("Unclassified channel clip")
            counts[kind] += 1
            end_tick = max(end_tick, start + length)
            if len(clips) < _MAX_CLIPS:
                row = {
                    "arrangement": arrangement,
                    "kind": kind,
                    "track": max_track + 1 - track,
                    "start_tick": start,
                    "length_ticks": length,
                    "end_tick": start + length,
                    "group": group,
                    "flags": mask,
                    "reference_resolved": target is not None,
                }
                row["pattern_id" if item > base else "channel_id"] = ref
                if width == 88:
                    # Audio offsets can contain 0xBF800000 (-1.0 as a float).
                    # Only Pattern clips have verified integer tick windows.
                    if kind == "pattern" and lo <= hi < 0x80000000:
                        row.update(window_start_tick=lo, window_end_tick=hi)
                    else:
                        row.update(window_start_raw=lo, window_end_raw=hi)
                clips.append(row)
    total = sum(counts.values())
    return {
        "record_bytes": width,
        "parsed_count": total,
        "counts": dict(counts),
        "last_end_tick": end_tick if total else None,
        "clips": clips,
        "clips_truncated": total > len(clips),
        "unparsed_blocks": rejected,
    }


def _parse(data, lookup):
    if len(data) < _HEADER.size:
        raise ValueError("Truncated FLhd / FLdt")
    magic, size, fmt, declared, ppq, chunk, n = _HEADER.unpack_from(data)
    if magic != b"FLhd" or size != 6 or fmt != 0:
        raise ValueError("Invalid FLhd or non-project format")
    if chunk != b"FLdt" or not n or n != len(data) - _HEADER.size:
        raise ValueError("Invalid FLdt tag or length")
    if ppq not in _PPQ:
        raise ValueError(f"Unsupported PPQ {ppq}")
    issues = set()
    selected = []
    scalar = {}
    version_text = None
    count = 0
    for key, raw in _events(memoryview(data)):
        count += 1
        if key == 199:
            if len(raw) > 80:
                raise ValueError("Invalid version length")
            value = bytes(raw).rstrip(b"\0").decode("ascii")
            if version_text and value != version_text:
                raise ValueError("Conflicting FL versions")
            version_text = value
        elif key in (66, 93, 156, 169):
            num = int.from_bytes(raw, "little")
            if scalar.setdefault(key, num) != num:
                raise ValueError(f"Conflicting project event {key}")
        elif key in (
            21,
            33,
            34,
            38,
            64,
            65,
            98,
            99,
            148,
            192,
            193,
            196,
            203,
            205,
            224,
            233,
            236,
            241,
        ):
            if len(selected) >= 100000:
                raise ValueError("Too many metadata records")
            selected.append((key, raw))
    version = ()
    if version_text and re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,6}){1,3}", version_text):
        version = tuple(int(s) for s in version_text.split(".")[:3])
        version = version + (0,) * (3 - len(version))
    report = {
        "structure_valid": True,
        "header": {
            "FLhd": True,
            "FLdt": True,
            "format": fmt,
            "declared_channels": declared,
            "data_bytes": n,
            "events": count,
        },
        "version": version_text,
        "ppq": ppq,
        "tempo_bpm": None,
    }
    # The 26.2.3.5893 full build has independently verified record layouts.
    # Keep unknown builds partial until their structures have been checked.
    verified_build = version_text == "26.2.3.5893" and scalar.get(169) == 15
    if not (8, 1, 0) <= version < (26, 1, 7) and not verified_build:
        return {
            **report,
            "issues": ["Unsupported FL version or layout. Only framing checked."],
            "channels": None,
            "patterns": None,
            "markers": None,
            "playlist": None,
            "missing_audio": None,
        }
    if 156 in scalar:
        tempo = scalar[156] / 1000
    elif 66 in scalar and scalar.get(93, 0) < 1000:
        tempo = scalar[66] + scalar.get(93, 0) / 1000
    else:
        tempo = None
    if tempo is None or not 10 <= tempo <= 522:
        issues.add("Missing or unsupported tempo")
    else:
        report["tempo_bpm"] = tempo
    codec = "utf-16-le" if version >= (11, 5, 0) else "ascii"

    def text(raw):
        if len(raw) > 8192:
            issues.add("Unsupported text length")
            return None
        try:
            value = bytes(raw).decode(codec).rstrip("\0")
        except UnicodeError:
            issues.add("Unsupported text encoding")
            return None
        if "\0" in value:
            issues.add("Embedded NUL in text")
            return None
        return value

    channels, patterns, arrangements = {}, {}, {}
    markers, blocks = [], []
    channel = pattern = arrangement = marker = None
    for key, raw in selected:
        if (
            len(channels) + len(patterns) + len(arrangements) + len(markers) + len(blocks)
            > _MAX_ROWS
        ):
            raise ValueError("Project metadata limit exceeded")
        if key < 192:
            value = int.from_bytes(raw, "little")
        if key in (38, 64, 65, 98, 99, 236):
            channel = pattern = arrangement = marker = None
        if key == 64:
            if value in channels:
                issues.add("Repeated channel ID")
            channel = channels.setdefault(
                value, {"id": value, "name": None, "type": None, "sample_path": None}
            )
        elif key == 21 and channel is not None:
            channel["type"] = value
        elif key in (192, 203) and channel is not None:
            channel["name"] = text(raw) or channel["name"]
        elif key == 196:
            if channel is None:
                issues.add("Unassigned sample path")
            else:
                ref = text(raw)
                if channel["sample_path"] and ref != channel["sample_path"]:
                    issues.add("Conflicting sample paths")
                channel["sample_path"] = ref
        elif key == 65:
            pattern = patterns.setdefault(value, {"id": value, "name": None, "note_count": 0})
        elif key in (193, 224):
            if pattern is None:
                issues.add("Pattern metadata without a pattern ID")
            elif key == 193:
                pattern["name"] = text(raw)
            elif len(raw) % 24:
                issues.add("Unsupported pattern note record size")
                pattern["note_count"] = None
            elif pattern["note_count"] is not None:
                pattern["note_count"] += len(raw) // 24
        elif key == 99:
            arrangement = arrangements.setdefault(value, {"id": value, "name": None})
        elif key == 241 and arrangement is not None:
            arrangement["name"] = text(raw)
        elif key == 233:
            if arrangement is None:
                issues.add("Playlist without explicit arrangement ID")
            blocks.append((arrangement["id"] if arrangement else None, raw))
        elif key == 148:
            marker = {
                "type": value >> 24,
                "tick": value & 0xFFFFFF,
                "name": None,
                "arrangement": arrangement["id"] if arrangement else None,
                "pattern_id": pattern["id"] if pattern else None,
            }
            if marker["type"] > 12 or (pattern is None and arrangement is None):
                issues.add("Unknown marker type or scope")
            markers.append(marker)
        elif key == 205:
            if marker is None:
                issues.add("Marker name without position")
            else:
                marker["name"] = text(raw)
        elif key in (33, 34) and marker is not None and marker["type"] == 8:
            marker["numerator" if key == 33 else "denominator"] = value
    if len(channels) != declared:
        issues.add("Channel count differs from FLhd")
    missing, unresolved = [], []
    for ch in channels.values():
        ref = ch["sample_path"]
        if ref:
            found = lookup(ref)
        elif ch["type"] == 4:
            found = {"status": "no_sample_path"}
        else:
            continue
        ch["sample"] = found
        if found["status"] in ("missing", "missing_in_zip"):
            missing.append({"channel_id": ch["id"], "path": ref})
        elif found["status"] != "present":
            unresolved.append({"channel_id": ch["id"], "path": ref, "reason": found["status"]})
    playlist = _clips(blocks, version, scalar.get(169), channels, patterns, issues)
    return {
        **report,
        "issues": sorted(issues),
        "channels": list(channels.values()),
        "patterns": list(patterns.values()),
        "arrangements": list(arrangements.values()),
        "playlist": playlist,
        "markers": markers,
        "missing_audio": missing,
        "unresolved_audio": unresolved,
    }


def fl_inspect_project_file(path: str) -> dict:
    """Inspect a saved local FLP or one FLP in a ZIP without FL or extraction.
    Reports PPQ, stored tempo, sample paths, pattern counts, markers and up to 1000
    clips in ticks. Check status, issues and unresolved_audio. ZIP audio is matched
    by member name only. No plugin state, tempo automation or live unsaved edits."""
    try:
        data, member, lookup = read_project(path)
        result = _parse(data, lookup)
        partial = bool(result["issues"])
        return {
            "ok": not partial,
            "status": "partial" if partial else "parsed",
            "path": str(path),
            "zip_member": member,
            "flp_sha256": hashlib.sha256(data).hexdigest(),
            **result,
        }
    except (
        OSError,
        ValueError,
        OverflowError,
        zipfile.BadZipFile,
        NotImplementedError,
        EOFError,
        struct.error,
        zlib.error,
    ) as exc:
        return {"ok": False, "status": "rejected", "error": f"{type(exc).__name__}: {exc}"}


def register(mcp: FastMCP) -> None:
    mcp.tool(
        annotations={
            "title": "Inspect saved FL project",
            "readOnlyHint": True,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    )(fl_inspect_project_file)
