"""Comparator: compile the frozen 16-option pool for each row. No localization, no search.

  wsl: python blind_pool.py --rows ROWS.jsonl --out results/NAME --work ~/decomp/experiments/NAME

Uses fp_search.Case, so compile, link and full_grade are identical to the permuter's.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import fp_env as env
from fp_search import Case


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--rows', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--work', type=Path, required=True)
    a = p.parse_args()
    edits = env.frozen_edits()
    data = [json.loads(x) for x in a.rows.read_bytes().splitlines()]
    a.out.mkdir(parents=True, exist_ok=False)
    a.work.mkdir(parents=True, exist_ok=False)
    cases = []
    with (a.out / 'attempts.jsonl').open('x') as log:
        for i, row in enumerate(data):
            case = Case(row, a.work / f'{i:03d}', 17, 900)
            root = case.evaluate(row['before']['source'], 'root')
            best, exact = root['key'], False
            options = edits.proposals(row['before']['source'], None, limit=16)
            for k, e in enumerate(options):
                o = case.evaluate(edits.apply_edit(row['before']['source'], e), f'opt-{k:02d}')
                log.write(json.dumps(dict(case_id=row['id'], function=row['function'], option=e['id'], family=e['family'],
                                          compiled=o['compiled'], linked=o['linked'], exact=o['exact'],
                                          key=list(o['key']) if o['linked'] else None)) + '\n')
                best = min(best, o['key'])
                exact |= o['exact']
            cases.append(dict(id=row['id'], function=row['function'], root=list(root['key']) if root['linked'] else None,
                              options=len(options), compiles=case.compiles, exact=exact, best=list(best),
                              improved=root['linked'] and best < root['key']))
            print(f"{i+1}/{len(data)} {row['function'][:28]:28} root {cases[-1]['root']} best {cases[-1]['best']} exact {exact}", flush=True)
    total = dict(cases=len(cases), exact=sum(c['exact'] for c in cases), improved=sum(bool(c['improved']) for c in cases),
                 compiles=sum(c['compiles'] for c in cases), rows_sha256=env.sha(a.rows.read_bytes()))
    (a.out / 'summary.json').write_text(json.dumps(dict(total=total, cases=cases), indent=1))
    print(json.dumps(total))


if __name__ == '__main__':
    main()
