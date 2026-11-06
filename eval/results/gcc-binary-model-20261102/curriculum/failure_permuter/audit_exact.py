"""Re-check every exact the permuter reported, with the grader's independent GNU reader.

  wsl: python audit_exact.py RUN_NAME WORK_DIR ROWS.jsonl

For each exact attempt: find the compile directory whose candidate.c has the logged source
hash, read the function's address and bytes from the linked candidate and from the
reference ELF with ledger_ceiling/audit.py (GNU tools, not the release Elf class), and
require both to match. Writes results/RUN_NAME/audit-exact.json.
"""
import hashlib
import json
from pathlib import Path
import sys

import fp_env as env

run, work, rows_path = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
reader = env.module('fp_independent_gnu', env.CUR / 'ledger_ceiling/audit.py')
rows = {r['id']: r for r in map(json.loads, rows_path.read_bytes().splitlines())}
attempts = [json.loads(x) for x in (env.HERE / 'results' / run / 'attempts.jsonl').read_bytes().splitlines()]
exact = [a for a in attempts if a['exact']]
by_sha = {}
for c in work.rglob('candidate.c'):
    by_sha.setdefault(hashlib.sha256(c.read_bytes()).hexdigest(), []).append(c.parent)
out = []
for a in exact:
    row = rows[a['case_id']]
    image = Path(row['reference_elf'])
    assert env.sha(image.read_bytes()) == row['context_sha256']
    dirs = [d for d in by_sha.get(a['source_sha256'], []) if (d / 'check/candidate.elf').exists()]
    assert dirs, 'no compile directory for ' + a['function']
    ref_addr, ref = reader.code(image, row['function'])
    results = []
    for d in dirs:
        addr, cand = reader.code(d / 'check/candidate.elf', row['function'])
        results.append(dict(directory=str(d), address_equal=addr == ref_addr, bytes_equal=cand == ref, bytes=len(cand)))
    ok = all(r['address_equal'] and r['bytes_equal'] for r in results)
    out.append(dict(case_id=a['case_id'], function=a['function'], move=a['move'], path=a['path'],
                    source_sha256=a['source_sha256'], reference_address=ref_addr, reference_bytes=len(ref),
                    target_sha256=env.sha(ref), checks=results, independent_exact=ok))
    print(a['function'], 'independent exact:', ok, [(r['bytes'], r['address_equal'], r['bytes_equal']) for r in results], flush=True)
(env.HERE / 'results' / run / 'audit-exact.json').write_text(json.dumps(dict(
    reader_sha256=env.sha((env.CUR / 'ledger_ceiling/audit.py').read_bytes()), exact_reported=len(exact),
    independently_confirmed=sum(r['independent_exact'] for r in out), rows=out), indent=1))
assert all(r['independent_exact'] for r in out), 'independent reader disagrees'
