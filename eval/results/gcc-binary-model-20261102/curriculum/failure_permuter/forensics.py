"""TRAIN-only forensics of stalled near misses no single edit helps.

  wsl: python forensics.py [N] [MAXWORDS]      -> prints, and writes results/broad2/forensics.json

For each stalled function with no improving single edit in the broad probe: recompile the
stalled state, align it to the target, and print each mismatch as target vs candidate
assembly with the candidate's source line, then the ORIGINAL TRAIN function (read from its
corpus unit -- allowed for TRAIN, never for a fresh panel).
"""
import gzip
import json
from pathlib import Path
import subprocess
import sys

import fp_env as env
import fp4_search
import broad_probe
from fp_localize import word_owners
from fp_search import Case

HERE = env.HERE
n_max = int(sys.argv[1]) if len(sys.argv) > 1 else 8
max_words = int(sys.argv[2]) if len(sys.argv) > 2 else 2
rows = [json.loads(l) for f in sorted((HERE / 'results/broad2').glob('part*.jsonl')) for l in f.read_bytes().splitlines()]
helped = {r['case_id'] for r in rows if r.get('improved')}
stalled = [t for t in broad_probe.stalled() if t[0]['id'] not in helped and t[2]['best'][0] <= max_words][:n_max]
sys.path.insert(0, str(env.RESULTS.parents[1]))
from tools.n64_corpus import extract_functions
old = env.release() and sys.modules['freeze_panel'].old
work = Path('/home/grant/decomp/experiments/failure-permuter-forensics')
work.mkdir(parents=True, exist_ok=True)
rel, m = env.release(), env.metrics()
report = []
for n, (row, source, summary) in enumerate(stalled):
    case = Case(row, work / f'{row["function"][:40]}-{n:02d}', 4, 600)
    o = case.evaluate(source, 'stalled')
    W = lambda b: tuple(b[i:i + 4] for i in range(0, len(b), 4))
    al = m.align(W(case.target), W(o['code']))
    owners = word_owners(source, row['function'], row['flags'], o['object_code'])
    elf = Path(case.ck.work / 'stalled/check/candidate.elf')
    dis = subprocess.run(['mips-linux-gnu-objdump', '-d', '--no-show-raw-insn', '-M', 'reg-names=numeric', str(elf)], capture_output=True, text=True).stdout
    addr = {}
    for line in dis.splitlines():
        p = line.split(':', 1)
        if len(p) == 2 and p[0].strip() and all(ch in '0123456789abcdef' for ch in p[0].strip()):
            addr[int(p[0].strip(), 16)] = p[1].strip()
    start = rel.Elf(elf.read_bytes()).function(row['function'])['value']
    lines = source.split('\n')
    unit = json.loads(gzip.decompress((old.TRACES / (row['id'].partition(':')[0] + '.json.gz')).read_bytes()))
    original = next((f['body'] for f in extract_functions(unit['source']) if f['name'] == row['function']), None)
    print('=' * 110)
    print(row['function'], row['project'], 'stalled at', summary['best'])
    mism = []
    for e in al['edits']:
        t, j = e['target_index'], e['candidate_index']
        tl = row['listing'][t] if e['operation'] != 'insert_candidate' and t < len(row['listing']) else '-'
        cl = addr.get(start + 4 * j, '?') if e['operation'] != 'delete_target' else '-'
        sl = owners['words'][j]['line'] if 'words' in owners and j < len(owners['words']) else None
        src = lines[sl - 1].strip() if sl else ''
        print(f"  {e['operation']:16} T[{t:3}] {tl:36} C[{j:3}] {cl:32} L{sl}: {src}")
        mism.append(dict(op=e['operation'], target=tl, candidate=cl, line=sl, source=src))
    print('  -- original TRAIN function --')
    for l in (original or '(not found)').split('\n')[:40]:
        print('   |', l)
    report.append(dict(id=row['id'], function=row['function'], stalled=summary['best'], mismatches=mism, original=original))
(HERE / 'results/broad2/forensics.json').write_text(json.dumps(report, indent=1))
