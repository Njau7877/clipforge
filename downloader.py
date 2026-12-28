"""Download a video from a link.

YouTube blocks requests from server IPs: "Sign in to confirm you're not a bot".
First try the link directly. If that fails, get free public proxies from open
lists and try them until one works.

Set CLIPPER_PROXY_URL to use your own proxy first.
Set CLIPPER_DOWNLOAD_TIMEOUT to change the total time limit (seconds, default 900).
"""
import concurrent.futures
import os
import random
import subprocess
import time
import urllib.parse
import urllib.request

UA = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
}
YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
# Up to 720p keeps the file small. Free proxies are slow.
FORMAT = "bv*[height<=720]+ba/b[height<=720]/b"
PROXY_SOURCES = (
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=http&proxy_format=protocolipport&format=text",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt",
    "https://www.proxy-list.download/api/v1/get?type=http",
)
MAX_CANDIDATES = 3600
OEMBED_BATCH = 400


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
    """Remove files from an older try (input.mp4, input.mp4.part, input.mp4.webm...)."""
    base = os.path.abspath(out_path)
    folder = os.path.dirname(base)
    name = os.path.basename(base)
    try:
        for f in os.listdir(folder):
            if f == name or f.startswith(name + "."):
                try:
                    os.remove(os.path.join(folder, f))
                except OSError:
                    pass
    except OSError:
        pass


def _ytdlp(url, out_path=None, proxy=None, timeout=60, simulate=False):
    cmd = ["yt-dlp", "--no-playlist", "--no-progress", "--socket-timeout", "10", "-f", FORMAT]
    if simulate:
        cmd += ["--simulate", "--retries", "0", "--fragment-retries", "0", "--extractor-retries", "1"]
    else:
        cmd += ["-o", out_path, "--remux-video", "mp4", "--retries", "2", "--fragment-retries", "2"]
    if proxy:
        cmd[1:1] = ["--proxy", proxy]
    cmd.append(url)
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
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
            return urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore")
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
        r = opener.open(oembed_url, timeout=4)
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
            if len(passing) >= want or time.time() > deadline - 30:
                break
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return passing


def _probe_group(url, group):
    """Return proxies from group that can fetch the video details with yt-dlp."""
    found = []
    if not group:
        return found
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(group)) as ex:
        futs = {ex.submit(_ytdlp, url, None, p, 35, True): p for p in group}
        for f in concurrent.futures.as_completed(futs):
            try:
                if f.result():
                    found.append(futs[f])
            except Exception:
                pass
    return found


def _working_proxies(url, deadline):
    """Yield proxy URLs that can get the video details with yt-dlp."""
    proxies = _fetch_sources()
    random.shuffle(proxies)
    if not proxies:
        return
    oembed_url = "https://www.youtube.com/oembed?url=" + urllib.parse.quote(url, safe="") + "&format=json"
    # Small server: only a few yt-dlp probes at a time.
    probe_workers = max(1, _env_int("CLIPPER_PROXY_PROBE_WORKERS", 3))
    oembed_workers = max(1, _env_int("CLIPPER_PROXY_OEMBED_WORKERS", 60))
    seen = set()
    for start in range(0, min(len(proxies), MAX_CANDIDATES), OEMBED_BATCH):
        if time.time() > deadline - 30:
            return
        batch = [p for p in proxies[start:start + OEMBED_BATCH] if p not in seen]
        seen.update(batch)
        passing = _oembed_batch(batch, oembed_url, oembed_workers, max(8, probe_workers * 3), deadline)
        for i in range(0, len(passing), probe_workers):
            if time.time() > deadline - 30:
                return
            for p in _probe_group(url, passing[i:i + probe_workers]):
                yield p


def download(url, out_path, max_seconds=None):
    """Save the video at url to out_path. Return True on success."""
    if max_seconds is None:
        max_seconds = _env_float("CLIPPER_DOWNLOAD_TIMEOUT", 900.0)
    start = time.time()
    deadline = start + max_seconds
    env_proxy = proxy_from_env()
    if env_proxy:
        _clean(out_path)
        if _ytdlp(url, out_path, env_proxy, timeout=min(max_seconds, 300)):
            return True
    _clean(out_path)
    left = max(15.0, deadline - time.time())
    if _ytdlp(url, out_path, None, timeout=min(60.0, left)):
        return True
    if not is_youtube(url):
        _clean(out_path)
        return False
    for proxy in _working_proxies(url, deadline):
        left = deadline - time.time()
        if left < 20:
            break
        _clean(out_path)
        if _ytdlp(url, out_path, proxy, timeout=min(left, 150.0)):
            return True
    _clean(out_path)
    return False
