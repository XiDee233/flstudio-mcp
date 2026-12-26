"""Lazy, interpreter-specific diagnostics for the offline audio engines."""

from __future__ import annotations

import math
import shutil
import sys
from importlib import import_module, metadata


class MissingModel(RuntimeError):
    pass


class TempoError(ValueError):
    pass


def checked_bpm(value):
    bpm = float(value)
    if not math.isfinite(bpm) or not 4 <= bpm <= 1000:
        raise TempoError("No usable tempo. Supply bpm explicitly (4..1000) for this recording.")
    return bpm


def recovery(feature):
    """Return argv arrays so spaces in interpreter / checkout paths are unambiguous."""
    # Do not reinstall the MCP entry point. On Windows it may still be in use.
    pip = [sys.executable, "-m", "pip", "install"]
    packages = ["librosa>=0.10", "soundfile>=0.12", "numpy>=1.24", "scipy>=1.10"]
    if feature == "chords":
        packages.extend(
            [
                "onnxruntime>=1.16",
                "pretty-midi>=0.2.9",
                "mir-eval>=0.6",
                "resampy>=0.2.2,<0.4.3",
                "setuptools<81",
                "scikit-learn",
                "typing-extensions",
            ]
        )
    commands = [pip + packages]
    if feature == "chords":
        # The upstream TensorFlow constraint is incompatible with CPython 3.12.
        commands.append(pip + ["--no-deps", "--force-reinstall", "basic-pitch==0.4.0"])
    return {
        "install_argv": commands,
        "next": "Use the MCP interpreter, reconnect this server and run fl_audio_doctor.",
    }


def audio_error(exc, feature="audio"):
    result = {
        "ok": False,
        "error": f"{type(exc).__name__}: {exc}",
        "feature": feature,
        "code": "AUDIO_PROCESSING_FAILED",
    }
    if isinstance(exc, (ImportError, MissingModel)):
        result.update(code="AUDIO_DEPENDENCY", python=sys.executable, **recovery(feature))
        if getattr(exc, "name", None):
            result["module"] = exc.name
    elif isinstance(exc, TempoError):
        result.update(code="TEMPO_REQUIRED", next="Pass bpm from the source session.")
    elif isinstance(exc, FileExistsError):
        result.update(code="OUTPUT_EXISTS", next="Choose an unused output path.")
    else:
        result["next"] = "Check input audio and settings. Run fl_audio_doctor for engine errors."
    return result


def _check_librosa():
    import librosa
    import soundfile
    from scipy.signal import butter, sosfilt

    # Access lazy imports too: importing librosa alone can hide missing subdependencies.
    for fn in (
        librosa.load,
        librosa.pyin,
        librosa.beat.beat_track,
        librosa.feature.chroma_cqt,
        librosa.onset.onset_detect,
        butter,
        sosfilt,
    ):
        if not callable(fn):
            raise ImportError("Audio engine entry point unavailable")
    return {
        "libsndfile": soundfile.__libsndfile_version__,
        "mp3_native": "MP3" in soundfile.available_formats(),
    }


def _check_chords():
    import onnxruntime as ort

    from ..tools.audio import _onnx_model_path

    path = _onnx_model_path()
    # These are the two quiet inference stages used by the stdio tool.
    from basic_pitch.inference import run_inference  # noqa: F401
    from basic_pitch.note_creation import model_output_to_notes  # noqa: F401

    if not path:
        raise MissingModel("Basic Pitch nmp.onnx not found")
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    session = ort.InferenceSession(path, opts, providers=["CPUExecutionProvider"])
    return {
        "model": str(path),
        "providers": session.get_providers(),
        "backend": "ONNX. Basic Pitch 0.4.0 may declare TensorFlow in pip check.",
    }


def _check_crepe():
    import_module("torchcrepe")
    return {}


def audio_doctor():
    """Actually load dependencies and ONNX graph. No DAW, downloads or playback."""
    versions = {}
    for name in (
        "numpy",
        "scipy",
        "librosa",
        "soundfile",
        "numba",
        "onnxruntime",
        "basic-pitch",
        "pretty-midi",
        "resampy",
        "setuptools",
        "torch",
        "torchcrepe",
    ):
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None
    checks = {}
    for name, check in (
        ("audio", _check_librosa),
        ("chords", _check_chords),
        ("crepe", _check_crepe),
    ):
        try:
            checks[name] = {"ok": True, **check()}
        except Exception as exc:
            checks[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if name == "crepe":
                checks[name]["next"] = "Optional. Use engine='pyin' or install audio-accurate."
            else:
                checks[name].update(recovery(name))
    base = checks["audio"]["ok"]
    ready = {
        "analysis": base,
        "pyin": base,
        "drums": base,
        "chords": base and checks["chords"]["ok"],
        "crepe": base and checks["crepe"]["ok"],
    }
    return {
        "ok": ready["chords"],
        "python": sys.executable,
        "version": sys.version.split()[0],
        "versions": versions,
        "checks": checks,
        "ready": ready,
        "ffmpeg": shutil.which("ffmpeg"),
        "scope": "Imports and ONNX load only. CREPE is optional. FL connectivity is separate.",
    }
