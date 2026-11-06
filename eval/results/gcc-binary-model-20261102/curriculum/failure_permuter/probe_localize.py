"""Localization accuracy on TRAIN-bank rows whose corrupted line is known (no fresh data).

For each synthetic corruption, is the corrupted line among the failing sites, and at what
rank? Declaration (hardreg) corruptions emit no instruction of their own, so they are
reported separately as a family localization cannot point at directly.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import json
from pathlib import Path
import sys

import fp_env as env
from fp_localize import failing_sites, word_owners

DATA = env.RC / 'data/full-v1'


def rows(path):
    return [json.loads(x) for x in Path(path).read_bytes().splitlines()]


def main(out):
    rel = env.release()
    align = env.metrics().align
    labels = {r['id']: r for r in rows(DATA / 'labels.jsonl')}
    result, summary = [], defaultdict(Counter)
    for r in rows(DATA / 'inputs.jsonl'):
        lab = labels[r['id']]
        kind = lab['kind']
        before = r['before']
        obj = rel.Elf(Path(before['object']).read_bytes()).code(r['function'])
        owners = word_owners(before['source'], r['function'], r['flags'], obj)
        rec = dict(id=r['id'], kind=kind, partition=r['partition'])
        if 'refused' in owners:
            rec['refused'] = owners['refused']
            summary[kind]['refused'] += 1
            result.append(rec)
            continue
        target = tuple(bytes.fromhex(w) for w in r['target_words'])
        cand = bytes.fromhex(before['code_hex'])
        cand = tuple(cand[i:i + 4] for i in range(0, len(cand), 4))
        if len(cand) != owners['n']:
            rec['refused'] = 'linked_extent_differs_from_object'
            summary[kind]['refused'] += 1
            result.append(rec)
            continue
        a = align(target, cand)
        sites = failing_sites(a['edits'], owners['words'], len(cand))
        lines = [s['line'] for s in sites]
        rec.update(word_distance=a['distance'], sites=lines, lines_known=owners['lines_known'], words=owners['n'],
                   line_table=owners['line_table'])
        summary[kind]['localized'] += 1
        summary[kind]['frame_site'] += 'frame' in lines
        if kind == 'synthetic_corruption':
            c = lab['provenance']['corruption']
            fam = c['family']
            rec.update(corruption_line=c['line'], family=fam)
            hit = c['line'] in lines
            summary['by_family:' + fam]['n'] += 1
            summary['by_family:' + fam]['hit'] += hit
            if hit:
                rank = lines.index(c['line'])
                summary['by_family:' + fam]['rank0' if rank == 0 else 'rank1-2' if rank < 3 else 'rank3+'] += 1
            rec['hit'] = hit
        result.append(rec)
        print(kind[:9], r['function'][:28].ljust(28), 'd', a['distance'], 'sites', lines[:6], rec.get('corruption_line'), rec.get('hit'), flush=True)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(dict(summary={k: dict(v) for k, v in summary.items()}, rows=result), indent=1))
    print(json.dumps({k: dict(v) for k, v in summary.items()}, indent=1))


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else env.HERE / 'results/localize-train.json')
