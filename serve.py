import os, urllib.request
print("SERVE_LOADER_V3", flush=True)
base = os.path.dirname(os.path.abspath(__file__))
# Fetch the latest chunks from GitHub so Render's stale local copies
# never mask new code (e.g. timing surfacing).
chunks = []
i = 0
while True:
    url = "https://raw.githubusercontent.com/Njau7877/clipforge/main/_sp%d.txt" % i
    try:
        data = urllib.request.urlopen(url, timeout=30).read().decode("utf-8")
    except Exception as e:
        # fall back to local file if network fails
        p = os.path.join(base, "_sp%d.txt" % i)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                data = f.read()
        else:
            break
    chunks.append(data)
    i += 1
    if i > 50:
        break
s = "".join(chunks)
print("SERVE_CHUNKS", len(chunks), flush=True)
exec(compile(s, "serve.py", "exec"), globals())
