"""Transcription with faster-whisper: word-level timestamps."""
import os
import subprocess
import numpy as np
from faster_whisper import WhisperModel

MODEL_NAME = os.environ.get("CLIPPER_MODEL", "base")
_model = None


def get_model():
    global _model
    if _model is None:
        _model = WhisperModel(MODEL_NAME, device="cpu", compute_type="int8")
    return _model


def probe_duration(path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True, check=True,
    )
    return float(r.stdout.strip())


def extract_audio_array(video_path):
    """Decode audio to 16kHz mono float32 numpy array via ffmpeg (avoids PyAV)."""
    cmd = ["ffmpeg", "-nostdin", "-i", video_path, "-vn",
           "-acodec", "pcm_f32le", "-ar", "16000", "-ac", "1", "-f", "f32le", "pipe:1"]
    r = subprocess.run(cmd, capture_output=True, check=True)
    arr = np.frombuffer(r.stdout, dtype=np.float32).copy()
    return arr


def transcribe(video_path, progress=None):
    """Return list of segments, each with text, start, end, and words."""
    if progress:
        progress("transcribing", 0.1)
    model = get_model()
    audio = extract_audio_array(video_path)
    duration = len(audio) / 16000.0
    if progress:
        progress("transcribing", 0.2)
    segments, info = model.transcribe(
        audio, beam_size=5, word_timestamps=True, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
    )
    out = []
    for seg in segments:
        words = []
        if seg.words:
            for w in seg.words:
                words.append({"word": w.word.strip(), "start": w.start, "end": w.end,
                              "prob": round(w.probability, 3)})
        out.append({"text": seg.text.strip(), "start": seg.start, "end": seg.end,
                    "words": words})
        if progress:
            progress("transcribing", min(0.9, seg.end / max(duration, 1)))
    return out, (info.duration if hasattr(info, "duration") else duration)
