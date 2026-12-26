import os
base = os.path.dirname(os.path.abspath(__file__))
s = ''
i = 0
while True:
    p = os.path.join(base, '_pm%d.txt' % i)
    if not os.path.exists(p):
        break
    with open(p, encoding='utf-8') as f:
        s += f.read()
    i += 1
s = s.replace('text)\\",b", p)', 'text)\\b", p)')
exec(compile(s, 'prompt_plan.py', 'exec'), globals())
