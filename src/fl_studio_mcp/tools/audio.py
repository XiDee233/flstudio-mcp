"""Audio analysis (Integration 2/3): tempo + key (Stage 1).

Pure server-side analysis -- does NOT touch FL. librosa/numpy are imported
LAZILY inside the functions so the MCP server starts fast and stays usable
even if the optional [audio] extra isn't installed.

Key detection (Krumhansl-Schmuckler chroma correlation) is ~60-80% accurate and
often confuses relative major/minor -- always labelled 'estimated'.
"""
from __future__ import annotations

import math
import os
from typing import Annotated, Optional

from fastmcp import FastMCP
from pydantic import Field

from .. import safety
from ..music.midi_export import build_midi
from ..music.midi_io import save_midi, save_verified
from ..utils.audio_files import check_audio_file
from ..utils.audio_runtime import MissingModel, audio_doctor, audio_error, checked_bpm
from .export import export_path

# Krumhansl-Schmuckler key profiles (C-rooted; rotated per candidate tonic).
_KS_MAJOR = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
_KS_MINOR = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]
_NOTES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def estimate_key(chroma_mean):
    """12-bin mean chroma -> {key, tonic, mode, confidence, estimated}."""
    import numpy as np
    if not np.all(np.isfinite(chroma_mean)) or np.ptp(chroma_mean) < 1e-10:
        return {"key": None, "tonic": None, "mode": None, "confidence": 0.0, "estimated": True}
    maj, minr = np.array(_KS_MAJOR), np.array(_KS_MINOR)
    best = None
    for i in range(12):
        for mode, prof in (("major", maj), ("minor", minr)):
            r = float(np.corrcoef(np.roll(prof, i), chroma_mean)[0, 1])
            if best is None or r > best["confidence"]:
                best = {"tonic": _NOTES[i], "mode": mode, "confidence": r}
    return {"key": "%s %s" % (best["tonic"], best["mode"]),
            "tonic": best["tonic"], "mode": best["mode"],
            "confidence": round(best["confidence"], 3), "estimated": True}


def audio_analyze(path):
    """Tempo (beat_track), estimated key, duration, beat/onset counts."""
    import numpy as np
    import librosa
    y, sr = librosa.load(path, mono=True)          # WAV direct; MP3 via ffmpeg
    if not y.size or not np.all(np.isfinite(y)):
        raise ValueError("No finite audio samples. Check the source file.")
    duration = float(librosa.get_duration(y=y, sr=sr))
    if not np.any(y):
        return {"path": str(path), "duration_sec": round(duration, 2), "tempo_bpm": None,
                "beats": 0, "onsets": 0, "key": estimate_key(np.zeros(12)), "note": "Silence"}
    tempo, beats = librosa.beat.beat_track(y=y, sr=sr)
    tempo = float(np.atleast_1d(tempo).ravel()[0])
    chroma = librosa.feature.chroma_cqt(y=y, sr=sr)
    key = estimate_key(chroma.mean(axis=1))
    onsets = librosa.onset.onset_detect(y=y, sr=sr)
    out = {"path": str(path), "duration_sec": round(duration, 2),
           "tempo_bpm": round(tempo, 1), "beats": int(len(beats)),
           "onsets": int(len(onsets)), "key": key,
           "note": "key is ESTIMATED (~60-80% accurate; may confuse relative major/minor)"}
    # beat_track often locks to 2x on busy material -> surface the halved value.
    if tempo > 180.0:
        out["tempo_bpm_likely"] = round(tempo / 2.0, 1)
        out["tempo_note"] = ("tempo > 180 BPM -- likely a 2x (octave) detection; "
                             "tempo_bpm_likely is the halved, probably-real value")
    return out


def analyze_bands(path):
    """Reference-track tonal profile: overall level (rms/peak dBFS) + low/mid/high
    spectral-band energy SHARES (%). Offline; reuses librosa (cheap STFT)."""
    import numpy as np
    import librosa
    y, sr = librosa.load(path, mono=True)
    if not y.size:
        return {"path": str(path), "error": "empty audio"}
    rms = float(np.sqrt(np.mean(y ** 2)))
    peak = float(np.max(np.abs(y)))
    n_fft = 2048
    S = np.abs(librosa.stft(y, n_fft=n_fft)) ** 2
    freqs = librosa.fft_frequencies(sr=sr, n_fft=n_fft)
    low = float(S[freqs < 250].sum())
    mid = float(S[(freqs >= 250) & (freqs < 4000)].sum())
    high = float(S[freqs >= 4000].sum())
    total = (low + mid + high) or 1.0
    return {"path": str(path),
            "duration_sec": round(float(librosa.get_duration(y=y, sr=sr)), 2),
            "rms_db": round(20 * np.log10(rms), 1) if rms > 0 else None,
            "peak_db": round(20 * np.log10(peak), 1) if peak > 0 else None,
            "bands_pct": {"low": round(100 * low / total, 1),
                          "mid": round(100 * mid / total, 1),
                          "high": round(100 * high / total, 1)},
            "band_edges_hz": {"low": "<250", "mid": "250-4000", "high": ">4000"}}


# -- pitch engines ----------------------------------------------------------
# Two monophonic pitch trackers share one segmenter/quantizer:
#   pyin  -- librosa, light, instant, lower accuracy (ships in [audio]).
#   crepe -- torchcrepe deep model: ~500MB (torch), slower on CPU, but much
#            higher accuracy AND meaningful confidence (ships in
#            [audio-accurate]). Engine resolves: arg -> $FLSTUDIO_MCP_PITCH_ENGINE
#            -> "auto" (= crepe if torch+torchcrepe import, else pyin).

def _crepe_available() -> bool:
    try:
        import torch  # noqa: F401
        import torchcrepe  # noqa: F401
        return True
    except Exception:
        return False


def resolve_pitch_engine(engine=None) -> str:
    """Pick 'crepe' or 'pyin' from arg / env / availability."""
    if not engine:
        engine = os.environ.get("FLSTUDIO_MCP_PITCH_ENGINE", "auto")
    engine = str(engine).lower()
    if engine == "auto":
        return "crepe" if _crepe_available() else "pyin"
    if engine == "crepe" and not _crepe_available():
        return "pyin"                              # asked for crepe but not installed
    return engine if engine in ("pyin", "crepe") else "pyin"


def _pyin_window(sr, fmin, fmax, frame_length=None, hop_length=512):
    """Use at least four cycles for low fundamentals without changing the time axis."""
    if not 10 <= fmin < fmax <= sr / 2:
        raise ValueError("Require 10 Hz <= fmin < fmax <= sample rate / 2")
    if frame_length is None:
        frame_length = max(2048, 2 ** math.ceil(math.log2(4 * sr / fmin)))
    if frame_length < 2 * sr / fmin:
        raise ValueError("Frame too short for two cycles at fmin. Increase frame_length or omit it.")
    if not 0 < hop_length <= frame_length:
        raise ValueError("hop_length must be positive and no larger than frame_length")
    return frame_length, hop_length


def _pitch_pyin(y, sr, fmin, fmax, frame_length, hop_length):
    """librosa pyin -> (f0 [NaN where unvoiced], conf, times); conf = voiced prob."""
    import numpy as np
    import librosa
    f0, _voiced, vprob = librosa.pyin(y, fmin=fmin, fmax=fmax, sr=sr,
                                     frame_length=frame_length, hop_length=hop_length)
    times = librosa.times_like(f0, sr=sr, hop_length=hop_length)
    return f0, np.nan_to_num(vprob, nan=0.0), times


def _pitch_crepe(y, sr, fmin, fmax, voiced_floor=0.3, hop_sec=0.01):
    """torchcrepe -> (f0 [NaN where conf<voiced_floor], periodicity, times).

    CREPE emits a pitch every frame; we NaN-out sub-floor frames so the shared
    segmenter treats them as silence -- same contract as pyin's f0."""
    import numpy as np
    import librosa
    import torch
    import torchcrepe
    target_sr = 16000                              # CREPE is trained at 16 kHz
    if sr != target_sr:
        y = librosa.resample(y, orig_sr=sr, target_sr=target_sr)
    hop = int(target_sr * hop_sec)
    audio = torch.tensor(y, dtype=torch.float32).unsqueeze(0)
    pitch, period = torchcrepe.predict(
        audio, target_sr, hop_length=hop, fmin=float(fmin), fmax=float(fmax),
        model="full", return_periodicity=True, batch_size=512, device="cpu")
    f0 = pitch.squeeze(0).cpu().numpy().astype(float).copy()
    conf = period.squeeze(0).cpu().numpy().astype(float)
    f0[conf < voiced_floor] = np.nan
    times = np.arange(len(f0)) * hop / float(target_sr)
    return f0, conf, times


def _segment_notes(f0, conf, times, min_note_sec):
    """Group consecutive same-rounded-pitch voiced (non-NaN) frames into
    (midi, start_sec, dur_sec, mean_conf) tuples. Engine-agnostic."""
    import numpy as np
    import librosa
    midi = librosa.hz_to_midi(f0)
    raw, cur, start, probs = [], None, None, []

    def flush(end_t):
        if cur is not None and start is not None and (end_t - start) >= min_note_sec:
            raw.append((int(round(cur)), float(start), float(end_t - start),
                        float(np.mean(probs)) if probs else 0.0))

    for i in range(len(f0)):
        if not np.isnan(midi[i]):
            if cur is None or int(round(midi[i])) != int(round(cur)):
                flush(times[i])
                cur, start, probs = midi[i], times[i], [conf[i]]
            else:
                probs.append(conf[i])
        else:
            flush(times[i])
            cur = start = None
            probs = []
    if len(times):
        flush(times[-1])
    return raw


_DEFAULT_MIN_CONF = {"crepe": 0.8, "pyin": 0.0}    # pyin conf doesn't discriminate -> keep all
_QUALITY = {
    "crepe": ("CREPE (torchcrepe deep pitch tracker): strong on solo/sung/lead; "
              "confidence is MEANINGFUL -- min_conf gate filters most errors. "
              "Monophonic; review before writing (in-key != correct note)."),
    "pyin": ("pyin = MONOPHONIC only: clean on solo vocal/lead/isolated stem; "
             "ROUGH/unreliable on full polyphonic mixes -- review before writing"),
}


def audio_extract_melody(path, bpm=None, quantize=1 / 16.0, min_note_sec=0.06,
                         fmin_note="C2", fmax_note="C7", min_conf=None,
                         engine=None, voiced_floor=0.3, max_notes=200, midi_out=None,
                         fmin_hz=None, fmax_hz=None, frame_length=None, hop_length=512):
    """Transcribe a MONOPHONIC melody into quantized notes.

    engine: "crepe" (accurate, needs [audio-accurate]), "pyin" (light), or
    "auto"/None (crepe if installed, else pyin; also reads
    $FLSTUDIO_MCP_PITCH_ENGINE). min_conf defaults per engine (crepe 0.8,
    pyin 0.0).

    Returns a capped preview of detected notes with voiced_prob and a kept flag
    (kept = voiced_prob >= min_conf). bridge_notes holds ONLY kept notes, so a
    caller can write the confident set while still seeing/keeping low-conf ones.
    """
    import numpy as np
    import librosa
    y, sr = librosa.load(path, mono=True)
    fmin = float(librosa.note_to_hz(fmin_note) if fmin_hz is None else fmin_hz)
    fmax = float(librosa.note_to_hz(fmax_note) if fmax_hz is None else fmax_hz)
    if not 10 <= fmin < fmax <= sr / 2:
        raise ValueError("Choose fmin below fmax within 10 Hz to Nyquist.")

    requested = (engine or os.environ.get("FLSTUDIO_MCP_PITCH_ENGINE", "auto")).lower()
    if requested not in ("auto", "pyin", "crepe"):
        raise ValueError("Choose pyin, crepe or auto")
    eng = resolve_pitch_engine(requested)
    if min_conf is None:
        min_conf = _DEFAULT_MIN_CONF.get(eng, 0.0)

    if eng == "crepe":
        f0, conf, times = _pitch_crepe(y, sr, fmin, fmax, voiced_floor=voiced_floor)
    else:
        frame_length, hop_length = _pyin_window(sr, fmin, fmax, frame_length, hop_length)
        f0, conf, times = _pitch_pyin(y, sr, fmin, fmax, frame_length, hop_length)

    if bpm is None:
        tempo, _ = librosa.beat.beat_track(y=y, sr=sr)
        bpm = float(np.atleast_1d(tempo).ravel()[0])
        if bpm > 180.0:
            bpm /= 2.0

    bpm = checked_bpm(bpm)
    raw = _segment_notes(f0, conf, times, min_note_sec)
    barlen = 4.0 * 60.0 / bpm                       # seconds per 4/4 bar

    def q(x):
        return round(round(x / quantize) * quantize, 4) if quantize else round(x, 4)

    notes, bridge, kept = [], [], 0
    for pitch, st, dur, pr in raw:
        is_kept = pr >= min_conf
        notes.append({"midi": pitch, "name": str(librosa.midi_to_note(pitch, unicode=False)),
                      "start_sec": round(st, 3), "dur_sec": round(dur, 3),
                      "voiced_prob": round(pr, 3), "kept": bool(is_kept)})
        if is_kept:
            kept += 1
            bridge.append({"pitch": pitch, "time_bars": q(st / barlen),
                           "length_bars": max(q(dur / barlen), quantize), "velocity": 0.787})
    kept_notes = [n for n in notes if n["kept"]]
    conf_mean = round(float(np.mean([n["voiced_prob"] for n in kept_notes])), 3) if kept_notes else 0.0
    out = {"path": str(path), "engine": eng, "bpm_used": round(bpm, 1),
            "note_count": len(notes), "kept_count": kept, "confidence": conf_mean,
            "filters": {"fmin": fmin_note if fmin_hz is None else None,
                        "fmax": fmax_note if fmax_hz is None else None, "min_conf": min_conf,
                        "fmin_hz": round(fmin, 4), "fmax_hz": round(fmax, 4),
                        "sample_rate": sr if eng == "pyin" else 16000,
                        "frame_length": frame_length if eng == "pyin" else None,
                        "hop_length": hop_length if eng == "pyin" else None,
                        "voiced_floor": voiced_floor if eng == "crepe" else None,
                        "below_gate": len(notes) - kept},
            "quality": _QUALITY.get(eng, _QUALITY["pyin"]),
            "quantize_bars": quantize, "notes": notes[:max_notes], "bridge_notes": bridge[:max_notes],
            "notes_truncated": len(notes) > max_notes, "bridge_notes_truncated": kept > max_notes}
    if requested == "crepe" and eng != "crepe":
        out["fallback"] = "CREPE unavailable. Used pyin. See fl_audio_doctor."
    if midi_out:
        track = {"name": "Melody", "notes": [dict(n, start_bars=n["time_bars"]) for n in bridge]}
        out["midi_receipt"] = save_midi(build_midi([track], bpm), midi_out, kept)
        out["midi_file"] = str(midi_out)
    return out


# -- polyphonic transcription (chords) ----------------------------------------
# Spotify's Basic Pitch on its bundled ONNX model (no TensorFlow needed).

def _import_basic_pitch():
    # Keep global log levels unchanged for concurrent MCP calls.
    import basic_pitch
    import basic_pitch.inference
    return basic_pitch


def _onnx_model_path():
    basic_pitch = _import_basic_pitch()
    p = os.path.join(os.path.dirname(basic_pitch.__file__),
                     "saved_models", "icassp_2022", "nmp.onnx")
    return p if os.path.isfile(p) else None


def chords_available() -> bool:
    try:
        import onnxruntime  # noqa: F401
        return _onnx_model_path() is not None
    except Exception:
        return False


_CHORD_QUALITIES = {
    (0, 4, 7): "", (0, 3, 7): "m", (0, 3, 6): "dim", (0, 4, 8): "aug",
    (0, 2, 7): "sus2", (0, 5, 7): "sus4",
    (0, 4, 7, 10): "7", (0, 3, 7, 10): "m7", (0, 4, 7, 11): "maj7",
    (0, 2, 3, 7): "m(add9)", (0, 2, 4, 7): "add9",
}


def _chord_name(pitch_classes):
    """Chord name for a set of pitch classes (0-11), or None if no known shape."""
    pcs = sorted(set(pitch_classes))
    for root in pcs:
        shape = tuple(sorted((p - root) % 12 for p in pcs))
        if shape in _CHORD_QUALITIES:
            return _NOTES[root] + _CHORD_QUALITIES[shape]
    return None


def _bar_progression(events, barlen, max_notes=4):
    """Per bar: strongest pitch classes (by duration) and a rough chord name.
    A note counts in every bar it sounds in, weighted by its time in that bar."""
    bars = {}
    for st, en, pitch, _amp in events:
        bar = int(st // barlen)
        while bar * barlen < en:
            overlap = min(en, (bar + 1) * barlen) - max(st, bar * barlen)
            if overlap > 0:
                weights = bars.setdefault(bar, {})
                weights[pitch % 12] = weights.get(pitch % 12, 0.0) + overlap
            bar += 1
    out = []
    for bar in sorted(bars):
        top = sorted(bars[bar], key=bars[bar].get, reverse=True)[:max_notes]
        name = None
        for n in range(len(top), 2, -1):           # all top notes, then fewer
            name = _chord_name(top[:n])
            if name:
                break
        out.append({"bar": bar + 1, "chord": name, "notes": [_NOTES[p] for p in top]})
    return out


def _group_chords(events, window_sec=0.06):
    """Group notes whose onsets fall within window_sec of each other."""
    groups = []
    for st, _en, pitch, _amp in sorted(events, key=lambda e: e[0]):
        if groups and st - groups[-1]["start_sec"] <= window_sec:
            groups[-1]["pitches"].append(pitch)
        else:
            groups.append({"start_sec": st, "pitches": [pitch]})
    return groups


def audio_extract_chords(path, bpm=None, quantize=1 / 16.0, onset_threshold=0.5,
                         frame_threshold=0.3, min_note_ms=80.0, midi_out=None,
                         include_notes=False, max_notes=500):
    """Transcribe POLYPHONIC audio (chords, piano, keys) with Basic Pitch.

    Returns a per-bar chord progression; midi_out writes every note to a .mid;
    include_notes also returns up to max_notes notes + bridge_notes."""
    import librosa
    import numpy as np
    import onnxruntime  # noqa: F401

    model = _onnx_model_path()
    from basic_pitch.constants import AUDIO_SAMPLE_RATE, FFT_HOP
    from basic_pitch.inference import run_inference
    from basic_pitch.note_creation import model_output_to_notes

    if model is None:
        raise MissingModel("Basic Pitch nmp.onnx not found")
    if bpm is None:
        y, sr = librosa.load(path, mono=True)
        tempo, _ = librosa.beat.beat_track(y=y, sr=sr)
        bpm = float(np.atleast_1d(tempo).ravel()[0])
        if bpm > 180.0:
            bpm /= 2.0
    bpm = checked_bpm(bpm)
    # predict() prints to stdout. Redirecting it to stderr still fails on Windows
    # when the MCP owner closes its stderr pipe (Errno 22). Use the two silent
    # stages directly, leaving global streams untouched even for concurrent calls.
    output = run_inference(path, model)
    frames = max(1, round(min_note_ms * AUDIO_SAMPLE_RATE / (1000 * FFT_HOP)))
    midi_data, events = model_output_to_notes(
        output, onset_thresh=onset_threshold, frame_thresh=frame_threshold,
        min_note_len=frames, midi_tempo=bpm)
    barlen = 4.0 * 60.0 / bpm

    def q(x):
        return round(round(x / quantize) * quantize, 4) if quantize else round(x, 4)

    simple = [(float(e[0]), float(e[1]), int(e[2]), float(e[3])) for e in events]
    notes, bridge = [], []
    for st, en, pitch, amp in sorted(simple, key=lambda e: (e[0], e[2])):
        notes.append({"midi": pitch, "name": str(librosa.midi_to_note(pitch, unicode=False)),
                      "start_sec": round(st, 3), "dur_sec": round(en - st, 3),
                      "amplitude": round(amp, 3)})
        bridge.append({"pitch": pitch, "time_bars": q(st / barlen),
                       "length_bars": max(q((en - st) / barlen), quantize),
                       "velocity": round(min(1.0, max(0.2, amp)), 3)})

    chord_count = sum(1 for g in _group_chords(simple) if len(set(g["pitches"])) >= 2)

    out = {"path": str(path), "engine": "basic-pitch (onnx)", "bpm_used": round(bpm, 1),
           "note_count": len(notes), "chord_count": chord_count,
           "quality": ("Polyphonic transcription: best on a clean, isolated keys/piano/"
                       "guitar stem. Expect some stray or missing notes; review before writing. "
                       "Chord names are a rough per-bar reading (chord None = no known shape)."),
           "progression": _bar_progression(simple, barlen)}
    if include_notes:
        out["notes"] = notes[:max_notes]
        out["bridge_notes"] = bridge[:max_notes]
        out["notes_truncated"] = len(notes) > max_notes
    if midi_out:
        out["midi_receipt"] = save_verified(midi_out, midi_data.write, len(notes))
        out["midi_timing"] = "Original detected timing. Quantization applies to bridge_notes only."
        out["midi_file"] = str(midi_out)
    return out


def register(mcp: FastMCP) -> None:
    _RO = {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": True}

    @mcp.tool(annotations={"title": "Check offline audio engines and interpreter", **_RO})
    def fl_audio_doctor() -> dict:
        """Check this MCP Python, versions, lazy imports and Basic Pitch ONNX model.
        Reports missing dependencies and repair commands. Does not open FL or install packages."""
        return audio_doctor()

    @mcp.tool(annotations={"title": "Analyze audio (tempo/key)", **_RO})
    def fl_analyze_audio(
        path: Annotated[str, Field(description="Path to audio. See fl_audio_doctor for decoder support.")],
    ) -> dict:
        """Estimate tempo + key (+ duration, beats, onsets) of an audio file.
        Pure offline analysis -- does NOT touch FL. Key is ESTIMATED."""
        err = check_audio_file(path)
        if err:
            return {"ok": False, "error": err}
        try:
            return {"ok": True, **audio_analyze(path)}
        except Exception as e:
            return audio_error(e)

    @mcp.tool(annotations={"title": "Extract melody from audio (pyin/CREPE)",
                           "readOnlyHint": False, "destructiveHint": False,
                           "idempotentHint": False, "openWorldHint": True})
    def fl_extract_melody(
        path: Annotated[str, Field(description="Path to a MONOPHONIC source (solo vocal/lead/stem).")],
        bpm: Annotated[Optional[float], Field(ge=4, le=1000, description="Override BPM for bar quantization; auto-detected if omitted.")] = None,
        engine: Annotated[Optional[str], Field(description="Pitch engine: 'crepe' (accurate, needs [audio-accurate] extra), 'pyin' (light), or 'auto' (default: crepe if installed). Overrides $FLSTUDIO_MCP_PITCH_ENGINE.")] = None,
        min_conf: Annotated[Optional[float], Field(ge=0, le=1, description="Confidence gate for bridge_notes and MIDI.")] = None,
        max_notes: Annotated[int, Field(ge=1, le=2000)] = 200,
        quantize_bars: Annotated[float, Field(ge=0, le=1)] = 0.0625,
        save_midi: bool = False,
        fmin_note: str = "C2",
        fmax_note: str = "C7",
        fmin_hz: Annotated[Optional[float], Field(ge=10, le=11025)] = None,
        fmax_hz: Annotated[Optional[float], Field(ge=10, le=11025)] = None,
        frame_length: Annotated[Optional[int], Field(ge=256, le=16384)] = None,
        hop_length: Annotated[int, Field(ge=64, le=2048)] = 512,
        min_note_sec: Annotated[float, Field(ge=0.01, le=10)] = 0.06,
    ) -> dict:
        """Transcribe an isolated monophonic source. Return a capped preview and
        optionally export ALL kept notes, independent of max_notes. Set quantize_bars
        to 0 to retain detected timing. For bass use engine=pyin, fmin_note=C1,
        fmax_note=C3 and frame_length=4096. Hz bounds override note names.
        pYIN frames auto-size to at least four periods when omitted. Frame and hop
        are samples at 22050 Hz. Shorter hops improve timing resolution. No live FL access."""
        err = check_audio_file(path)
        if err:
            return {"ok": False, "error": err}
        try:
            midi = export_path(path, "melody") if save_midi else None
            if midi:
                preview = safety.preview_write(tool="extract_melody", params={"path": midi})
                if preview is not None:
                    return preview
            return {"ok": True, **audio_extract_melody(
                path, bpm, engine=engine, min_conf=min_conf, quantize=quantize_bars,
                max_notes=max_notes, midi_out=midi, min_note_sec=min_note_sec,
                fmin_note=fmin_note, fmax_note=fmax_note, fmin_hz=fmin_hz, fmax_hz=fmax_hz,
                frame_length=frame_length, hop_length=hop_length)}
        except Exception as e:
            return audio_error(e, "melody")

    @mcp.tool(annotations={"title": "Extract chords/polyphonic notes from audio (Basic Pitch)",
                           "readOnlyHint": False, "destructiveHint": False,
                           "idempotentHint": False, "openWorldHint": True})
    def fl_extract_chords(
        path: Annotated[str, Field(description="Path to a WAV/MP3 with chords or several notes at once (keys, piano, guitar stem).")],
        bpm: Annotated[Optional[float], Field(ge=4, le=1000, description="Override BPM for bar quantization; auto-detected if omitted.")] = None,
        save_midi: Annotated[bool, Field(description="Write ALL notes to a .mid file in ~/.flstudio-mcp/exports to drag into FL.")] = True,
        include_notes: Annotated[bool, Field(description="Also return notes + bridge_notes (first max_notes) for fl_write_piano_roll_notes. Large; use for short clips.")] = False,
        max_notes: Annotated[int, Field(ge=1, le=2000, description="Cap for include_notes. Default 500.")] = 500,
        onset_threshold: Annotated[float, Field(ge=0, le=1, description="Higher = fewer, surer note starts. Default 0.5.")] = 0.5,
        frame_threshold: Annotated[float, Field(ge=0, le=1, description="Higher = fewer, surer sustained notes. Default 0.3.")] = 0.3,
        quantize_bars: Annotated[float, Field(ge=0, le=1)] = 0.0625,
        min_note_ms: Annotated[float, Field(ge=10, le=10000)] = 80,
    ) -> dict:
        """Transcribe POLYPHONIC audio (full chords) to notes with Basic Pitch.
        Returns a per-bar chord estimate. save_midi exports all notes with original timing.
        include_notes returns bridge_notes with optional quantization in bars (0 disables it).
        Does NOT write to FL; review first."""
        err = check_audio_file(path)
        if err:
            return {"ok": False, "error": err}
        try:
            midi_out = export_path(path, "chords") if save_midi else None
            if midi_out:
                preview = safety.preview_write(tool="extract_chords", params={"path": midi_out})
                if preview is not None:
                    return preview
            return {"ok": True, **audio_extract_chords(
                path, bpm, quantize=quantize_bars, min_note_ms=min_note_ms,
                onset_threshold=onset_threshold, frame_threshold=frame_threshold,
                midi_out=midi_out, include_notes=include_notes, max_notes=max_notes)}
        except Exception as e:
            return audio_error(e, "chords")
