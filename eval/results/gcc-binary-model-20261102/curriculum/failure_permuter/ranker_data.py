"""Ranking dataset from the shuffled TRAIN exploration: one row per attempted move.

  python ranker_data.py            -> results/ranker/data.jsonl

Label: `improved` (strictly closer (word, byte) than the state the move was applied to).
Group: the state (case_id, parent_sha256) -- the unit a ranker orders. Fold: the
exploration shard (train-r2/shard-k.jsonl = rows i % 3 == k), so folds are disjoint by
function. Features use only what the search knows when it ranks: the parent source, the
localized lines, the move descriptor, the parent's distance and the target's size. Never
the move's own outcome. `window` is a compact text view (move header, implicated lines,
unified diff parent -> candidate) for a model that reads code.
"""
from __future__ import annotations

import difflib
import json
import math
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
FAMILIES = ['move', 'long_move', 'label_move', 'decl_bind', 'decl_order', 'register', 'swap', 'invert_if',
            'frame_size', 'frozen_hardreg', 'frozen_comparison', 'frozen_arithmetic', 'frozen_signedness', 'frozen_literal']
DECL = re.compile(r'^\s*(?:register\s+)?(?:unsigned\s+|signed\s+)?(?:int|char|short|long)\s+([A-Za-z_]\w*)\b')


def rows(path):
    return [json.loads(x) for x in Path(path).read_bytes().splitlines()]


def edit_line(move, parent_lines):
    d = move['detail']
    if 'line' in d:
        return d['line']
    if 'branch_line' in d:
        return d['branch_line']
    if 'name' in d:
        for i, t in enumerate(parent_lines, 1):
            m = DECL.match(t)
            if m and m[1] == d['name']:
                return i
    return None


def features(a, parent, target_words):
    lines = parent.split('\n')
    sites = a['localized'] or []
    fam = a['move']['family']
    line = edit_line(a['move'], lines)
    d = a['move']['detail']
    uses = 0
    if 'name' in d:
        uses = sum(bool(re.search(r'\b%s\b' % re.escape(d['name']), lines[s - 1])) for s in sites if 1 <= s <= len(lines))
    dist = min((abs(line - s) for s in sites), default=99) if line is not None else 99
    by = d.get('by', 0) if isinstance(d.get('by', 0), int) else 0
    f = {'fam=' + x: float(fam == x) for x in FAMILIES}
    f.update(level=a['level'], parent_words=math.log1p(a['parent_key'][0]), parent_bytes=math.log1p(a['parent_key'][1]),
             target_words=math.log1p(target_words), magnitude=abs(by), down=float(by > 0), up=float(by < 0),
             on_site=float(dist == 0), near_site=float(dist <= 1), site_distance=min(dist, 20) / 20,
             site_rank=(sites.index(line) if line in sites else 6) / 6, n_sites=len(sites) / 6,
             frame_site=float(bool(a['frame_site'])), offset_branch=float(bool(a.get('offset_branches'))),
             decl_uses_on_sites=uses, relative_line=(line or 0) / max(1, len(lines)))
    return f


def window(a, parent, limit=1400):
    p, c = parent.split('\n'), a['source'].split('\n')
    sites = a['localized'] or []
    head = [f"move {a['move']['family']} {json.dumps(a['move']['detail'], sort_keys=True)}",
            f"parent distance {a['parent_key'][0]} words {a['parent_key'][1]} bytes",
            'implicated: ' + ' | '.join(p[s - 1].strip() for s in sites[:3] if 1 <= s <= len(p))]
    diff = [x for x in difflib.unified_diff(p, c, lineterm='', n=2)][2:]
    return '\n'.join(head + diff)[:limit]


def main():
    out = HERE / 'results/ranker/data.jsonl'
    out.parent.mkdir(parents=True, exist_ok=True)
    cases = {}
    for k in range(3):
        for r in rows(HERE / f'train-r2/shard-{k}.jsonl'):
            cases[r['id']] = (k, r)
    n = 0
    with out.open('x', encoding='utf-8') as f:
        for k in range(3):
            attempts = rows(HERE / f'results/train-explore-s{k}/attempts.jsonl')
            sources = {}
            for a in attempts:
                sources[a['source_sha256']] = a['source']
            for cid, (fold, r) in cases.items():
                if fold == k:
                    sources[r['before']['source_sha256']] = r['before']['source']
            for a in attempts:
                fold, r = cases[a['case_id']]
                assert fold == k, 'attempt outside its shard'
                parent = sources[a['parent_sha256']]
                f.write(json.dumps(dict(case_id=a['case_id'], state=a['case_id'] + '@' + a['parent_sha256'][:16], fold=fold,
                    family=a['move']['family'], improved=bool(a['improved']), exact=a['exact'], linked=a['linked'],
                    gain=(a['parent_key'][0] - a['key'][0]) if a['linked'] else None,
                    x=features(a, parent, len(r['target_words'])), window=window(a, parent))) + '\n')
                n += 1
    print('rows', n, '->', out)


if __name__ == '__main__':
    main()
