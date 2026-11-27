# Probe POST /api/v1/files/ with a guest token: can our tier upload images?
import base64
import json
import struct
import urllib.request
import uuid
import zlib

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36'}


def make_png(rgb, size=64):
    def chunk(typ, data):
        c = typ + data
        return struct.pack('>I', len(data)) + c + struct.pack('>I', zlib.crc32(c) & 0xffffffff)
    ihdr = struct.pack('>IIBBBBB', size, size, 8, 2, 0, 0, 0)
    raw = b''.join(b'\x00' + bytes(rgb) * size for _ in range(size))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr)
            + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


PNG = make_png((255, 0, 0))

# guest token
req = urllib.request.Request('https://chat.z.ai/api/v1/auths/',
                             headers={**UA, 'Accept': 'application/json'})
TOKEN = json.loads(urllib.request.urlopen(req, timeout=30).read())['token']
print('guest token ok')

# multipart upload
boundary = uuid.uuid4().hex
body = b''
body += ('--%s\r\nContent-Disposition: form-data; name="file"; '
         'filename="red.png"\r\nContent-Type: image/png\r\n\r\n'
         % boundary).encode() + PNG + ('\r\n--%s--\r\n' % boundary).encode()
req = urllib.request.Request(
    'https://chat.z.ai/api/v1/files/', data=body, method='POST',
    headers={**UA,
             'Authorization': 'Bearer ' + TOKEN,
             'Accept': 'application/json',
             'Content-Type': 'multipart/form-data; boundary=' + boundary,
             'Origin': 'https://chat.z.ai', 'Referer': 'https://chat.z.ai/'})
try:
    resp = urllib.request.urlopen(req, timeout=60)
    print('HTTP', resp.status)
    print(resp.read().decode('utf-8', 'replace')[:600])
except urllib.error.HTTPError as e:
    print('HTTP', e.code)
    print(e.read().decode('utf-8', 'replace')[:600])
