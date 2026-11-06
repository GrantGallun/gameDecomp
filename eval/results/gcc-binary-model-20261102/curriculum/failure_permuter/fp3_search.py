"""Permuter v3 search: rank each state's candidates, try them in capped rounds, advance early.

  wsl: python fp3_search.py --rows ROWS --out results/NAME --work ~/decomp/experiments/NAME
       --scorer features:results/ranker/features-not0.json | prior:order-v2.json  --cap K [--depth 12]

Per level: every frontier state's candidates (fp2 moves + frozen pool at round 0) are scored
with ranker_data.features -- the exact function the ranker was trained on -- and sorted.
Rounds then try the next `cap` candidates of every frontier state; as soon as a round has
produced any strictly improving child, the level ends and the best `beam` children advance.
A state's later candidates are reached only when no frontier state has improved yet, so
nothing is discarded, only deferred. Case, localization, grading and logging are v1's.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import time

import fp_env as env
import ranker_data
import ranker_fit
from fp2_moves import arrange, moves
from fp_search import Case, localize


def make_scorer(spec):
    kind, _, path = spec.partition(':')
    obj = json.loads(Path(path).read_bytes())
    if kind == 'features':
        return lambda x, family: ranker_fit.score(obj, x), env.sha(Path(path).read_bytes())
    if kind == 'prior':
        rates = {f: s['rate'] for f, s in obj['stats'].items()}
        return lambda x, family: rates.get(family, 0.0), env.sha(Path(path).read_bytes())
    raise SystemExit('scorer must be features:PATH or prior:PATH')


def search(row, work, log, scorer, cap, budget=300, beam=3, depth=12, max_sites=6, seconds=1800):
    started = time.monotonic()
    case = Case(row, work, budget, seconds)
    root_source = row['before']['source']
    root = case.evaluate(root_source, 'root')
    summary = dict(id=row['id'], project=row.get('project'), function=case.fn, root_linked=root['linked'],
                   root=list(root['key']) if root['linked'] else None)
    if not root['linked']:
        return dict(summary, stopped='root_not_linked', compiles=case.compiles, exact=False)
    edits, size = env.frozen_edits(), len(row['target_words'])
    best, best_path, frontier, stopped, levels = root, [], [(root_source, root, [])], None, []
    for level in range(depth):
        queues = []
        for source, state, path in frontier:
            loc = localize(case, source, state, max_sites)
            cands = moves(source, loc['lines'], frame=loc['frame'], offset_branch_lines=loc.get('offset_branches', ()))
            if level == 0:
                cands += [dict(family='frozen_' + e['family'], detail=dict(id=e['id'], line=e['line']),
                               source=edits.apply_edit(source, e)) for e in edits.proposals(source, None, limit=16)]
            cands = arrange(cands, source)
            ctx = dict(localized=loc.get('lines'), level=level, parent_key=list(state['key']),
                       frame_site=loc.get('frame'), offset_branches=loc.get('offset_branches'))
            for c in cands:
                c['score'] = scorer(ranker_data.features(dict(ctx, move=dict(family=c['family'], detail=c['detail'])), source, size), c['family'])
                c['tie'] = hashlib.sha256(c['source'].encode()).hexdigest()
            cands.sort(key=lambda c: (-c['score'], c['tie']))
            queues.append(dict(source=source, state=state, path=path, loc=loc, cands=cands, pos=0))
        children, tried, rounds = [], 0, 0
        while not stopped:
            progressed = False
            rounds += 1
            for q in queues:
                chunk = q['cands'][q['pos']:q['pos'] + cap]
                q['pos'] += cap
                progressed |= bool(chunk)
                for c in chunk:
                    if case.compiles >= budget:
                        stopped = 'budget'
                        break
                    if env.text_sha(c['source']) in case.seen:
                        continue
                    o = case.evaluate(c['source'], f'{level}-{case.compiles:04d}')
                    tried += 1
                    state, step = q['state'], dict(family=c['family'], detail=c['detail'])
                    log.write(json.dumps(dict(case_id=row['id'], function=case.fn, level=level, round=rounds,
                        parent_sha256=state['source_sha256'], parent_key=list(state['key']), path=q['path'], move=step,
                        score=c['score'], rank=q['cands'].index(c), localized=q['loc'].get('lines'),
                        frame_site=q['loc'].get('frame'), offset_branches=q['loc'].get('offset_branches'),
                        localize_refused=q['loc'].get('refused'), source=c['source'], source_sha256=o['source_sha256'],
                        compiled=o['compiled'], linked=o['linked'], exact=o['exact'], status=o['status'],
                        key=list(o['key']) if o['linked'] else None, improved=o['linked'] and o['key'] < state['key'])) + '\n')
                    if o['linked'] and o['key'] < state['key']:
                        children.append((c['source'], o, q['path'] + [step]))
                    if o['key'] < best['key']:
                        best, best_path = o, q['path'] + [step]
                    if o['exact']:
                        stopped = 'exact'
                        break
                if stopped:
                    break
            if children or not progressed:
                break
        levels.append(dict(level=level, frontier=len(frontier), tried=tried, rounds=rounds, improving=len(children)))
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
    p.add_argument('--scorer', required=True)
    p.add_argument('--cap', type=int, required=True)
    p.add_argument('--depth', type=int, default=12)
    p.add_argument('--budget', type=int, default=300)
    a = p.parse_args()
    scorer, scorer_sha = make_scorer(a.scorer)
    data = [json.loads(x) for x in a.rows.read_bytes().splitlines()]
    a.out.mkdir(parents=True, exist_ok=False)
    a.work.mkdir(parents=True, exist_ok=False)
    results = []
    with (a.out / 'attempts.jsonl').open('x') as log:
        for i, row in enumerate(data):
            r = search(row, a.work / f'{i:03d}', log, scorer, a.cap, a.budget, depth=a.depth)
            results.append(r)
            print(f"{i+1}/{len(data)} {r['function'][:28]:28} root {r.get('root')} best {r.get('best')} exact {r['exact']} "
                  f"compiles {r['compiles']} {r['stopped']} {[s['family'] for s in r.get('best_path', [])]}", flush=True)
    total = dict(cases=len(results), exact=sum(r['exact'] for r in results), improved=sum(bool(r.get('improved')) for r in results),
                 words_left=sum(r['best'][0] for r in results if r.get('best')), compiles=sum(r['compiles'] for r in results),
                 rows_sha256=env.sha(a.rows.read_bytes()), scorer=a.scorer, scorer_sha256=scorer_sha, cap=a.cap, depth=a.depth, budget=a.budget)
    (a.out / 'summary.json').write_text(json.dumps(dict(total=total, cases=results), indent=1))
    print(json.dumps(total))


if __name__ == '__main__':
    main()
