"""Only opaque non-musical binary fixtures. Never launch a DAW."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import struct
import zipfile
from pathlib import Path

import pytest
from fastmcp import Client

from fl_studio_mcp.server import build_server
from fl_studio_mcp.tools.project_file import fl_inspect_project_file as inspect
from fl_studio_mcp.utils import project_files


def event(key, value):
    if key < 256:
        prefix = bytes([key])
        kind = key >> 6
    else:
        prefix = struct.pack("<BI", 172, key)
        kind = key >> 30
    if kind < 3:
        return prefix + value.to_bytes(1 << kind, "little")
    if isinstance(value, str):
        value = (value + "\0").encode("utf-16-le")
    n = len(value)
    while n >= 128:
        prefix += bytes([(n & 127) | 128])
        n >>= 7
    return prefix + bytes([n]) + value


def framed(body, channels=0, ppq=96):
    return struct.pack("<4sIHHH4sI", b"FLhd", 6, 0, channels, ppq, b"FLdt", len(body)) + body


def record(size, index, start=96):
    return struct.pack("<IHHIHH2xH4xII", start, 20480, index, 192, 499, 0, 64, 3, 195).ljust(
        size, b"\0"
    )


def fixture(version=b"26.1.4.5432", width=88, flags=15, ref=r"audio\sample.wav", notes=48):
    items = [
        (199, version + b"\0"),
        (0xC0000101, "metadata"),
        (256, 1),
        (0x40000102, 2),
        (0x80000101, 3),
        (156, 124500),
    ]
    if flags is not None:
        items.append((169, flags))
    items.extend(
        [
            (65, 2),
            (224, bytes(notes)),
            (65, 2),
            (193, "占位"),
            (64, 0),
            (21, 4),
            (203, "音频"),
            (196, ref),
            (64, 1),
            (21, 5),
            (203, "automation"),
            (99, 0),
            (241, "arrangement"),
            (233, record(width, 0) + record(width, 20482, 288) + record(width, 1, 480)),
            (148, 0x08000060),
            (33, 3),
            (34, 4),
            (205, "位置"),
        ]
    )
    return framed(b"".join(event(*pair) for pair in items), channels=2)


def archive(*items):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for key, value in items:
            z.writestr(key, value)
    return out.getvalue()


def check(tmp_path, content, name="test.flp"):
    path = tmp_path / name
    path.write_bytes(content)
    before = set(tmp_path.rglob("*"))
    result = inspect(str(path))
    assert set(tmp_path.rglob("*")) == before and path.read_bytes() == content
    json.dumps(result, allow_nan=False)
    return result


@pytest.mark.parametrize(
    "ver,size,flags",
    [
        (b"20.9.2", 32, None),
        (b"21.2.1", 60, 1),
        (b"24.2.0", 80, 3),
        (b"25.2.3", 80, None),
        (b"26.1.0", 88, 15),
        (b"26.2.3.5893", 88, 15),
        (b"26.1.4", 88, None),
        (b"26.1.0", 80, 7),
    ],
)
def test_project_versions(tmp_path, monkeypatch, ver, size, flags):
    (tmp_path / "audio").mkdir()
    (tmp_path / "audio" / "sample.wav").touch()
    monkeypatch.chdir(tmp_path.parent)
    data = fixture(ver, size, flags)
    r = check(tmp_path, data)
    assert r["ok"] and r["flp_sha256"] == hashlib.sha256(data).hexdigest()
    assert r["ppq"] == 96 and r["tempo_bpm"] == 124.5
    assert r["channels"][0]["name"] == "音频" and not r["missing_audio"]
    assert r["channels"][0]["sample"]["status"] == "present"
    assert r["patterns"] == [{"id": 2, "name": "占位", "note_count": 2}]
    assert r["markers"][0]["name"] == "位置" and r["markers"][0]["tick"] == 96
    assert r["markers"][0]["numerator"] == 3 and r["markers"][0]["denominator"] == 4
    pl = r["playlist"]
    assert pl["record_bytes"] == size and pl["counts"] == {
        "pattern": 1,
        "audio": 1,
        "automation": 1,
    }
    assert pl["clips"][1]["start_tick"] == 288 and pl["clips"][1]["end_tick"] == 480
    assert pl["clips"][1]["pattern_id"] == 2 and pl["clips"][1]["track"] == 1
    if size == 88:
        assert pl["clips"][1]["window_start_tick"] == 3
        assert pl["clips"][0]["window_start_raw"] == 3
        assert "window_start_tick" not in pl["clips"][0]


def test_tempo_and_extended_lengths(tmp_path):
    body = event(199, b"20.9") + event(66, 111) + event(93, 250) + event(220, bytes(16388))
    assert check(tmp_path, framed(body))["tempo_bpm"] == 111.25


def test_ambiguous_record_lengths_follow_metadata(tmp_path):
    items = record(88, 20481) * 10  # also divisible by 80
    body = b"".join(
        event(*e)
        for e in [(199, b"26.1.4"), (156, 124000), (169, 15), (65, 1), (99, 0), (233, items)]
    )
    assert check(tmp_path, framed(body))["playlist"]["parsed_count"] == 10


@pytest.mark.parametrize(
    "data",
    [
        b"FLhd",
        fixture()[1:],
        fixture()[:-1],
        fixture() + b"\0",
        fixture().replace(b"FLdt", b"TEST"),
        framed(b"X", ppq=0),
        framed(b"\x9c\x00"),
        framed(b"\xc1\x80"),
        framed(b"\xc1\xff" * 3),
        framed(b"\xac\x11"),
        framed(b"\xac\x00\x01\x00\x10"),
        framed(b"\xc1" + b"\x80" * 6),
        framed(b"\xc1\x03xy"),
        framed(b""),
        fixture().replace(b"FLhd\x06", b"FLhd\x05"),
    ],
)
def test_malformed(tmp_path, data):
    assert check(tmp_path, data)["status"] == "rejected"


def test_unsupported_layouts_are_not_reported_as_empty(tmp_path):
    r = check(tmp_path, fixture(width=60, notes=23))
    assert not r["ok"] and r["status"] == "partial"
    assert r["patterns"][0]["note_count"] is None and r["playlist"]["unparsed_blocks"]
    assert r["missing_audio"] == [{"channel_id": 0, "path": r"audio\sample.wav"}]
    for flags in (None, 7, 11):
        assert check(tmp_path, fixture(b"26.2.3.5893", flags=flags))["status"] == "partial"
    for v in (b"27.0", b"26.1.7", b"26.2.3", b"26.2.3.5894", b""):
        r = check(tmp_path, fixture(version=v))
        assert r["status"] == "partial" and r["playlist"] is None and r["tempo_bpm"] is None


def test_local_missing_and_unresolved(tmp_path):
    for ref in (r"\\server\share\test.wav", r"%FLStudioData%\x.wav", r"\\?\C:\x.wav"):
        r = check(tmp_path, fixture(ref=ref))
        assert r["unresolved_audio"] and not r["missing_audio"]


def test_no_zip_disk_lookup(tmp_path, monkeypatch):
    original = project_files._local

    def guard(path):
        assert Path(path).suffix == ".zip"
        return original(path)

    monkeypatch.setattr(project_files, "_local", guard)
    p = ("Folder/Test.FLP", fixture())
    r = check(tmp_path, archive(p, ("folder/AUDIO/Sample.WAV", b"")), "sample.zip")
    assert r["ok"] and r["channels"][0]["sample"]["status"] == "present"
    assert r["zip_member"] == p[0]
    r = check(tmp_path, archive(p), "sample.zip")
    assert r["missing_audio"] and not r["unresolved_audio"]
    for n, status in [(1, "basename_only"), (2, "ambiguous")]:
        extra = [(f"{i}/sample.wav", b"") for i in range(n)]
        r = check(tmp_path, archive(p, *extra), "sample.zip")
        assert r["unresolved_audio"][0]["reason"] == status
    r = check(tmp_path, archive(("project.flp", fixture(ref="../escape.wav"))), "sample.zip")
    assert r["unresolved_audio"][0]["reason"] == "unsafe_reference"


@pytest.mark.parametrize(
    "name",
    [
        "../bad",
        "X:/bad",
        "/bad",
        r"..\bad",
        "a//b",
        "A.FLP",
        "b.flp",
        "a:stream",
        "x/../y",
        r"\\server\share\bad",
    ],
)
def test_unsafe_or_ambiguous_zip(tmp_path, name):
    b = archive(("a.flp", fixture()), (name, b""))
    assert check(tmp_path, b, "x.zip")["status"] == "rejected"


def test_zip_limits_and_corruption(tmp_path, monkeypatch):
    symlink = zipfile.ZipInfo("link")
    symlink.external_attr = stat.S_IFLNK << 16
    project = ("a.flp", fixture())
    for data in [
        archive(project, (symlink, b"target")),
        archive(("x", b"")),
        b"not zip",
        archive(project)[:-4],
        archive(("bad.flp", b"bad")),
    ]:
        assert not check(tmp_path, data, "bad.zip")["ok"]
    monkeypatch.setattr(project_files, "MAX_FLP", 64)
    assert not check(tmp_path, archive(project), "bad.zip")["ok"]
    assert not check(tmp_path, fixture())["ok"]


@pytest.mark.asyncio
async def test_registered(tmp_path):
    project = tmp_path / "data.zip"
    project.write_bytes(archive(("a.flp", fixture())))
    async with Client(build_server()) as client:
        item = next(t for t in await client.list_tools() if t.name == "fl_inspect_project_file")
        assert item.annotations.model_dump(by_alias=True)["readOnlyHint"]
        result = (await client.call_tool(item.name, {"path": str(project)})).data
    assert result == inspect(str(project))


@pytest.mark.asyncio
async def test_group_scope_and_length_check(tmp_path, monkeypatch):
    from fl_studio_mcp import connection
    from tests.conftest import FakeBridge

    project = tmp_path / "local.flp"
    project.write_bytes(fixture())
    reply = {
        "ok": True,
        "index": 2,
        "name": "占位",
        "length_beats": 8,
        "ppq": 96,
        "beats_per_bar": 4,
        "length_ticks": 768,
        "length_bars": 2,
    }
    bridge = FakeBridge(
        {
            "pattern_get_length": reply,
            "get_project_state": {"channel_count": 8},
            "channel_list": {"total": 0, "channels": [], "next_start": None},
        }
    )
    monkeypatch.setattr(connection, "_bridge", bridge)
    async with Client(build_server()) as client:
        state = (await client.call_tool("fl_get_project_state", {})).data
        assert state["channel_count_scope"] == "current_group"
        assert state["channel_count"] == 8 and state["channel_count_global"] is None
        assert (await client.call_tool("fl_get_channel_state", {})).data[
            "channel_scope"
        ] == "current_group"
        plain = (await client.call_tool("fl_pattern_get_length", {"index": 2})).data
        assert plain["length_check"]["status"] == "unverified"
        checked = (
            await client.call_tool(
                "fl_pattern_get_length", {"index": 2, "saved_project_path": str(project)}
            )
        ).data
        assert checked["length_check"]["matched_unit"] == "sixteenth_steps"
        assert checked["length_check"]["observed_clip_ticks"] == [192]
        assert checked["length_ticks"] == 768 and checked["length_bars"] == 2
        assert bridge.calls_to("pattern_get_length") == [{"index": 2}, {"index": 2}]


def test_length_ambiguity_and_mismatch(tmp_path):
    from fl_studio_mcp.tools.pattern import check_length

    source = tmp_path / "saved.flp"
    source.write_bytes(fixture())
    reply = dict(ok=True, index=2, name="占位", length_beats=2, ppq=96, beats_per_bar=4)

    def compare(**extra):
        return check_length({**reply, **extra}, str(source))["length_check"]

    assert compare()["matched_unit"] == "quarter_notes"
    assert compare(length_beats=192)["matched_unit"] == "ticks"
    assert compare(length_beats=0)["status"] == "insufficient_data"
    assert compare(length_beats=3)["status"] == "inconclusive"
    assert compare(ppq=192)["status"] == "reference_mismatch"
    assert compare(name="different")["status"] == "reference_mismatch"
    other = bytearray(record(88, 20482))
    struct.pack_into("<I", other, 8, 384)
    source.write_bytes(framed(fixture()[22:] + event(233, other), channels=2))
    assert compare()["status"] == "mixed_clip_lengths" and compare()["matched_unit"] is None
    source.write_bytes(b"bad")
    assert compare()["status"] == "reference_unavailable"
