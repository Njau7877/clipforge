import os, urllib.request, time, random
print("SERVE_LOADER_V5", flush=True)
base = os.path.dirname(os.path.abspath(__file__))
chunks = []
i = 0
while True:
    cb = "cb=%d%d" % (int(time.time()*1000), random.randint(0,9999))
    url = "https://raw.githubusercontent.com/Njau7877/clipforge/main/_sp%d.txt?%s" % (i, cb)
    data = None
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            data = r.read().decode("utf-8")
    except Exception as e:
        print("SERVE_FETCH_ERR", i, repr(e), flush=True)
        p = os.path.join(base, "_sp%d.txt" % i)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                data = f.read()
        else:
            break
    if data is None:
        break
    chunks.append(data)
    i += 1
    if i > 50:
        break
s = "".join(chunks)
print("SERVE_CHUNKS", len(chunks), flush=True)
exec(compile(s, "serve.py", "exec"), globals())
# debug: which run_url_pipeline is loaded?
try:
    import inspect
    src = inspect.getsource(run_url_pipeline)
    print("RUN_URL_PIPELINE_HEAD", repr(src[:80]), flush=True)
except Exception as e:
    print("RUN_URL_PIPELINE_INSPECT_ERR", repr(e), flush=True)
