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


def test_out_size_and_crf():
    from process import out_size, crf_for
    assert out_size("9:16") == (720, 1280)
    assert out_size("9:16", "1080") == (1080, 1920)
    assert out_size("16:9", "1080") == (1920, 1080)
    assert out_size("4:5", "1080") == (1080, 1350)
    assert crf_for("1080") == "20"
    assert crf_for("720") == "22"


def test_make_ass_playres_and_caption_position(tmp_path):
    from process import make_ass
    words = [{"word": "hello", "start": 0.0, "end": 0.4},
             {"word": "world", "start": 0.4, "end": 0.8}]
    out = str(tmp_path / "top.ass")
    make_ass(words, out, title="My Title", caption_pos="top", res=(1080, 1920))
    text = open(out, encoding="utf-8").read()
    assert "PlayResX: 1080" in text and "PlayResY: 1920" in text

    def fields(name):
        line = [l for l in text.splitlines() if l.startswith(f"Style: {name},")][0]
        return line.split(":", 1)[1].strip().split(",")

    default, emph, title = fields("Default"), fields("Emphasis"), fields("Title")
    assert default[18] == "8" and emph[18] == "8"   # top, aligned
    assert default[21] == "285"                       # 190 * 1.5
    assert title[18] == "8" and title[21] == "60"
    assert int(default[2]) == 84                      # 56 * 1.5
    dialog = [l for l in text.splitlines() if l.startswith("Dialogue: 1")][0]
    assert r"{\fad(200,300)}My Title" in dialog

    out2 = str(tmp_path / "bottom.ass")
    make_ass(words, out2, caption_pos="middle", res=(720, 1280))
    text2 = open(out2, encoding="utf-8").read()
    d2 = [l for l in text2.splitlines() if l.startswith("Style: Default,")][0]
    assert d2.split(":", 1)[1].strip().split(",")[18] == "5"
    assert int(d2.split(":", 1)[1].strip().split(",")[2]) == 56


def test_encode_blur_makes_vertical(tmp_path):
    from process import encode_blur, probe
    src = tmp_path / "src.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=2",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-shortest",
                    "-c:v", "libx264", "-c:a", "aac", str(src)],
                   capture_output=True, check=True)
    out = tmp_path / "blur.mp4"
    encode_blur(str(src), 0.0, 2.0, str(out), 720, 1280)
    info = probe(str(out))
    assert int(info["width"]) == 720 and int(info["height"]) == 1280
    assert float(info.get("duration", 0)) > 1.5
