# Extract the byte-upload function from the bundle + probe /api/v1/files/.
import base64
import json
import re
import struct
import urllib.request
import uuid
import zlib

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36'}
BUNDLE = 'https://z-cdn.chatglm.cn/z-ai/frontend/prod-fe-1.1.92/assets/index-CrxzZnYM.js'

req = urllib.request.Request(BUNDLE, headers=UA)
with urllib.request.urlopen(req, timeout=60) as r:
    js = r.read().decode('utf-8', 'replace')

# Every POST to files/ — wide window to catch the FormData appends.
idxs = [m.start() for m in re.finditer(r'files/', js)]
print('files/ hits:', len(idxs))
for i in idxs[:6]:
    snip = js[max(0, i - 500):i + 500].replace('\n', ' ')
    if 'POST' in snip or 'FormData' in snip or 'append' in snip:
        print('----')
        print(snip[:1000])
