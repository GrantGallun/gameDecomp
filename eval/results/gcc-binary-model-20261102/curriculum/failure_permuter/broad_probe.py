"""Are we permuting enough, in the right spots? Broad single-edit probe from stalled states.

  wsl: python broad_probe.py --shard K --of N --out results/broad/partK.jsonl

TRAIN only. For every v4 (300-compile) TRAIN search that stalled within 6 words of the
target, rebuild its best state and compile a much wider single-edit neighbourhood than v4
generates:

  everywhere   every fp4 family on EVERY statement/brace/label line (v4 only uses the lines
               the diff implicates, +-1), long moves included, frame resize on, every goto
               treated as an offset branch
  bind_grid    every declared int variable bound to every register $2..$25, or unbound
  var_subst    every variable read on implicated lines (+-2) replaced by every other
               declared variable

Every result is tagged with its family, the edited line, and that line's distance from the
nearest localized line, so the analysis can separate "wrong spot" from "wrong kind".
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import fp_env as env
import fp4_search                     # installs v4's localize/moves into fp_search
import fp4_moves
import fp_moves
from fp_search import Case

HERE = env.HERE
IDENT = re.compile(r'[A-Za-z_]\w*')


def stalled():
    rows, out = {}, []
    for k in range(3):
        for r in (json.loads(x) for x in (HERE / f'train-r2/shard-{k}.jsonl').read_bytes().splitlines()):
            rows[r['id']] = r
        attempts = {json.loads(x)['source_sha256']: json.loads(x)['source']
                    for x in (HERE / f'results/train-v4-s{k}/attempts.jsonl').read_bytes().splitlines()}
        for c in json.loads((HERE / f'results/train-v4-s{k}/summary.json').read_bytes())['cases']:
            if c['exact'] or not c.get('best') or c['best'][0] > 6:
                continue
            row = rows[c['id']]
            attempts.setdefault(row['before']['source_sha256'], row['before']['source'])
            out.append((row, attempts[c['best_source_sha256']], c))
    return sorted(out, key=lambda t: t[0]['id'])


def edit_line(c):
    d = c['detail']
    return d.get('line') or d.get('branch_line') or d.get('decl_line')


def candidates(source, loc_lines, hints):
    lines, depth, kinds, segment = fp_moves.structure(source)
    every = [i + 1 for i, k in enumerate(kinds) if k in ('stmt', 'brace', 'label')]
    gotos = [i + 1 for i, t in enumerate(lines) if 'goto' in t]
    out = [dict(c, scope='everywhere') for c in fp4_moves.moves(source, every, frame=True, window=0,
                                                                  offset_branch_lines=gotos, reg_hints=hints)]
    decls = [(i, m) for i, k in enumerate(kinds) if k == 'decl' and (m := fp_moves.DECL_LINE.match(lines[i]))]
    for i, m in decls:
        for r in range(2, 26):
            if m['reg'] == str(r):
                continue
            new = list(lines)
            new[i] = f"{m['indent']}register {m['type']} {m['name']} __asm__(\"${r}\");"
            out.append(dict(family='bind_grid', detail=dict(name=m['name'], to=f'${r}', decl_line=i + 1), scope='bind_grid', source='\n'.join(new)))
        if m['reg']:
            new = list(lines)
            new[i] = f"{m['indent']}{m['type']} {m['name']};"
            out.append(dict(family='bind_grid', detail=dict(name=m['name'], to='unbound', decl_line=i + 1), scope='bind_grid', source='\n'.join(new)))
    names = [m['name'] for _, m in decls]
    near = sorted({k for s in loc_lines for k in range(s - 2, s + 3) if 1 <= k <= len(lines)})
    for ln in near:
        i = ln - 1
        if kinds[i] not in ('stmt', 'brace'):
            continue
        for v in names:
            for occ, (s, e) in enumerate(fp4_moves._uses(lines[i], v)):
                for u in names:
                    if u != v:
                        new = list(lines)
                        new[i] = lines[i][:s] + u + lines[i][e:]
                        out.append(dict(family='var_subst', detail=dict(line=ln, replace=v, by=u, occurrence=occ), scope='var_subst', source='\n'.join(new)))
    seen, unique = {source}, []
    for c in out:
        if c['source'] not in seen:
            seen.add(c['source'])
            unique.append(c)
    return unique


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--shard', type=int, required=True)
    p.add_argument('--of', type=int, required=True)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--work', type=Path, required=True)
    a = p.parse_args()
    todo = stalled()[a.shard::a.of]
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.work.mkdir(parents=True, exist_ok=False)
    with a.out.open('x') as f:
        for n, (row, source, summary) in enumerate(todo):
            cands = None
            case = Case(row, a.work / f'{n:03d}', 6000, 7200)
            state = case.evaluate(source, 'stalled')
            if not state['linked'] or list(state['key']) != summary['best']:
                f.write(json.dumps(dict(case_id=row['id'], function=row['function'], error='stalled state did not reproduce')) + '\n')
                continue
            loc = fp4_search.localize(case, source, state, 6)
            hints = fp4_search.HINTS.get(source, [])
            sites = loc.get('all_lines') or loc.get('lines') or []
            cands = candidates(source, loc.get('lines') or [], hints)
            for j, c in enumerate(cands):
                o = case.evaluate(c['source'], f'p{j:05d}')
                ln = edit_line(c)
                f.write(json.dumps(dict(case_id=row['id'], function=row['function'], stalled_key=summary['best'],
                    family=c['family'], scope=c['scope'], detail=c['detail'], line=ln,
                    site_distance=min((abs(ln - s) for s in sites), default=None) if ln else None,
                    compiled=o['compiled'], linked=o['linked'], exact=o['exact'],
                    key=list(o['key']) if o['linked'] else None,
                    improved=o['linked'] and o['key'] < state['key'], source=c['source'] if o['linked'] and o['key'] < state['key'] else None)) + '\n')
            f.write(json.dumps(dict(case_id=row['id'], function=row['function'], done=True, candidates=len(cands),
                                    sites=sites, localized=loc.get('lines'), hints=len(hints))) + '\n')
            f.flush()
            print(f"{n+1}/{len(todo)} {row['function'][:28]:28} {summary['best']} candidates {len(cands)}", flush=True)


if __name__ == '__main__':
    main()
