import urllib.request
_src = urllib.request.urlopen("https://raw.githubusercontent.com/Njau7877/clipforge/4c660c2592c49022435bfa2952aff72ba12e0cac/downloader.py", timeout=30).read().decode("utf-8")
exec(compile(_src, "downloader.py", "exec"), globals())
# In-memory timing store for hosts where file writes fail (e.g. Render).
_TIMING_STORE = {}
_orig_tlog = _tlog
_orig_timing_lines = timing_lines
def _tlog(out_path, msg):
    line = f"{round(__import__('time').time() - _T0, 1)} {msg}"
    # recompute line the same way as original (original already printed); just store
    _TIMING_STORE.setdefault(str(out_path), []).append(line)
    try:
        _orig_tlog(out_path, msg)
    except Exception:
        pass
def timing_lines(out_path, limit=20):
    lines = list(_TIMING_STORE.get(str(out_path), []))
    if not lines:
        lines = _orig_timing_lines(out_path, limit)
    return lines[-limit:]
globals()["_tlog"] = _tlog
globals()["timing_lines"] = timing_lines
