import json
import urllib.request

req = urllib.request.Request("https://babsbsb-glm-worker.hf.space/health")
d = json.loads(urllib.request.urlopen(req, timeout=30).read())
print(json.dumps(d.get("captcha_factory"), indent=1)[:700])
