"""Subprocess entry for OpenCV work, so the web process never loads OpenCV."""
import json
import sys


def detect_faces(video_path, sample_every=6, start=None, end=None):
    """Return list of (t, cx, cy) for frames where a face was found.

    start/end limit the scan to a time range in the source video.
    """
    import cv2
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return []
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    if start and start > 0:
        cap.set(cv2.CAP_PROP_POS_MSEC, float(start) * 1000.0)
    cascade = cv2.CascadeClassifier(
        cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    out = []
    idx = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        t = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000.0
        if not t or t < 0:
            t = (float(start) if start else 0.0) + idx / fps
        if end is not None and t > float(end) + 0.5:
            break
        if idx % sample_every == 0:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            faces = cascade.detectMultiScale(gray, 1.1, 4, minSize=(40, 40))
            if len(faces):
                f = max(faces, key=lambda r: r[2] * r[3])
                x, y, w, h = f
                out.append((round(t, 3), (x + w / 2) / frame.shape[1],
                            (y + h / 2) / frame.shape[0]))
        idx += 1
    cap.release()
    return out


def main():
    mode = sys.argv[1]
    video_path = sys.argv[2]
    if mode == "faces":
        start = float(sys.argv[3]) if len(sys.argv) > 3 else None
        end = float(sys.argv[4]) if len(sys.argv) > 4 else None
        print(json.dumps(detect_faces(video_path, start=start, end=end)))
    elif mode == "scenes":
        from scenes import detect_scenes
        print(json.dumps(detect_scenes(video_path)))
    else:
        raise SystemExit("unknown mode: " + mode)


if __name__ == "__main__":
    main()
