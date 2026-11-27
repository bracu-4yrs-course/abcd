# Find z.ai's real image message wire format from its public frontend JS.
import re
import urllib.request

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36'}


def get(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode('utf-8', 'replace')


html = get('https://chat.z.ai/')
scripts = sorted(set(re.findall(r'(/_next/static/[^"\'\s>]+\.js)', html)))
print('script chunks:', len(scripts))

patterns = ('image_url', 'file_url', 'fileUrl', 'uploadFile', 'files/upload',
            'file_id', 'attachment', 'imageUpload', 'multipart', 'imageUrl')
hits = {}
for s in scripts[:60]:
    url = 'https://chat.z.ai' + s
    try:
        js = get(url, timeout=30)
    except Exception:
        continue
    for pat in patterns:
        if pat in js:
            m = re.search(re.escape(pat), js)
            start = max(0, m.start() - 250)
            snippet = js[start:m.end() + 250].replace('\n', ' ')
            hits.setdefault(pat, []).append((s.rsplit('/', 1)[-1][:24], snippet[:480]))
            break

for pat in sorted(hits):
    print()
    print('===', pat, '(%d chunks)' % len(hits[pat]))
    for chunk, snip in hits[pat][:2]:
        print('--', chunk)
        print('   ', snip)
