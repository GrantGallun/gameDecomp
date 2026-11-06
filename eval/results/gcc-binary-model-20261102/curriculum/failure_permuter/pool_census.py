"""How much of the dev pool is left for a fresh panel? (diagnostic only, writes nothing else)

Mirrors ledger_retrain/freeze_panel.select's eligibility (dev-only repositories, not excluded
by v9's exclusion set, 8-192 words, no prior content key, classifiable) but without its
1,536-unit screening cap, and counts candidate functions and distinct projects per stratum.
"""
from collections import Counter, defaultdict
import json
import sys

import fp_env as env
import panel_v9 as v9

freeze, rc, old = v9.v4.freeze, v9.rc, v9.old
sys.path.insert(0, str(env.EXP / 'v3/runtime/frame_store_snapshot'))
from lift import Unlift

projects, keys, history, aliases = rc.prior_data()
index = list(old.jsonl(old.INDEX))
groups = defaultdict(set)
for r in index:
    if r.get('repo') and r.get('use') in ('train', 'dev', 'test', 'sealed'):
        groups[r['repo'].casefold()].add(r['use'])
pool = old.split.metadata_pools(index, 1_000_000)['dev']
eligible = [r for r in pool if r['repo'].casefold() not in projects and groups[r['repo'].casefold()] == {'dev'}
            and r['repo'].casefold().split('/')[-1] not in aliases and 'snowboardkid' not in r['repo'].casefold()]
by_stratum, projects_by = Counter(), defaultdict(set)
for r in eligible:
    trace = old.TRACES / (r['key'] + '.json.gz')
    if not trace.exists() or trace.stat().st_size > 3_000_000:
        continue
    blob = trace.read_bytes()
    unit, functions = v9.v6.project_trace(blob)
    for facts in functions:
        if not 8 <= len(facts['words']) <= 192:
            continue
        fk = {**old.keys(facts), 'word_key': freeze.word_key(facts['words'])}
        if keys.intersection(fk.values()):
            continue
        try:
            s = freeze.previous.stratum(facts)
        except (Unlift, ValueError, AssertionError, KeyError, IndexError, NotImplementedError):
            continue
        by_stratum[s] += 1
        projects_by[s].add(r['repo'].casefold())
print('dev-only eligible units', len(eligible), 'distinct projects', len({r['repo'].casefold() for r in eligible}))
print('quotas', freeze.previous.QUOTAS)
for s in sorted(by_stratum):
    print(f'{s:16} candidate functions {by_stratum[s]:5}  distinct projects {len(projects_by[s]):4}')
