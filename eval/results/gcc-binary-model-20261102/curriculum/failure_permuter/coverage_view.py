"""Show TRAIN residuals: target vs candidate assembly at each mismatch, with the source line.

  wsl: python coverage_view.py CLASS [N]      (CLASS as in census.json, e.g. reg, missing_store)

Reads results/coverage/census.json and the census compile directories; TRAIN only.
"""
import json
from pathlib import Path
import subprocess
import sys

import fp_env as env
from fp_localize import word_owners

HERE = env.HERE
census = json.loads((HERE / 'results/coverage/census.json').read_bytes())
want, n = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 4
rows = {}
for k in range(3):
    for r in (json.loads(x) for x in (HERE / f'train-r2/shard-{k}.jsonl').read_bytes().splitlines()):
        rows[r['id']] = r
work = Path('/home/grant/decomp/experiments/failure-permuter-coverage-census')
dirs = {}
for d in work.glob('*/best'):
    src = (d / 'candidate.c').read_text()
    dirs[env.text_sha(src)] = d
picked = sorted((r for r in census['rows'] if r['classes'].get(want) and r['best'][0] <= 6), key=lambda r: r['best'])[:n]
m, rel = env.metrics(), env.release()
for c in picked:
    row = rows[c['id']]
    d = next(dd for dd in dirs.values() if (dd / 'candidate.c').exists() and row['function'] in (dd / 'candidate.c').read_text()
             and Path(dd / 'check/candidate.elf').exists() and rel.Elf((dd / 'check/candidate.elf').read_bytes()).code(row['function']).hex()
             and (dd.parent.name, ) and True)
    src = (d / 'candidate.c').read_text()
    code = rel.Elf((d / 'check/candidate.elf').read_bytes()).code(row['function'])
    target = bytes.fromhex(''.join(row['target_words']))
    W = lambda b: tuple(b[j:j + 4] for j in range(0, len(b), 4))
    al = m.align(W(target), W(code))
    if al['distance'] != c['best'][0]:
        continue
    owners = word_owners(src, row['function'], row['flags'], rel.Elf((d / 'candidate.o').read_bytes()).code(row['function']))
    dis = subprocess.run(['mips-linux-gnu-objdump', '-d', '--no-show-raw-insn', '-M', 'reg-names=numeric', str(d / 'check/candidate.elf')],
                         capture_output=True, text=True).stdout
    addr = {}
    for line in dis.splitlines():
        p = line.split(':', 1)
        if len(p) == 2 and p[0].strip() and all(ch in '0123456789abcdef' for ch in p[0].strip()):
            addr[int(p[0].strip(), 16)] = p[1].strip()
    start = rel.Elf((d / 'check/candidate.elf').read_bytes()).function(row['function'])['value']
    lines = src.split('\n')
    print('=' * 100)
    print(row['function'], row['project'], 'best', c['best'], c['classes'])
    for e in al['edits']:
        t, j = e['target_index'], e['candidate_index']
        tl = row['listing'][t] if e['operation'] != 'insert_candidate' and t < len(row['listing']) else '-'
        cl = addr.get(start + 4 * j, '?') if e['operation'] != 'delete_target' else '-'
        sl = owners['words'][j]['line'] if 'words' in owners and j < len(owners['words']) else None
        print(f"  {e['operation']:16} T[{t:3}] {tl:38} C[{j:3}] {cl:34} L{sl}: {lines[sl - 1].strip() if sl else ''}")
    near = {owners['words'][e['candidate_index']]['line'] for e in al['edits']
            if 'words' in owners and e['candidate_index'] < len(owners['words'])} - {None}
    keep = {i for s in near for i in range(s - 6, s + 4)} | {i for i, l in enumerate(lines, 1) if 'register' in l or l.strip().startswith('int ')}
    print('  -- source (declarations and lines near mismatches) --')
    for i, l in enumerate(lines, 1):
        if l.strip() and i in keep:
            print(f'  {i:3} {l}')
