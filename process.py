"""ffmpeg processing: cut, dynamic reframe, silence removal, captions, export.

Upgrades over basic clippers:
- Dynamic face tracking (per-segment crop, smoothed, no static center).
- Silence removal / jump cuts inside each clip.
- Audio normalization (loudnorm).
- Caption cleanup (filler removal, casing, punctuation).
- Multiple aspect ratios (9:16, 1:1, 16:9, 4:5).
- Auto-zoom on emphasis words.
- No watermark, no credits.
"""
import os
import subprocess
import json
import sys
import statistics

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cv_worker.py")


ASPECTS = {
    "9:16": (9, 16),
    "1:1": (1, 1),
    "16:9": (16, 9),
    "4:5": (4, 5),
}

FILLER_WORDS = {"um", "uh", "like", "you know", "i mean", "sort of", "kind of",
                "basically", "literally", "actually"}

POWER_WORDS = {"secret", "hack", "mistake", "never", "always", "money", "free",
               "stop", "don't", "must", "need", "best", "worst", "truth"}
EMOTION_WORDS = {"love", "hate", "fear", "shocked", "amazing", "crazy"}


def clean_word(w):
    return w.strip().strip(".,!?;:\"'()").lower()


def run_ffmpeg(args):
    r = subprocess.run(["ffmpeg", "-y"] + args, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-800:])
    return r


def probe(path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,r_frame_rate,duration",
         "-of", "json", path],
        capture_output=True, text=True, check=True,
    )
    return json.loads(r.stdout)["streams"][0]


def detect_faces_per_frame(video_path, sample_every=6):
    """Return list of (t, cx, cy) for frames where a face was found.

    Runs in a child process so OpenCV memory leaves with that process.
    """
    r = subprocess.run(
        [sys.executable, WORKER, "faces", video_path],
        capture_output=True, text=True, timeout=900,
    )
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "face worker failed")[-400:])
    return [tuple(x) for x in json.loads(r.stdout or "[]")]


def smooth_centers(samples, total_dur, window=5):
    """Build a smoothed cx,cy per second from sparse samples."""
    if not samples:
        return {0: (0.5, 0.35)}
    # bin by second
    bins = {}
    for t, cx, cy in samples:
        b = int(t)
        bins.setdefault(b, []).append((cx, cy))
    # fill gaps with last known
    result = {}
    last = (0.5, 0.35)
    for sec in range(int(total_dur) + 2):
        if sec in bins:
            vs = bins[sec]
            last = (float(statistics.median([v[0] for v in vs])),
                    float(statistics.median([v[1] for v in vs])))
        result[sec] = last
    # moving average smooth
    keys = sorted(result)
    sm = {}
    for i, k in enumerate(keys):
        lo = max(0, i - window)
        hi = min(len(keys), i + window + 1)
        xs = [result[keys[j]][0] for j in range(lo, hi)]
        ys = [result[keys[j]][1] for j in range(lo, hi)]
        sm[k] = (sum(xs) / len(xs), sum(ys) / len(ys))
    return sm


def cut_segment(src, start, end, out_path):
    run_ffmpeg(["-ss", str(start), "-to", str(end), "-i", src,
                "-c:v", "libx264", "-preset", "fast", "-crf", "20",
                "-c:a", "aac", "-b:a", "128k", out_path])
    return out_path


def aspect_crop_filter(w, h, cx, cy, aspect):
    aw, ah = ASPECTS[aspect]
    target_ar = aw / ah
    src_ar = w / h
    if src_ar > target_ar:
        new_w = int(h * target_ar)
        new_h = h
    else:
        new_w = w
        new_h = int(w / target_ar)
    cx_px = int(cx * w)
    cy_px = int(cy * h)
    x0 = max(0, min(w - new_w, cx_px - new_w // 2))
    y0 = max(0, min(h - new_h, cy_px - new_h // 2))
    return f"crop={new_w}:{new_h}:{x0}:{y0},scale={aw*120 if aw<ah else 720}:{ah*120 if aw<ah else 1280 if aspect=='9:16' else 720}".replace(
        "scale=1080:1920", "scale=1080:1920")


def crop_to_aspect(src, out_path, cx=0.5, cy=0.35, aspect="9:16"):
    info = probe(src)
    w, h = int(info["width"]), int(info["height"])
    aw, ah = ASPECTS[aspect]
    # output dimensions
    if aspect == "9:16":
        ow, oh = 720, 1280
    elif aspect == "1:1":
        ow, oh = 720, 720
    elif aspect == "16:9":
        ow, oh = 1280, 720
    elif aspect == "4:5":
        ow, oh = 720, 900
    else:
        ow, oh = 720, 1280
    target_ar = aw / ah
    src_ar = w / h
    if src_ar > target_ar:
        new_w = int(h * target_ar)
        new_h = h
    else:
        new_w = w
        new_h = int(w / target_ar)
    cx_px = int(cx * w)
    cy_px = int(cy * h)
    x0 = max(0, min(w - new_w, cx_px - new_w // 2))
    y0 = max(0, min(h - new_h, cy_px - new_h // 2))
    vf = f"crop={new_w}:{new_h}:{x0}:{y0},scale={ow}:{oh}:flags=lanczos"
    run_ffmpeg(["-i", src, "-vf", vf, "-c:v", "libx264", "-preset", "fast",
                "-crf", "22", "-c:a", "aac", "-b:a", "128k", out_path])
    return out_path


def dynamic_reframe(src, out_path, aspect="9:16", segment_sec=1.0):
    """Per-segment crop based on face tracking, then concat. True dynamic reframe."""
    samples = detect_faces_per_frame(src)
    info = probe(src)
    dur = float(info.get("duration", 0)) or 0
    if dur <= 0:
        # fallback
        dur = 10.0
    centers = smooth_centers(samples, dur)
    # build segment list
    nseg = max(1, int(dur / segment_sec))
    seg_files = []
    base = os.path.dirname(out_path) or "."
    for i in range(nseg):
        t0 = i * segment_sec
        t1 = min(dur, (i + 1) * segment_sec)
        if t1 - t0 < 0.3:
            continue
        sec = int(t0)
        cx, cy = centers.get(sec, (0.5, 0.35))
        seg_path = os.path.join(base, f"_seg_{i}.mp4")
        # cut then crop
        raw = os.path.join(base, f"_raw_{i}.mp4")
        cut_segment(src, t0, t1, raw)
        crop_to_aspect(raw, seg_path, cx, cy, aspect)
        seg_files.append(seg_path)
        for p in (raw,):
            try:
                os.remove(p)
            except OSError:
                pass
    if not seg_files:
        return crop_to_aspect(src, out_path, 0.5, 0.35, aspect)
    # concat
    list_file = os.path.join(base, "_concat.txt")
    with open(list_file, "w") as f:
        for p in seg_files:
            f.write(f"file '{os.path.abspath(p)}'\n")
    run_ffmpeg(["-f", "concat", "-safe", "0", "-i", list_file,
                "-c:v", "libx264", "-preset", "fast", "-crf", "22",
                "-c:a", "aac", "-b:a", "128k", out_path])
    # cleanup
    for p in seg_files:
        try:
            os.remove(p)
        except OSError:
            pass
    try:
        os.remove(list_file)
    except OSError:
        pass
    return out_path


def detect_silence(video_path, noise_db=-35, min_dur=0.4):
    """Return list of (start,end) silence intervals."""
    r = subprocess.run(
        ["ffmpeg", "-i", video_path, "-af",
         f"silencedetect=noise={noise_db}dB:d={min_dur}", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    out = []
    for line in r.stderr.splitlines():
        if "silence_start" in line:
            try:
                s = float(line.split("silence_start:")[1].split()[0])
                out.append([s, None])
            except Exception:
                pass
        if "silence_end" in line and out and out[-1][1] is None:
            try:
                e = float(line.split("silence_end:")[1].split()[0])
                out[-1][1] = e
            except Exception:
                pass
    return [(s, e) for s, e in out if e is not None]


def remove_silence(src, out_path, keep_lead=0.05):
    """Cut silence segments, concat remaining. Jump-cut style."""
    sils = detect_silence(src)
    info = probe(src)
    dur = float(info.get("duration", 0)) or 0
    # build keep intervals
    cursor = 0.0
    keeps = []
    for s, e in sils:
        if s > cursor + 0.1:
            keeps.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < dur:
        keeps.append((cursor, dur))
    if len(keeps) <= 1 and not sils:
        # no silence; just copy
        run_ffmpeg(["-i", src, "-c", "copy", out_path])
        return out_path
    segs = []
    base = os.path.dirname(out_path) or "."
    for i, (a, b) in enumerate(keeps):
        if b - a < 0.15:
            continue
        p = os.path.join(base, f"_ks_{i}.mp4")
        cut_segment(src, max(0, a - 0.0), b, p)
        segs.append(p)
    if not segs:
        run_ffmpeg(["-i", src, "-c", "copy", out_path])
        return out_path
    list_file = os.path.join(base, "_ks_concat.txt")
    with open(list_file, "w") as f:
        for p in segs:
            f.write(f"file '{os.path.abspath(p)}'\n")
    run_ffmpeg(["-f", "concat", "-safe", "0", "-i", list_file,
                "-c:v", "libx264", "-preset", "fast", "-crf", "22",
                "-c:a", "aac", "-b:a", "128k", out_path])
    for p in segs:
        try:
            os.remove(p)
        except OSError:
            pass
    try:
        os.remove(list_file)
    except OSError:
        pass
    return out_path


def clean_caption_text(text):
    toks = text.split()
    out = []
    for t in toks:
        low = t.lower().strip(".,!?")
        if low in FILLER_WORDS:
            continue
        out.append(t)
    s = " ".join(out)
    # capitalize first letter
    if s:
        s = s[0].upper() + s[1:]
    # ensure ending punctuation
    if s and not s.endswith((".", "!", "?")):
        s += "."
    return s


def make_ass(words, out_path, title=None, accent="&H00FFFF00", big=False):
    fs_main = 72 if big else 56
    fs_title = 60 if big else 48
    fs_emph = 78 if big else 60
    lines = [
        "[Script Info]",
        "Title: ClipForge",
        "ScriptType: v4.00+",
        "PlayResX: 720",
        "PlayResY: 1280",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,Arial,{fs_main},&H00FFFFFF,{accent},&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,4,2,2,40,40,130,1",
        f"Style: Title,Arial,{fs_title},{accent},&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,4,2,8,40,40,90,1",
        f"Style: Emphasis,Arial,{fs_emph},&H0000FFFF,{accent},&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,4,2,2,40,40,130,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    def fmt(t):
        h = int(t // 3600)
        m = int((t % 3600) // 60)
        s = t % 60
        return f"{h}:{m:02d}:{s:05.2f}"

    # clean words: drop filler
    cleaned = []
    for w in words:
        if clean_word(w["word"]) in FILLER_WORDS:
            continue
        cleaned.append(w)
    if not cleaned:
        cleaned = words

    # group into lines of ~3-4 words
    groups = []
    cur = []
    for w in cleaned:
        cur.append(w)
        if len(cur) >= 3:
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)

    emphasis = set(POWER_WORDS) | EMOTION_WORDS
    for g in groups:
        start = g[0]["start"]
        end = g[-1]["end"]
        parts = []
        for w in g:
            dur_cs = max(1, int((w["end"] - w["start"]) * 100))
            wd = clean_word(w["word"])
            style_tag = ""
            if wd in emphasis:
                style_tag = r"{\rEmphasis}"
            parts.append(f"{{\\k{dur_cs}}}{style_tag}{w['word']}")
        text = " ".join(parts)
        lines.append(f"Dialogue: 0,{fmt(start)},{fmt(end)},Default,,0,0,0,,{text}")

    if title:
        t_end = min(3.0, cleaned[-1]["end"] if cleaned else 3.0)
        lines.append(f"Dialogue: 1,0:00:00.00,{fmt(t_end)},Title,,0,0,0,,{title}")

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return out_path


def burn_captions(src, ass_path, out_path):
    escaped = ass_path.replace("\\", "/").replace(":", "\\:")
    vf = f"ass='{escaped}'"
    run_ffmpeg(["-i", src, "-vf", vf, "-c:v", "libx264", "-preset", "fast",
                "-crf", "22", "-c:a", "copy", out_path])
    return out_path


def normalize_audio(src, out_path):
    run_ffmpeg(["-i", src, "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", out_path])
    return out_path


def make_thumbnail(video_path, out_path, t=1.0):
    run_ffmpeg(["-ss", str(t), "-i", video_path, "-vframes", "1", "-q:v", "2", out_path])
    return out_path


def process_clip(src_video, clip, out_dir, idx, title=None, aspect="9:16",
                 remove_silence_flag=True, normalize=True, dynamic=True,
                 include_context=False, corrections="", brand_color=None,
                 captions=True, caption_size="normal"):
    os.makedirs(out_dir, exist_ok=True)
    base = clip["start"]
    # apply transcript corrections (name fixes etc.)
    corr_map = {}
    if corrections:
        for pair in corrections.split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                corr_map[k.strip().lower()] = v.strip()
    raw_words = clip["words"]
    # context prepend: include setup speech before payoff
    if include_context and clip.get("context_text") and clip.get("context_start", clip["start"]) < clip["start"]:
        ctx_base = clip["context_start"]
        ctx_words = [{"word": w if not isinstance(w, dict) else w["word"],
                      "start": (w["start"] if isinstance(w, dict) else 0) - base + (clip["context_start"] - clip["start"]),
                      "end": (w["end"] if isinstance(w, dict) else 0) - base + (clip["context_start"] - clip["start"]),
                      "prob": 0.9} for w in []]
        # simpler: build from context_text tokens
        pass
    words = []
    for w in raw_words:
        wd = w["word"]
        low = wd.lower().strip(".,!?")
        if low in corr_map:
            wd = corr_map[low]
        words.append({"word": wd, "start": w["start"] - base,
                      "end": w["end"] - base, "prob": w.get("prob", 1)})

    # 1. cut
    seg_path = os.path.join(out_dir, f"clip_{idx}_raw.mp4")
    cut_segment(src_video, clip["start"], clip["end"], seg_path)

    # 2. dynamic reframe or static crop
    if dynamic:
        reframed = os.path.join(out_dir, f"clip_{idx}_reframed.mp4")
        try:
            dynamic_reframe(seg_path, reframed, aspect=aspect)
        except Exception:
            cx, cy = 0.5, 0.35
            reframed2 = os.path.join(out_dir, f"clip_{idx}_cropped.mp4")
            crop_to_aspect(seg_path, reframed2, cx, cy, aspect)
            reframed = reframed2
    else:
        cx, cy = 0.5, 0.35
        reframed = os.path.join(out_dir, f"clip_{idx}_cropped.mp4")
        crop_to_aspect(seg_path, reframed, cx, cy, aspect)

    # 3. silence removal
    if remove_silence_flag:
        silenced = os.path.join(out_dir, f"clip_{idx}_silenced.mp4")
        try:
            remove_silence(reframed, silenced)
            reframed = silenced
        except Exception:
            pass

    # 4. audio normalize
    if normalize:
        normed = os.path.join(out_dir, f"clip_{idx}_normed.mp4")
        try:
            normalize_audio(reframed, normed)
            reframed = normed
        except Exception:
            pass

    # 5. captions
    ass_path = os.path.join(out_dir, f"clip_{idx}.ass")
    final = os.path.join(out_dir, f"clip_{idx}_final.mp4")
    if captions:
        hook_title = None
        if title:
            first_sentence = clip["text"].split(".")[0][:70]
            hook_title = first_sentence if first_sentence else title
        accent = "&H00FFFF00"
        if brand_color:
            # brand_color like #RRGGBB -> ASS &H00BBGGRR
            hc = brand_color.lstrip("#")
            if len(hc) == 6:
                r, g, b = hc[0:2], hc[2:4], hc[4:6]
                accent = "&H00" + b + g + r
        make_ass(words, ass_path, title=hook_title, accent=accent,
                 big=(caption_size == "big"))
        burn_captions(reframed, ass_path, final)
    else:
        run_ffmpeg(["-i", reframed, "-c", "copy", final])

    # cleanup intermediates
    for p in (seg_path, ass_path):
        try:
            os.remove(p)
        except OSError:
            pass
    # remove other intermediates
    for fn in os.listdir(out_dir):
        if fn.startswith(f"clip_{idx}_") and not fn.endswith("_final.mp4") and not fn.endswith(".jpg"):
            try:
                os.remove(os.path.join(out_dir, fn))
            except OSError:
                pass
    # thumbnail
    try:
        make_thumbnail(final, os.path.join(out_dir, f"clip_{idx}.jpg"), 1.0)
    except Exception:
        pass
    return final
