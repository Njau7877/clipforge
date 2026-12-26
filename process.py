"""ffmpeg processing: cut, dynamic reframe, silence removal, captions, export.

Fast path for small CPUs:
- No extra "cut" pass. Crop is cut straight from the source video.
- Face tracking only re-crops when the face actually moves.
- Joins segment files by stream copy, not a second encode.
- Normalize and caption burn happen in one pass.
- Caption times follow the cuts when silence is removed.

Upgrades over basic clippers:
- Dynamic face tracking (per-segment crop, smoothed, no static center).
- Silence removal / jump cuts inside each clip.
- Audio normalization (loudnorm).
- Caption cleanup (filler removal, casing, punctuation).
- Multiple aspect ratios (9:16, 1:1, 16:9, 4:5).
- Auto-zoom on emphasis words.
- No watermark, no credits.
"""
import math
import os
import subprocess
import json
import sys
import statistics

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cv_worker.py")

# Speed knobs. veryfast is about 2-3x faster than fast on small CPUs.
ENC_PRESET = os.environ.get("CLIPPER_PRESET", "veryfast")
ENC_CRF = os.environ.get("CLIPPER_CRF", "22")

ASPECTS = {
    "9:16": (9, 16),
    "1:1": (1, 1),
    "16:9": (16, 9),
    "4:5": (4, 5),
}

OUT_SIZES = {
    "9:16": (720, 1280),
    "1:1": (720, 720),
    "16:9": (1280, 720),
    "4:5": (720, 900),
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


def detect_faces_per_frame(video_path, sample_every=6, start=None, end=None):
    """Return list of (t, cx, cy) for frames where a face was found.

    Runs in a child process so OpenCV memory leaves with that process.
    t is an absolute time in the source video.
    """
    cmd = [sys.executable, WORKER, "faces", video_path]
    if start is not None and end is not None:
        cmd += [f"{float(start):.3f}", f"{float(end):.3f}"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "face worker failed")[-400:])
    return [tuple(x) for x in json.loads(r.stdout or "[]")]


def smooth_centers(samples, total_dur, window=5):
    """Build a smoothed cx,cy per second from sparse samples."""
    if not samples:
        return {0: (0.5, 0.35)}
    bins = {}
    for t, cx, cy in samples:
        b = int(t)
        bins.setdefault(b, []).append((cx, cy))
    result = {}
    last = (0.5, 0.35)
    for sec in range(int(total_dur) + 2):
        if sec in bins:
            vs = bins[sec]
            last = (float(statistics.median([v[0] for v in vs])),
                    float(statistics.median([v[1] for v in vs])))
        result[sec] = last
    keys = sorted(result)
    sm = {}
    for i, k in enumerate(keys):
        lo = max(0, i - window)
        hi = min(len(keys), i + window + 1)
        xs = [result[keys[j]][0] for j in range(lo, hi)]
        ys = [result[keys[j]][1] for j in range(lo, hi)]
        sm[k] = (sum(xs) / len(xs), sum(ys) / len(ys))
    return sm


def cut_segment(src, start, end, out_path, audio_bitrate="128k"):
    run_ffmpeg(["-ss", f"{start:.3f}", "-t", f"{max(0.05, end - start):.3f}",
                "-i", src, "-c:v", "libx264", "-preset", ENC_PRESET,
                "-crf", ENC_CRF, "-c:a", "aac", "-b:a", audio_bitrate,
                "-avoid_negative_ts", "make_zero", out_path])
    return out_path


def crop_rect(w, h, cx, cy, aspect):
    """Return (crop_w, crop_h, x0, y0) even sizes for the target aspect."""
    aw, ah = ASPECTS[aspect]
    target_ar = aw / ah
    if w / h > target_ar:
        cw = int(h * target_ar)
        ch = h
    else:
        cw = w
        ch = int(w / target_ar)
    cw -= cw % 2
    ch -= ch % 2
    cx_px = int(cx * w)
    cy_px = int(cy * h)
    x0 = max(0, min(w - cw, cx_px - cw // 2))
    y0 = max(0, min(h - ch, cy_px - ch // 2))
    return cw, ch, x0, y0


def encode_crop(src, start, end, out_path, rect, ow, oh):
    """One ffmpeg pass: cut a range from src and crop/scale it."""
    cw, ch, x0, y0 = rect
    vf = f"crop={cw}:{ch}:{x0}:{y0},scale={ow}:{oh}:flags=bilinear"
    run_ffmpeg(["-ss", f"{start:.3f}", "-t", f"{max(0.05, end - start):.3f}",
                "-i", src, "-vf", vf,
                "-c:v", "libx264", "-preset", ENC_PRESET, "-crf", ENC_CRF,
                "-c:a", "aac", "-b:a", "128k",
                "-avoid_negative_ts", "make_zero", out_path])
    return out_path


def concat_copy(seg_files, out_path):
    """Join files with the same codec by stream copy. Fall back to encode."""
    base = os.path.dirname(out_path) or "."
    list_file = os.path.join(base, "_concat.txt")
    with open(list_file, "w") as f:
        for p in seg_files:
            f.write(f"file '{os.path.abspath(p)}'\n")
    try:
        run_ffmpeg(["-f", "concat", "-safe", "0", "-i", list_file,
                    "-c", "copy", "-movflags", "+faststart", out_path])
    except Exception:
        run_ffmpeg(["-f", "concat", "-safe", "0", "-i", list_file,
                    "-c:v", "libx264", "-preset", ENC_PRESET, "-crf", ENC_CRF,
                    "-c:a", "aac", "-b:a", "128k", out_path])
    try:
        os.remove(list_file)
    except OSError:
        pass
    return out_path


def plan_reframe_runs(samples, dur, w, h, aspect):
    """Turn face samples into (t0, t1, rect) runs. Merge runs with same rect."""
    if not samples:
        return [(0.0, dur, crop_rect(w, h, 0.5, 0.35, aspect))]
    centers = smooth_centers(samples, dur)
    runs = []
    for s in range(max(1, int(math.ceil(dur)))):
        t0 = float(s)
        t1 = min(dur, t0 + 1.0)
        if t1 - t0 < 0.05:
            continue
        cx, cy = centers.get(s, (0.5, 0.35))
        rect = crop_rect(w, h, cx, cy, aspect)
        if runs and runs[-1][2] == rect:
            runs[-1] = (runs[-1][0], t1, rect)
        else:
            runs.append((t0, t1, rect))
    return runs or [(0.0, dur, crop_rect(w, h, 0.5, 0.35, aspect))]


def reframe_clip(src_video, clip_start, clip_end, aspect, dynamic, out_dir, idx):
    """Cut the clip from the source and crop it. One encode for a static shoot."""
    info = probe(src_video)
    w, h = int(info["width"]), int(info["height"])
    dur = max(0.1, float(clip_end) - float(clip_start))
    ow, oh = OUT_SIZES.get(aspect, OUT_SIZES["9:16"])
    samples = []
    if dynamic:
        try:
            found = detect_faces_per_frame(src_video, start=clip_start, end=clip_end)
            samples = [(t - clip_start, cx, cy) for t, cx, cy in found
                       if 0.0 <= t - clip_start <= dur]
        except Exception:
            samples = []
    runs = plan_reframe_runs(samples, dur, w, h, aspect)
    out_path = os.path.join(out_dir, f"clip_{idx}_reframed.mp4")
    if len(runs) == 1:
        t0, t1, rect = runs[0]
        encode_crop(src_video, clip_start + t0, clip_start + t1, out_path, rect, ow, oh)
        return out_path
    segs = []
    for i, (t0, t1, rect) in enumerate(runs):
        p = os.path.join(out_dir, f"_rf_{idx}_{i}.mp4")
        encode_crop(src_video, clip_start + t0, clip_start + t1, p, rect, ow, oh)
        segs.append(p)
    concat_copy(segs, out_path)
    for p in segs:
        try:
            os.remove(p)
        except OSError:
            pass
    return out_path


def crop_to_aspect(src, out_path, cx=0.5, cy=0.35, aspect="9:16"):
    """Kept for callers and tests. Crops a whole file to the target aspect."""
    info = probe(src)
    w, h = int(info["width"]), int(info["height"])
    rect = crop_rect(w, h, cx, cy, aspect)
    ow, oh = OUT_SIZES.get(aspect, OUT_SIZES["9:16"])
    vf = f"crop={rect[0]}:{rect[1]}:{rect[2]}:{rect[3]},scale={ow}:{oh}:flags=bilinear"
    run_ffmpeg(["-i", src, "-vf", vf, "-c:v", "libx264", "-preset", ENC_PRESET,
                "-crf", ENC_CRF, "-c:a", "aac", "-b:a", "128k", out_path])
    return out_path


def dynamic_reframe(src, out_path, aspect="9:16", segment_sec=1.0):
    """Kept for callers. Reframe a stand-alone clip with face tracking."""
    samples = detect_faces_per_frame(src)
    info = probe(src)
    w, h = int(info["width"]), int(info["height"])
    dur = float(info.get("duration", 0)) or 10.0
    runs = plan_reframe_runs(samples, dur, w, h, aspect)
    ow, oh = OUT_SIZES.get(aspect, OUT_SIZES["9:16"])
    if len(runs) == 1:
        encode_crop(src, runs[0][0], runs[0][1], out_path, runs[0][2], ow, oh)
        return out_path
    base = os.path.dirname(out_path) or "."
    segs = []
    for i, (t0, t1, rect) in enumerate(runs):
        p = os.path.join(base, f"_seg_{i}.mp4")
        encode_crop(src, t0, t1, p, rect, ow, oh)
        segs.append(p)
    concat_copy(segs, out_path)
    for p in segs:
        try:
            os.remove(p)
        except OSError:
            pass
    return out_path


def detect_silence(video_path, noise_db=-35, min_dur=0.4):
    """Return list of (start,end) silence intervals."""
    r = subprocess.run(
        ["ffmpeg", "-nostdin", "-i", video_path, "-vn", "-af",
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


def plan_keep_intervals(src, keep_lead=0.05):
    """Return (keeps, duration, changed). keeps are the speech parts to keep."""
    sils = detect_silence(src)
    info = probe(src)
    dur = float(info.get("duration", 0)) or 0
    cursor = 0.0
    keeps = []
    for s, e in sils:
        if s > cursor + 0.15:
            keeps.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < dur:
        keeps.append((cursor, dur))
    keeps = [(a, b) for a, b in keeps if b - a >= 0.15]
    if not sils or not keeps:
        return [], dur, False
    return keeps, dur, True


def map_time(t, keeps):
    """Map a time on the old timeline to the new timeline after silence cut."""
    new_t = 0.0
    for a, b in keeps:
        if t < a:
            return new_t
        if t <= b:
            return new_t + (t - a)
        new_t += (b - a)
    return new_t


def remove_silence_cut(src, out_path):
    """Cut silence segments and join the rest. Return (path, keeps, changed)."""
    keeps, dur, changed = plan_keep_intervals(src)
    if not changed:
        run_ffmpeg(["-i", src, "-c", "copy", out_path])
        return out_path, [], False
    base = os.path.dirname(out_path) or "."
    segs = []
    for i, (a, b) in enumerate(keeps):
        p = os.path.join(base, f"_ks_{i}.mp4")
        cut_segment(src, max(0.0, a), b, p)
        segs.append(p)
    if len(segs) == 1:
        try:
            os.replace(segs[0], out_path)
            return out_path, keeps, True
        except OSError:
            pass
    concat_copy(segs, out_path)
    for p in segs:
        try:
            os.remove(p)
        except OSError:
            pass
    return out_path, keeps, True


def remove_silence(src, out_path, keep_lead=0.05):
    """Kept for callers. Returns the new path."""
    path, _, _ = remove_silence_cut(src, out_path)
    return path


def clean_caption_text(text):
    toks = text.split()
    out = []
    for t in toks:
        low = t.lower().strip(".,!?")
        if low in FILLER_WORDS:
            continue
        out.append(t)
    s = " ".join(out)
    if s:
        s = s[0].upper() + s[1:]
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

    cleaned = []
    for w in words:
        if clean_word(w["word"]) in FILLER_WORDS:
            continue
        cleaned.append(w)
    if not cleaned:
        cleaned = words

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
            style_tag = r"{\rEmphasis}" if wd in emphasis else ""
            parts.append(f"{{\\k{dur_cs}}}{style_tag}{w['word']}")
        text = " ".join(parts)
        lines.append(f"Dialogue: 0,{fmt(start)},{fmt(end)},Default,,0,0,0,,{text}")

    if title:
        t_end = min(3.0, cleaned[-1]["end"] if cleaned else 3.0)
        lines.append(f"Dialogue: 1,0:00:00.00,{fmt(t_end)},Title,,0,0,0,,{title}")

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return out_path


def finish_clip(src, out_path, ass_path=None, normalize=False):
    """Last pass. Burn captions and normalize audio together in one encode."""
    args = ["-i", src]
    if ass_path:
        escaped = ass_path.replace("\\", "/").replace(":", "\\:")
        args += ["-vf", f"ass='{escaped}'",
                 "-c:v", "libx264", "-preset", ENC_PRESET, "-crf", ENC_CRF]
    else:
        args += ["-c:v", "copy"]
    if normalize:
        args += ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                 "-c:a", "aac", "-b:a", "128k"]
    else:
        args += ["-c:a", "copy"]
    args += ["-movflags", "+faststart", out_path]
    run_ffmpeg(args)
    return out_path


def burn_captions(src, ass_path, out_path):
    return finish_clip(src, out_path, ass_path=ass_path, normalize=False)


def normalize_audio(src, out_path):
    return finish_clip(src, out_path, ass_path=None, normalize=True)


def make_thumbnail(video_path, out_path, t=1.0):
    run_ffmpeg(["-ss", str(t), "-i", video_path, "-vframes", "1", "-q:v", "2", out_path])
    return out_path


def process_clip(src_video, clip, out_dir, idx, title=None, aspect="9:16",
                 remove_silence_flag=True, normalize=True, dynamic=True,
                 include_context=False, corrections="", brand_color=None,
                 captions=True, caption_size="normal"):
    os.makedirs(out_dir, exist_ok=True)
    base = clip["start"]
    corr_map = {}
    if corrections:
        for pair in corrections.split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                corr_map[k.strip().lower()] = v.strip()
    words = []
    for w in clip["words"]:
        wd = w["word"]
        low = wd.lower().strip(".,!?")
        if low in corr_map:
            wd = corr_map[low]
        words.append({"word": wd, "start": w["start"] - base,
                      "end": w["end"] - base, "prob": w.get("prob", 1)})

    # 1+2. cut from the source and crop/reframe in the same pass
    reframed = reframe_clip(src_video, clip["start"], clip["end"], aspect,
                            dynamic, out_dir, idx)

    # 3. silence removal. Move caption times to match the new timeline.
    if remove_silence_flag:
        silenced = os.path.join(out_dir, f"clip_{idx}_silenced.mp4")
        try:
            new_reframed, keeps, changed = remove_silence_cut(reframed, silenced)
            reframed = new_reframed
            if changed and keeps:
                moved = []
                for w in words:
                    s2 = map_time(w["start"], keeps)
                    e2 = map_time(w["end"], keeps)
                    if e2 <= s2:
                        e2 = s2 + 0.01
                    moved.append({"word": w["word"], "start": s2, "end": e2,
                                  "prob": w["prob"]})
                words = moved
        except Exception:
            pass

    # 4+5. captions and audio normalize in one final pass
    ass_path = os.path.join(out_dir, f"clip_{idx}.ass")
    final = os.path.join(out_dir, f"clip_{idx}_final.mp4")
    if captions:
        hook_title = title[:70] if title else None
        accent = "&H00FFFF00"
        if brand_color:
            hc = brand_color.lstrip("#")
            if len(hc) == 6:
                r, g, b = hc[0:2], hc[2:4], hc[4:6]
                accent = "&H00" + b + g + r
        make_ass(words, ass_path, title=hook_title, accent=accent,
                 big=(caption_size == "big"))
        finish_clip(reframed, final, ass_path=ass_path, normalize=normalize)
    elif normalize:
        finish_clip(reframed, final, ass_path=None, normalize=True)
    else:
        run_ffmpeg(["-i", reframed, "-c", "copy", "-movflags", "+faststart", final])

    # cleanup intermediates
    for fn in os.listdir(out_dir):
        if (fn.startswith(f"clip_{idx}_") or fn.startswith(f"_rf_{idx}_")
                or fn.startswith(f"_ks_")) \
                and fn != f"clip_{idx}_final.mp4" and not fn.endswith(".jpg"):
            try:
                os.remove(os.path.join(out_dir, fn))
            except OSError:
                pass
    try:
        os.remove(ass_path)
    except OSError:
        pass
    try:
        make_thumbnail(final, os.path.join(out_dir, f"clip_{idx}.jpg"), 1.0)
    except Exception:
        pass
    return final
