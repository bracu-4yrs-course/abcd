# Step 1: see the actual HTML z.ai serves, find where JS lives.
import re
import urllib.request

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36'}

req = urllib.request.Request('https://chat.z.ai/', headers=UA)
with urllib.request.urlopen(req, timeout=30) as r:
    html = r.read().decode('utf-8', 'replace')

print('len:', len(html))
print('---- first 1200 chars ----')
print(html[:1200])
print('---- all script/js refs ----')
refs = re.findall(r'(?:src|href)=["\']([^"\']*(?:\.js|chunk|static)[^"\']*)["\']', html)
for r_ in refs[:20]:
    print(' ', r_)
print('---- next_f presence:', '__next_f' in html, '| _next mention:', html.count('/_next'))
