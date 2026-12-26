"""Offline MIDI interchange and editing of existing track data."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastmcp import FastMCP
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from .. import safety
from ..music.midi_export import build_midi
from ..music.midi_io import describe_midi, edit_tracks, load_midi, midi_path, save_midi

_EXPORT_DIR = os.path.join(os.path.expanduser("~"), ".flstudio-mcp", "exports")


def export_path(source, tag):
    stem = Path(source).stem[:90] if source else "arrangement"
    return str(Path(_EXPORT_DIR) / f"{stem}_{tag}_{uuid4().hex[:12]}.mid")


def file_error(exc):
    if isinstance(exc, FileExistsError):
        return {
            "ok": False,
            "code": "OUTPUT_EXISTS",
            "error": str(exc),
            "next": "Choose a new filename. The existing file was preserved.",
        }
    return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


class TrackEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(ge=0, description="File track index from fl_read_midi, including conductor.")
    name: str | None = Field(None, min_length=1, max_length=128)
    shift_ticks: int = Field(0, ge=-268435455, le=268435455)
    velocity_scale: float = Field(1, gt=0, le=8)
    channel: int | None = Field(None, ge=0, le=15)


class ExportNote(BaseModel):
    pitch: int = Field(ge=0, le=127, description="MIDI note (60 = middle C).")
    start_bars: float = Field(
        ge=0.0,
        allow_inf_nan=False,
        validation_alias=AliasChoices("start_bars", "time_bars"),
        description="Start in bars. Also accepts time_bars from bridge_notes.",
    )
    length_bars: float = Field(gt=0.0, allow_inf_nan=False, description="Duration in bars.")
    velocity: float = Field(
        0.787, ge=0, le=127, description="0..1 (0.787~=vel 100) or a raw 1..127 int."
    )


class ExportTrack(BaseModel):
    name: str = Field(description="Track name, e.g. 'Drums', 'Bass', 'Lead'.")
    channel: int = Field(
        0, ge=0, le=15, description="MIDI channel 0-15 (9 = GM drums, by convention)."
    )
    offset_bars: float = Field(0, ge=0, allow_inf_nan=False, description="Track placement in bars.")
    notes: list[ExportNote]


def register(mcp: FastMCP) -> None:
    @mcp.tool(
        annotations={
            "title": "Export arrangement to .mid",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        }
    )
    def fl_export_midi(
        tracks: list[ExportTrack],
        bpm: Annotated[float, Field(ge=4, le=1000, description="Tempo (BPM).")] = 120.0,
        output_path: Annotated[
            str | None, Field(description="Output .mid path; defaults to ~/.flstudio-mcp/exports/.")
        ] = None,
        beats_per_bar: Annotated[
            int, Field(ge=1, le=16, description="Time-signature numerator (4 = 4/4).")
        ] = 4,
    ) -> dict:
        """Save named tracks from existing notes or bridge_notes to a new type-1 MIDI.
        Set offset_bars on each track to place sections. Times use the given meter
        with a quarter-note denominator. Velocity 0..1 is normalized. Import manually
        into FL. No FL access, instrument loading, or overwriting existing files."""
        if not tracks:
            return {"ok": False, "error": "no tracks given"}
        try:
            path = midi_path(output_path or export_path(None, "tracks"))
            count = sum(len(t.notes) for t in tracks)
            preview = safety.preview_write(
                tool="export_midi", params={"path": str(path), "note_count": count}
            )
            if preview is not None:
                return preview
            specs = [t.model_dump() for t in tracks]
            for spec in specs:
                for n in spec["notes"]:
                    n["start_bars"] += spec["offset_bars"]
            midi = build_midi(specs, bpm, beats_per_bar=beats_per_bar)
            receipt = save_midi(midi, path, count)
        except Exception as exc:
            return file_error(exc)
        return {
            "ok": True,
            **receipt,
            "format": "SMF type 1",
            "bpm": bpm,
            "beats_per_bar": beats_per_bar,
            "track_count": len(tracks),
            "track_names": [t.name for t in tracks],
            "import": "Import the MIDI file into FL and assign instruments manually.",
        }

    @mcp.tool(
        annotations={
            "title": "Read and verify existing MIDI",
            "readOnlyHint": True,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    )
    def fl_read_midi(
        path: str,
        track: Annotated[int | None, Field(ge=0)] = None,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=2000)] = 200,
    ) -> dict:
        """Read type 0/1 MIDI offline. Return track/channel indices, tempo/meter,
        markers and paged notes in ticks (also in bars for 4/4). Includes SHA-256
        for guarded edits. Track 0 may be the conductor. Does not read the live Piano roll."""
        try:
            mf, digest = load_midi(path)
            return {"ok": True, "sha256": digest, **describe_midi(mf, track, offset, limit)}
        except Exception as exc:
            return file_error(exc)

    @mcp.tool(
        annotations={
            "title": "Edit a copy of existing MIDI tracks",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        }
    )
    def fl_edit_midi(
        path: str,
        edits: list[TrackEdit],
        output_path: str | None = None,
        expected_sha256: str | None = None,
    ) -> dict:
        """Save edits to a NEW MIDI. Use fl_read_midi indices and optional source hash.
        Per track, shift all channel events by ticks, scale attack velocities, rename or
        remap the channel. Tempo, markers, meta and SysEx stay at their original ticks.
        Does not touch FL or change pitches. A channel remap requires a single-channel track."""
        try:
            if not edits:
                raise ValueError("Provide at least one track edit")
            mf, digest = load_midi(path)
            if expected_sha256 is not None and expected_sha256.lower() != digest:
                return {
                    "ok": False,
                    "code": "SOURCE_CHANGED",
                    "error": "Read the source again before editing.",
                }
            summary = describe_midi(mf, None, 0, 1)
            for change in edits:
                if change.index >= len(mf.tracks):
                    raise ValueError("Track index outside source MIDI")
                if (
                    change.channel is not None
                    and len(summary["tracks"][change.index]["channels"]) > 1
                ):
                    raise ValueError("Channel remap would merge multiple source channels")
            dest = midi_path(output_path or export_path(path, "edited"))
            edit_tracks(mf, edits)
            preview = safety.preview_write(
                tool="edit_midi",
                params={
                    "source": path,
                    "path": str(dest),
                    "edits": [e.model_dump() for e in edits],
                },
            )
            if preview is not None:
                return preview
            receipt = save_midi(mf, dest, summary["note_count"])
            return {
                "ok": True,
                **receipt,
                "source_sha256": digest,
                "edited_tracks": [e.index for e in edits],
            }
        except Exception as exc:
            return file_error(exc)
