import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from analyze import find_clips, score_text, build_word_list


def test_score_text_question():
    s = score_text("How do you make money online fast?")
    assert s > 0.4


def test_find_clips_basic():
    segs = [{"text": "How do you make money online fast? Here is the secret nobody tells you.",
             "start": 0.0, "end": 6.0,
             "words": [{"word": w, "start": i*0.4, "end": i*0.4+0.3, "prob": 0.9}
                       for i, w in enumerate("How do you make money online fast? Here is the secret nobody tells you.".split())]}]
    clips = find_clips(segs, duration=6, count=1)
    assert len(clips) == 1
    assert clips[0]["score"] > 0


def test_build_word_list_fallback():
    segs = [{"text": "hello world test", "start": 0.0, "end": 3.0, "words": []}]
    wl = build_word_list(segs)
    assert len(wl) == 3
