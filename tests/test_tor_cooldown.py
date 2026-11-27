# Tor-relay cooldown semantics: no_cooldown ON = ABSOLUTE (nothing ever
# sticks, including explicit-second dead-deployment exiles); OFF restores
# cooldown behaviour. Run: python tests/test_tor_cooldown.py
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from glm2api import relays as relays_mod
from glm2api.relays import EgressPool


class FakeDB:
    def __init__(self):
        self.kv = {}

    def get_setting(self, k, d=None):
        return self.kv.get(k, d)

    def set_setting(self, k, v):
        self.kv[k] = v


fake_db = FakeDB()
real_db = relays_mod.db
relays_mod.db = fake_db
try:
    pool = EgressPool()
    TR = "tor-relay:https://tor.example.com"
    R = "relay:https://r.example.com"

    # no_cooldown default ON — ABSOLUTE: no-arg, 600s transport AND 24h
    # dead-deployment exiles all vanish for tor relays
    pool.cooldown(TR)
    assert pool.cooldown_left(TR) == 0, "no-arg cooldown stuck with no_cooldown ON"
    pool.cooldown(TR, seconds=600)
    assert pool.cooldown_left(TR) == 0, "600s transport cooldown stuck with no_cooldown ON"
    pool.cooldown(TR, seconds=86400)
    assert pool.cooldown_left(TR) == 0, "24h dead-relay cooldown stuck with no_cooldown ON"
    print("tor no_cooldown=ON absolute: OK (nothing ever sticks)")

    # normal relays keep full cooldown behaviour
    pool.cooldown(R)
    assert 0 < pool.cooldown_left(R) <= 600
    pool.cooldown(R, seconds=86400)
    assert pool.cooldown_left(R) > 23 * 3600
    print("normal relay cooldowns intact: OK")

    # no_cooldown OFF -> tor relays get gentle 10min IP-block bench and
    # explicit seconds stick
    pool.save_tor_settings(no_cooldown=False)
    pool.cooldown(TR)
    assert 0 < pool.cooldown_left(TR) <= 600, "IP-block bench missing with no_cooldown OFF"
    pool.cooldown(TR, seconds=86400)
    assert pool.cooldown_left(TR) > 23 * 3600, "explicit seconds must stick with no_cooldown OFF"
    print("tor no_cooldown=OFF restores cooldowns: OK")

    # aux_relays includes tor relays when enabled (models-list fetch path)
    pool.clear_cooldowns()
    pool.save_tor_relays("https://tor.example.com", enabled=True)
    aux = pool.aux_relays()
    assert "https://tor.example.com" in aux, aux
    print("aux_relays includes tor relays: OK")
finally:
    relays_mod.db = real_db

print("ALL TOR COOLDOWN TESTS PASSED")
