"""Transcription with faster-whisper: word-level timestamps."""
import os
import subprocess
import numpy as np
from faster_whisper import WhisperModel

MODEL_NAME = os.environ.get("CLIPPER_MODEL", "base")
_model = None
CHUNK_SEC = 600


def get_model():
    global _model
    if _model is None:
        _model = WhisperModel(MODEL_NAME, device="cpu", compute_type="int8")
    return _model


def extract_audio_array(video_path):
    cmd = ["ffmpeg", "-nostdin", "-i", video_path, "-vn",
           "-acodec", "pcm_f32le", "-ar", "16000", "-ac", "1", "-f", "f32le", "pipe:1"]
    r = subprocess.run(cmd, capture_output=True, check=True)
    arr = np.frombuffer(r.stdout, dtype=np.float32).copy()
    return arr


def transcribe(video_path, progress=None):
    if progress:
        progress("transcribing", 0.05)
    model = get_model()
    audio = extract_audio_array(video_path)
    duration = len(audio) / 16000.0
    out = []
    detected_lang = None
    nchunks = max(1, int(np.ceil(duration / CHUNK_SEC)))
    for ci in range(nchunks):
        start_sample = ci * CHUNK_SEC * 16000
        end_sample = min(len(audio), (ci + 1) * CHUNK_SEC * 16000)
        chunk = audio[start_sample:end_sample]
        offset = ci * CHUNK_SEC
        if progress:
            progress("transcribing", 0.1 + 0.8 * (ci / nchunks))
        segments, info = model.transcribe(
            chunk, beam_size=5, word_timestamps=True, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
        )
        if detected_lang is None:
            detected_lang = getattr(info, "language", None)
        for seg in segments:
            words = []
            if seg.words:
                for w in seg.words:
                    words.append({"word": w.word.strip(),
                                  "start": w.start + offset,
                                  "end": w.end + offset,
                                  "prob": round(w.probability, 3)})
            out.append({"text": seg.text.strip(),
                        "start": seg.start + offset,
                        "end": seg.end + offset,
                        "words": words})
    return out, duration, detected_lang
