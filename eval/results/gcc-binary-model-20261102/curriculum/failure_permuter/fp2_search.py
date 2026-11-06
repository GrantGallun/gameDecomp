"""Permuter v2 search: fp_search (v1) with fp2 moves and a candidate arrangement.

  wsl: python fp2_search.py --rows ROWS --out results/NAME --work ~/decomp/experiments/NAME
       [--order order.json | --shuffle SEED] [--budget 300]

Differences from v1, and nothing else: candidates come from fp2_moves (v1 families + long
moves); the frozen 16-option pool joins the same candidate list at round 0 instead of being
appended after it; the combined list is arranged by a TRAIN-derived family order
(`--order`) or a seeded shuffle (`--shuffle`, exploration). Case, localization, grading,
acceptance, beam and logging are v1's own code (imported from fp_search).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import time

import fp_env as env
from fp2_moves import arrange, moves
from fp_search import Case, localize


def search(row, work, log, budget=300, beam=3, depth=4, max_sites=6, seconds=1800, order=None, shuffle_seed=None):
    started = time.monotonic()
    case = Case(row, work, budget, seconds)
    root_source = row['before']['source']
    root = case.evaluate(root_source, 'root')
    summary = dict(id=row['id'], project=row.get('project'), function=case.fn, root_linked=root['linked'],
                   root=list(root['key']) if root['linked'] else None)
    if not root['linked']:
        return dict(summary, stopped='root_not_linked', compiles=case.compiles, exact=False)
    best, best_path, frontier, stopped, levels = root, [], [(root_source, root, [])], None, []
    edits = env.frozen_edits()
    for level in range(depth):
        children, tried = [], 0
        for source, state, path in frontier:
            loc = localize(case, source, state, max_sites)
            cands = moves(source, loc['lines'], frame=loc['frame'], offset_branch_lines=loc.get('offset_branches', ()))
            if level == 0:
                cands += [dict(family='frozen_' + e['family'], detail=dict(id=e['id'], line=e['line']),
                               source=edits.apply_edit(source, e)) for e in edits.proposals(source, None, limit=16)]
            cands = arrange(cands, source, order=order, shuffle_seed=shuffle_seed)
            for c in cands:
                if case.compiles >= budget:
                    stopped = 'budget'
                    break
                if env.text_sha(c['source']) in case.seen:
                    continue
                o = case.evaluate(c['source'], f'{level}-{case.compiles:04d}')
                tried += 1
                step = dict(family=c['family'], detail=c['detail'])
                log.write(json.dumps(dict(case_id=row['id'], function=case.fn, level=level, parent_sha256=state['source_sha256'],
                    parent_key=list(state['key']), path=path, move=step, localized=loc.get('lines'), frame_site=loc.get('frame'),
                    offset_branches=loc.get('offset_branches'), localize_refused=loc.get('refused'), source=c['source'],
                    source_sha256=o['source_sha256'], compiled=o['compiled'], linked=o['linked'], exact=o['exact'],
                    status=o['status'], key=list(o['key']) if o['linked'] else None,
                    improved=o['linked'] and o['key'] < state['key'])) + '\n')
                if o['linked'] and o['key'] < state['key']:
                    children.append((c['source'], o, path + [step]))
                if o['key'] < best['key']:
                    best, best_path = o, path + [step]
                if o['exact']:
                    stopped = 'exact'
                    break
            if stopped:
                break
        levels.append(dict(level=level, frontier=len(frontier), tried=tried, improving=len(children)))
        if stopped:
            break
        children.sort(key=lambda x: x[1]['key'])
        frontier, keys = [], set()
        for ch in children:
            if ch[1]['source_sha256'] not in keys:
                keys.add(ch[1]['source_sha256'])
                frontier.append(ch)
            if len(frontier) >= beam:
                break
        if not frontier:
            stopped = 'no_improvement'
            break
    log.flush()
    return dict(summary, stopped=stopped or 'depth', compiles=case.compiles, exact=best['exact'],
                best=list(best['key']), best_path=best_path, best_source_sha256=best['source_sha256'],
                improved=best['key'] < root['key'], levels=levels, seconds=time.monotonic() - started)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--rows', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--work', type=Path, required=True)
    p.add_argument('--order', type=Path)
    p.add_argument('--shuffle')
    p.add_argument('--budget', type=int, default=300)
    a = p.parse_args()
    if bool(a.order) == bool(a.shuffle):
        raise SystemExit('Give exactly one of --order or --shuffle')
    order = json.loads(a.order.read_bytes())['order'] if a.order else None
    data = [json.loads(x) for x in a.rows.read_bytes().splitlines()]
    a.out.mkdir(parents=True, exist_ok=False)
    a.work.mkdir(parents=True, exist_ok=False)
    results = []
    with (a.out / 'attempts.jsonl').open('x') as log:
        for i, row in enumerate(data):
            r = search(row, a.work / f'{i:03d}', log, a.budget, order=order, shuffle_seed=a.shuffle)
            results.append(r)
            print(f"{i+1}/{len(data)} {r['function'][:28]:28} root {r.get('root')} best {r.get('best')} exact {r['exact']} "
                  f"compiles {r['compiles']} {r['stopped']} {[s['family'] for s in r.get('best_path', [])]}", flush=True)
    total = dict(cases=len(results), exact=sum(r['exact'] for r in results), improved=sum(bool(r.get('improved')) for r in results),
                 compiles=sum(r['compiles'] for r in results), rows_sha256=env.sha(a.rows.read_bytes()), budget=a.budget,
                 order_sha256=env.sha(a.order.read_bytes()) if a.order else None, shuffle=a.shuffle)
    (a.out / 'summary.json').write_text(json.dumps(dict(total=total, cases=results), indent=1))
    print(json.dumps(total))


if __name__ == '__main__':
    main()
