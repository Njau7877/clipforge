"""Score transcript segments and pick the best clip windows.

Upgrades over basic clippers:
- Sentence-boundary snapping (no mid-thought cuts).
- Deduplication of near-identical clips.
- Narrative patterns (Q->A, setup->punchline, numbered lists).
- Curiosity-gap and emotional triggers.
- Quality threshold to drop junk clips.
- Smart duration based on content density.
"""
import re
import math

POWER_WORDS = {
    "secret", "hack", "mistake", "never", "always", "worst", "best", "free",
    "money", "profit", "lose", "gain", "truth", "lie", "wrong", "right",
    "shocking", "insane", "crazy", "amazing", "incredible", "huge", "massive",
    "fast", "instant", "easy", "simple", "proven", "guaranteed", "warning",
    "danger", "stop", "don't", "do not", "must", "need", "should", "actually",
    "really", "literally", "insane", "wild", "crazy", "mind-blowing",
}

EMOTION_WORDS = {
    "love", "hate", "fear", "angry", "sad", "happy", "excited", "frustrated",
    "confused", "shocked", "surprised", "disgusted", "proud", "ashamed",
}

CURIOSITY_PHRASES = [
    "here's why", "here is why", "the reason", "the truth", "nobody tells",
    "what nobody", "you won't believe", "you will not believe", "secret to",
    "how to", "how i", "how we", "why i", "why you", "the real", "actually",
    "turns out", "plot twist", "but here's", "but wait", "listen", "watch this",
]

FILLER = {"um", "uh", "like", "you know", "i mean", "sort of", "kind of", "basically"}

HOOK_STARTERS = ("how", "why", "what", "when", "where", "who", "is", "are",
                 "do", "does", "can", "will", "should", "the", "this", "here",
                 "i", "we", "stop", "don't", "never", "if")


def try_import_scenes():
    try:
        from scenes import snap_to_scene
        return snap_to_scene
    except Exception:
        def _noop(s, e, scenes=None, max_shift=2.0):
            return s, e
        return _noop


snap_to_scene = try_import_scenes()


def clean_word(w):
    return w.strip().strip(".,!?;:\"'()").lower()


def split_sentences(words):
    """Group words into sentences based on punctuation and pauses."""
    sents = []
    cur = []
    for w in words:
        cur.append(w)
        txt = w["word"].strip()
        if txt.endswith((".", "!", "?")) or (len(cur) >= 6 and
                                            (cur[-1]["start"] - (cur[0]["start"] if cur else 0)) > 0):
            # break on punctuation or long pause handled below
            pass
        # break on punctuation
        if txt.endswith((".", "!", "?", ":", ";")):
            sents.append(cur)
            cur = []
    if cur:
        sents.append(cur)
    # merge tiny sentences
    merged = []
    for s in sents:
        if merged and len(s) < 3:
            merged[-1] = merged[-1] + s
        else:
            merged.append(s)
    return merged


def score_text(text):
    t = text.lower()
    score = 0.0
    if "?" in text:
        score += 0.2
    if "!" in text:
        score += 0.12
    if re.search(r"\d", text):
        score += 0.1
    tokens = set(re.findall(r"[a-z']+", t))
    pw_hits = len(tokens & POWER_WORDS)
    score += min(0.25, pw_hits * 0.08)
    emo_hits = len(tokens & EMOTION_WORDS)
    score += min(0.15, emo_hits * 0.06)
    for phrase in CURIOSITY_PHRASES:
        if phrase in t:
            score += 0.12
            break
    nwords = len(text.split())
    if 12 <= nwords <= 45:
        score += 0.15
    elif 6 <= nwords <= 70:
        score += 0.07
    first = text.split()[:1]
    if first and clean_word(first[0]) in HOOK_STARTERS:
        score += 0.1
    # narrative: question then answer
    if "?" in text and len(text.split("?")[-1].split()) >= 4:
        score += 0.1
    # numbered list
    if re.search(r"\b(one|two|three|first|second|third|number)\b", t):
        score += 0.08
    # penalty for filler-heavy
    filler_count = sum(1 for f in FILLER if f in t)
    score -= min(0.15, filler_count * 0.05)
    return max(0.0, min(1.0, score))


def word_energy_proxy(words):
    if not words:
        return 0.0
    dur = max(words[-1]["end"] - words[0]["start"], 0.1)
    return len(words) / dur


def build_word_list(segments):
    words = []
    for seg in segments:
        for w in seg.get("words", []):
            words.append(w)
        if not seg.get("words"):
            toks = seg["text"].split()
            dur = seg["end"] - seg["start"]
            step = dur / max(len(toks), 1)
            for i, tk in enumerate(toks):
                words.append({"word": tk, "start": seg["start"] + i * step,
                              "end": seg["start"] + (i + 1) * step, "prob": 0.5})
    return words


def text_similarity(a, b):
    sa = set(a.lower().split())
    sb = set(b.lower().split())
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    union = len(sa | sb)
    return inter / union


def auto_params(segments, video_duration):
    """Suggest clip length, count, aspect and toggles from content analysis."""
    words = build_word_list(segments)
    if not words or video_duration <= 0:
        return {"duration": 30, "count": 5, "aspect": "9:16",
                "remove_silence": True, "normalize": True, "dynamic": True}
    # speech rate
    wpm = len(words) / max(video_duration / 60.0, 0.1)
    # fast talkers -> shorter clips; slow -> longer
    if wpm > 150:
        duration = 20
    elif wpm > 120:
        duration = 30
    else:
        duration = 45
    # count: ~1 clip per 4 min, cap 10, floor 2
    count = max(2, min(10, int(video_duration / 240) + 1))
    # silence detection: if avg gap large, remove silence
    gaps = [words[i+1]["start"] - words[i]["end"] for i in range(len(words)-1)]
    avg_gap = (sum(gaps) / len(gaps)) if gaps else 0
    remove_silence = avg_gap > 0.6
    # faces -> dynamic reframe
    dynamic = True
    aspect = "9:16"
    return {"duration": duration, "count": count, "aspect": aspect,
            "remove_silence": remove_silence, "normalize": True, "dynamic": dynamic,
            "wpm": round(wpm, 1), "avg_gap": round(avg_gap, 2)}


def explain_score(c, words_all):
    """Return human-readable reasons for a clip's score."""
    reasons = []
    t = c["text"].lower()
    if "?" in c["text"]:
        reasons.append("opens with/contains a question")
    if any(p in t for p in CURIOSITY_PHRASES):
        reasons.append("curiosity hook phrase")
    pw = [w for w in POWER_WORDS if w in t.split() or w in t]
    if pw:
        reasons.append("power words: " + ", ".join(pw[:4]))
    if any(ch.isdigit() for ch in c["text"]):
        reasons.append("contains specific numbers")
    if c["text"].strip().endswith((".", "!", "?")):
        reasons.append("ends on a complete sentence")
    if c["score"] >= 0.6:
        reasons.append("high overall score")
    if not reasons:
        reasons.append("steady pacing and energy")
    return reasons


def find_clips(segments, duration=30, count=5, min_gap=5.0, scenes=None,
               score_threshold=0.25, dedup_threshold=0.6,
               context_sec=4.0, focus=""):
    words = build_word_list(segments)
    if not words:
        return []
    total = words[-1]["end"]
    sentences = split_sentences(words)
    # candidate start positions: sentence starts
    sent_starts = [s[0]["start"] for s in sentences if s]
    if not sent_starts:
        sent_starts = [w["start"] for w in words[::max(1, len(words) // 20)]]

    cands = []
    for st in sent_starts:
        start_t = st
        # try a few durations around target
        for dur_try in (duration * 0.8, duration, duration * 1.2):
            end_t = start_t + dur_try
            if end_t > total:
                end_t = total
            if end_t - start_t < duration * 0.4:
                continue
            wlist = [w for w in words if w["start"] >= start_t - 0.05 and w["end"] <= end_t + 0.5]
            if len(wlist) < 6:
                continue
            # snap end to sentence boundary
            # find last sentence end <= end_t
            best_end = end_t
            for s in sentences:
                if not s:
                    continue
                se = s[-1]["end"]
                if start_t < se <= end_t + 2.0 and se <= total:
                    if abs(se - end_t) < abs(best_end - end_t) or best_end == end_t:
                        best_end = se
            if best_end - start_t < duration * 0.4:
                best_end = end_t
            end_t = best_end
            wlist = [w for w in words if w["start"] >= start_t - 0.05 and w["end"] <= end_t + 0.5]
            if len(wlist) < 6:
                continue
            text = " ".join(w["word"] for w in wlist)
            tscore = score_text(text)
            e = word_energy_proxy(wlist)
            energy_boost = min(0.15, e / 5.0)
            # pacing variance
            gaps = [wlist[k + 1]["start"] - wlist[k]["end"] for k in range(len(wlist) - 1)]
            var_boost = 0.0
            if gaps:
                import statistics
                try:
                    var = statistics.pstdev(gaps)
                    var_boost = min(0.08, var * 2)
                except Exception:
                    var_boost = 0.0
            first3 = [w for w in wlist if w["start"] < start_t + 3]
            first3_text = " ".join(w["word"] for w in first3)
            hook_boost = 0.12 if score_text(first3_text) > 0.3 else 0.0
            # sentence completeness bonus: ends with punctuation
            last_word = wlist[-1]["word"].strip()
            completeness = 0.1 if last_word.endswith((".", "!", "?")) else 0.0
            score = tscore + energy_boost + var_boost + hook_boost + completeness
            s, e2 = start_t, end_t
            if scenes:
                s, e2 = snap_to_scene(s, e2, scenes, max_shift=1.5)
            wlist2 = [w for w in words if w["start"] >= s - 0.05 and w["end"] <= e2 + 0.5]
            if len(wlist2) >= 6:
                wlist = wlist2
                text = " ".join(w["word"] for w in wlist)
                start_t, end_t = s, e2
            cands.append({"start": round(start_t, 2), "end": round(end_t, 2),
                          "score": round(score, 3), "text": text, "words": wlist})

    # boost clips that talk about the topic the user asked for
    focus_tokens = [t for t in re.findall(r"[a-z0-9']+", (focus or "").lower())
                    if len(t) >= 3]
    if focus_tokens:
        for c in cands:
            text_low = c["text"].lower()
            hits = sum(1 for t in focus_tokens if t in text_low)
            if hits:
                c["score"] = round(min(1.0, c["score"] + min(0.3, 0.06 + 0.05 * hits)), 3)
    # filter by threshold
    cands = [c for c in cands if c["score"] >= score_threshold]
    # sort by score
    cands.sort(key=lambda c: c["score"], reverse=True)
    # dedup
    deduped = []
    for c in cands:
        if any(text_similarity(c["text"], d["text"]) > dedup_threshold for d in deduped):
            continue
        deduped.append(c)
    # greedy non-overlap
    chosen = []
    for c in deduped:
        if all(not (c["start"] < ch["end"] and c["end"] > ch["start"]) for ch in chosen):
            chosen.append(c)
            if len(chosen) >= count:
                break
    chosen.sort(key=lambda c: c["start"])
    # add context (setup before payoff) and explainable reasons
    for c in chosen:
        # find preceding speech within context_sec
        ctx_words = [w for w in words if c["start"] - context_sec <= w["start"] < c["start"]]
        c["context_start"] = round(ctx_words[0]["start"], 2) if ctx_words else c["start"]
        c["context_text"] = " ".join(w["word"] for w in ctx_words)
        c["reasons"] = explain_score(c, words)
        # prepend context words to clip words when context_sec>0
        if context_sec and context_sec > 0 and ctx_words:
            c["start"] = c["context_start"]
            c["words"] = list(ctx_words) + list(c["words"])
    for idx, c in enumerate(chosen, 1):
        c["index"] = idx
    return chosen


def visual_clips(duration, clip_len=30, count=3, scenes=None):
    """Pick clip windows from pictures when the video has no speech.

    Videos with only music (car films, b-roll, trailers) have no words to
    score. Use scene cuts when they exist, and spread the clips over the
    whole video so they do not repeat the same shot.
    """
    try:
        duration = float(duration)
    except Exception:
        return []
    if duration < 3.0:
        return []
    try:
        clip_len = float(clip_len)
    except Exception:
        clip_len = 30.0
    clip_len = max(3.0, min(clip_len, duration))
    try:
        count = max(1, int(count))
    except Exception:
        count = 3
    cuts = []
    for s in (scenes or []):
        try:
            t = float(s)
        except Exception:
            continue
        if 0.0 <= t <= duration - 1.0:
            cuts.append(round(t, 2))
    cuts = sorted(set(cuts))
    # Stay away from the intro and the end card of music videos.
    margin = min(0.10 * duration, 30.0)
    if margin * 2 + clip_len + 3.0 > duration:
        margin = 0.0
    lo = margin
    span = max(duration - clip_len - 2.0 * margin, 0.0)
    starts = []
    for i in range(count):
        target = lo + ((i / max(count - 1, 1)) * span if count > 1 else span / 2.0)
        pick = None
        if cuts:
            near = [c for c in cuts
                    if lo - 1.0 <= c <= lo + span + 1.0
                    and abs(c - target) <= clip_len * 0.6]
            if near:
                pick = min(near, key=lambda c: abs(c - target))
        if pick is None:
            pick = target
        if starts and pick < starts[-1] + clip_len * 0.5:
            pick = min(max(pick, starts[-1] + clip_len), lo + span)
        starts.append(round(min(max(pick, lo), lo + span), 2))
    clips = []
    for s in starts:
        e = round(min(s + clip_len, duration), 2)
        if e - s < min(3.0, duration):
            continue
        clips.append({"start": s, "end": e, "score": 0.5, "text": "", "words": [],
                      "context_text": "",
                      "reasons": ["no speech in this video: cut from the visuals"]})
    for idx, c in enumerate(clips, 1):
        c["index"] = idx
    return clips
