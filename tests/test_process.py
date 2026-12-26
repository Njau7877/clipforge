import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from process import probe
import subprocess


def test_probe_dimensions():
    # uses test_input if exists; generate otherwise
    import os
    p = "_probe_test.mp4"
    if not os.path.exists(p):
        subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x480:rate=30:duration=5",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-shortest",
                        "-c:v", "libx264", "-c:a", "aac", p],
                       capture_output=True, check=True)
    info = probe(p)
    assert int(info["width"]) == 640
    assert int(info["height"]) == 480
