# Grep z.ai's real frontend bundle for the image message wire format.
import re
import urllib.request

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36'}
BUNDLE = 'https://z-cdn.chatglm.cn/z-ai/frontend/prod-fe-1.1.92/assets/index-CrxzZnYM.js'

req = urllib.request.Request(BUNDLE, headers=UA)
with urllib.request.urlopen(req, timeout=60) as r:
    js = r.read().decode('utf-8', 'replace')
print('bundle len:', len(js))

patterns = ('image_url', 'imageUrl', 'file_url', 'fileUrl', 'file_id', 'uploadFile',
            'files/upload', '/api/v1/files', 'attachment', 'multipart', 'image_type',
            'upload_url', 'img_url', 'content_type')
for pat in patterns:
    idxs = [m.start() for m in re.finditer(re.escape(pat), js)]
    if not idxs:
        continue
    print()
    print('===', pat, '(%d hits)' % len(idxs))
    for i in idxs[:3]:
        start = max(0, i - 260)
        snip = js[start:i + 300].replace('\n', ' ')
        print('--', snip[:540])
