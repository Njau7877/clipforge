import urllib.request
print("DOWNLOADER_LOADER_RUNNING", flush=True)
_src = urllib.request.urlopen("https://raw.githubusercontent.com/Njau7877/clipforge/e46e8c72347485cfe08cb537afaf6a5f116b0a12/downloader.py", timeout=30).read().decode("utf-8")
exec(compile(_src, "downloader.py", "exec"), globals())
print("DOWNLOADER_BASE_LOADED", flush=True)
# In-memory timing store for hosts where file writes fail (e.g. Render).
_TIMING_STORE = {}
_orig_tlog = _tlog
_orig_timing_lines = timing_lines
_orig_timing_text = timing_text

def _tlog(out_path, msg):
    try:
        line = f"{round(__import__('time').time() - _T0, 1)} {msg}"
    except Exception:
        line = f"0.0 {msg}"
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
            __import__("os").fsync(f.fileno())
    except Exception as e:
        print("TLOG_WRITE_FAILED", repr(e), "path=", _timing_path(out_path), flush=True)

def timing_lines(out_path, limit=20):
    mem = list(_TIMING_STORE.get(str(out_path), []))
    if mem:
        return mem[-limit:]
    try:
        return _orig_timing_lines(out_path, limit)
    except Exception:
        return []

def timing_text(out_path, limit=12):
    mem = list(_TIMING_STORE.get(str(out_path), []))
    if mem:
        r = "\n".join(mem[-limit:])
        print("TIMING_TEXT", repr(r[:80]), "path=", _timing_path(out_path), flush=True)
        return r
    try:
        r = _orig_timing_text(out_path, limit)
        print("TIMING_TEXT", repr(str(r)[:80]), "path=", _timing_path(out_path), flush=True)
        return r
    except Exception as e:
        print("TIMING_TEXT_EXC", repr(e), flush=True)
        return ""

# Wrap _download_direct to clear the in-memory store per job.
_orig_download_direct = _download_direct
def _download_direct(url, out_path, max_seconds=None):
    _TIMING_STORE.pop(str(out_path), None)
    return _orig_download_direct(url, out_path, max_seconds)

globals()["_tlog"] = _tlog
globals()["timing_lines"] = timing_lines
globals()["timing_text"] = timing_text
globals()["_TIMING_STORE"] = _TIMING_STORE
globals()["_download_direct"] = _download_direct
print("DOWNLOADER_PATCHED", flush=True)
