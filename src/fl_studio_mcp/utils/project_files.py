"""Bounded read-only FLP input. A ZIP is its own namespace, never a source of OS paths."""

from __future__ import annotations

import os
import posixpath
import re
import stat
import struct
import zipfile
from collections import defaultdict
from pathlib import Path, PureWindowsPath

MAX_FLP = 64 << 20
MAX_DIRECTORY = 8 << 20
MAX_MEMBERS = 10000


def _local(path):
    """Reject network/device paths, drive-relative names and linked path components."""
    raw = str(path)
    win = PureWindowsPath(raw)
    if (
        raw.replace("\\", "/").startswith("//")
        or ":" in raw[len(win.drive) :]
        or win.is_reserved()
        or (win.drive and not win.root)
    ):
        raise ValueError("Expected a local file, not a device, stream or network path")
    if os.name != "nt" and win.drive:
        raise ValueError("Foreign drive")
    path = Path(os.path.abspath(raw))
    if os.name == "nt":
        import ctypes

        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6):
            raise ValueError("Expected a local drive")
    for part in [*reversed(path.parents), path]:
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Linked or redirected paths are not inspected")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Expected a regular file")
    return path


def _zip_limits(stream):
    # Bound the central directory before ZipFile allocates its member list.
    end = stream.seek(0, 2)
    stream.seek(max(0, end - 65557))
    tail = stream.read()
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) - at < 22 or tail[max(0, at - 20) : at - 16] == b"PK\x06\x07":
        raise ValueError("Missing, truncated or ZIP64 directory")
    disk, cd_disk, local, count, size, offset, comment = struct.unpack_from("<4H2IH", tail, at + 4)
    if (
        disk
        or cd_disk
        or local != count
        or count > MAX_MEMBERS
        or size > MAX_DIRECTORY
        or len(tail) - at != 22 + comment
        or offset + size != end - 22 - comment
    ):
        raise ValueError("Unsupported, oversized or inconsistent ZIP directory")
    return count


def _archive(stream):
    count = _zip_limits(stream)
    names = {}
    projects = []
    with zipfile.ZipFile(stream) as z:
        if len(z.infolist()) != count:
            raise ValueError("ZIP member count mismatch")
        for item in z.infolist():
            name = item.orig_filename.replace("\\", "/")
            parts = name.removesuffix("/").split("/")
            if (
                "\0" in name
                or ":" in name
                or len(name) > 4096
                or any(p in ("", ".", "..") or p.endswith((" ", ".")) for p in parts)
                or stat.S_ISLNK(item.external_attr >> 16)
                or item.flag_bits & 1
            ):
                raise ValueError("Unsafe ZIP name, symlink or encrypted member")
            if name.endswith("/"):
                continue
            key = name.casefold()
            if key in names:
                raise ValueError("Duplicate or case-ambiguous ZIP path")
            names[key] = name
            if key.endswith(".flp"):
                projects.append((item, name))
        if len(projects) != 1:
            raise ValueError(f"ZIP must contain exactly one FLP, found {len(projects)}")
        item, name = projects[0]
        if (
            item.file_size > MAX_FLP
            or item.compress_size > MAX_FLP + (1 << 20)
            or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        ):
            raise ValueError("Unsupported compression or oversized FLP")
        with z.open(item) as project:
            data = project.read(MAX_FLP + 1)
        if len(data) != item.file_size:
            raise ValueError("FLP size does not match ZIP entry")
    by_name = defaultdict(list)
    for key, original in names.items():
        by_name[posixpath.basename(key)].append(original)

    def lookup(ref):
        key = ref.replace("\\", "/").casefold()
        if not PureWindowsPath(key).drive and not key.startswith("/") and "%" not in key:
            relative = posixpath.normpath(posixpath.join(posixpath.dirname(name).casefold(), key))
            if relative == ".." or relative.startswith("../") or ":" in key:
                return {"status": "unsafe_reference"}
            if relative in names:
                return {"status": "present", "member": names[relative]}
        matches = by_name.get(posixpath.basename(key), [])
        if matches:
            return {
                "status": "basename_only" if len(matches) == 1 else "ambiguous",
                "candidates": matches[:3],
            }
        return {"status": "missing_in_zip"}

    return data, name, lookup


def read_project(path):
    project = _local(path)
    suffix = project.suffix.lower()
    if suffix not in (".flp", ".zip"):
        raise ValueError("Use .flp or .zip")
    with project.open("rb") as stream:
        if suffix == ".zip":
            return _archive(stream)
        data = stream.read(MAX_FLP + 1)
    if len(data) > MAX_FLP:
        raise ValueError("FLP exceeds 64 MiB")

    def lookup(ref):
        # No expansion of OS environment variables or probing FL search folders.
        ref = ref.replace("\\", "/")
        if re.search(r"%[^%]+%|^\$|^~", ref):
            return {"status": "unresolved_token"}
        if ref.startswith("//") or (os.name == "nt" and ref.startswith("/")):
            return {"status": "unchecked_path"}
        try:
            candidate = Path(ref)
            if PureWindowsPath(ref).drive and not candidate.is_absolute():
                return {"status": "unchecked_path"}
            dest = _local(project.parent / candidate)
            return {"status": "present", "resolved_path": str(dest)}
        except (FileNotFoundError, NotADirectoryError):
            return {"status": "missing", "resolved_path": os.path.abspath(project.parent / ref)}
        except (OSError, ValueError):
            return {"status": "unchecked_path"}

    return data, None, lookup
