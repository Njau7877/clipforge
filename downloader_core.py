"""Download a video from a link.

YouTube blocks requests from server IPs: "Sign in to confirm you're not a bot".
First try the link directly. If that fails, use free public relays first
(GenDownload, FreeTheVideo), then find free public proxies from open lists and
try them. Up to two downloads run at the same time; the first one that
finishes wins.

Timing: each step writes a line "<seconds since start> <text>" to
<out_path>.timing.txt. The web server reads this file to show progress.

Settings (environment):
  CLIPPER_PROXY_URL             use your own proxy first
  CLIPPER_DOWNLOAD_TIMEOUT      total time limit in seconds (default 300)
  CLIPPER_DOWNLOAD_SUBPROCESS   run the download in a child process (default 0)
  CLIPPER_DOWNLOAD_ATTEMPTS     downloads to run at the same time (default 2)
  CLIPPER_DOWNLOAD_TRY_SECONDS  time limit for one download try (default 40)
  CLIPPER_PROXY_STAGE_SECONDS   time limit for the proxy stage (default 75)
  CLIPPER_PROXY_PROBE_WORKERS   proxies to probe at the same time (default 2)
  CLIPPER_PROXY_OEMBED_WORKERS  quick proxy checks at the same time (default 20)
  CLIPPER_PROXY_LIST_URLS       extra proxy list links, comma separated
  CLIPPER_YT_MAX_HEIGHT         max video height in pixels (default 480)
"""
import collections
import concurrent.futures
import threading
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request

UA = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}
YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
PROXY_SOURCES = (
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=http&proxy_format=protocolipport&format=text",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt",
    "https://www.proxy-list.download/api/v1/get?type=http",
)
MAX_CANDIDATES = 160  # one small oembed batch: discovery is the slow step on Render
OEMBED_BATCH = 160
OEMBED_TIMEOUT = 3
PROBE_TIMEOUT = 12
DIRECT_TIMEOUT = 30
_T0 = time.time()


def _env_float(name, default):
    try:
        return float(os.environ.get(name, str(default)))
    except Exception:
        return default


def _env_int(name, default):
    try:
        return int(os.environ.get(name, str(default)))
    except Exception:
        return default


def _timing_path(out_path):
    return str(out_path) + ".timing.txt"


_TIMING_STORE = {}


def _tlog(out_path, msg):
    """Write one timing line. Never raise."""
    line = f"{round(time.time() - _T0, 1)} {msg}"
    print(line, flush=True)
    if out_path:
        _TIMING_STORE.setdefault(str(out_path), []).append(line)
    if not out_path:
        return
    try:
        tp = _timing_path(out_path)
        with open(tp, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
    except Exception as e:
        print("TLOG_WRITE_FAILED", repr(e), "path=", _timing_path(out_path), flush=True)


def timing_lines(out_path, limit=20):
    mem = list(_TIMING_STORE.get(str(out_path), []))
    if mem:
        return mem[-limit:]
    try:
        with open(_timing_path(out_path), encoding="utf-8") as f:
            lines = [l.strip() for l in f if l.strip()]
    except Exception as e:
        print("TIMING_READ_FAILED", repr(e), "path=", _timing_path(out_path), flush=True)
        return []
    return lines[-limit:]


def timing_tail(out_path, n=2):
    return " | ".join(timing_lines(out_path, n))


def timing_text(out_path, limit=12):
    r = "\n".join(timing_lines(out_path, limit))
    print("TIMING_TEXT", repr(r[:80]), "path=", _timing_path(out_path), flush=True)
    return r


def _format():
    """One small file downloads faster through free proxies."""
    h = max(144, _env_int("CLIPPER_YT_MAX_HEIGHT", 480))
    return f"b[ext=mp4][height<={h}]/b[height<={h}]/bv*[height<={h}]+ba/b"


def proxy_from_env():
    for k in ("CLIPPER_PROXY_URL", "HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        v = (os.environ.get(k) or "").strip()
        if v:
            return v
    return None


def is_youtube(url):
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in YOUTUBE_HOSTS)


def _clean(out_path):
    """Remove files from an older try (input.mp4, input.mp4.part, input.mp4.try1.mp4...)."""
    base = os.path.abspath(out_path)
    folder = os.path.dirname(base)
    name = os.path.basename(base)
    try:
        for f in os.listdir(folder):
            if f.endswith(".timing.txt"):
                continue
            if f == name or f.startswith(name + "."):
                try:
                    os.remove(os.path.join(folder, f))
                except OSError:
                    pass
    except OSError:
        pass


def _ytdlp_cmd(url, out_path, proxy, simulate):
    cmd = ["yt-dlp", "--no-playlist", "--no-progress", "--socket-timeout", "8", "-f", _format()]
    if simulate:
        cmd += ["--simulate", "--retries", "0", "--fragment-retries", "0", "--extractor-retries", "1"]
    else:
        cmd += ["-o", out_path, "--remux-video", "mp4", "--retries", "2", "--fragment-retries", "2"]
    if proxy:
        cmd[1:1] = ["--proxy", proxy]
    cmd.append(url)
    return cmd


def _ytdlp_run(url, out_path=None, proxy=None, timeout=60, simulate=False):
    try:
        r = subprocess.run(_ytdlp_cmd(url, out_path, proxy, simulate),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
        return r.returncode == 0
    except Exception:
        return False


def _fetch_sources():
    urls = list(PROXY_SOURCES)
    extra = os.environ.get("CLIPPER_PROXY_LIST_URLS", "")
    urls += [u.strip() for u in extra.split(",") if u.strip()]

    def get(u):
        try:
            req = urllib.request.Request(u, headers=UA)
            return urllib.request.urlopen(req, timeout=10).read().decode("utf-8", "ignore")
        except Exception:
            return ""

    out = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for txt in ex.map(get, urls):
            for line in txt.splitlines():
                line = line.strip()
                if not line or " " in line or ":" not in line or line.startswith("https://"):
                    continue
                p = line if line.startswith("http://") else "http://" + line
                parts = p.split(":")
                if len(parts) == 3 and parts[2].isdigit():
                    out.append(p)
    return list(dict.fromkeys(out))


def _oembed_ok(proxy, oembed_url):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        r = opener.open(oembed_url, timeout=OEMBED_TIMEOUT)
        return r.status == 200 and b"title" in r.read(2048)
    except Exception:
        return False


def _oembed_batch(batch, oembed, workers, want, deadline):
    """Return proxies from batch that pass the oembed check."""
    passing = []
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    try:
        futs = {ex.submit(_oembed_ok, p, oembed): p for p in batch}
        for f in concurrent.futures.as_completed(futs):
            try:
                if f.result():
                    passing.append(futs[f])
            except Exception:
                pass
            if len(passing) >= want or time.time() > deadline - 10:
                break
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return passing


def _probe_group(url, group, timeout=PROBE_TIMEOUT):
    """Return proxies from group that can fetch the video details with yt-dlp."""
    found = []
    if not group:
        return found
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(group)) as ex:
        futs = {ex.submit(_ytdlp_run, url, None, p, timeout, True): p for p in group}
        for f in concurrent.futures.as_completed(futs):
            try:
                if f.result():
                    found.append(futs[f])
            except Exception:
                pass
    return found


def _working_proxies(url, deadline, out_path=None):
    """Yield proxy URLs that can get the video details with yt-dlp."""
    proxies = _fetch_sources()
    _tlog(out_path, f"sources: {len(proxies)} proxies")
    random.shuffle(proxies)
    if not proxies:
        return
    oembed_url = "https://www.youtube.com/oembed?url=" + urllib.parse.quote(url, safe="") + "&format=json"
    # Small server: only a few yt-dlp probes at a time.
    probe_workers = max(1, _env_int("CLIPPER_PROXY_PROBE_WORKERS", 2))
    oembed_workers = max(1, _env_int("CLIPPER_PROXY_OEMBED_WORKERS", 20))
    seen = set()
    batch_no = 0
    for start in range(0, min(len(proxies), MAX_CANDIDATES), OEMBED_BATCH):
        if time.time() > deadline - 10:
            return
        batch = [p for p in proxies[start:start + OEMBED_BATCH] if p not in seen]
        seen.update(batch)
        batch_no += 1
        t = time.time()
        passing = _oembed_batch(batch, oembed_url, oembed_workers, max(4, probe_workers * 2), deadline)
        _tlog(out_path, f"oembed batch {batch_no}: {len(passing)} pass of {len(batch)} ({time.time() - t:.1f}s)")
        for i in range(0, len(passing), probe_workers):
            if time.time() > deadline - 10:
                return
            group = passing[i:i + probe_workers]
            t = time.time()
            found = _probe_group(url, group)
            _tlog(out_path, f"probe: {len(found)} of {len(group)} ok ({time.time() - t:.1f}s)")
            for p in found:
                yield p


def _download_parallel(url, out_path, deadline):
    """Run a few downloads through proxies at the same time. First finished wins."""
    attempts = max(1, _env_int("CLIPPER_DOWNLOAD_ATTEMPTS", 2))
    try_seconds = _env_float("CLIPPER_DOWNLOAD_TRY_SECONDS", 40.0)
    winners = collections.deque()
    gen = _working_proxies(url, deadline, out_path)
    exhausted = False
    active = []
    counter = 0
    try:
        while time.time() < deadline - 5:
            while len(active) < attempts and not exhausted:
                if not winners:
                    try:
                        winners.append(next(gen))
                    except Exception:
                        exhausted = True
                        break
                left = deadline - time.time()
                if left < 10:
                    break
                if not winners:
                    continue
                proxy = winners.popleft()
                counter += 1
                tmp = f"{out_path}.try{counter}.mp4"
                _clean(tmp)
                try:
                    proc = subprocess.Popen(_ytdlp_cmd(url, tmp, proxy, False),
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except Exception:
                    continue
                active.append({"proc": proc, "tmp": tmp, "started": time.time()})
                _tlog(out_path, f"download try{counter} start")
            if not active:
                break
            time.sleep(1.0)
            for item in list(active):
                proc = item["proc"]
                rc = proc.poll()
                limit = min(try_seconds, max(5.0, deadline - item["started"] - 3.0))
                if rc is None and time.time() - item["started"] > limit:
                    try:
                        proc.kill()
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                    rc = -9
                if rc is None:
                    continue
                active.remove(item)
                took = time.time() - item["started"]
                if rc == 0 and os.path.exists(item["tmp"]) and os.path.getsize(item["tmp"]) > 0:
                    size = os.path.getsize(item["tmp"])
                    os.replace(item["tmp"], out_path)
                    _tlog(out_path, f"download end rc=0 size={size} ({took:.1f}s)")
                    return True
                _tlog(out_path, f"download end rc={rc} size=0 ({took:.1f}s)")
                _clean(item["tmp"])
        return False
    finally:
        for item in active:
            try:
                if item["proc"].poll() is None:
                    item["proc"].kill()
            except Exception:
                pass
            _clean(item["tmp"])


def _download_direct(url, out_path, max_seconds=None):
    global _T0
    _T0 = time.time()
    _TIMING_STORE.pop(str(out_path), None)
    if max_seconds is None:
        max_seconds = _env_float("CLIPPER_DOWNLOAD_TIMEOUT", 300.0)
    deadline = time.time() + max_seconds
    try:
        os.remove(_timing_path(out_path))
    except Exception:
        pass
    _tlog(out_path, "start")
    env_proxy = proxy_from_env()
    if env_proxy:
        _clean(out_path)
        t = time.time()
        ok = _ytdlp_run(url, out_path, env_proxy, timeout=min(max_seconds, 120))
        _tlog(out_path, f"env proxy: ok={ok} ({time.time() - t:.1f}s)")
        if ok:
            _tlog(out_path, f"done ok total={time.time() - _T0:.1f}s")
            return True
    _clean(out_path)
    t = time.time()
    ok = _ytdlp_run(url, out_path, None, timeout=min(DIRECT_TIMEOUT, max(10.0, deadline - time.time())))
    _tlog(out_path, f"direct: ok={ok} ({time.time() - t:.1f}s)")
    if ok:
        _tlog(out_path, f"done ok total={time.time() - _T0:.1f}s")
        return True
    if not is_youtube(url):
        _clean(out_path)
        _tlog(out_path, f"done fail total={time.time() - _T0:.1f}s")
        return False
    max_h = max(144, _env_int("CLIPPER_YT_MAX_HEIGHT", 480))
    # Free public relays: work from datacenter IPs where YouTube blocks us.
    for name, fn in (("gendownload", _download_gendownload), ("freethevideo", _download_freethevideo)):
        if time.time() > deadline - 10:
            break
        _clean(out_path)
        t = time.time()
        try:
            ok = fn(url, out_path, max_h, max(15.0, deadline - time.time()))
        except Exception as e:
            _tlog(out_path, f"{name}: error {e}")
            ok = False
        _tlog(out_path, f"{name}: ok={ok} ({time.time() - t:.1f}s)")
        if ok:
            _tlog(out_path, f"done ok total={time.time() - _T0:.1f}s")
            return True
    _clean(out_path)
    t = time.time()
    stage = _env_float("CLIPPER_PROXY_STAGE_SECONDS", 75.0)
    stage_deadline = min(deadline, time.time() + stage)
    ok = _download_parallel(url, out_path, stage_deadline)
    _tlog(out_path, f"proxy stage: ok={ok} ({time.time() - t:.1f}s)")
    if not ok:
        _clean(out_path)
    _tlog(out_path, f"done {'ok' if ok else 'fail'} total={time.time() - _T0:.1f}s")
    return ok


def _stream_to_file(url, out_path, timeout, headers=None, relay_name="relay"):
    """Download url to out_path. Return True if the file is not empty."""
    out_path = str(out_path)
    try:
        h = dict(UA)
        if headers:
            h.update(headers)
        req = urllib.request.Request(url, headers=h)
        with urllib.request.urlopen(req, timeout=timeout) as r, open(out_path, "wb") as out:
            shutil.copyfileobj(r, out, length=1024 * 1024)
    except Exception as e:
        _tlog(out_path, f"{relay_name} stream failed: {e}")
        try: os.remove(out_path)
        except OSError: pass
        return False
    if not os.path.exists(out_path) or os.path.getsize(out_path) <= 0:
        _tlog(out_path, f"{relay_name}: empty file")
        try: os.remove(out_path)
        except OSError: pass
        return False
    _tlog(out_path, f"{relay_name}: ok size={os.path.getsize(out_path)}")
    return True


def _gendownload_pick(formats, max_height):
    """Pick the best video format at or below max_height."""
    best = None
    best_h = -1
    for f in formats or []:
        if (f.get("type") or "").lower() != "video":
            continue
        label = str(f.get("label") or "")
        m = re.search(r"(\d+)\s*p", label, re.I)
        h = int(m.group(1)) if m else 0
        if h and h > max_height:
            continue
        if h > best_h:
            best_h = h
            best = f
    if best is None:
        for f in formats or []:
            if (f.get("type") or "").lower() == "video":
                best = f
                break
    return best


def _download_gendownload(url, out_path, max_height=480, budget=120.0):
    """Download a YouTube video through the free GenDownload relay.

    GenDownload is a free public service with no API key. It returns a list
    of format URLs; we pick the best one at or below max_height and stream
    it to out_path. Returns True on success.
    """
    out_path = str(out_path)
    try:
        data = json.dumps({"url": url}).encode("utf-8")
        req = urllib.request.Request(
            "https://gendownload.com/api/extract", data=data,
            headers={"Content-Type": "application/json", "User-Agent": UA["User-Agent"]})
        with urllib.request.urlopen(req, timeout=min(20.0, max(5.0, budget))) as r:
            info = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as e:
        _tlog(out_path, f"gendownload extract failed: {e}")
        return False
    fmt = _gendownload_pick(info.get("formats"), max_height)
    if not fmt or not fmt.get("url"):
        _tlog(out_path, "gendownload: no usable format")
        return False
    _tlog(out_path, f"gendownload: {fmt.get('label')} via {fmt.get('url')[:40]}...")
    return _stream_to_file(fmt["url"], out_path, min(120.0, max(10.0, budget)), relay_name="gendownload")


def _download_freethevideo(url, out_path, max_height=480, budget=150.0):
    """Download a YouTube video through the free FreeTheVideo relay.

    FreeTheVideo (freethevideo.com) is a free public service with no API key
    and no account. POST the link, poll the job until it is ready, then fetch
    the file. Some long or restricted videos become payment_required or
    failed; in that case give up and return False.
    """
    out_path = str(out_path)
    started = time.time()
    try:
        data = json.dumps({"url": url}).encode("utf-8")
        req = urllib.request.Request(
            "https://freethevideo.com/api/v1/downloads", data=data,
            headers={"Content-Type": "application/json", "Accept": "application/json",
                     "User-Agent": UA["User-Agent"]})
        with urllib.request.urlopen(req, timeout=min(15.0, max(5.0, budget))) as r:
            job = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as e:
        _tlog(out_path, f"freethevideo submit failed: {e}")
        return False
    status_url = job.get("status_url")
    download_url = job.get("download_url")
    status = (job.get("status") or "").lower()
    poll_deadline = min(time.time() + 45.0, started + max(20.0, budget - 30.0))
    while status in ("queued", "downloading", "processing", "pending") and time.time() < poll_deadline:
        time.sleep(3.0)
        try:
            req = urllib.request.Request(status_url, headers={"Accept": "application/json", "User-Agent": UA["User-Agent"]})
            with urllib.request.urlopen(req, timeout=15) as r:
                job = json.loads(r.read().decode("utf-8", "ignore"))
            status = (job.get("status") or "").lower()
            status_url = job.get("status_url") or status_url
            download_url = job.get("download_url") or download_url
        except Exception as e:
            _tlog(out_path, f"freethevideo poll failed: {e}")
            return False
    if status != "ready" or not download_url:
        err = job.get("error") or {}
        _tlog(out_path, f"freethevideo: status={status or 'unknown'} {str(err)[:120]}")
        return False
    _tlog(out_path, f"freethevideo: ready {str(job.get('title') or '')[:40]} size_mb={job.get('size_mb')}")
    return _stream_to_file(download_url, out_path, min(120.0, max(10.0, budget - (time.time() - started))),
                           relay_name="freethevideo")


def download(url, out_path, max_seconds=None, progress=None):
    """Save the video at url to out_path. Return True on success.

    The work runs in a background thread, so the web server keeps its memory
    free for transcription and rendering on small hosts. progress(text)
    gets the last timing line about every 3 seconds.
    """
    if max_seconds is None:
        max_seconds = _env_float("CLIPPER_DOWNLOAD_TIMEOUT", 300.0)
    if os.environ.get("CLIPPER_DOWNLOAD_SUBPROCESS", "0") == "0":
        result = {"ok": False}
        def _worker():
            result["ok"] = _download_direct(url, out_path, max_seconds)
        th = threading.Thread(target=_worker, daemon=True)
        th.start()
        last = None
        while th.is_alive():
            if progress:
                now = timing_tail(out_path, 1)
                if now and now != last:
                    last = now
                    try:
                        progress(now)
                    except Exception:
                        pass
            th.join(timeout=3.0)
        return bool(result["ok"])
    try:
        os.remove(_timing_path(out_path))
    except Exception:
        pass
    cmd = [sys.executable, os.path.abspath(__file__), "--worker", url, out_path, str(max_seconds)]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=None)
    except Exception:
        return False
    end = time.time() + max_seconds + 30
    last = None
    try:
        while True:
            rc = proc.poll()
            if progress:
                now = timing_tail(out_path, 1)
                if now and now != last:
                    last = now
                    try:
                        progress(now)
                    except Exception:
                        pass
            if rc is not None:
                return rc == 0
            if time.time() > end:
                proc.kill()
                return False
            time.sleep(3.0)
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass


if __name__ == "__main__":
    if len(sys.argv) >= 5 and sys.argv[1] == "--worker":
        try:
            ok = _download_direct(sys.argv[2], sys.argv[3], float(sys.argv[4]))
        except Exception as e:
            import traceback
            try:
                with open(sys.argv[3] + ".timing.txt", "a", encoding="utf-8") as f:
                    f.write(f"CRASH: {e}\n{traceback.format_exc()}\n")
            except Exception:
                pass
            sys.exit(1)
        sys.exit(0 if ok else 1)
    sys.exit(2)
