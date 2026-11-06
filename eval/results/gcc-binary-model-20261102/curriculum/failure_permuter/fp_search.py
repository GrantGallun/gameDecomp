"""Failure-site permutation search: localize the diff, permute there, compile, keep improvements.

  wsl: python fp_search.py --rows ROWS.jsonl --out results/NAME --work ~/decomp/experiments/NAME
       [--labels LABELS.jsonl --kind real_repair] [--budget 300]

Every compile goes through the release runtime's Checker and is graded by full_grade on the
linked image, exactly as repair_choice/grade_panel.py grades. No model and no target C: the
only target information is its linked bytes. Round 0 also includes the frozen 16-option pool,
so this pool always contains the blind pool. Every attempt (source, move, parent, outcome) is
logged to attempts.jsonl -- the record is the training set for a later learned stage.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import time

import fp_env as env
from fp_localize import FRAME, failing_sites, offset_only_branches, word_owners
from fp_moves import moves

INF = (float('inf'), float('inf'))


class Case:
    def __init__(self, row, work, budget, seconds):
        self.rel, self.metrics = env.release(), env.metrics()
        self.fn, self.flags = row['function'], row['flags']
        self.image = Path(row['reference_elf'])
        blob = self.image.read_bytes()
        if env.sha(blob) != row['context_sha256']:
            raise ValueError('Reference ELF changed')
        self.ref = self.rel.Elf(blob)
        self.target = self.ref.code(self.fn)
        if self.target.hex() != ''.join(row['target_words']):
            raise ValueError('Target bytes differ from the frozen input')
        work.mkdir(parents=True, exist_ok=False)
        self.ck = self.rel.Checker(work, budget + 1, seconds)
        self.ck.linker.limit = budget + 2
        self.compiles, self.seen = 0, {}

    def evaluate(self, source, label):
        key = env.text_sha(source)
        if key in self.seen:
            return self.seen[key]
        a = self.ck.attempt(source, self.fn, self.flags, self.image, label)
        self.compiles += 1
        out = dict(source_sha256=key, compiled=bool(a['compile']['compiled']), linked=False, exact=False,
                   key=INF, comparison=None, object_code=None, status=a['status'])
        if 'comparison' in a and a['comparison'].get('address_equal'):
            d = Path(a['directory'])
            cand = self.rel.Elf((d / 'check/candidate.elf').read_bytes()).code(self.fn)
            cmp = self.metrics.compare(self.target, cand)
            exact = self.rel.full_grade(self.ref, self.fn, a)
            if exact != (cand == self.target):
                raise ValueError('Independent exactness differs')
            out.update(linked=True, exact=exact, key=(cmp['word_distance'], cmp['byte_distance']), comparison=cmp, code=cand,
                       object_code=self.rel.Elf((d / 'candidate.o').read_bytes()).code(self.fn))
        self.seen[key] = out
        return out


def localize(case, source, state, max_sites):
    owners = word_owners(source, case.fn, case.flags, state['object_code'])
    if 'refused' in owners:
        return dict(refused=owners['refused'], lines=[], frame=False)
    edits = state['comparison']['word_alignment']['edits']
    sites = failing_sites(edits, owners['words'], len(owners['words']))
    lines = [s['line'] for s in sites if s['line'] != FRAME]
    words = lambda b: tuple(b[i:i + 4] for i in range(0, len(b), 4))
    branches = offset_only_branches(edits, words(case.target), words(state['code']), owners['words'])
    return dict(lines=lines[:max_sites], all_lines=lines, frame=any(s['line'] == FRAME for s in sites),
                offset_branches=branches, words=owners['n'], lines_known=owners['lines_known'])


def search(row, work, log, budget=300, beam=3, depth=4, max_sites=6, seconds=1800):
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
                for e in edits.proposals(source, None, limit=16):
                    cands.append(dict(family='frozen_' + e['family'], detail=dict(id=e['id'], line=e['line']),
                                      source=edits.apply_edit(source, e)))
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
                    offset_branches=loc.get('offset_branches'),
                    localize_refused=loc.get('refused'), source=c['source'], source_sha256=o['source_sha256'],
                    compiled=o['compiled'], linked=o['linked'], exact=o['exact'], status=o['status'],
                    key=list(o['key']) if o['linked'] else None,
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
    p.add_argument('--labels', type=Path)
    p.add_argument('--kind')
    p.add_argument('--budget', type=int, default=300)
    p.add_argument('--beam', type=int, default=3)
    p.add_argument('--depth', type=int, default=4)
    a = p.parse_args()
    data = [json.loads(x) for x in a.rows.read_bytes().splitlines()]
    if a.kind:
        kinds = {r['id']: r['kind'] for r in map(json.loads, a.labels.read_bytes().splitlines())}
        data = [r for r in data if kinds[r['id']] == a.kind]
    a.out.mkdir(parents=True, exist_ok=False)
    a.work.mkdir(parents=True, exist_ok=False)
    results = []
    with (a.out / 'attempts.jsonl').open('x') as log:
        for i, row in enumerate(data):
            r = search(row, a.work / f'{i:03d}', log, a.budget, a.beam, a.depth)
            results.append(r)
            print(f"{i+1}/{len(data)} {r['function'][:28]:28} root {r.get('root')} best {r.get('best')} exact {r['exact']} "
                  f"compiles {r['compiles']} {r['stopped']} {[s['family'] for s in r.get('best_path', [])]}", flush=True)
    total = dict(cases=len(results), exact=sum(r['exact'] for r in results), improved=sum(bool(r.get('improved')) for r in results),
                 compiles=sum(r['compiles'] for r in results), rows_sha256=env.sha(a.rows.read_bytes()),
                 budget=a.budget, beam=a.beam, depth=a.depth)
    (a.out / 'summary.json').write_text(json.dumps(dict(total=total, cases=results), indent=1))
    print(json.dumps(total))


if __name__ == '__main__':
    main()
