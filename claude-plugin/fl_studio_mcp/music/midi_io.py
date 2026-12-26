"""Offline Standard MIDI File I/O. Never open a MIDI port or replace a file."""

from __future__ import annotations

import hashlib
import io
from collections import Counter, defaultdict, deque
from pathlib import Path
from threading import RLock

import mido

# mido's text codec is process-global while a file is being parsed or written.
_CODEC_LOCK = RLock()


def _decode(data):
    with _CODEC_LOCK:
        try:
            return mido.MidiFile(file=io.BytesIO(data), charset="utf8")
        except UnicodeDecodeError:
            return mido.MidiFile(file=io.BytesIO(data), charset="latin1")


def midi_path(path):
    dest = Path(path).expanduser().absolute()
    if dest.suffix.lower() not in (".mid", ".midi"):
        raise ValueError("Use a .mid or .midi path")
    return dest


def load_midi(path):
    source = midi_path(path)
    if not source.is_file() or source.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("Expected a readable Standard MIDI file up to 32 MiB")
    data = source.read_bytes()
    if not data.startswith(b"MThd"):
        raise ValueError("Not a Standard MIDI file")
    mf = _decode(data)
    if mf.type not in (0, 1) or mf.ticks_per_beat <= 0:
        raise ValueError("Only type 0/1 files with PPQ timing are supported")
    return mf, hashlib.sha256(data).hexdigest()


def save_verified(path, writer, expected_notes):
    """Serialize first, check counts, create exclusively and verify on-disk bytes."""
    dest = midi_path(path)
    buf = io.BytesIO()
    with _CODEC_LOCK:
        writer(buf)
    data = buf.getvalue()
    readback = _decode(data)
    active = Counter()
    count = 0
    for i, tr in enumerate(readback.tracks):
        for msg in tr:
            if not 0 <= msg.time <= 0x0FFFFFFF:
                raise ValueError("MIDI delta exceeds the four-byte SMF limit")
            if msg.type not in ("note_on", "note_off"):
                continue
            key = (i, msg.channel, msg.note)
            if msg.type == "note_on" and msg.velocity:
                active[key] += 1
                count += 1
            elif active[key]:
                active[key] -= 1
            else:
                raise ValueError(f"Unmatched MIDI note-off on track {i}")
    if any(active.values()) or count != expected_notes:
        raise ValueError(
            f"MIDI verification failed: expected {expected_notes} paired notes, got {count}"
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("xb") as stream:
        stream.write(data)
    if dest.read_bytes() != data:
        raise OSError(f"MIDI readback mismatch at {dest}. Inspect the output before retrying.")
    return {
        "verified": True,
        "path": str(dest),
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "ppq": readback.ticks_per_beat,
        "note_count": count,
        "tracks_in_file": len(readback.tracks),
    }


def save_midi(mf, path, count):
    return save_verified(path, lambda buf: mf.save(file=buf), count)


def describe_midi(mf, track, offset, limit):
    """FIFO pairing by track, channel and pitch. Preserve original integer ticks."""
    if track is not None and not 0 <= track < len(mf.tracks):
        raise ValueError("MIDI track index out of range (includes conductor track)")
    timeline, tracks, notes = [], [], []
    ppq = mf.ticks_per_beat
    total = 0
    four = True
    for i, tr in enumerate(mf.tracks):
        pending = defaultdict(deque)
        channels = set()
        tick = pairs = orphan_off = overlapping = 0
        for msg in tr:
            tick += msg.time
            if msg.type == "set_tempo":
                timeline.append({"tick": tick, "bpm": mido.tempo2bpm(msg.tempo)})
            elif msg.type == "time_signature":
                four &= (msg.numerator, msg.denominator) == (4, 4)
                timeline.append({"tick": tick, "meter": f"{msg.numerator}/{msg.denominator}"})
            elif msg.type == "marker":
                timeline.append({"tick": tick, "marker": msg.text})
            if not msg.is_meta and hasattr(msg, "channel"):
                channels.add(msg.channel)
            if msg.type not in ("note_on", "note_off"):
                continue
            queue = pending[msg.channel, msg.note]
            if msg.type == "note_on" and msg.velocity:
                overlapping += bool(queue)
                queue.append((tick, msg.velocity))
            elif queue:
                start, velocity = queue.popleft()
                pairs += 1
                if track in (None, i):
                    notes.append(
                        {
                            "track": i,
                            "channel": msg.channel,
                            "pitch": msg.note,
                            "velocity_midi": velocity,
                            "start_tick": start,
                            "length_ticks": tick - start,
                        }
                    )
            else:
                orphan_off += 1
        total += pairs
        tracks.append(
            {
                "index": i,
                "name": tr.name,
                "channels": sorted(channels),
                "note_count": pairs,
                "end_tick": tick,
                "overlap_fifo": overlapping,
                "missing_off": sum(map(len, pending.values())),
                "missing_on": orphan_off,
            }
        )
    notes.sort(key=lambda n: (n["start_tick"], n["track"], n["channel"], n["pitch"]))
    page = notes[offset : offset + limit]
    if four:
        for n in page:
            n.update(
                time_bars=n["start_tick"] / (4 * ppq),
                length_bars=n["length_ticks"] / (4 * ppq),
                velocity=n["velocity_midi"] / 127,
            )
    timeline.sort(key=lambda e: e["tick"])
    return {
        "format": mf.type,
        "ppq": ppq,
        "tracks": tracks,
        "note_count": total,
        "timeline": timeline[:500],
        "timeline_truncated": len(timeline) > 500,
        "selected_count": len(notes),
        "notes": page,
        "offset": offset,
        "next_offset": offset + limit if offset + limit < len(notes) else None,
        "timing": "ticks + 4/4 bars" if four else "ticks only (non-4/4 meter)",
        "pairing": "FIFO per track/channel/pitch. Key releases exclude sustain extension.",
    }


def edit_tracks(mf, edits):
    """Shift channel events together. Leave conductor data and other tracks intact."""
    seen = set()
    for edit in edits:
        i = edit.index
        if not 0 <= i < len(mf.tracks) or i in seen:
            raise ValueError("Use each existing track index at most once (including conductor)")
        seen.add(i)
        tr = mf.tracks[i]
        if edit.name is not None:
            tr.name = edit.name
        events = []
        tick = 0
        for msg in tr:
            tick += msg.time
            if msg.type == "end_of_track":
                continue
            dest = tick
            if not msg.is_meta and hasattr(msg, "channel"):
                dest += edit.shift_ticks
                if dest < 0:
                    raise ValueError(f"Shift would move track {i} before tick zero")
                if edit.channel is not None:
                    msg.channel = edit.channel
                if msg.type == "note_on" and msg.velocity:
                    msg.velocity = max(1, min(127, round(msg.velocity * edit.velocity_scale)))
            events.append((dest, msg))
        tr.clear()
        last = 0
        for dest, msg in sorted(events, key=lambda pair: pair[0]):
            tr.append(msg.copy(time=dest - last))
            last = dest
        tr.append(mido.MetaMessage("end_of_track", time=max(0, tick - last)))
    return mf
