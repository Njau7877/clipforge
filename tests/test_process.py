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


def test_crop_rect_even_and_inside():
    from process import crop_rect
    cw, ch, x0, y0 = crop_rect(1280, 720, 0.5, 0.35, "9:16")
    assert cw % 2 == 0 and ch % 2 == 0
    assert 0 <= x0 <= 1280 - cw and 0 <= y0 <= 720 - ch
    cw2, ch2, x02, y02 = crop_rect(720, 1280, 0.5, 0.5, "16:9")
    assert (cw2, ch2) == (720, 404)
    assert (x02, y02) == (0, 438)


def test_plan_reframe_runs_static():
    from process import plan_reframe_runs, crop_rect
    runs = plan_reframe_runs([], 15.0, 1280, 720, "9:16")
    assert len(runs) == 1
    assert runs[0][2] == crop_rect(1280, 720, 0.5, 0.35, "9:16")
    same = plan_reframe_runs([(i * 1.0, 0.5, 0.35) for i in range(10)], 10.0,
                             1280, 720, "9:16")
    assert len(same) == 1


def test_map_time_shifts_after_cut():
    from process import map_time
    keeps = [(0.0, 2.0), (4.0, 6.0)]
    assert map_time(1.0, keeps) == 1.0
    assert map_time(5.0, keeps) == 3.0
    assert map_time(3.0, keeps) == 2.0
