# Per-account + per-egress counters: db.account_served() and stats.egress_result().
# Run: python tests/test_counters.py
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from glm2api import db  # noqa: E402

# -- per-account: report_account_error then account_served -------------------
db._conn = sqlite3.connect(os.path.join(tempfile.mkdtemp(), 't.db'),
                           check_same_thread=False)
db._conn.row_factory = sqlite3.Row
db._init(db._conn)
c = db._connect()
c.execute('INSERT INTO accounts(email,password,status,created_at) VALUES(?,?,?,?)',
          ('t@x.pl', 'pw', 'active', 0))
c.commit()
aid = c.execute('SELECT id FROM accounts WHERE email=?', ('t@x.pl',)).fetchone()['id']

db.report_account_error(aid, 'boom')
db.report_account_error(aid, 'boom2')
a = db.get_account(aid)
assert a['consecutive_errors'] == 2 and a['fail_count'] == 2, dict(a)
assert a['total_requests'] == 0, 'fresh account must start at 0'

db.account_served(aid)
a = db.get_account(aid)
assert a['total_requests'] == 1, a['total_requests']
assert a['consecutive_errors'] == 0 and not a['last_error'], dict(a)
assert a['fail_count'] == 2, 'lifetime fails must survive the streak reset'
db.account_served(aid)
assert db.get_account(aid)['total_requests'] == 2
print('account_served: OK (reqs increment, streak clears, lifetime fails persist)')

# -- per-egress: stats.egress_result + persistence roundtrip + map bound -----
from glm2api.stats import Stats, stats  # noqa: E402

stats.egress_result('relay:https://a.dev', True)
stats.egress_result('relay:https://a.dev', True)
stats.egress_result('relay:https://a.dev', False, 'payment required')
m = stats.by_egress['relay:https://a.dev']
assert m['served'] == 2 and m['errors'] == 1, m
assert m['last_error'] == 'payment required', m

raw = stats.serialize()
s2 = Stats()
s2.load(raw)
assert s2.by_egress['relay:https://a.dev']['served'] == 2, 'lost in roundtrip'
snap = stats.snapshot()
assert snap['by_egress']['relay:https://a.dev']['errors'] == 1, 'missing in snapshot'

for i in range(350):
    stats.egress_result('w-%d' % i, True)
assert len(stats.by_egress) <= 300, len(stats.by_egress)
print('egress_result: OK (served/errors/last_error, roundtrip, map bounded at',
      len(stats.by_egress), 'entries)')

print('ALL COUNTER TESTS PASSED')
