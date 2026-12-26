"""Prepare existing stems for manual DAW import, without accessing FL Studio."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Annotated

from fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field

from .. import safety
from ..utils.audio_files import check_audio_file
from ..utils.audio_runtime import audio_error
from .export import file_error


class Stem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    name: str | None = Field(None, min_length=1, max_length=96)
    start_frame: int = Field(0, ge=0, description="First source frame to keep (aligned mode).")
    end_frame: int | None = Field(None, ge=1, description="Exclusive end, default source length.")
    offset_frames: int = Field(0, ge=0, description="Leading silence on the destination timeline.")


def _hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _plan(stems, align):
    import soundfile as sf

    rows = []
    for index, spec in enumerate(stems, 1):
        source = Path(spec.path).expanduser().resolve(strict=True)
        problem = check_audio_file(str(source))
        if problem:
            raise ValueError(problem)
        info = sf.info(str(source))
        end = info.frames if spec.end_frame is None else spec.end_frame
        if not spec.start_frame < end <= info.frames:
            raise ValueError(f"Invalid source frame range for {source.name}")
        if not align and (spec.start_frame or spec.end_frame is not None or spec.offset_frames):
            raise ValueError("Set align=true to trim or offset source audio")
        if align and (
            info.format not in ("WAV", "WAVEX", "RF64")
            or info.subtype not in ("PCM_16", "PCM_24", "PCM_32", "FLOAT", "DOUBLE")
        ):
            raise ValueError("Aligned export supports PCM 16/24/32 or floating-point WAV only")
        stem = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", spec.name or source.stem)[:96].strip(" .")
        filename = f"{index:03d} {stem or 'Stem'}" + (".wav" if align else source.suffix)
        rows.append(
            {
                "source": str(source),
                "file": filename,
                "rate": info.samplerate,
                "channels": info.channels,
                "subtype": info.subtype,
                "frames": info.frames,
                "start_frame": spec.start_frame,
                "end_frame": end,
                "offset_frames": spec.offset_frames,
                "timeline_end": spec.offset_frames + end - spec.start_frame,
            }
        )
    rates = {row["rate"] for row in rows}
    if align and len(rates) != 1:
        raise ValueError("Aligned stems require identical sample rates. No implicit resampling.")
    if align:
        length = max(row["timeline_end"] for row in rows)
        for row in rows:
            row["output_frames"] = length
            if length * row["channels"] * 8 >= 2**32 - 4096:
                raise ValueError("Aligned stem may exceed WAV size limit. Export shorter sections.")
    return rows


def _align(row, dest):
    import numpy as np
    import soundfile as sf

    dtype = "float64" if row["subtype"] in ("FLOAT", "DOUBLE") else "int32"
    zero = np.zeros((65536, row["channels"]), dtype=dtype)

    def blocks():
        with sf.SoundFile(row["source"]) as src:
            src.seek(row["start_frame"])
            for n in range(0, row["offset_frames"], len(zero)):
                yield zero[: row["offset_frames"] - n]
            count = row["end_frame"] - row["start_frame"]
            yield from src.blocks(blocksize=len(zero), frames=count, always_2d=True, dtype=dtype)
            pad = row["output_frames"] - row["timeline_end"]
            for n in range(0, pad, len(zero)):
                yield zero[: pad - n]

    with sf.SoundFile(
        str(dest),
        "x",
        samplerate=row["rate"],
        channels=row["channels"],
        format="WAV",
        subtype=row["subtype"],
    ) as target:
        for block in blocks():
            target.write(block)
    with sf.SoundFile(str(dest)) as check:
        if check.frames != row["output_frames"] or check.samplerate != row["rate"]:
            raise OSError(f"Frame/rate verification failed for {dest}")
        for block in blocks():
            if not np.array_equal(check.read(len(block), dtype=dtype, always_2d=True), block):
                raise OSError(f"Sample verification failed for {dest}")


def register(mcp: FastMCP) -> None:
    @mcp.tool(
        annotations={
            "title": "Package or align existing audio stems",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        }
    )
    def fl_prepare_stems(
        stems: Annotated[list[Stem], Field(min_length=1, max_length=256)],
        output_dir: str,
        align: bool = False,
        preview: bool = False,
    ) -> dict:
        """Create a NEW folder of numbered tracks and a JSON manifest. Default is byte-exact
        copies. align=true trims same-rate WAVs to source frame ranges and pads with silence
        for simultaneous import at time zero. No stretching, mixing or metadata preservation
        in aligned mode. Preview first to check lengths. Does not open, save or render FLP."""
        dest = Path(output_dir).expanduser().absolute()
        created = False
        try:
            if dest.exists():
                raise FileExistsError(f"Output directory already exists: {dest}")
            rows = _plan(stems, align)
            plan = {"output_dir": str(dest), "aligned": align, "stems": rows}
            if preview or safety.is_dry_run():
                return {"ok": True, "dry_run": True, "planned": plan}
            dest.mkdir(parents=True, exist_ok=False)
            created = True
            for row in rows:
                source, target = Path(row["source"]), dest / row["file"]
                row["source_sha256"] = _hash(source)
                if align:
                    _align(row, target)
                else:
                    with source.open("rb") as src, target.open("xb") as dst:
                        shutil.copyfileobj(src, dst)
                row["sha256"] = _hash(target)
                if row["source_sha256"] != (_hash(source) if align else row["sha256"]):
                    raise OSError(f"Source changed or copy mismatch: {source}")
            manifest = dest / "manifest.json"
            with manifest.open("x", encoding="utf8") as stream:
                json.dump(plan, stream, ensure_ascii=False, indent=2)
            return {"ok": True, **plan, "verified": True, "manifest": str(manifest)}
        except ImportError as exc:
            return audio_error(exc, "stems")
        except Exception as exc:
            result = file_error(exc)
            if created:
                result.update(
                    partial_dir=str(dest), next="Inspect partial files. Retry in a new folder."
                )
            return result
