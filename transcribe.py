"""Transcription with faster-whisper: word-level timestamps.

Memory-safe for small hosts:
- Audio is decoded one short chunk at a time.
- The Whisper model is released after each job, so OpenCV has room later.
"""
import gc
import os
import subprocess
import sys
import threading
import types

import numpy as np

# faster-whisper imports PyAV for file decoding. We pass already-decoded
# audio, so skip PyAV to save about 80 MB of memory.
_AV_STUB = False
if "av" not in sys.modules:
    sys.modules["av"] = types.ModuleType("av")
    _AV_STUB = True
try:
    from faster_whisper import WhisperModel
except Exception:
    if _AV_STUB:
        sys.modules.pop("av", None)
        from faster_whisper import WhisperModel
    else:
        raise

MODEL_NAME = os.environ.get("CLIPPER_MODEL", "tiny")
SAMPLE_RATE = 16000
CHUNK_SEC = max(15, int(os.environ.get("CLIPPER_CHUNK_SEC", "30") or 30))  # short chunks keep memory low
_MODEL = None
_MODEL_LOCK = threading.Lock()


def get_model():
    global _MODEL
    if _MODEL is None:
        _MODEL = WhisperModel(
            MODEL_NAME,
            device="cpu",
            compute_type="int8",
            cpu_threads=int(os.environ.get("CLIPPER_THREADS", "1")),
        )
    return _MODEL


def release_model():
    global _MODEL
    _MODEL = None
    gc.collect()


def probe_duration(video_path):
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", video_path],
            capture_output=True, text=True, timeout=60,
        )
    except Exception:
        return 0.0
    try:
        return float(r.stdout.strip())
    except Exception:
        return 0.0


def extract_audio_chunk(video_path, start=0.0, length=None):
    """Decode one piece of audio to a 16kHz mono float32 numpy array via ffmpeg."""
    cmd = ["ffmpeg", "-nostdin", "-ss", str(start)]
    if length:
        cmd += ["-t", str(length)]
    cmd += ["-i", video_path, "-vn", "-acodec", "pcm_f32le",
            "-ar", str(SAMPLE_RATE), "-ac", "1", "-f", "f32le", "pipe:1"]
    try:
        r = subprocess.run(cmd, capture_output=True, check=True, timeout=600)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Audio reading took too long and was stopped.")
    return np.frombuffer(r.stdout, dtype=np.float32).copy()


def transcribe(video_path, progress=None):
    """Return (segments, duration_sec, language).

    Each segment has text, start, end and word timestamps.
    """
    if progress:
        progress("transcribing", 0.05)
    duration = probe_duration(video_path)
    nchunks = max(1, int(np.ceil(duration / CHUNK_SEC)))
    out = []
    detected_lang = None
    with _MODEL_LOCK:
        model = get_model()
        try:
            for ci in range(nchunks):
                start = ci * CHUNK_SEC
                chunk = extract_audio_chunk(video_path, start, CHUNK_SEC)
                if len(chunk) == 0:
                    continue
                if progress:
                    progress("transcribing", 0.1 + 0.8 * (ci / nchunks))
                # VAD stays off: its runtime costs about 45 MB. Beam 1 is
                # faster on small CPUs and uses slightly less memory.
                segments, info = model.transcribe(
                    chunk, beam_size=int(os.environ.get("CLIPPER_BEAM", "1")),
                    word_timestamps=True, vad_filter=False,
                    condition_on_previous_text=False,
                )
                if detected_lang is None:
                    detected_lang = getattr(info, "language", None)
                for seg in segments:
                    words = []
                    if seg.words:
                        for w in seg.words:
                            words.append({"word": w.word.strip(),
                                          "start": w.start + start,
                                          "end": w.end + start,
                                          "prob": round(w.probability, 3)})
                    out.append({"text": seg.text.strip(),
                                "start": seg.start + start,
                                "end": seg.end + start,
                                "words": words})
                del chunk, segments
                gc.collect()
        finally:
            release_model()
    if duration <= 0 and out:
        duration = out[-1]["end"]
    return out, duration, detected_lang
