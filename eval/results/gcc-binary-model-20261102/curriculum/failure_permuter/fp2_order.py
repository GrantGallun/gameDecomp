"""Permuter v2's family order, from TRAIN exploration attempts only.

  python fp2_order.py --rows train-r2/inference-all.jsonl --out order.json RUN [RUN ...]

Each RUN is a shuffled (unordered) exploration of one shard of the TRAIN rows; together the
shards must be exactly the rows in --rows, with one shuffle seed. That keeps the per-family
rates free of any earlier order and guarantees no fresh outcome is read.
Rate = (improved + 1) / (tried + 2): improved means strictly closer (word, byte) than the
state the move was applied to. Families sort by rate, highest first.
"""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

p = argparse.ArgumentParser(description=__doc__)
p.add_argument('--rows', type=Path, required=True)
p.add_argument('--out', type=Path, required=True)
p.add_argument('runs', type=Path, nargs='+')
a = p.parse_args()
if 'train' not in a.rows.parent.name:
    raise SystemExit('Order must come from TRAIN rows')
want = sorted(json.loads(x)['id'] for x in a.rows.read_bytes().splitlines())
seeds, got = set(), []
for run in a.runs:
    s = json.loads((run / 'summary.json').read_bytes())
    if not s['total'].get('shuffle'):
        raise SystemExit(f'{run} is not a shuffled exploration')
    seeds.add(s['total']['shuffle'])
    got += [c['id'] for c in s['cases']]
if len(seeds) != 1 or sorted(got) != want:
    raise SystemExit('Runs do not cover exactly these TRAIN rows with one seed')
tried, improved, exact, gain = Counter(), Counter(), Counter(), Counter()
for run in a.runs:
    for line in (run / 'attempts.jsonl').read_bytes().splitlines():
        r = json.loads(line)
        f = r['move']['family']
        tried[f] += 1
        if r['improved']:
            improved[f] += 1
            gain[f] += r['parent_key'][0] - r['key'][0]
        exact[f] += r['exact']
rate = {f: (improved[f] + 1) / (tried[f] + 2) for f in tried}
order = sorted(tried, key=lambda f: (-rate[f], -tried[f], f))
a.out.write_text(json.dumps(dict(schema='failure-permuter-v2-order-v1', order=order,
    runs=[str(r) for r in a.runs], rows_sha256=hashlib.sha256(a.rows.read_bytes()).hexdigest(), shuffle=seeds.pop(),
    stats={f: dict(tried=tried[f], improved=improved[f], exact=exact[f], rate=round(rate[f], 4),
                   mean_word_gain_when_improved=round(gain[f] / improved[f], 2) if improved[f] else None) for f in order}),
    indent=1) + '\n')
for f in order:
    print(f'{f:20} tried {tried[f]:5} improved {improved[f]:4} exact {exact[f]:3} rate {rate[f]:.4f}')
