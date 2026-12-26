"""Scene change detection to snap clip boundaries to visual cuts."""
import subprocess
import cv2
import numpy as np


def detect_scenes(video_path, threshold=0.35, sample_every=5):
    """Return list of scene-cut timestamps (seconds)."""
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return []
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    prev = None
    cuts = [0.0]
    idx = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if idx % sample_every == 0:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            gray = cv2.resize(gray, (160, 90))
            if prev is not None:
                diff = cv2.absdiff(gray, prev)
                score = float(diff.mean()) / 255.0
                if score > threshold:
                    t = idx / fps
                    if t - cuts[-1] > 1.0:
                        cuts.append(round(t, 2))
            prev = gray
        idx += 1
    cap.release()
    return cuts


def snap_to_scene(start, end, scenes, max_shift=2.0):
    """Snap start/end to nearest scene cut within max_shift seconds."""
    def nearest(t):
        if not scenes:
            return t
        best = min(scenes, key=lambda s: abs(s - t))
        if abs(best - t) <= max_shift:
            return best
        return t
    return round(nearest(start), 2), round(nearest(end), 2)
