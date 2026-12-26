"""High-end web app for the automated clipping tool."""
import os
import sys
import uuid
import json
import html
import threading
import shutil
import zipfile
import time
import subprocess
import urllib.parse
from pathlib import Path

from starlette.applications import Starlette
from starlette.routing import Route, Mount
from starlette.responses import JSONResponse, HTMLResponse, FileResponse, RedirectResponse
from starlette.staticfiles import StaticFiles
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
    try:
        return int(os.environ.get(name, str(default)))
    except Exception:
        return default


def upload_limit_bytes():
    return max(1, _env_int("CLIPPER_MAX_UPLOAD_MB", 300)) * 1024 * 1024


def min_free_disk_bytes():
    return max(0, _env_int("CLIPPER_MIN_FREE_MB", 150)) * 1024 * 1024


def disk_has_room(extra_bytes=0):
    try:
        free = shutil.disk_usage(str(WORK_DIR)).free
    except OSError:
        return True
    return free - extra_bytes >= min_free_disk_bytes()


def safe_name(name):
    """Keep only the base file name so an upload cannot write outside its folder."""
    base = Path(str(name or "")).name.strip()
    return base if base not in ("", ".", "..") else "input.mp4"


def clamp_int(value, default, lo, hi):
    try:
        n = int(value)
    except Exception:
        n = default
    return max(lo, min(hi, n))


def active_job_count():
    with JOB_LOCK:
        return sum(1 for j in JOBS.values() if j.get("status") not in ("done", "error"))


def prune_jobs(max_age_hours=KEEP_FINISHED_JOBS_HOURS):
    """Forget old finished jobs so memory and the job list stay small."""
    cutoff = time.time() - max_age_hours * 3600
    with JOB_LOCK:
        for jid in list(JOBS):
            job = JOBS[jid]
            if job.get("status") in ("done", "error") and not job.get("posting"):
                if float(job.get("created_at") or 0) < cutoff:
                    JOBS.pop(jid, None)


def merge_posts(old, new):
    """Combine earlier post results with new ones. New results win for the same clip and platform."""
    keys = {(r.get("index"), r.get("platform")) for r in new}
    kept = [r for r in (old or []) if (r.get("index"), r.get("platform")) not in keys]
    return kept + list(new)


def acquire_heavy(jid):
    """Only one heavy job step at a time keeps memory safe on 512 MB hosts."""
    if HEAVY_LOCK.acquire(blocking=False):
        return True
    update_job(jid, status="queued", message="Waiting for another job to finish...")
    HEAVY_LOCK.acquire()
    update_job(jid, status="queued", message="Starting now...")
    return True


def release_heavy():
    try:
        HEAVY_LOCK.release()
    except RuntimeError:
        pass


def start_cleaner():
    """Clean old work at boot and every 20 minutes so the disk cannot fill up."""
    global CLEANER_STARTED
    if CLEANER_STARTED:
        return
    CLEANER_STARTED = True
    cleanup_old_work()
    prune_jobs()

    def loop():
        while True:
            time.sleep(CLEAN_INTERVAL_SEC)
            cleanup_old_work()
            prune_jobs()

    threading.Thread(target=loop, daemon=True).start()


def clip_public_url(jid, idx):
    """Public link to a finished clip. Instagram and Facebook read the clip from here."""
    return f"{PUBLIC_URL}/api/jobs/{jid}/clips/{idx}"


def connected_platforms():
    return [p for p in social.PLATFORMS if social.get_connection(p)]


def resolve_targets(requested):
    """Turn requested names into connected platforms. "all" means every connected one."""
    connected = connected_platforms()
    if not requested:
        return connected
    out = []
    for t in requested:
        t = str(t).lower()
        if t in ("all", "connected"):
            out.extend(connected)
        elif t in social.PLATFORMS and t in connected:
            out.append(t)
    return list(dict.fromkeys(out))


def run_post(jid, clips, targets):
    """Post the given clips to the given platforms. Runs in a background thread.

    A clip is never posted twice to the same platform.
    """
    results = []
    try:
        with JOB_LOCK:
            existing = {}
            for r in JOBS.get(jid, {}).get("posts", []):
                if r.get("ok"):
                    existing[(r.get("index"), r.get("platform"))] = r
        for c in clips:
            for p in targets:
                already = existing.get((c["index"], p))
                if already:
                    results.append(already)
                    continue
                url = clip_public_url(jid, c["index"])
                r = social.post_to(p, c["path"], url, c.get("title") or "",
                                   c.get("description") or "", c.get("hashtags") or "",
                                   public=True)
                r["index"] = c["index"]
                results.append(r)
                with JOB_LOCK:
                    if jid in JOBS:
                        JOBS[jid]["posts"] = merge_posts(JOBS[jid].get("posts", []), results)
    finally:
        with JOB_LOCK:
            if jid in JOBS:
                JOBS[jid]["posts"] = merge_posts(JOBS[jid].get("posts", []), results)
                JOBS[jid]["posting"] = False


def gen_metadata(clip):
    """Generate title, description, hashtags for a clip."""
    text = clip.get("text", "")
    first = text.split(".")[0][:80] if text else "Clip"
    title = first if first else "Clip"
    # hashtags from power words in text
    toks = set(text.lower().split())
    tags = ["#shorts", "#viral"]
    for w in ("money", "secret", "hack", "fitness", "tech", "business", "mindset"):
        if w in toks:
            tags.append("#" + w)
    tags = list(dict.fromkeys(tags))[:8]
    desc = text[:200] + ("..." if len(text) > 200 else "")
    # A/B hook variants
    hooks = []
    hooks.append(title)
    if "?" in text:
        hooks.append(text.split("?")[0][:70] + "?")
    hooks.append("Here's why: " + (text.split(".")[0][:60] if text else "this matters"))
    hooks = list(dict.fromkeys([h for h in hooks if h]))[:3]
    return {"title": title, "description": desc, "hashtags": " ".join(tags),
            "hook_variants": hooks}


def update_job(jid, **kw):
    with JOB_LOCK:
        if jid in JOBS:
            JOBS[jid].update(kw)


def cleanup_old_work(max_age_hours=3.0):
    """Delete old job folders so the small free disk does not fill up.

    A job that is still running keeps its folder. A finished job folder is
    removed after the age limit, and its job record goes with it.
    """
    cutoff = time.time() - max_age_hours * 3600
    try:
        for d in WORK_DIR.iterdir():
            if not d.is_dir():
                continue
            try:
                if d.stat().st_mtime >= cutoff:
                    continue
                with JOB_LOCK:
                    job = JOBS.get(d.name)
                    if job and (job.get("status") not in ("done", "error") or job.get("posting")):
                        continue
                shutil.rmtree(d, ignore_errors=True)
                with JOB_LOCK:
                    JOBS.pop(d.name, None)
            except OSError:
                pass
    except OSError:
        pass


def cleanup_job_input(job_dir):
    """Drop the uploaded source after the clips exist to free disk."""
    try:
        for p in job_dir.iterdir():
            if p.is_file() and not p.name.startswith("clip"):
                try:
                    p.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def run_transcribe_job(video_path, job_dir, jid):
    """Run transcription in a child process. Model memory leaves with it."""
    out_json = job_dir / "_transcript.json"
    err_log = job_dir / "_transcribe.log"
    worker = BASE_DIR / "transcribe_worker.py"
    timeout = _env_int("CLIPPER_TRANSCRIBE_TIMEOUT", 1500)
    expired = {"v": False}
    with open(err_log, "w", encoding="utf-8") as errf:
        proc = subprocess.Popen(
            [sys.executable, str(worker), video_path, str(out_json)],
            cwd=str(BASE_DIR), stdout=subprocess.PIPE, stderr=errf, text=True,
        )

        def _stop():
            expired["v"] = True
            try:
                proc.kill()
            except Exception:
                pass

        timer = threading.Timer(timeout, _stop)
        timer.daemon = True
        timer.start()
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if "p" in msg:
                    update_job(jid, status="transcribing",
                               progress=0.05 + float(msg["p"]) * 0.35)
            code = proc.wait()
        finally:
            timer.cancel()
    if expired["v"]:
        try:
            proc.kill()
        except Exception:
            pass
        raise RuntimeError("Transcription took too long and was stopped. Try a shorter video.")
    if code != 0:
        tail = ""
        try:
            tail = err_log.read_text(encoding="utf-8")[-300:]
        except OSError:
            pass
        raise RuntimeError("Transcription failed. " + tail)
    data = json.loads(out_json.read_text(encoding="utf-8"))
    for p in (out_json, err_log):
        try:
            p.unlink()
        except OSError:
            pass
    return data.get("segments", []), data.get("duration", 0.0), data.get("language")


def detect_scenes_worker(video_path):
    """Find scene cuts in a child process. OpenCV stays out of the web app."""
    worker = BASE_DIR / "cv_worker.py"
    r = subprocess.run([sys.executable, str(worker), "scenes", video_path],
                       cwd=str(BASE_DIR), capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "scene worker failed")[-300:])
    return json.loads(r.stdout or "[]")


def run_pipeline(jid, video_path, duration, count, title, aspect, remove_silence, normalize, dynamic,
                 auto, include_context, corrections, brand_color, captions=True, caption_size="normal",
                 focus="", overrides=None, fill="crop", quality="720", caption_pos="bottom",
                 autopost=False, post_targets=None):
    job_dir = WORK_DIR / jid
    job_dir.mkdir(exist_ok=True)
    overrides = overrides or {}
    try:
        acquire_heavy(jid)
        try:
            update_job(jid, status="transcribing", progress=0.05, message="Transcribing audio...")
            segments, dur, lang = run_transcribe_job(video_path, job_dir, jid)
        finally:
            release_heavy()
        update_job(jid, language=lang)
        if not segments:
            update_job(jid, status="error", progress=1.0,
                       message="No speech was found in this video. Try a video with talking.")
            cleanup_job_input(job_dir)
            return
        auto_note = None
        if auto:
            try:
                ap = auto_params(segments, dur)
                duration = ap["duration"]
                count = ap["count"]
                aspect = ap["aspect"]
                remove_silence = ap["remove_silence"]
                normalize = ap["normalize"]
                dynamic = ap["dynamic"]
                auto_note = f"Auto: {duration}s clips, {count} of them, {aspect}."
            except Exception:
                pass
        # Your typed or spoken request wins over Auto and the form.
        duration = overrides.get("duration", duration)
        count = overrides.get("count", count)
        aspect = overrides.get("aspect", aspect)
        remove_silence = overrides.get("remove_silence", remove_silence)
        normalize = overrides.get("normalize", normalize)
        dynamic = overrides.get("dynamic", dynamic)
        include_context = overrides.get("include_context", include_context)
        captions = overrides.get("captions", captions)
        caption_size = overrides.get("caption_size", caption_size)
        focus = overrides.get("focus", focus)
        title = overrides.get("title", title)
        brand_color = overrides.get("brand_color", brand_color)
        fill = overrides.get("fill", fill)
        quality = overrides.get("quality", quality)
        caption_pos = overrides.get("caption_pos", caption_pos)
        update_job(jid, plan=describe({
            "count": count, "duration": duration, "aspect": aspect,
            "captions": captions, "caption_size": caption_size,
            "remove_silence": remove_silence, "normalize": normalize,
            "dynamic": dynamic, "include_context": include_context,
            "fill": fill, "quality": quality, "caption_pos": caption_pos,
            "autopost": autopost, "post_targets": post_targets,
            "focus": focus, "focus_label": overrides.get("focus_label"),
            "title": title, "brand_color": brand_color,
        }), auto_note=auto_note)
        update_job(jid, status="analyzing", progress=0.45,
                   message=auto_note or "Scoring highlights...")
        try:
            scenes = detect_scenes_worker(video_path)
        except Exception:
            scenes = None
        clips = find_clips(segments, duration=duration, count=count, scenes=scenes,
                           context_sec=4.0 if include_context else 0.0, focus=focus)
        if not clips:
            update_job(jid, status="error", progress=1.0, message="No clips found.")
            cleanup_job_input(job_dir)
            return
        # candidate review gate: wait for user approval
        update_job(jid, status="review", progress=0.5,
                   message=f"Review {len(clips)} candidates. Approve or drop each.",
                   candidates=[{"index": c["index"], "start": c["start"], "end": c["end"],
                               "score": c["score"], "text": c["text"][:200],
                               "reasons": c.get("reasons", []),
                               "context_text": c.get("context_text", "")} for c in clips])
        # store clips and params for processing after review
        with JOB_LOCK:
            JOBS[jid]["_clips"] = clips
            JOBS[jid]["_params"] = {
                "video_path": video_path, "title": title, "aspect": aspect,
                "remove_silence": remove_silence, "normalize": normalize,
                "dynamic": dynamic, "include_context": include_context,
                "corrections": corrections, "brand_color": brand_color,
                "captions": captions, "caption_size": caption_size,
                "fill": fill, "quality": quality, "caption_pos": caption_pos,
            }
            JOBS[jid]["_review_event"] = threading.Event()
        JOBS[jid]["_review_event"].wait()
        # after review, approved indices stored in job["approved"]
        with JOB_LOCK:
            approved = JOBS[jid].get("approved", [c["index"] for c in clips])
            params = JOBS[jid]["_params"]
            clips_to_process = [c for c in JOBS[jid]["_clips"] if c["index"] in approved]
        if not clips_to_process:
            update_job(jid, status="error", progress=1.0, message="No clips approved.")
            cleanup_job_input(job_dir)
            return
        update_job(jid, status="processing", progress=0.55,
                   message=f"Cutting {len(clips_to_process)} clips...")
        out_dir = (WORK_DIR / jid / "clips")
        out_dir.mkdir(exist_ok=True)
        done = [None] * len(clips_to_process)

        def worker(i, c):
            update_job(jid, progress=0.55 + (i / len(clips_to_process)) * 0.4,
                       message=f"Processing clip {i+1}/{len(clips_to_process)}...")
            final = process_clip(params["video_path"], c, str(out_dir), c["index"],
                                 title=params["title"], aspect=params["aspect"],
                                 remove_silence_flag=params["remove_silence"],
                                 normalize=params["normalize"], dynamic=params["dynamic"],
                                 include_context=params["include_context"],
                                 corrections=params["corrections"],
                                 brand_color=params["brand_color"],
                                 captions=params["captions"],
                                 caption_size=params["caption_size"],
                                 fill=params["fill"], quality=params["quality"],
                                 caption_pos=params["caption_pos"])
            thumb = str(out_dir / ("clip_%d.jpg" % c["index"]))
            if not os.path.exists(thumb):
                thumb = None
            meta = gen_metadata(c)
            if params.get("title"):
                meta["title"] = params["title"][:100]
                meta["hook_variants"] = [meta["title"]] + [h for h in meta["hook_variants"] if h != meta["title"]]
            return {"index": c["index"], "path": final, "thumb": thumb,
                    "start": c["start"], "end": c["end"], "score": c["score"],
                    "title": meta["title"], "description": meta["description"],
                    "hashtags": meta["hashtags"],
                    "hook_variants": meta["hook_variants"]}

        from concurrent.futures import ThreadPoolExecutor
        # One clip at a time keeps memory low enough for 512 MB hosts.
        acquire_heavy(jid)
        try:
            with ThreadPoolExecutor(max_workers=1) as ex:
                futures = [ex.submit(worker, i, c) for i, c in enumerate(clips_to_process)]
                for i, f in enumerate(futures):
                    done[i] = f.result()
        finally:
            release_heavy()
        done = [d for d in done if d]
        update_job(jid, status="done", progress=1.0, message="Done.",
                   done=done, clip_count=len(done))
        if autopost:
            targets = resolve_targets(post_targets)
            if not targets:
                update_job(jid, post_note="No platform is connected yet. Connect one above, then press Post on a clip.")
            else:
                with JOB_LOCK:
                    JOBS[jid]["posting"] = True
                threading.Thread(target=run_post, args=(jid, done, targets), daemon=True).start()
        # Free transcript and frame data now that clips exist on disk.
        with JOB_LOCK:
            for k in ("_clips", "_params", "_review_event", "approved", "candidates"):
                JOBS[jid].pop(k, None)
        cleanup_job_input(job_dir)
        cleanup_old_work()
        return
    except Exception as e:
        update_job(jid, status="error", progress=1.0, message=str(e)[:300])
        cleanup_job_input(job_dir)
        with JOB_LOCK:
            for k in ("_clips", "_params", "_review_event", "approved", "candidates"):
                JOBS[jid].pop(k, None)


async def create_job(request: Request):
    cleanup_old_work()
    prune_jobs()
    if active_job_count() >= MAX_ACTIVE_JOBS:
        return JSONResponse({"error": "ClipForge is busy right now. Wait a few minutes and try again."},
                            status_code=429)
    form = await request.form()
    auto = form.get("auto") == "on"
    include_context = form.get("include_context") == "on"
    duration = clamp_int(form.get("duration", 30), 30, 5, 180)
    count = clamp_int(form.get("count", 5), 5, 1, 10)
    title = (form.get("title", "") or "").strip()[:100] or None
    aspect = form.get("aspect", "9:16")
    remove_silence = form.get("remove_silence") == "on"
    normalize = form.get("normalize") == "on"
    dynamic = form.get("dynamic") == "on"
    captions = form.get("captions") == "on"
    caption_size = "big" if form.get("big_captions") == "on" else "normal"
    corrections = form.get("corrections", "").strip()
    brand_color = form.get("brand_color", "").strip() or None
    prompt = form.get("prompt", "").strip()
    overrides = parse_prompt(prompt)
    # The typed or spoken request wins over the form.
    duration = clamp_int(overrides.get("duration", duration), duration, 5, 180)
    count = clamp_int(overrides.get("count", count), count, 1, 10)
    aspect = overrides.get("aspect", aspect)
    if aspect not in ASPECTS:
        aspect = "9:16"
    remove_silence = overrides.get("remove_silence", remove_silence)
    normalize = overrides.get("normalize", normalize)
    dynamic = overrides.get("dynamic", dynamic)
    include_context = overrides.get("include_context", include_context)
    captions = overrides.get("captions", captions)
    caption_size = overrides.get("caption_size", caption_size)
    title = overrides.get("title", title)
    if title:
        title = str(title)[:100]
    brand_color = overrides.get("brand_color", brand_color)
    if brand_color and not (str(brand_color).startswith("#") and len(str(brand_color)) == 7):
        brand_color = None
    focus = overrides.get("focus", "")
    fill = overrides.get("fill", form.get("fill", "crop"))
    quality = overrides.get("quality", form.get("quality", "720"))
    caption_pos = overrides.get("caption_pos", form.get("caption_pos", "bottom"))
    fill = fill if fill in ("crop", "blur") else "crop"
    quality = str(quality) if str(quality) in ("720", "1080") else "720"
    caption_pos = caption_pos if caption_pos in ("bottom", "middle", "top") else "bottom"
    autopost = (form.get("autopost") == "on") or (overrides.get("autopost") is True)
    if overrides.get("autopost") is False:
        autopost = False
    post_targets = overrides.get("post_targets") or ["all"]
    url = form.get("url", "").strip()
    upload = form.get("file")
    jid = uuid.uuid4().hex[:12]
    job_dir = WORK_DIR / jid
    job_dir.mkdir(exist_ok=True)
    video_path = None
    if upload and getattr(upload, "filename", None):
        if not disk_has_room():
            shutil.rmtree(job_dir, ignore_errors=True)
            return JSONResponse({"error": "The server is low on disk space. Try again later."},
                                status_code=507)
        video_path = str(job_dir / safe_name(upload.filename))
        total = 0
        limit = upload_limit_bytes()
        too_big = False
        with open(video_path, "wb") as f:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    too_big = True
                    break
                f.write(chunk)
        if too_big:
            shutil.rmtree(job_dir, ignore_errors=True)
            return JSONResponse({"error": f"That file is too large. The limit is {limit // (1024 * 1024)} MB."},
                                status_code=413)
        if total == 0:
            shutil.rmtree(job_dir, ignore_errors=True)
            return JSONResponse({"error": "The file is empty."}, status_code=400)
    elif url:
        if urllib.parse.urlparse(url).scheme not in ("http", "https"):
            shutil.rmtree(job_dir, ignore_errors=True)
            return JSONResponse({"error": "Paste a full link that starts with http:// or https://."},
                                status_code=400)
        video_path = str(job_dir / "input.mp4")
        try:
            dl_cmd = ["yt-dlp", "--no-playlist", "-f", "best[ext=mp4]/best",
                      "-o", video_path, url]
            proxy = os.environ.get("CLIPPER_PROXY_URL") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
            if proxy:
                dl_cmd[1:1] = ["--proxy", proxy]
            subprocess.run(dl_cmd, check=True, capture_output=True, timeout=600)
        except Exception:
            shutil.rmtree(job_dir, ignore_errors=True)
            return JSONResponse({"error": "Could not get the video from that link. Check the link and try again."},
                                status_code=400)
    else:
        shutil.rmtree(job_dir, ignore_errors=True)
        return JSONResponse({"error": "no input"}, status_code=400)
    try:
        info = probe(video_path)
        ok_video = int(info.get("width", 0)) > 0 and int(info.get("height", 0)) > 0
    except Exception:
        ok_video = False
    if not ok_video:
        shutil.rmtree(job_dir, ignore_errors=True)
        return JSONResponse({"error": "This file is not a playable video."}, status_code=400)
    with JOB_LOCK:
        JOBS[jid] = {"id": jid, "status": "queued", "progress": 0.0,
                      "message": "Queued.", "clips": [], "done": [], "clip_count": 0,
                      "posting": False, "posts": [], "post_note": None,
                      "created_at": time.time(),
                      "prompt": prompt or None, "plan": describe(overrides)}
    threading.Thread(target=run_pipeline, args=(jid, video_path, duration, count, title,
                     aspect, remove_silence, normalize, dynamic, auto, include_context,
                     corrections, brand_color, captions, caption_size,
                     focus, overrides, fill, quality, caption_pos,
                     autopost, post_targets), daemon=True).start()
    return JSONResponse({"job_id": jid})


async def job_status(request: Request):
    jid = request.path_params["jid"]
    with JOB_LOCK:
        job = JOBS.get(jid)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    internal = {"_clips", "_params", "_review_event", "approved"}
    safe = {k: v for k, v in job.items() if k != "done" and k not in internal}
    if "done" in job:
        safe["done"] = [{"index": d["index"], "start": d["start"],
                         "end": d["end"], "score": d["score"],
                         "thumb": d.get("thumb"),
                         "title": d.get("title"), "description": d.get("description"),
                         "hashtags": d.get("hashtags"),
                         "hook_variants": d.get("hook_variants")} for d in job["done"]]
    return JSONResponse(safe)


async def submit_review(request: Request):
    jid = request.path_params["jid"]
    with JOB_LOCK:
        job = JOBS.get(jid)
    if not job or job.get("status") != "review":
        return JSONResponse({"error": "not in review"}, status_code=400)
    try:
        data = await request.json()
    except Exception:
        data = {}
    approved = data.get("approved", [])
    with JOB_LOCK:
        JOBS[jid]["approved"] = [int(x) for x in approved]
        ev = JOBS[jid].get("_review_event")
    if ev:
        ev.set()
    return JSONResponse({"ok": True})


async def download_thumb(request: Request):
    jid = request.path_params["jid"]
    idx = request.path_params["idx"]
    with JOB_LOCK:
        job = JOBS.get(jid)
    if not job or job.get("status") != "done":
        return JSONResponse({"error": "not ready"}, status_code=404)
    for d in job.get("done", []):
        if str(d["index"]) == str(idx) and d.get("thumb") and os.path.exists(d["thumb"]):
            return FileResponse(d["thumb"], media_type="image/jpeg")
    return JSONResponse({"error": "not found"}, status_code=404)


async def download_clip(request: Request):
    jid = request.path_params["jid"]
    idx = request.path_params["idx"]
    with JOB_LOCK:
        job = JOBS.get(jid)
    if not job or job.get("status") != "done":
        return JSONResponse({"error": "not ready"}, status_code=404)
    for d in job.get("done", []):
        if str(d["index"]) == str(idx) and os.path.exists(d["path"]):
            return FileResponse(d["path"], filename=f"clip_{idx}.mp4", media_type="video/mp4")
    return JSONResponse({"error": "clip not found"}, status_code=404)


async def download_zip(request: Request):
    jid = request.path_params["jid"]
    with JOB_LOCK:
        job = JOBS.get(jid)
    if not job or job.get("status") != "done":
        return JSONResponse({"error": "not ready"}, status_code=404)
    job_dir = WORK_DIR / jid
    zip_path = job_dir / "clips.zip"
    try:
        if not zip_path.exists():
            with zipfile.ZipFile(zip_path, "w") as z:
                for d in job.get("done", []):
                    z.write(d["path"], arcname=f"clip_{d['index']}.mp4")
    except OSError:
        return JSONResponse({"error": "Clips are no longer on disk. Make a new job."}, status_code=404)
    return FileResponse(str(zip_path), filename="clips.zip", media_type="application/zip")


async def preview_plan(request: Request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    p = parse_prompt(str(data.get("prompt", "")))
    return JSONResponse({"params": p, "summary": describe(p)})


async def healthz(request: Request):
    return JSONResponse({"status": "ok"})


async def readyz(request: Request):
    return JSONResponse({"status": "ready"})


async def version(request: Request):
    return JSONResponse({"name": "clipper", "version": "1.5.0"})


async def connections(request: Request):
    return JSONResponse({"platforms": social.connection_status(), "public_url": PUBLIC_URL})


def request_base(request):
    """Base URL for sign-in callbacks. PUBLIC_URL wins when it is set."""
    env = os.environ.get("PUBLIC_URL", "").strip()
    return env.rstrip("/") if env else str(request.base_url).rstrip("/")


async def connect_platform(request: Request):
    platform = request.path_params["platform"]
    if platform not in social.PLATFORMS:
        return JSONResponse({"error": "unknown platform"}, status_code=404)
    try:
        url = social.auth_url(platform, request_base(request))
    except social.SocialError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return RedirectResponse(url, status_code=302)


async def oauth_callback(request: Request):
    platform = request.path_params["platform"]
    params = request.query_params
    if params.get("error"):
        msg = params.get("error_description") or params.get("error")
        return HTMLResponse(f"<h3>Connection cancelled.</h3><p>{html.escape(str(msg))}</p><p><a href='/'>Back to ClipForge</a></p>", status_code=400)
    code = params.get("code")
    state = params.get("state")
    if not code or not state:
        return HTMLResponse("<h3>Missing sign-in code.</h3><p><a href='/'>Back to ClipForge</a></p>", status_code=400)
    try:
        got = social.exchange_code(platform, code, state)
    except social.SocialError as e:
        return HTMLResponse(f"<h3>Could not connect.</h3><p>{html.escape(str(e))}</p><p><a href='/'>Back to ClipForge</a></p>", status_code=400)
    names = ", ".join(social.LABELS.get(p, p) for p in got)
    return RedirectResponse("/?connected=" + urllib.parse.quote(names), status_code=303)


async def disconnect_platform(request: Request):
    platform = request.path_params["platform"]
    if platform not in social.PLATFORMS:
        return JSONResponse({"error": "unknown platform"}, status_code=404)
    social.drop_connection(platform)
    return JSONResponse({"ok": True})


async def post_clips(request: Request):
    """Post one clip, or all clips, to connected platforms now."""
    jid = request.path_params["jid"]
    with JOB_LOCK:
        job = JOBS.get(jid)
        if not job or job.get("status") != "done":
            return JSONResponse({"error": "not ready"}, status_code=400)
        if job.get("posting"):
            return JSONResponse({"error": "Posting is already running."}, status_code=409)
        done = list(job.get("done", []))
    try:
        data = await request.json()
    except Exception:
        data = {}
    idx = data.get("index")
    if idx is None:
        clips = done
    else:
        clips = [c for c in done if str(c["index"]) == str(idx)]
        if not clips:
            return JSONResponse({"error": "clip not found"}, status_code=404)
    requested = data.get("platforms")
    targets = resolve_targets(requested) if requested else connected_platforms()
    if not targets:
        return JSONResponse({"error": "No platform is connected yet."}, status_code=400)
    posted_idx = {c["index"] for c in clips}
    with JOB_LOCK:
        JOBS[jid]["posting"] = True
        JOBS[jid]["posts"] = [r for r in JOBS[jid].get("posts", [])
                              if r.get("ok") or r.get("index") not in posted_idx]
        JOBS[jid]["post_note"] = None
    threading.Thread(target=run_post, args=(jid, clips, targets), daemon=True).start()
    return JSONResponse({"ok": True, "started": True, "platforms": targets,
                         "clips": [c["index"] for c in clips]})


async def list_accounts(request: Request):
    out = {}
    for p in social.PLATFORMS:
        out[p] = social.list_accounts(p)
    return JSONResponse({"accounts": out})


async def switch_account(request: Request):
    platform = request.path_params["platform"]
    if platform not in social.PLATFORMS:
        return JSONResponse({"error": "unknown platform"}, status_code=404)
    try:
        data = await request.json()
    except Exception:
        data = {}
    name = data.get("name") or request.query_params.get("name")
    if not name:
        return JSONResponse({"error": "name required"}, status_code=400)
    ok = social.switch_account(platform, name)
    if not ok:
        return JSONResponse({"error": "account not found"}, status_code=404)
    return JSONResponse({"ok": True})


async def remove_account(request: Request):
    platform = request.path_params["platform"]
    name = request.path_params["name"]
    if platform not in social.PLATFORMS:
        return JSONResponse({"error": "unknown platform"}, status_code=404)
    ok = social.remove_account(platform, name)
    return JSONResponse({"ok": ok})


async def schedule_post(request: Request):
    jid = request.path_params["jid"]
    with JOB_LOCK:
        job = JOBS.get(jid)
        if not job or job.get("status") != "done":
            return JSONResponse({"error": "not ready"}, status_code=400)
    try:
        data = await request.json()
    except Exception:
        data = {}
    idx = data.get("index")
    platforms = data.get("platforms") or ["all"]
    run_at = data.get("run_at")
    if run_at is None:
        minutes = data.get("in_minutes", 10)
        try:
            minutes = float(minutes)
        except Exception:
            minutes = 10.0
        run_at = time.time() + minutes * 60
    else:
        try:
            run_at = float(run_at)
        except Exception:
            try:
                import datetime
                run_at = datetime.datetime.fromisoformat(str(run_at)).timestamp()
            except Exception:
                run_at = time.time() + 600
    sid = add_schedule(jid, idx, platforms, run_at)
    return JSONResponse({"ok": True, "schedule_id": sid, "run_at": run_at})


async def list_scheduled(request: Request):
    return JSONResponse({"schedules": list_schedules()})


async def cancel_scheduled(request: Request):
    sid = request.path_params["sid"]
    ok = cancel_schedule(sid)
    return JSONResponse({"ok": ok})


async def index(request: Request):
    return HTMLResponse(INDEX_HTML)


INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ClipForge — Automated Clipping Tool</title>
<style>
:root{--bg:#0a0e17;--bg2:#111827;--card:#151c2c;--border:#1f2937;--text:#e5e7eb;--muted:#9ca3af;--accent:#22d3ee;--accent2:#a78bfa;--good:#34d399;--warn:#fbbf24}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:var(--bg);color:var(--text);min-height:100vh}
.wrap{max-width:1100px;margin:0 auto;padding:32px 24px}
header{display:flex;align-items:center;justify-content:space-between;margin-bottom:40px}
.logo{font-size:22px;font-weight:700;letter-spacing:-.5px}
.logo span{color:var(--accent)}
.badge{font-size:11px;padding:4px 10px;border-radius:999px;background:rgba(34,211,238,.12);color:var(--accent);border:1px solid rgba(34,211,238,.3)}
.hero{text-align:center;margin-bottom:48px}
.hero h1{font-size:44px;font-weight:800;letter-spacing:-1.5px;line-height:1.1;margin-bottom:14px}
.hero h1 .grad{background:linear-gradient(120deg,var(--accent),var(--accent2));-webkit-background-clip:text;background-clip:text;color:transparent}
.hero p{color:var(--muted);font-size:17px;max-width:640px;margin:0 auto}
.grid{display:grid;grid-template-columns:1.1fr .9fr;gap:24px}
.card{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:24px}
.card h2{font-size:16px;font-weight:600;margin-bottom:16px;color:var(--text)}
label{display:block;font-size:12px;color:var(--muted);margin-bottom:6px;text-transform:uppercase;letter-spacing:.5px}
input,select,textarea{width:100%;background:var(--bg2);border:1px solid var(--border);color:var(--text);padding:11px 14px;border-radius:10px;font-size:14px;margin-bottom:14px;font-family:inherit}
input:focus,select:focus,textarea:focus{outline:none;border-color:var(--accent)}
.drop{border:2px dashed var(--border);border-radius:12px;padding:36px 20px;text-align:center;color:var(--muted);cursor:pointer;transition:.2s;margin-bottom:14px}
.drop:hover,.drop.over{border-color:var(--accent);color:var(--text);background:rgba(34,211,238,.04)}
.drop input{display:none}
.btn{background:linear-gradient(120deg,var(--accent),var(--accent2));color:#0a0e17;border:none;padding:12px 24px;border-radius:10px;font-size:14px;font-weight:700;cursor:pointer;width:100%;transition:.15s}
.btn:hover{transform:translateY(-1px);box-shadow:0 8px 24px rgba(34,211,238,.25)}
.btn:disabled{opacity:.5;cursor:not-allowed;transform:none}
.row{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:20px}
.stat{background:var(--bg2);border:1px solid var(--border);border-radius:10px;padding:14px}
.stat .n{font-size:24px;font-weight:700;color:var(--accent)}
.stat .l{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;margin-top:2px}
.progress{height:6px;background:var(--bg2);border-radius:999px;overflow:hidden;margin:12px 0}
.progress .bar{height:100%;background:linear-gradient(90deg,var(--accent),var(--accent2));transition:width .3s}
.log{font-size:12px;color:var(--muted);margin-top:8px;min-height:18px}
.clips{margin-top:20px}
.clip{display:flex;align-items:center;gap:12px;padding:12px;background:var(--bg2);border:1px solid var(--border);border-radius:10px;margin-bottom:8px}
.clip .idx{width:32px;height:32px;border-radius:8px;background:rgba(34,211,238,.12);color:var(--accent);display:flex;align-items:center;justify-content:center;font-weight:700;font-size:13px}
.clip .meta{flex:1}
.clip .meta .t{font-size:13px;font-weight:600}
.clip .meta .s{font-size:11px;color:var(--muted);margin-top:2px}
.clip a{color:var(--accent);font-size:12px;text-decoration:none;padding:6px 12px;border:1px solid rgba(34,211,238,.3);border-radius:8px}
.clip a:hover{background:rgba(34,211,238,.08)}
.features{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin-top:16px}
.feat{font-size:12px;color:var(--muted);padding:8px 10px;background:var(--bg2);border-radius:8px;border:1px solid var(--border)}
.feat b{color:var(--text)}
.ask{background:var(--bg2);border:1px solid rgba(34,211,238,.25);border-radius:12px;padding:14px;margin-bottom:16px}
.ask textarea{margin-bottom:8px;resize:vertical}
.ask .rowbtns{display:flex;gap:8px;margin-bottom:4px}
.ask .rowbtns .btn{width:auto;flex:0 0 auto;padding:9px 16px}
.btn.sec{background:var(--bg2);color:var(--text);border:1px solid var(--border)}
.btn.sec:hover{box-shadow:none;border-color:var(--accent)}
.btn.live{background:#ef4444;color:#fff;box-shadow:none}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px;min-height:18px;font-size:12px;color:var(--muted)}
.chip{font-size:11px;padding:4px 10px;border-radius:999px;background:rgba(34,211,238,.1);border:1px solid rgba(34,211,238,.3);color:var(--accent)}
.row3{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:14px}
.conns{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin-top:12px}
.conn{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 12px;background:var(--bg2);border:1px solid var(--border);border-radius:10px;font-size:12px}
.conn .nm{font-weight:600}
.conn .st{color:var(--muted);font-size:11px;margin-top:2px}
.conn .st.ok{color:var(--good)}
.conn button,.conn a.small{background:var(--bg2);color:var(--accent);border:1px solid rgba(34,211,238,.3);border-radius:8px;padding:6px 12px;font-size:12px;cursor:pointer;text-decoration:none;white-space:nowrap}
.conn button:hover,.conn a.small:hover{background:rgba(34,211,238,.08)}
.posts{margin-top:12px;font-size:12px;color:var(--muted);line-height:1.7}
.posts .ok{color:var(--good)}
.posts .bad{color:var(--warn)}
.clip button.pbtn{background:rgba(34,211,238,.12);color:var(--accent);border:1px solid rgba(34,211,238,.3);border-radius:8px;padding:6px 12px;font-size:12px;cursor:pointer}
.clip button.pbtn:hover{background:rgba(34,211,238,.2)}
@media(max-width:800px){.grid{grid-template-columns:1fr}.hero h1{font-size:32px}.row3,.conns{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="wrap">
<header>
<div class="logo">Clip<span>Forge</span></div>
<span class="badge">v1.5 · proxy + schedule + accounts</span>
</header>
<div class="hero">
<h1>Turn long videos into <span class="grad">viral clips</span> automatically</h1>
<p>Upload a video or paste a link. Type or speak what you want. We transcribe, score every moment, cut the best clips, crop to vertical, and burn captions. Ready to post.</p>
</div>
<div class="grid">
<div class="card">
<h2>Input</h2>
<form id="form">
<div class="ask">
<label style="color:var(--accent)">Tell ClipForge what you want — type or speak</label>
<textarea name="prompt" id="prompt" rows="2" placeholder="Example: Make 3 short clips for TikTok. Use the funny parts. Big captions, no silence."></textarea>
<div class="rowbtns">
<button type="button" class="btn" id="mic">Speak</button>
<button type="button" class="btn sec" id="applyPrompt">Apply to settings</button>
</div>
<div class="chips" id="plan"></div>
</div>
<div class="drop" id="drop">
<p>Drop a video here or click to browse</p>
<input type="file" id="file" name="file" accept="video/*">
</div>
<label>Or paste a URL (YouTube, etc.)</label>
<input type="url" name="url" id="url" placeholder="https://...">
<div class="row">
<div>
<label>Clip length (sec)</label>
<select name="duration" id="duration">
<option value="15">15</option>
<option value="20">20</option>
<option value="30" selected>30</option>
<option value="45">45</option>
<option value="60">60</option>
</select>
</div>
<div>
<label>Number of clips</label>
<select name="count" id="count">
<option value="3">3</option>
<option value="5" selected>5</option>
<option value="8">8</option>
<option value="10">10</option>
</select>
</div>
</div>
<div class="row">
<div>
<label>Aspect ratio</label>
<select name="aspect" id="aspect">
<option value="9:16" selected>9:16 (Shorts/TikTok)</option>
<option value="1:1">1:1 (Square)</option>
<option value="4:5">4:5 (Portrait)</option>
<option value="16:9">16:9 (Landscape)</option>
</select>
</div>
<div>
<label>Hook title (optional)</label>
<input type="text" name="title" id="title" placeholder="Shown first 3s">
</div>
</div>
<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:14px">
<label style="display:flex;align-items:center;gap:6px;font-size:12px;text-transform:none"><input type="checkbox" name="auto" id="auto" checked style="width:auto;margin:0"> Auto (AI picks settings)</label>
<label style="display:flex;align-items:center;gap:6px;font-size:12px;text-transform:none"><input type="checkbox" name="include_context" id="include_context" checked style="width:auto;margin:0"> Include setup before payoff</label>
<label style="display:flex;align-items:center;gap:6px;font-size:12px;text-transform:none"><input type="checkbox" name="dynamic" id="dynamic" checked style="width:auto;margin:0"> Dynamic reframe</label>
</div>
<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:14px">
<label style="display:flex;align-items:center;gap:6px;font-size:12px;text-transform:none"><input type="checkbox" name="remove_silence" id="remove_silence" checked style="width:auto;margin:0"> Remove silence</label>
<label style="display:flex;align-items:center;gap:6px;font-size:12px;text-transform:none"><input type="checkbox" name="normalize" id="normalize" checked style="width:auto;margin:0"> Normalize audio</label>
<div><label>Brand color</label><input type="color" name="brand_color" id="brand_color" value="#22d3ee" style="height:38px;padding:2px"></div>
</div>
<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:14px">
<label style="display:flex;align-items:center;gap:6px;font-size:12px;text-transform:none"><input type="checkbox" name="captions" id="captions" checked style="width:auto;margin:0"> Captions</label>
<label style="display:flex;align-items:center;gap:6px;font-size:12px;text-transform:none"><input type="checkbox" name="big_captions" id="big_captions" style="width:auto;margin:0"> Big captions</label>
<div></div>
</div>
<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:14px">
<label style="display:flex;align-items:center;gap:6px;font-size:12px;text-transform:none"><input type="checkbox" name="autopost" id="autopost" style="width:auto;margin:0"> Auto-post when done</label>
<div></div><div></div>
</div>
<div class="row3">
<div>
<label>Background fill</label>
<select name="fill" id="fill">
<option value="crop" selected>Crop to subject</option>
<option value="blur">Blur background (full frame)</option>
</select>
</div>
<div>
<label>Quality</label>
<select name="quality" id="quality">
<option value="720" selected>720p (fast)</option>
<option value="1080">1080p (sharper, slower)</option>
</select>
</div>
<div>
<label>Captions place</label>
<select name="caption_pos" id="caption_pos">
<option value="bottom" selected>Bottom</option>
<option value="middle">Middle</option>
<option value="top">Top</option>
</select>
</div>
</div>
<label>Transcript corrections (optional, name=fix pairs)</label>
<input type="text" name="corrections" placeholder="e.g. jon=John, aye=AI">
<button class="btn" id="go" type="submit">Forge clips</button>
</form>
<div class="progress"><div class="bar" id="bar" style="width:0%"></div></div>
<div class="log" id="log">Idle.</div>
<div class="clips" id="clips"></div>
</div>
<div class="card">
<h2>Pipeline</h2>
<div class="stats">
<div class="stat"><div class="n">1</div><div class="l">Transcribe</div></div>
<div class="stat"><div class="n">2</div><div class="l">Score</div></div>
<div class="stat"><div class="n">3</div><div class="l">Cut+crop</div></div>
</div>
<div class="features">
<div class="feat"><b>Whisper</b> word-level transcription</div>
<div class="feat"><b>Multi-signal</b> scoring + dedup</div>
<div class="feat"><b>Dynamic reframe</b> face tracking</div>
<div class="feat"><b>Silence removal</b> jump cuts</div>
<div class="feat"><b>Karaoke</b> captions, word highlight</div>
<div class="feat"><b>Audio normalize</b> loudnorm</div>
<div class="feat"><b>Sentence snap</b> no mid-thought cuts</div>
<div class="feat"><b>Multi-aspect</b> 9:16 1:1 4:5 16:9</div>
<div class="feat"><b>No watermark</b> no credits no limits</div>
<div class="feat"><b>Zip export</b> all clips at once</div>
<div class="feat"><b>Prompt + voice</b> type or speak edits</div>
<div class="feat"><b>Auto from words</b> your request sets the plan</div>
<div class="feat"><b>Blur fill</b> full frame on blurred background</div>
<div class="feat"><b>1080p export</b> sharper clips, slower render</div>
<div class="feat"><b>Caption place</b> top, middle or bottom</div>
<div class="feat"><b>Auto-post</b> YouTube, TikTok, IG, Facebook</div>
</div>
<p style="color:var(--muted);font-size:12px;margin-top:16px;line-height:1.6">No real orders, no profit promises. Runs on CPU. Heavy videos may take a few minutes. One job runs at a time. Upload limit is 300 MB.</p>
</div>
</div>
<div class="card" style="margin-top:24px" id="connect">
<h2>Connected platforms</h2>
<p style="font-size:12px;color:var(--muted);line-height:1.6">Connect your accounts once. ClipForge can then post new clips for you. Turn on "Auto-post when done", or press Post on a clip.</p>
<div class="conns" id="conns"><div class="st">Loading...</div></div>
<p style="font-size:11px;color:var(--muted);margin-top:12px;line-height:1.6">Tokens stay on this server. If ClipForge restarts or redeploys, connect again. Instagram and Facebook read each clip from this site's public link, so keep ClipForge awake.</p>
</div>
</div>
<script>
const drop=document.getElementById('drop'),file=document.getElementById('file');
drop.addEventListener('click',()=>file.click());
drop.addEventListener('dragover',e=>{e.preventDefault();drop.classList.add('over')});
drop.addEventListener('dragleave',()=>drop.classList.remove('over'));
drop.addEventListener('drop',e=>{e.preventDefault();drop.classList.remove('over');file.files=e.dataTransfer.files;drop.querySelector('p').textContent=file.files[0]?.name||'Drop a video here'});
file.addEventListener('change',()=>{drop.querySelector('p').textContent=file.files[0]?.name||'Drop a video here'});
const form=document.getElementById('form');
const promptEl=document.getElementById('prompt'),planBox=document.getElementById('plan'),micBtn=document.getElementById('mic');
const ctrl=id=>document.getElementById(id);
function showPlan(items){planBox.innerHTML='';(items||[]).forEach(t=>{const s=document.createElement('span');s.className='chip';s.textContent=t;planBox.appendChild(s);});}
function setSelect(id,val){const el=ctrl(id);val=String(val);if(![...el.options].some(o=>o.value===val)){const o=document.createElement('option');o.value=val;o.textContent=val;el.appendChild(o);}el.value=val;}
function applyControls(o){
  if(o.duration)setSelect('duration',o.duration);
  if(o.count)setSelect('count',o.count);
  if(o.aspect)setSelect('aspect',o.aspect);
  if('remove_silence' in o)ctrl('remove_silence').checked=!!o.remove_silence;
  if('normalize' in o)ctrl('normalize').checked=!!o.normalize;
  if('dynamic' in o)ctrl('dynamic').checked=!!o.dynamic;
  if('include_context' in o)ctrl('include_context').checked=!!o.include_context;
  if('captions' in o)ctrl('captions').checked=!!o.captions;
  if(o.caption_size)ctrl('big_captions').checked=(o.caption_size==='big');
  if(o.brand_color)ctrl('brand_color').value=o.brand_color;
  if(o.title)ctrl('title').value=o.title;
  if(o.fill)setSelect('fill',o.fill);
  if(o.quality)setSelect('quality',String(o.quality));
  if(o.caption_pos)setSelect('caption_pos',o.caption_pos);
  if('autopost' in o)ctrl('autopost').checked=!!o.autopost;
}
async function loadConnections(){
  const box=document.getElementById('conns');
  try{
    const r=await fetch('/api/connections');const j=await r.json();
    box.innerHTML='';
    (j.platforms||[]).forEach(p=>{
      const d=document.createElement('div');d.className='conn';
      const left=document.createElement('div');
      const nm=document.createElement('div');nm.className='nm';nm.textContent=p.label;left.appendChild(nm);
      const st=document.createElement('div');st.className='st'+(p.connected?' ok':'');
      if(p.connected){st.textContent='Connected: '+(p.account||'account');}
      else if(p.can_connect){st.textContent='Not connected';}
      else{st.textContent='Add '+p.needs.join(' and ')+' on Render first';}
      left.appendChild(st);d.appendChild(left);
      if(p.connected){
        const b=document.createElement('button');b.textContent='Disconnect';
        b.onclick=async()=>{await fetch('/api/connections/'+p.platform,{method:'DELETE'});loadConnections();};
        d.appendChild(b);
      }else if(p.can_connect){
        const a=document.createElement('a');a.className='small';a.href=p.connect_url;a.textContent='Connect';d.appendChild(a);
      }
      box.appendChild(d);
    });
  }catch(err){box.textContent='Could not load connections.';}
}
loadConnections();
function renderPosts(posts,note){
  const clips=document.getElementById('clips');
  let box=document.getElementById('posts');
  if(!box){box=document.createElement('div');box.id='posts';box.className='posts';clips.appendChild(box);}
  box.innerHTML='';
  if(note){const p=document.createElement('div');p.textContent=note;box.appendChild(p);}
  (posts||[]).forEach(r=>{
    const line=document.createElement('div');line.className=r.ok?'ok':'bad';
    if(r.ok){
      line.textContent='Clip '+r.index+' → '+(r.label||r.platform)+': Posted. ';
      if(r.url){const a=document.createElement('a');a.href=r.url;a.target='_blank';a.rel='noopener';a.style.color='var(--accent)';a.textContent='Open post';line.appendChild(a);}
      if(r.note){const d=document.createElement('div');d.style.color='var(--muted)';d.textContent=r.note;line.appendChild(d);}
    }else{
      line.textContent='Clip '+r.index+' → '+(r.label||r.platform)+': '+(r.message||'Failed.');
    }
    box.appendChild(line);
  });
}
async function followPosts(id){
  for(let i=0;i<300;i++){
    const s=await (await fetch('/api/jobs/'+id)).json();
    renderPosts(s.posts,s.post_note);
    if(!s.posting){break;}
    await new Promise(r=>setTimeout(r,2000));
  }
}
window.renderClips=function(id,s){
  const box=document.getElementById('clips');box.innerHTML='';
  (s.done||[]).forEach(c=>{
    const div=document.createElement('div');div.className='clip';
    div.innerHTML=`<div class="idx">${c.index}</div><div class="meta"><div class="t">${c.title||('Clip '+c.index)} · ${c.start}s–${c.end}s</div><div class="s">score ${c.score} · ${c.hashtags||''}</div></div>`;
    if(c.description){const d=document.createElement('div');d.style.cssText='font-size:11px;color:var(--muted);margin:6px 0 0 44px';d.textContent=c.description;div.appendChild(d);}
    if(c.hook_variants){const h=document.createElement('div');h.style.cssText='font-size:11px;color:var(--accent);margin:4px 0 0 44px';h.textContent='Hooks: '+c.hook_variants.join(' | ');div.appendChild(h);}
    const dl=document.createElement('a');dl.href='/api/jobs/'+id+'/clips/'+c.index;dl.download='clip_'+c.index+'.mp4';dl.textContent='Download';div.appendChild(dl);
    const pb=document.createElement('button');pb.className='pbtn';pb.textContent='Post';pb.onclick=()=>window.postClip(id,c.index);div.appendChild(pb);
    box.appendChild(div);
  });
  const z=document.createElement('div');z.style.marginTop='12px';
  z.innerHTML=`<a class="btn" href="/api/jobs/${id}/zip" style="display:inline-block;text-align:center;text-decoration:none">Download all as ZIP</a>`;
  box.appendChild(z);
};
window.postClip=async function(id,idx){
  const body=idx==null?{}:{index:idx};
  const r=await fetch('/api/jobs/'+id+'/post',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const j=await r.json();
  if(j.error){
    const clips=document.getElementById('clips');
    const d=document.createElement('div');d.className='posts bad';d.textContent=j.error;clips.appendChild(d);return;
  }
  document.getElementById('log').textContent='Posting...';
  await followPosts(id);
  document.getElementById('log').textContent='Done.';
};
async function readPrompt(){
  const text=promptEl.value.trim();
  if(!text){planBox.textContent='Type or speak what you want first.';return null;}
  try{
    const r=await fetch('/api/plan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({prompt:text})});
    const j=await r.json();
    applyControls(j.params||{});
    if((j.summary||[]).length){showPlan(j.summary);}
    else{planBox.textContent='I did not catch a setting. Try: "3 short clips for TikTok with big captions".';}
    return j;
  }catch(err){planBox.textContent='Could not read the request. Try again.';return null;}
}
document.getElementById('applyPrompt').onclick=readPrompt;
let rec=null,listening=false;
const SR=window.SpeechRecognition||window.webkitSpeechRecognition;
if(!SR){
  micBtn.disabled=true;micBtn.textContent='Voice not supported here';
  micBtn.title='Use Chrome or Edge for voice, or type your request.';
}else{
  rec=new SR();rec.lang='en-US';rec.interimResults=true;rec.continuous=false;
  rec.onstart=()=>{listening=true;micBtn.textContent='Stop';micBtn.classList.add('live');planBox.textContent='Listening...';};
  rec.onresult=e=>{let t='';for(let i=0;i<e.results.length;i++)t+=e.results[i][0].transcript;promptEl.value=t.trim();};
  rec.onerror=e=>{listening=false;micBtn.textContent='Speak';micBtn.classList.remove('live');planBox.textContent=((e.error==='not-allowed'||e.error==='service-not-allowed')?'Microphone is blocked. Allow it in the browser, or type instead.':'Voice error: '+e.error+'. You can type instead.');};
  rec.onend=()=>{listening=false;micBtn.textContent='Speak';micBtn.classList.remove('live');if(promptEl.value.trim())readPrompt();};
  micBtn.onclick=()=>{if(listening){rec.stop();}else{try{rec.start();}catch(err){}}};
}
form.addEventListener('submit',async e=>{
  e.preventDefault();
  const btn=document.getElementById('go');btn.disabled=true;
  const fd=new FormData(form);
  window._planKey='';window._reviewShown=false;
  document.getElementById('log').textContent='Uploading...';
  document.getElementById('bar').style.width='5%';
  const r=await fetch('/api/jobs',{method:'POST',body:fd});
  const j=await r.json();
  if(j.error){document.getElementById('log').textContent=j.error;btn.disabled=false;return}
  const id=j.job_id;
  let rendered=false;
  const poll=setInterval(async()=>{
    const s=await (await fetch('/api/jobs/'+id)).json();
    document.getElementById('bar').style.width=(s.progress*100)+'%';
    document.getElementById('log').textContent=(s.posting?'Posting... ':'')+(s.message||s.status);
    if(s.plan && s.plan.length){const key=s.plan.join('|');if(window._planKey!==key){window._planKey=key;showPlan(s.plan);}}
    if(s.status==='review' && !window._reviewShown){
      window._reviewShown=true;
      const box=document.getElementById('clips');box.innerHTML='';
      const hdr=document.createElement('div');hdr.style.cssText='font-size:13px;color:var(--muted);margin-bottom:8px';hdr.textContent='Review candidates. Uncheck to drop.';box.appendChild(hdr);
      (s.candidates||[]).forEach(c=>{
        const div=document.createElement('div');div.className='clip';
        const cb=document.createElement('input');cb.type='checkbox';cb.checked=true;cb.value=c.index;cb.style.cssText='width:auto;margin:0 10px 0 0';
        div.appendChild(cb);
        const meta=document.createElement('div');meta.className='meta';
        meta.innerHTML=`<div class="idx">${c.index}</div><div class="meta"><div class="t">Clip ${c.index} · ${c.start}s–${c.end}s · score ${c.score}</div><div class="s">${(c.reasons||[]).join(' · ')}</div>`;
        div.appendChild(meta);
        box.appendChild(div);
      });
      const btn=document.createElement('button');btn.className='btn';btn.textContent='Approve selected & forge';btn.style.marginTop='12px';
      btn.onclick=async()=>{
        const ids=[...document.querySelectorAll('#clips input[type=checkbox]:checked')].map(x=>x.value);
        await fetch('/api/jobs/'+id+'/review',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({approved:ids})});
        btn.disabled=true;btn.textContent='Forging...';
      };
      box.appendChild(btn);
    }
    if(s.status==='done'){
      if(!rendered){rendered=true;window.renderClips(id,s);}
      renderPosts(s.posts,s.post_note);
      if(!s.posting){clearInterval(poll);btn.disabled=false;}
    } else if(s.status==='error'){
      clearInterval(poll);document.getElementById('log').textContent='Error: '+s.message;btn.disabled=false;
    }
  },1500);
});
</script>
</body>
</html>"""


start_cleaner()

SCHEDULE_FILE = BASE_DIR / "data" / "schedules.json"
SCHEDULES = {}
SCHED_LOCK = threading.Lock()
SCHEDULER_STARTED = False


def _load_schedules():
    global SCHEDULES
    try:
        SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            SCHEDULES = data
    except Exception:
        SCHEDULES = {}


def _save_schedules():
    try:
        SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SCHEDULE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(SCHEDULES, indent=1), encoding="utf-8")
        os.replace(tmp, SCHEDULE_FILE)
    except OSError:
        pass


def add_schedule(jid, idx, platforms, run_at):
    sid = uuid.uuid4().hex[:10]
    with SCHED_LOCK:
        SCHEDULES[sid] = {"id": sid, "job_id": jid, "index": idx,
                          "platforms": list(platforms), "run_at": float(run_at),
                          "done": False, "created_at": time.time()}
        _save_schedules()
    return sid


def cancel_schedule(sid):
    with SCHED_LOCK:
        if sid in SCHEDULES:
            SCHEDULES.pop(sid, None)
            _save_schedules()
            return True
    return False


def list_schedules():
    with SCHED_LOCK:
        return [dict(v) for v in SCHEDULES.values()]


def start_scheduler():
    global SCHEDULER_STARTED
    if SCHEDULER_STARTED:
        return
    SCHEDULER_STARTED = True
    _load_schedules()

    def loop():
        while True:
            now = time.time()
            due = []
            with SCHED_LOCK:
                for sid, s in list(SCHEDULES.items()):
                    if not s.get("done") and float(s.get("run_at", 0)) <= now:
                        due.append((sid, dict(s)))
            for sid, s in due:
                jid = s["job_id"]
                with JOB_LOCK:
                    job = JOBS.get(jid)
                    if not job or job.get("status") != "done":
                        continue
                    if job.get("posting"):
                        continue
                    done_clips = list(job.get("done", []))
                    idx = s.get("index")
                    if idx is None:
                        clips = done_clips
                    else:
                        clips = [c for c in done_clips if str(c["index"]) == str(idx)]
                    if not clips:
                        continue
                    targets = resolve_targets(s.get("platforms"))
                    if not targets:
                        continue
                    JOBS[jid]["posting"] = True
                    JOBS[jid]["posts"] = [r for r in JOBS[jid].get("posts", [])
                                          if r.get("ok") or r.get("index") not in {c["index"] for c in clips}]
                threading.Thread(target=run_post, args=(jid, clips, targets), daemon=True).start()
                with SCHED_LOCK:
                    if sid in SCHEDULES:
                        SCHEDULES[sid]["done"] = True
                        _save_schedules()
            time.sleep(30)

    threading.Thread(target=loop, daemon=True).start()


start_scheduler()

routes = [
    Route("/", index),
    Route("/api/jobs", create_job, methods=["POST"]),
    Route("/api/plan", preview_plan, methods=["POST"]),
    Route("/api/jobs/{jid}", job_status),
    Route("/api/jobs/{jid}/review", submit_review, methods=["POST"]),
    Route("/api/jobs/{jid}/clips/{idx}", download_clip),
    Route("/api/jobs/{jid}/thumbs/{idx}", download_thumb),
    Route("/api/jobs/{jid}/zip", download_zip),
    Route("/api/connections", connections),
    Route("/api/connections/{platform}", disconnect_platform, methods=["DELETE"]),
    Route("/api/jobs/{jid}/post", post_clips, methods=["POST"]),
    Route("/api/jobs/{jid}/schedule", schedule_post, methods=["POST"]),
    Route("/api/scheduled", list_scheduled),
    Route("/api/scheduled/{sid}", cancel_scheduled, methods=["DELETE"]),
    Route("/api/accounts", list_accounts),
    Route("/api/accounts/{platform}/switch", switch_account, methods=["POST"]),
    Route("/api/accounts/{platform}/{name}", remove_account, methods=["DELETE"]),
    Route("/connect/{platform}", connect_platform),
    Route("/oauth/{platform}/callback", oauth_callback),
    Route("/healthz", healthz),
    Route("/readyz", readyz),
    Route("/version", version),
]

app = Starlette(routes=routes)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
