import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from prompt_plan import parse_prompt, describe


def test_prompt_full_request():
    p = parse_prompt("Make 3 short clips for TikTok about money. Big captions, remove silence, "
                     "no face tracking, title 'Money Truth', brand color #ff0000")
    assert p["count"] == 3
    assert p["duration"] == 20
    assert p["aspect"] == "9:16"
    assert p["captions"] is True
    assert p["caption_size"] == "big"
    assert p["remove_silence"] is True
    assert p["dynamic"] is False
    assert p["title"] == "Money Truth"
    assert p["brand_color"] == "#ff0000"
    assert "money" in p["focus"]
    assert "big" not in p["focus"].split()


def test_prompt_no_silence():
    p = parse_prompt("Make 3 short clips for TikTok about money with big captions and no silence")
    assert p["remove_silence"] is True
    assert p["caption_size"] == "big"
    assert p["focus"].split()[:1] == ["money"]
    assert "big" not in p["focus"].split()


def test_prompt_off_toggles():
    p = parse_prompt("Give me 2 long clips, square, no captions, keep pauses, "
                     "no audio normalize, skip the setup")
    assert p["count"] == 2
    assert p["duration"] == 60
    assert p["aspect"] == "1:1"
    assert p["captions"] is False
    assert p["remove_silence"] is False
    assert p["normalize"] is False
    assert p["include_context"] is False


def test_prompt_funny_and_numbers():
    p = parse_prompt("cut two funny videos about pricing with blue captions")
    assert p["count"] == 2
    assert "funny" in p["focus"]
    assert "pricing" in p["focus"]
    assert p["brand_color"] == "#3b82f6"
    assert p["captions"] is True


def test_prompt_empty_and_unclear():
    assert parse_prompt("") == {}
    assert parse_prompt("please make it look good") == {}


def test_describe_chips():
    chips = describe({"count": 3, "duration": 20, "aspect": "9:16", "captions": True,
                      "caption_size": "big", "remove_silence": True, "dynamic": True,
                      "normalize": True, "include_context": True, "focus": "funny laugh",
                      "focus_label": "funny"})
    assert chips == ["3 clips", "20s each", "9:16 vertical", "captions on",
                     "big captions", "remove silence", "face tracking",
                     "audio normalized", "include setup", "focus: funny"]
    assert describe({"captions": False}) == ["captions off"]


def test_prompt_blur_quality_position():
    p = parse_prompt("Make 2 clips for TikTok with blur background, 1080p, captions at the top")
    assert p["fill"] == "blur"
    assert p["quality"] == "1080"
    assert p["caption_pos"] == "top"
    assert "autopost" not in p
    q = parse_prompt("Keep pauses, no blur, bottom captions, 720p")
    assert q["fill"] == "crop"
    assert q["quality"] == "720"
    assert q["caption_pos"] == "bottom"
    r = parse_prompt("fit the whole video in the frame with high quality")
    assert r["fill"] == "blur" and r["quality"] == "1080"


def test_prompt_autopost_targets():
    p = parse_prompt("Make 3 clips and post them to TikTok and YouTube")
    assert p["autopost"] is True
    assert p["post_targets"] == ["tiktok", "youtube"]
    p2 = parse_prompt("auto post to my connected platforms, no captions")
    assert p2["autopost"] is True
    assert p2["post_targets"] == ["all"]
    p3 = parse_prompt("Make 3 clips for TikTok, don't post")
    assert p3.get("autopost") is False
    p4 = parse_prompt("Post to Instagram and Facebook, middle captions")
    assert p4["autopost"] is True
    assert p4["post_targets"] == ["instagram", "facebook"]
    assert p4["caption_pos"] == "middle"


def test_describe_new_chips():
    chips = describe({"fill": "blur", "quality": "1080", "caption_pos": "top",
                      "autopost": True, "post_targets": ["tiktok", "youtube"]})
    assert "blur background" in chips
    assert "1080p" in chips
    assert "captions top" in chips
    assert "auto-post: tiktok, youtube" in chips
    assert "auto-post: all connected" in describe({"autopost": True, "post_targets": ["all"]})
