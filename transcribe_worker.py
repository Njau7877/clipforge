"""Subprocess entry: transcribe one video, write JSON, then exit to free memory."""
import json
import sys


def main():
    video_path, out_path = sys.argv[1], sys.argv[2]
    from transcribe import transcribe

    def progress(stage, p):
        print(json.dumps({"p": round(float(p), 3)}), flush=True)

    segments, duration, language = transcribe(video_path, progress=progress)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({"segments": segments, "duration": duration,
                   "language": language}, f)


if __name__ == "__main__":
    main()
