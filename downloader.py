import os, time, random, urllib.request

print("DOWNLOADER_LOADER_RUNNING", flush=True)
_cb = "cb=%d%d" % (int(time.time() * 1000), random.randint(0, 9999))
_url = "https://raw.githubusercontent.com/Njau7877/clipforge/main/downloader_core.py?" + _cb
try:
    _src = urllib.request.urlopen(_url, timeout=30).read().decode("utf-8")
except Exception as e:
    print("DOWNLOADER_FETCH_ERR", repr(e), flush=True)
    _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "downloader_core.py")
    with open(_p, encoding="utf-8") as _f:
        _src = _f.read()
exec(compile(_src, "downloader_core.py", "exec"), globals())
print("DOWNLOADER_BASE_LOADED", flush=True)
globals()["_TIMING_STORE"] = _TIMING_STORE
globals()["_tlog"] = _tlog
globals()["timing_lines"] = timing_lines
globals()["timing_text"] = timing_text
globals()["_download_direct"] = _download_direct
print("DOWNLOADER_PATCHED", flush=True)
