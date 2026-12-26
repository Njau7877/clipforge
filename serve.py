"""High-end web app for the automated clipping tool."""
import os, sys, uuid, json, html, threading, shutil, zipfile, time, subprocess, urllib.parse
from pathlib import Path
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.responses import JSONResponse, HTMLResponse, FileResponse, RedirectResponse
from starlette.requests import Request
import uvicorn
from analyze import find_clips, auto_params
from process import process_clip, probe, ASPECTS
from prompt_plan import parse_prompt, describe
import social

BASE_DIR = Path(__file__).parent
WORK_DIR = BASE_DIR / "work"
WORK_DIR.mkdir(exist_ok=True)
JOBS = {}
JOB_LOCK = threading.Lock()
PUBLIC_URL = os.environ.get("PUBLIC_URL", "https://clipforge-l2yx.onrender.com").rstrip("/")
MAX_ACTIVE_JOBS = 10
KEEP_FINISHED_JOBS_HOURS = 24.0
CLEAN_INTERVAL_SEC = 1200
HEAVY_LOCK = threading.Lock()
CLEANER_STARTED = False

def _env_int(name, default):
    try: return int(os.environ.get(name, str(default)))
    except Exception: return default

def upload_limit_bytes(): return max(1, _env_int("CLIPPER_MAX_UPLOAD_MB", 300)) * 1024 * 1024
def min_free_disk_bytes(): return max(0, _env_int("CLIPPER_MIN_FREE_MB", 150)) * 1024 * 1024
def disk_has_room(extra_bytes=0):
    try: free = shutil.disk_usage(str(WORK_DIR)).free
    except OSError: return True
    return free - extra_bytes >= min_free_disk_bytes()
def safe_name(name):
    base = Path(str(name or "")).name.strip()
    return base if base not in ("", ".", "..") else "input.mp4"
def clamp_int(value, default, lo, hi):
    try: n = int(value)
    except Exception: n = default
    return max(lo, min(hi, n))
def active_job_count():
    with JOB_LOCK: return sum(1 for j in JOBS.values() if j.get("status") not in ("done", "error"))
def prune_jobs(max_age_hours=KEEP_FINISHED_JOBS_HOURS):
    cutoff = time.time() - max_age_hours * 3600
    with JOB_LOCK:
        for jid in list(JOBS):
            job = JOBS[jid]
            if job.get("status") in ("done", "error") and not job.get("posting"):
                if float(job.get("created_at") or 0) < cutoff: JOBS.pop(jid, None)
def merge_posts(old, new):
    keys = {(r.get("index"), r.get("platform")) for r in new}
    kept = [r for r in (old or []) if (r.get("index"), r.get("platform")) not in keys]
    return kept + list(new)
def acquire_heavy(jid):
    if HEAVY_LOCK.acquire(blocking=False): return True
    update_job(jid, status="queued", message="Waiting for another job to finish...")
    HEAVY_LOCK.acquire()
    update_job(jid, status="queued", message="Starting now...")
    return True
def release_heavy():
    try: HEAVY_LOCK.release()
    except RuntimeError: pass
def start_cleaner():
    global CLEANER_STARTED
    if CLEANER_STARTED: return
    CLEANER_STARTED = True
    cleanup_old_work(); prune_jobs()
    def loop():
        while True:
            time.sleep(CLEAN_INTERVAL_SEC); cleanup_old_work(); prune_jobs()
    threading.Thread(target=loop, daemon=True).start()
def clip_public_url(jid, idx): return f"{PUBLIC_URL}/api/jobs/{jid}/clips/{idx}"
def connected_platforms(): return [p for p in social.PLATFORMS if social.get_connection(p)]
def resolve_targets(requested):
    connected = connected_platforms()
    if not requested: return connected
    out = []
    for t in requested:
        t = str(t).lower()
        if t in ("all", "connected"): out.extend(connected)
        elif t in social.PLATFORMS and t in connected: out.append(t)
    return list(dict.fromkeys(out))

def run_post(jid, clips, targets):
    results = []
    try:
        with JOB_LOCK:
            existing = {}
            for r in JOBS.get(jid, {}).get("posts", []):
                if r.get("ok"): existing[(r.get("index"), r.get("platform"))] = r
        for c in clips:
            for p in targets:
                already = existing.get((c["index"], p))
                if already: results.append(already); continue
                url = clip_public_url(jid, c["index"])
                r = social.post_to(p, c["path"], url, c.get("title") or "", c.get("description") or "", c.get("hashtags") or "", public=True)
                r["index"] = c["index"]; results.append(r)
                with JOB_LOCK:
                    if jid in JOBS: JOBS[jid]["posts"] = merge_posts(JOBS[jid].get("posts", []), results)
    finally:
        with JOB_LOCK:
            if jid in JOBS:
                JOBS[jid]["posts"] = merge_posts(JOBS[jid].get("posts", []), results)
                JOBS[jid]["posting"] = False

def gen_metadata(clip):
    text = clip.get("text", "")
    first = text.split(".")[0][:80] if text else "Clip"
    title = first if first else "Clip"
    toks = set(text.lower().split())
    tags = ["#shorts", "#viral"]
    for w in ("money", "secret", "hack", "fitness", "tech", "business", "mindset"):
        if w in toks: tags.append("#" + w)
    tags = list(dict.fromkeys(tags))[:8]
    desc = text[:200] + ("..." if len(text) > 200 else "")
    hooks = [title]
    if "?" in text: hooks.append(text.split("?")[0][:70] + "?")
    hooks.append("Here's why: " + (text.split(".")[0][:60] if text else "this matters"))
    hooks = list(dict.fromkeys([h for h in hooks if h]))[:3]
    return {"title": title, "description": desc, "hashtags": " ".join(tags), "hook_variants": hooks}

def update_job(jid, **kw):
    with JOB_LOCK:
        if jid in JOBS: JOBS[jid].update(kw)

def cleanup_old_work(max_age_hours=3.0):
    cutoff = time.time() - max_age_hours * 3600
    try:
        for d in WORK_DIR.iterdir():
            if not d.is_dir(): continue
            try:
                if d.stat().st_mtime >= cutoff: continue
                with JOB_LOCK:
                    job = JOBS.get(d.name)
                    if job and (job.get("status") not in ("done", "error") or job.get("posting")): continue
                shutil.rmtree(d, ignore_errors=True)
                with JOB_LOCK: JOBS.pop(d.name, None)
            except OSError: pass
    except OSError: pass

def cleanup_job_input(job_dir):
    try:
        for p in job_dir.iterdir():
            if p.is_file() and not p.name.startswith("clip"):
                try: p.unlink()
                except OSError: pass
    except OSError: pass

def run_transcribe_job(video_path, job_dir, jid):
    out_json = job_dir / "_transcript.json"
    err_log = job_dir / "_transcribe.log"
    worker = BASE_DIR / "transcribe_worker.py"
    timeout = _env_int("CLIPPER_TRANSCRIBE_TIMEOUT", 1500)
    expired = {"v": False}
    with open(err_log, "w", encoding="utf-8") as errf:
        proc = subprocess.Popen([sys.executable, str(worker), video_path, str(out_json)], cwd=str(BASE_DIR), stdout=subprocess.PIPE, stderr=errf, text=True)
        def _stop():
            expired["v"] = True
            try: proc.kill()
            except Exception: pass
        timer = threading.Timer(timeout, _stop); timer.daemon = True; timer.start()
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line: continue
                try: msg = json.loads(line)
                except Exception: continue
                if "p" in msg: update_job(jid, status="transcribing", progress=0.05 + float(msg["p"]) * 0.35)
            code = proc.wait()
        finally: timer.cancel()
    if expired["v"]:
        try: proc.kill()
        except Exception: pass
        raise RuntimeError("Transcription took too long and was stopped. Try a shorter video.")
    if code != 0:
        tail = ""
        try: tail = err_log.read_text(encoding="utf-8")[-300:]
        except OSError: pass
        raise RuntimeError("Transcription failed. " + tail)
    data = json.loads(out_json.read_text(encoding="utf-8"))
    for p in (out_json, err_log):
        try: p.unlink()
        except OSError: pass
    return data.get("segments", []), data.get("duration", 0.0), data.get("language")

def detect_scenes_worker(video_path):
    worker = BASE_DIR / "cv_worker.py"
    r = subprocess.run([sys.executable, str(worker), "scenes", video_path], cwd=str(BASE_DIR), capture_output=True, text=True, timeout=900)
    if r.returncode != 0: raise RuntimeError((r.stderr or "scene worker failed")[-300:])
    return json.loads(r.stdout or "[]")

def run_pipeline(jid, video_path, duration, count, title, aspect, remove_silence, normalize, dynamic, auto, include_context, corrections, brand_color, captions=True, caption_size="normal", focus="", overrides=None, fill="crop", quality="720", caption_pos="bottom", autopost=False, post_targets=None, zoom="none", motion=False, transition="none", color_grade="none", caption_style="default", meme_style=False, broll_path=None):
    job_dir = WORK_DIR / jid; job_dir.mkdir(exist_ok=True)
    overrides = overrides or {}
    try:
        acquire_heavy(jid)
        try:
            update_job(jid, status="transcribing", progress=0.05, message="Transcribing audio...")
            segments, dur, lang = run_transcribe_job(video_path, job_dir, jid)
        finally: release_heavy()
        update_job(jid, language=lang)
        if not segments:
            update_job(jid, status="error", progress=1.0, message="No speech was found in this video. Try a video with talking.")
            cleanup_job_input(job_dir); return
        auto_note = None
        if auto:
            try:
                ap = auto_params(segments, dur)
                duration = ap["duration"]; count = ap["count"]; aspect = ap["aspect"]
                remove_silence = ap["remove_silence"]; normalize = ap["normalize"]; dynamic = ap["dynamic"]
                auto_note = f"Auto: {duration}s clips, {count} of them, {aspect}."
            except Exception: pass
        duration = overrides.get("duration", duration); count = overrides.get("count", count); aspect = overrides.get("aspect", aspect)
        remove_silence = overrides.get("remove_silence", remove_silence); normalize = overrides.get("normalize", normalize); dynamic = overrides.get("dynamic", dynamic)
        include_context = overrides.get("include_context", include_context); captions = overrides.get("captions", captions); caption_size = overrides.get("caption_size", caption_size)
        focus = overrides.get("focus", focus); title = overrides.get("title", title); brand_color = overrides.get("brand_color", brand_color)
        fill = overrides.get("fill", fill); quality = overrides.get("quality", quality); caption_pos = overrides.get("caption_pos", caption_pos)
        zoom = overrides.get("zoom", zoom); motion = overrides.get("motion", motion); transition = overrides.get("transition", transition)
        color_grade = overrides.get("color_grade", color_grade); caption_style = overrides.get("caption_style", caption_style); meme_style = overrides.get("meme_style", meme_style)
        update_job(jid, plan=describe({"count": count, "duration": duration, "aspect": aspect, "captions": captions, "caption_size": caption_size, "remove_silence": remove_silence, "normalize": normalize, "dynamic": dynamic, "include_context": include_context, "fill": fill, "quality": quality, "caption_pos": caption_pos, "zoom": zoom, "motion": motion, "transition": transition, "color_grade": color_grade, "caption_style": caption_style, "meme_style": meme_style, "autopost": autopost, "post_targets": post_targets, "focus": focus, "title": title, "brand_color": brand_color}), auto_note=auto_note)
        update_job(jid, status="analyzing", progress=0.45, message=auto_note or "Scoring highlights...")
        try: scenes = detect_scenes_worker(video_path)
        except Exception: scenes = None
        clips = find_clips(segments, duration=duration, count=count, scenes=scenes, context_sec=4.0 if include_context else 0.0, focus=focus)
        if not clips:
            update_job(jid, status="error", progress=1.0, message="No clips found."); cleanup_job_input(job_dir); return
        update_job(jid, status="review", progress=0.5, message=f"Review {len(clips)} candidates. Approve or drop each.", candidates=[{"index": c["index"], "start": c["start"], "end": c["end"], "score": c["score"], "text": c["text"][:200], "reasons": c.get("reasons", []), "context_text": c.get("context_text", "")} for c in clips])
        with JOB_LOCK:
            JOBS[jid]["_clips"] = clips
            JOBS[jid]["_params"] = {"video_path": video_path, "title": title, "aspect": aspect, "remove_silence": remove_silence, "normalize": normalize, "dynamic": dynamic, "include_context": include_context, "corrections": corrections, "brand_color": brand_color, "captions": captions, "caption_size": caption_size, "fill": fill, "quality": quality, "caption_pos": caption_pos, "zoom": zoom, "motion": motion, "transition": transition, "color_grade": color_grade, "caption_style": caption_style, "meme_style": meme_style, "broll_path": broll_path}
            JOBS[jid]["_review_event"] = threading.Event()
        JOBS[jid]["_review_event"].wait()
        with JOB_LOCK:
            approved = JOBS[jid].get("approved", [c["index"] for c in clips])
            params = JOBS[jid]["_params"]
            clips_to_process = [c for c in JOBS[jid]["_clips"] if c["index"] in approved]
        if not clips_to_process:
            update_job(jid, status="error", progress=1.0, message="No clips approved."); cleanup_job_input(job_dir); return
        update_job(jid, status="processing", progress=0.55, message=f"Cutting {len(clips_to_process)} clips...")
        out_dir = (WORK_DIR / jid / "clips"); out_dir.mkdir(exist_ok=True)
        done = [None] * len(clips_to_process)
        def worker(i, c):
            update_job(jid, progress=0.55 + (i / len(clips_to_process)) * 0.4, message=f"Processing clip {i+1}/{len(clips_to_process)}...")
            final = process_clip(params["video_path"], c, str(out_dir), c["index"], title=params["title"], aspect=params["aspect"], remove_silence_flag=params["remove_silence"], normalize=params["normalize"], dynamic=params["dynamic"], include_context=params["include_context"], corrections=params["corrections"], brand_color=params["brand_color"], captions=params["captions"], caption_size=params["caption_size"], fill=params["fill"], quality=params["quality"], caption_pos=params["caption_pos"], zoom=params.get("zoom", "none"), motion=params.get("motion", False), transition=params.get("transition", "none"), color_grade=params.get("color_grade", "none"), caption_style=params.get("caption_style", "default"), meme_style=params.get("meme_style", False), broll_path=params.get("broll_path"))
            thumb = str(out_dir / ("clip_%d.jpg" % c["index"]))
            if not os.path.exists(thumb): thumb = None
            meta = gen_metadata(c)
            if params.get("title"): meta["title"] = params["title"][:100]; meta["hook_variants"] = [meta["title"]] + [h for h in meta["hook_variants"] if h != meta["title"]]
            return {"index": c["index"], "path": final, "thumb": thumb, "start": c["start"], "end": c["end"], "score": c["score"], "title": meta["title"], "description": meta["description"], "hashtags": meta["hashtags"], "hook_variants": meta["hook_variants"]}
        from concurrent.futures import ThreadPoolExecutor
        acquire_heavy(jid)
        try:
            with ThreadPoolExecutor(max_workers=1) as ex:
                futures = [ex.submit(worker, i, c) for i, c in enumerate(clips_to_process)]
                for i, f in enumerate(futures): done[i] = f.result()
        finally: release_heavy()
        done = [d for d in done if d]
        update_job(jid, status="done", progress=1.0, message="Done.", done=done, clip_count=len(done))
        if autopost:
            targets = resolve_targets(post_targets)
            if not targets: update_job(jid, post_note="No platform is connected yet. Connect one above, then press Post on a clip.")
            else:
                with JOB_LOCK: JOBS[jid]["posting"] = True
                threading.Thread(target=run_post, args=(jid, done, targets), daemon=True).start()
        with JOB_LOCK:
            for k in ("_clips", "_params", "_review_event", "approved", "candidates"): JOBS[jid].pop(k, None)
        cleanup_job_input(job_dir); cleanup_old_work(); return
    except Exception as e:
        update_job(jid, status="error", progress=1.0, message=str(e)[:300]); cleanup_job_input(job_dir)
        with JOB_LOCK:
            for k in ("_clips", "_params", "_review_event", "approved", "candidates"): JOBS[jid].pop(k, None)

async def create_job(request):
    cleanup_old_work(); prune_jobs()
    if active_job_count() >= MAX_ACTIVE_JOBS: return JSONResponse({"error": "ClipForge is busy right now. Wait a few minutes and try again."}, status_code=429)
    form = await request.form()
    auto = form.get("auto") == "on"; include_context = form.get("include_context") == "on"
    duration = clamp_int(form.get("duration", 30), 30, 5, 180); count = clamp_int(form.get("count", 5), 5, 1, 10)
    title = (form.get("title", "") or "").strip()[:100] or None; aspect = form.get("aspect", "9:16")
    remove_silence = form.get("remove_silence") == "on"; normalize = form.get("normalize") == "on"; dynamic = form.get("dynamic") == "on"
    captions = form.get("captions") == "on"; caption_size = "big" if form.get("big_captions") == "on" else "normal"
    corrections = form.get("corrections", "").strip(); brand_color = form.get("brand_color", "").strip() or None
    prompt = form.get("prompt", "").strip(); overrides = parse_prompt(prompt)
    duration = clamp_int(overrides.get("duration", duration), duration, 5, 180); count = clamp_int(overrides.get("count", count), count, 1, 10)
    aspect = overrides.get("aspect", aspect)
    if aspect not in ASPECTS: aspect = "9:16"
    remove_silence = overrides.get("remove_silence", remove_silence); normalize = overrides.get("normalize", normalize); dynamic = overrides.get("dynamic", dynamic)
    include_context = overrides.get("include_context", include_context); captions = overrides.get("captions", captions); caption_size = overrides.get("caption_size", caption_size)
    title = overrides.get("title", title)
    if title: title = str(title)[:100]
    brand_color = overrides.get("brand_color", brand_color)
    if brand_color and not (str(brand_color).startswith("#") and len(str(brand_color)) == 7): brand_color = None
    focus = overrides.get("focus", "")
    fill = overrides.get("fill", form.get("fill", "crop")); quality = overrides.get("quality", form.get("quality", "720"))
    caption_pos = overrides.get("caption_pos", form.get("caption_pos", "bottom"))
    fill = fill if fill in ("crop", "blur") else "crop"; quality = str(quality) if str(quality) in ("720", "1080") else "720"; caption_pos = caption_pos if caption_pos in ("bottom", "middle", "top") else "bottom"
    zoom = overrides.get("zoom", form.get("zoom", "none")); zoom = zoom if zoom in ("none", "hook", "pulse") else "none"
    motion = (form.get("motion") == "on") or (overrides.get("motion") is True)
    if overrides.get("motion") is False: motion = False
    transition = overrides.get("transition", form.get("transition", "none")); transition = transition if transition in ("none", "fade") else "none"
    color_grade = overrides.get("color_grade", form.get("color_grade", "none")); color_grade = color_grade if color_grade in ("none", "vibrant", "cinematic", "warm") else "none"
    caption_style = overrides.get("caption_style", form.get("caption_style", "default")); caption_style = caption_style if caption_style in ("default", "meme", "neon", "minimal") else "default"
    meme_style = (form.get("meme_style") == "on") or (overrides.get("meme_style") is True)
    autopost = (form.get("autopost") == "on") or (overrides.get("autopost") is True)
    if overrides.get("autopost") is False: autopost = False
    post_targets = overrides.get("post_targets") or ["all"]
    url = form.get("url", "").strip(); upload = form.get("file"); broll_upload = form.get("broll")
    jid = uuid.uuid4().hex[:12]; job_dir = WORK_DIR / jid; job_dir.mkdir(exist_ok=True)
    video_path = None
    if upload and getattr(upload, "filename", None):
        if not disk_has_room(): shutil.rmtree(job_dir, ignore_errors=True); return JSONResponse({"error": "The server is low on disk space. Try again later."}, status_code=507)
        video_path = str(job_dir / safe_name(upload.filename)); total = 0; limit = upload_limit_bytes(); too_big = False
        with open(video_path, "wb") as f:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk: break
                total += len(chunk)
                if total > limit: too_big = True; break
                f.write(chunk)
        if too_big: shutil.rmtree(job_dir, ignore_errors=True); return JSONResponse({"error": f"That file is too large. The limit is {limit // (1024 * 1024)} MB."}, status_code=413)
        if total == 0: shutil.rmtree(job_dir, ignore_errors=True); return JSONResponse({"error": "The file is empty."}, status_code=400)
    elif url:
        if urllib.parse.urlparse(url).scheme not in ("http", "https"): shutil.rmtree(job_dir, ignore_errors=True); return JSONResponse({"error": "Paste a full link that starts with http:// or https://."}, status_code=400)
        video_path = str(job_dir / "input.mp4")
        try:
            dl_cmd = ["yt-dlp", "--no-playlist", "-f", "best[ext=mp4]/best", "-o", video_path, url]
            proxy = os.environ.get("CLIPPER_PROXY_URL") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
            if proxy: dl_cmd[1:1] = ["--proxy", proxy]
            subprocess.run(dl_cmd, check=True, capture_output=True, timeout=600)
        except Exception: shutil.rmtree(job_dir, ignore_errors=True); return JSONResponse({"error": "Could not get the video from that link. Check the link and try again."}, status_code=400)
    else:
        shutil.rmtree(job_dir, ignore_errors=True); return JSONResponse({"error": "no input"}, status_code=400)
    try:
        info = probe(video_path); ok_video = int(info.get("width", 0)) > 0 and int(info.get("height", 0)) > 0
    except Exception: ok_video = False
    if not ok_video: shutil.rmtree(job_dir, ignore_errors=True); return JSONResponse({"error": "This file is not a playable video."}, status_code=400)
    broll_path = None
    if broll_upload and getattr(broll_upload, "filename", None):
        bp = str(job_dir / ("broll_" + safe_name(broll_upload.filename))); total = 0
        with open(bp, "wb") as f:
            while True:
                chunk = await broll_upload.read(1024 * 1024)
                if not chunk: break
                total += len(chunk); f.write(chunk)
        if total > 0: broll_path = bp
    with JOB_LOCK:
        JOBS[jid] = {"id": jid, "status": "queued", "progress": 0.0, "message": "Queued.", "clips": [], "done": [], "clip_count": 0, "posting": False, "posts": [], "post_note": None, "created_at": time.time(), "prompt": prompt or None, "plan": describe(overrides)}
    threading.Thread(target=run_pipeline, args=(jid, video_path, duration, count, title, aspect, remove_silence, normalize, dynamic, auto, include_context, corrections, brand_color, captions, caption_size, focus, overrides, fill, quality, caption_pos, autopost, post_targets, zoom, motion, transition, color_grade, caption_style, meme_style, broll_path), daemon=True).start()
    return JSONResponse({"job_id": jid})

async def job_status(request):
    jid = request.path_params["jid"]
    with JOB_LOCK: job = JOBS.get(jid)
    if not job: return JSONResponse({"error": "not found"}, status_code=404)
    internal = {"_clips", "_params", "_review_event", "approved"}
    safe = {k: v for k, v in job.items() if k != "done" and k not in internal}
    if "done" in job: safe["done"] = [{"index": d["index"], "start": d["start"], "end": d["end"], "score": d["score"], "thumb": d.get("thumb"), "title": d.get("title"), "description": d.get("description"), "hashtags": d.get("hashtags"), "hook_variants": d.get("hook_variants")} for d in job["done"]]
    return JSONResponse(safe)

async def submit_review(request):
    jid = request.path_params["jid"]
    with JOB_LOCK: job = JOBS.get(jid)
    if not job or job.get("status") != "review": return JSONResponse({"error": "not in review"}, status_code=400)
    try: data = await request.json()
    except Exception: data = {}
    approved = data.get("approved", [])
    with JOB_LOCK: JOBS[jid]["approved"] = [int(x) for x in approved]; ev = JOBS[jid].get("_review_event")
    if ev: ev.set()
    return JSONResponse({"ok": True})

async def download_thumb(request):
    jid = request.path_params["jid"]; idx = request.path_params["idx"]
    with JOB_LOCK: job = JOBS.get(jid)
    if not job or job.get("status") != "done": return JSONResponse({"error": "not ready"}, status_code=404)
    for d in job.get("done", []):
        if str(d["index"]) == str(idx) and d.get("thumb") and os.path.exists(d["thumb"]): return FileResponse(d["thumb"], media_type="image/jpeg")
    return JSONResponse({"error": "not found"}, status_code=404)

async def download_clip(request):
    jid = request.path_params["jid"]; idx = request.path_params["idx"]
    with JOB_LOCK: job = JOBS.get(jid)
    if not job or job.get("status") != "done": return JSONResponse({"error": "not ready"}, status_code=404)
    for d in job.get("done", []):
        if str(d["index"]) == str(idx) and os.path.exists(d["path"]): return FileResponse(d["path"], filename=f"clip_{idx}.mp4", media_type="video/mp4")
    return JSONResponse({"error": "clip not found"}, status_code=404)

async def download_zip(request):
    jid = request.path_params["jid"]
    with JOB_LOCK: job = JOBS.get(jid)
    if not job or job.get("status") != "done": return JSONResponse({"error": "not ready"}, status_code=404)
    job_dir = WORK_DIR / jid; zip_path = job_dir / "clips.zip"
    try:
        if not zip_path.exists():
            with zipfile.ZipFile(zip_path, "w") as z:
                for d in job.get("done", []): z.write(d["path"], arcname=f"clip_{d['index']}.mp4")
    except OSError: return JSONResponse({"error": "Clips are no longer on disk. Make a new job."}, status_code=404)
    return FileResponse(str(zip_path), filename="clips.zip", media_type="application/zip")

async def preview_plan(request):
    try: data = await request.json()
    except Exception: data = {}
    p = parse_prompt(str(data.get("prompt", "")))
    return JSONResponse({"params": p, "summary": describe(p)})

async def healthz(request): return JSONResponse({"status": "ok"})
async def readyz(request): return JSONResponse({"status": "ready"})
async def version(request): return JSONResponse({"name": "clipper", "version": "1.6.0"})
async def connections(request): return JSONResponse({"platforms": social.connection_status(), "public_url": PUBLIC_URL})

def request_base(request):
    env = os.environ.get("PUBLIC_URL", "").strip()
    return env.rstrip("/") if env else str(request.base_url).rstrip("/")

async def connect_platform(request):
    platform = request.path_params["platform"]
    if platform not in social.PLATFORMS: return JSONResponse({"error": "unknown platform"}, status_code=404)
    try: url = social.auth_url(platform, request_base(request))
    except social.SocialError as e: return JSONResponse({"error": str(e)}, status_code=400)
    return RedirectResponse(url, status_code=302)

async def oauth_callback(request):
    platform = request.path_params["platform"]; params = request.query_params
    if params.get("error"):
        msg = params.get("error_description") or params.get("error")
        return HTMLResponse(f"<h3>Connection cancelled.</h3><p>{html.escape(str(msg))}</p><p><a href='/'>Back to ClipForge</a></p>", status_code=400)
    code = params.get("code"); state = params.get("state")
    if not code or not state: return HTMLResponse("<h3>Missing sign-in code.</h3><p><a href='/'>Back to ClipForge</a></p>", status_code=400)
    try: got = social.exchange_code(platform, code, state)
    except social.SocialError as e: return HTMLResponse(f"<h3>Could not connect.</h3><p>{html.escape(str(e))}</p><p><a href='/'>Back to ClipForge</a></p>", status_code=400)
    names = ", ".join(social.LABELS.get(p, p) for p in got)
    return RedirectResponse("/?connected=" + urllib.parse.quote(names), status_code=303)

async def disconnect_platform(request):
    platform = request.path_params["platform"]
    if platform not in social.PLATFORMS: return JSONResponse({"error": "unknown platform"}, status_code=404)
    social.drop_connection(platform); return JSONResponse({"ok": True})

async def post_clips(request):
    jid = request.path_params["jid"]
    with JOB_LOCK:
        job = JOBS.get(jid)
        if not job or job.get("status") != "done": return JSONResponse({"error": "not ready"}, status_code=400)
        if job.get("posting"): return JSONResponse({"error": "Posting is already running."}, status_code=409)
        done = list(job.get("done", []))
    try: data = await request.json()
    except Exception: data = {}
    idx = data.get("index")
    if idx is None: clips = done
    else:
        clips = [c for c in done if str(c["index"]) == str(idx)]
        if not clips: return JSONResponse({"error": "clip not found"}, status_code=404)
    requested = data.get("platforms"); targets = resolve_targets(requested) if requested else connected_platforms()
    if not targets: return JSONResponse({"error": "No platform is connected yet."}, status_code=400)
    posted_idx = {c["index"] for c in clips}
    with JOB_LOCK:
        JOBS[jid]["posting"] = True
        JOBS[jid]["posts"] = [r for r in JOBS[jid].get("posts", []) if r.get("ok") or r.get("index") not in posted_idx]
        JOBS[jid]["post_note"] = None
    threading.Thread(target=run_post, args=(jid, clips, targets), daemon=True).start()
    return JSONResponse({"ok": True, "started": True, "platforms": targets, "clips": [c["index"] for c in clips]})

async def list_accounts(request):
    out = {}
    for p in social.PLATFORMS: out[p] = social.list_accounts(p)
    return JSONResponse({"accounts": out})

async def switch_account(request):
    platform = request.path_params["platform"]
    if platform not in social.PLATFORMS: return JSONResponse({"error": "unknown platform"}, status_code=404)
    try: data = await request.json()
    except Exception: data = {}
    name = data.get("name") or request.query_params.get("name")
    if not name: return JSONResponse({"error": "name required"}, status_code=400)
    ok = social.switch_account(platform, name)
    if not ok: return JSONResponse({"error": "account not found"}, status_code=404)
    return JSONResponse({"ok": True})

async def remove_account(request):
    platform = request.path_params["platform"]; name = request.path_params["name"]
    if platform not in social.PLATFORMS: return JSONResponse({"error": "unknown platform"}, status_code=404)
    ok = social.remove_account(platform, name); return JSONResponse({"ok": ok})

async def schedule_post(request):
    jid = request.path_params["jid"]
    with JOB_LOCK:
        job = JOBS.get(jid)
        if not job or job.get("status") != "done": return JSONResponse({"error": "not ready"}, status_code=400)
    try: data = await request.json()
    except Exception: data = {}
    idx = data.get("index"); platforms = data.get("platforms") or ["all"]; run_at = data.get("run_at")
    if run_at is None:
        minutes = data.get("in_minutes", 10)
        try: minutes = float(minutes)
        except Exception: minutes = 10.0
        run_at = time.time() + minutes * 60
    else:
        try: run_at = float(run_at)
        except Exception:
            try:
                import datetime; run_at = datetime.datetime.fromisoformat(str(run_at)).timestamp()
            except Exception: run_at = time.time() + 600
    sid = add_schedule(jid, idx, platforms, run_at); return JSONResponse({"ok": True, "schedule_id": sid, "run_at": run_at})

async def list_scheduled(request): return JSONResponse({"schedules": list_schedules()})
async def cancel_scheduled(request):
    sid = request.path_params["sid"]; ok = cancel_schedule(sid); return JSONResponse({"ok": ok})
async def index(request): return HTMLResponse(INDEX_HTML)

INDEX_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ClipForge</title><style>body{font-family:sans-serif;background:#0a0e17;color:#e5e7eb;margin:0;padding:24px}.wrap{max-width:900px;margin:0 auto}.card{background:#151c2c;border:1px solid #1f2937;border-radius:16px;padding:24px;margin-bottom:16px}label{display:block;font-size:12px;color:#9ca3af;margin-bottom:6px;text-transform:uppercase}input,select,textarea{width:100%;background:#111827;border:1px solid #1f2937;color:#e5e7eb;padding:10px;border-radius:8px;margin-bottom:12px;font-size:14px}.btn{background:#22d3ee;color:#0a0e17;border:none;padding:12px 24px;border-radius:10px;font-size:14px;font-weight:700;cursor:pointer;width:100%}.row{display:grid;grid-template-columns:1fr 1fr;gap:12px}.chips{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}.chip{font-size:11px;padding:4px 10px;border-radius:999px;background:rgba(34,211,238,.1);border:1px solid rgba(34,211,238,.3);color:#22d3ee}.log{font-size:12px;color:#9ca3af;margin:8px 0}.clips .clip{background:#111827;border:1px solid #1f2937;border-radius:10px;padding:12px;margin-bottom:8px}</style></head><body><div class="wrap"><h1>ClipForge</h1><div class="card"><form id="form"><div><label>Tell ClipForge what you want</label><textarea name="prompt" id="prompt" rows="2" placeholder="3 short clips for TikTok with big captions"></textarea><button type="button" id="applyPrompt" class="btn" style="width:auto;margin-bottom:8px">Apply to settings</button><div class="chips" id="plan"></div></div><div><label>Video file</label><input type="file" name="file" accept="video/*"></div><div><label>Or URL</label><input type="url" name="url" placeholder="https://..."></div><div class="row"><div><label>Clip length</label><select name="duration"><option value="15">15</option><option value="30" selected>30</option><option value="45">45</option></select></div><div><label>Number of clips</label><select name="count"><option value="3">3</option><option value="5" selected>5</option></select></div></div><div class="row"><div><label>Aspect</label><select name="aspect"><option value="9:16" selected>9:16</option><option value="1:1">1:1</option><option value="16:9">16:9</option></select></div><div><label>Hook title</label><input type="text" name="title"></div></div><div class="row"><div><label>Zoom effect</label><select name="zoom"><option value="none" selected>None</option><option value="hook">Hook zoom</option><option value="pulse">Pulse zoom</option></select></div><div><label>Color grade</label><select name="color_grade"><option value="none" selected>None</option><option value="vibrant">Vibrant</option><option value="cinematic">Cinematic</option><option value="warm">Warm</option></select></div></div><div class="row"><div><label>Caption style</label><select name="caption_style"><option value="default" selected>Default</option><option value="meme">Meme</option><option value="neon">Neon</option><option value="minimal">Minimal</option></select></div><div><label>Transitions</label><select name="transition"><option value="none" selected>None</option><option value="fade">Fade in/out</option></select></div></div><div><label><input type="checkbox" name="motion" style="width:auto"> Motion graphics</label><label><input type="checkbox" name="meme_style" style="width:auto"> Meme style</label><label><input type="checkbox" name="captions" checked style="width:auto"> Captions</label><label><input type="checkbox" name="auto" checked style="width:auto"> Auto</label><label><input type="checkbox" name="dynamic" checked style="width:auto"> Dynamic reframe</label><label><input type="checkbox" name="remove_silence" checked style="width:auto"> Remove silence</label><label><input type="checkbox" name="normalize" checked style="width:auto"> Normalize audio</label></div><div><label>B-roll (optional)</label><input type="file" name="broll" accept="video/*,image/*"></div><button class="btn" type="submit">Forge clips</button></form><div class="log" id="log">Idle.</div><div class="progress" style="height:6px;background:#111827;border-radius:999px;overflow:hidden;margin:8px 0"><div class="bar" id="bar" style="height:100%;background:#22d3ee;width:0%"></div></div><div class="clips" id="clips"></div></div></div><script>
const form=document.getElementById('form');const promptEl=document.getElementById('prompt');const planBox=document.getElementById('plan');
document.getElementById('applyPrompt').onclick=async()=>{const text=promptEl.value.trim();if(!text)return;const r=await fetch('/api/plan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({prompt:text})});const j=await r.json();if(j.summary)planBox.innerHTML=j.summary.map(t=>'<span class="chip">'+t+'</span>').join('');};
form.addEventListener('submit',async e=>{e.preventDefault();const btn=form.querySelector('button[type=submit]');btn.disabled=true;const fd=new FormData(form);document.getElementById('log').textContent='Uploading...';const r=await fetch('/api/jobs',{method:'POST',body:fd});const j=await r.json();if(j.error){document.getElementById('log').textContent=j.error;btn.disabled=false;return;}const id=j.job_id;let rendered=false;const poll=setInterval(async()=>{const s=await (await fetch('/api/jobs/'+id)).json();document.getElementById('bar').style.width=(s.progress*100)+'%';document.getElementById('log').textContent=s.message||s.status;if(s.status==='done'){if(!rendered){rendered=true;const box=document.getElementById('clips');box.innerHTML='';(s.done||[]).forEach(c=>{const d=document.createElement('div');d.className='clip';d.innerHTML='<b>Clip '+c.index+'</b> '+c.start+'s-'+c.end+'s <a href="/api/jobs/'+id+'/clips/'+c.index+'">Download</a>';box.appendChild(d);});}clearInterval(poll);btn.disabled=false;}else if(s.status==='error'){clearInterval(poll);document.getElementById('log').textContent='Error: '+s.message;btn.disabled=false;}},1500);});
</script></body></html>"""

start_cleaner()

SCHEDULE_FILE = BASE_DIR / "data" / "schedules.json"
SCHEDULES = {}; SCHED_LOCK = threading.Lock(); SCHEDULER_STARTED = False
def _load_schedules():
    global SCHEDULES
    try:
        SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict): SCHEDULES = data
    except Exception: SCHEDULES = {}
def _save_schedules():
    try:
        SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SCHEDULE_FILE.with_suffix(".tmp"); tmp.write_text(json.dumps(SCHEDULES, indent=1), encoding="utf-8"); os.replace(tmp, SCHEDULE_FILE)
    except OSError: pass
def add_schedule(jid, idx, platforms, run_at):
    sid = uuid.uuid4().hex[:10]
    with SCHED_LOCK:
        SCHEDULES[sid] = {"id": sid, "job_id": jid, "index": idx, "platforms": list(platforms), "run_at": float(run_at), "done": False, "created_at": time.time()}; _save_schedules()
    return sid
def cancel_schedule(sid):
    with SCHED_LOCK:
        if sid in SCHEDULES: SCHEDULES.pop(sid, None); _save_schedules(); return True
    return False
def list_schedules():
    with SCHED_LOCK: return [dict(v) for v in SCHEDULES.values()]
def start_scheduler():
    global SCHEDULER_STARTED
    if SCHEDULER_STARTED: return
    SCHEDULER_STARTED = True; _load_schedules()
    def loop():
        while True:
            now = time.time(); due = []
            with SCHED_LOCK:
                for sid, s in list(SCHEDULES.items()):
                    if not s.get("done") and float(s.get("run_at", 0)) <= now: due.append((sid, dict(s)))
            for sid, s in due:
                jid = s["job_id"]
                with JOB_LOCK:
                    job = JOBS.get(jid)
                    if not job or job.get("status") != "done" or job.get("posting"): continue
                    done_clips = list(job.get("done", [])); idx = s.get("index")
                    clips = done_clips if idx is None else [c for c in done_clips if str(c["index"]) == str(idx)]
                    if not clips: continue
                    targets = resolve_targets(s.get("platforms"))
                    if not targets: continue
                    JOBS[jid]["posting"] = True
                    JOBS[jid]["posts"] = [r for r in JOBS[jid].get("posts", []) if r.get("ok") or r.get("index") not in {c["index"] for c in clips}]
                threading.Thread(target=run_post, args=(jid, clips, targets), daemon=True).start()
                with SCHED_LOCK:
                    if sid in SCHEDULES: SCHEDULES[sid]["done"] = True; _save_schedules()
            time.sleep(30)
    threading.Thread(target=loop, daemon=True).start()
start_scheduler()

routes = [
    Route("/", index), Route("/api/jobs", create_job, methods=["POST"]), Route("/api/plan", preview_plan, methods=["POST"]),
    Route("/api/jobs/{jid}", job_status), Route("/api/jobs/{jid}/review", submit_review, methods=["POST"]),
    Route("/api/jobs/{jid}/clips/{idx}", download_clip), Route("/api/jobs/{jid}/thumbs/{idx}", download_thumb),
    Route("/api/jobs/{jid}/zip", download_zip), Route("/api/connections", connections),
    Route("/api/connections/{platform}", disconnect_platform, methods=["DELETE"]), Route("/api/jobs/{jid}/post", post_clips, methods=["POST"]),
    Route("/api/jobs/{jid}/schedule", schedule_post, methods=["POST"]), Route("/api/scheduled", list_scheduled),
    Route("/api/scheduled/{sid}", cancel_scheduled, methods=["DELETE"]), Route("/api/accounts", list_accounts),
    Route("/api/accounts/{platform}/switch", switch_account, methods=["POST"]), Route("/api/accounts/{platform}/{name}", remove_account, methods=["DELETE"]),
    Route("/connect/{platform}", connect_platform), Route("/oauth/{platform}/callback", oauth_callback),
    Route("/healthz", healthz), Route("/readyz", readyz), Route("/version", version),
]
app = Starlette(routes=routes)
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
