import os
print("SERVE_LOADER_V2", flush=True)
base = os.path.dirname(os.path.abspath(__file__))
s = ''
i = 0
while True:
    p = os.path.join(base, '_sp%d.txt' % i)
    if not os.path.exists(p):
        break
    with open(p, encoding='utf-8') as f:
        s += f.read()
    i += 1
print("SERVE_CHUNKS", i, flush=True)
exec(compile(s, 'serve.py', 'exec'), globals())
