import os, urllib.request, time, random
print("SERVE_LOADER_V7", flush=True)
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
ns = dict(globals())
ns["__name__"] = "clipforge_serve"
exec(compile(s, "serve.py", "exec"), ns)
globals().update(ns)
print("AFTER_EXEC_OK", flush=True)
print("RUP", globals().get("run_url_pipeline"), flush=True)
port = int(os.environ.get("PORT", "8000"))
import uvicorn
uvicorn.run(globals()["app"], host="0.0.0.0", port=port)
