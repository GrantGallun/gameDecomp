"""What the permuter cannot reach: classify every residual word of v1's best TRAIN states.

  wsl: python coverage_census.py      -> results/coverage/census.json

TRAIN only (train-r2 rows, v1 out-of-fold runs). Each unsolved function's best source is
recompiled through the same Case, aligned to the target, and every edit is decoded:

  substitute  reg (only register fields differ), imm (only the 16-bit immediate),
              branch_offset (a branch whose offset alone differs), opcode (different
              instruction, sub-typed: load_width_sign, slt_sign, alu, other)
  insert / delete (extra / missing word), typed by what the word is: move, nop, load,
              store, branch, jump, lui, alu, other
  region      a maximal run of non-equal alignment, `reorder` when its target and candidate
              words are the same multiset (same instructions, different order)
  frame       the word has no source line (prologue/epilogue/hazard)
"""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path

import fp_env as env
from fp_localize import word_owners
from fp_search import Case

HERE = env.HERE
OUT = HERE / 'results/coverage'
LOADS = {32: 'lb', 33: 'lh', 35: 'lw', 36: 'lbu', 37: 'lhu'}
STORES = {40, 41, 43}
BRANCHES = {1, 4, 5, 6, 7, 20, 21, 22, 23}


def kind(w):
    x = int.from_bytes(w, 'big')
    op, rs, rt, rd, fn = x >> 26, (x >> 21) & 31, (x >> 16) & 31, (x >> 11) & 31, x & 63
    if x == 0:
        return 'nop'
    if op == 0 and fn in (33, 37) and (rt == 0 or rs == 0):
        return 'move'
    if op in LOADS:
        return 'load'
    if op in STORES:
        return 'store'
    if op in BRANCHES:
        return 'branch'
    if op in (2, 3) or (op == 0 and fn in (8, 9)):
        return 'jump'
    if op == 15:
        return 'lui'
    if op == 0 or op in (8, 9, 10, 11, 12, 13, 14):
        return 'alu'
    return 'other'


def substitute_class(t, c):
    x, y = int.from_bytes(t, 'big'), int.from_bytes(c, 'big')
    ox, oy = x >> 26, y >> 26
    if ox == oy and (ox != 0 or (x & 63) == (y & 63)):
        if ox == 0:
            return 'reg' if (x & 0x7ff) == (y & 0x7ff) or ((x >> 6) & 31) == ((y >> 6) & 31) else 'operands'
        if x >> 16 == y >> 16:
            return 'branch_offset' if ox in BRANCHES else 'imm'
        if (x & 0xffff) == (y & 0xffff):
            return 'reg'
        return 'operands'
    if ox in LOADS and oy in LOADS:
        return 'load_width_sign'
    if {ox, oy} <= {10, 11} or (ox == oy == 0 and {x & 63, y & 63} <= {42, 43}):
        return 'slt_sign'
    if kind(t) == 'alu' and kind(c) == 'alu':
        return 'alu'
    return 'opcode_' + kind(t) + '_vs_' + kind(c)


def regions(edits):
    out, cur = [], []
    for e in sorted(edits, key=lambda e: (e['target_index'], e['candidate_index'])):
        if cur and (e['target_index'] > cur[-1]['target_index'] + 1 or e['candidate_index'] > cur[-1]['candidate_index'] + 1):
            out.append(cur)
            cur = []
        cur.append(e)
    if cur:
        out.append(cur)
    return out


def main():
    rows = {}
    for k in range(3):
        for r in (json.loads(x) for x in (HERE / f'train-r2/shard-{k}.jsonl').read_bytes().splitlines()):
            rows[r['id']] = (k, r)
    OUT.mkdir(parents=True, exist_ok=True)
    work = Path('/home/grant/decomp/experiments/failure-permuter-coverage-census')
    work.mkdir(parents=True, exist_ok=False)
    m = env.metrics()
    words_by, fns_by, region_by, result = Counter(), Counter(), Counter(), []
    for k in range(3):
        summary = json.loads((HERE / f'results/oof-v1-s{k}/summary.json').read_bytes())['cases']
        sources = {json.loads(x)['source_sha256']: json.loads(x)['source'] for x in (HERE / f'results/oof-v1-s{k}/attempts.jsonl').read_bytes().splitlines()}
        for i, s in enumerate(summary):
            if s['exact'] or not s.get('root_linked'):
                continue
            _, row = rows[s['id']]
            sources[row['before']['source_sha256']] = row['before']['source']
            source = sources[s['best_source_sha256']]
            case = Case(row, work / f'{k}-{i:03d}', 2, 300)
            o = case.evaluate(source, 'best')
            assert o['linked'] and list(o['key']) == s['best'], 'best state did not reproduce'
            owners = word_owners(source, row['function'], row['flags'], o['object_code'])
            W = lambda b: tuple(b[j:j + 4] for j in range(0, len(b), 4))
            target, cand = W(case.target), W(o['code'])
            edits = m.align(target, cand)['edits']
            classes = Counter()
            for e in edits:
                j = e['candidate_index']
                frame = 'refused' not in owners and 0 <= j < len(cand) and owners['words'][j]['line'] is None and e['operation'] != 'delete_target'
                if e['operation'] == 'substitute':
                    c = substitute_class(target[e['target_index']], cand[j])
                elif e['operation'] == 'insert_candidate':
                    c = 'extra_' + kind(cand[j])
                else:
                    c = 'missing_' + kind(target[e['target_index']])
                classes[('frame:' if frame else '') + c] += 1
            regs = []
            for g in regions(edits):
                ts = sorted(target[e['target_index']] for e in g if e['operation'] != 'insert_candidate')
                cs = sorted(cand[e['candidate_index']] for e in g if e['operation'] != 'delete_target')
                regs.append('reorder' if ts == cs and ts else 'change')
            words_by.update(classes)
            fns_by.update(set(c.split(':')[-1] for c in classes))
            region_by.update(regs)
            result.append(dict(id=s['id'], function=row['function'], words=len(target), best=s['best'], stopped=s['stopped'],
                               classes=dict(classes), regions=Counter(regs), pure_reorder=sorted(target) == sorted(cand)))
            print(f"{row['function'][:28]:28} {s['best']} {s['stopped']:14} {dict(classes)}", flush=True)
    (OUT / 'census.json').write_text(json.dumps(dict(words_by_class=words_by.most_common(), functions_by_class=fns_by.most_common(),
        regions=dict(region_by), pure_reorder_functions=sum(r['pure_reorder'] for r in result), rows=result), indent=1))
    print('words by class', words_by.most_common(25))
    print('functions by class', fns_by.most_common(25))
    print('regions', dict(region_by), 'pure-reorder functions', sum(r['pure_reorder'] for r in result), 'of', len(result))


if __name__ == '__main__':
    main()
