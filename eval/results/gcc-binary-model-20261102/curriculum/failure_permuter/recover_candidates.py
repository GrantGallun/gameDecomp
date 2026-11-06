"""Recover a usable starting candidate for 'no_valid_candidate' functions (TRAIN batches).

  wsl: python recover_candidates.py --batches train-r2 --out train-r2/recovered.jsonl

Relinks every candidate the release decompiler already compiled, with fp_linkfix active
(non-ALLOC data names resolved as the reference link did), through the same Case/grade path
as the permuter. The closest same-address linked candidate becomes `before`, in the row
format the permuter reads. A receipt records, per function, the cause it was refused for,
whether it now links, its distance, and whether it is already exact. Generation refusals
(jump tables, variadic reads, stack addresses, $31 writes) have no candidate to relink and are
reported, not touched.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys

import fp_env as env
import fp_linkfix
from fp_search import Case

HERE = env.HERE


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--batches', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--work', type=Path, default=Path('/home/grant/decomp/experiments/failure-permuter-recover'))
    p.add_argument('--m2c', action='store_true', help='fall back to fp_m2c when no release candidate links')
    a = p.parse_args()
    sys.path.insert(0, str(env.CUR / 'miss_repair'))
    sys.path.insert(0, str(env.CUR / 'call_arity'))
    from repair_io import listing
    from delay_slot import binary_input
    rel = env.release()
    a.work.mkdir(parents=True, exist_ok=True)
    rows, receipt = [], []
    root = HERE / a.batches
    for b in ([root] if (root / 'cohort.json').exists() else sorted(root.glob('b[0-9][0-9]'))):
        if not (b / 'cohort.json').exists():
            continue
        fixtures = {f['id']: f for f in json.loads((b / 'fixtures.json').read_bytes())['rows']}
        base = {r['id']: r for r in json.loads((b / 'release/baseline.json').read_bytes())['rows']}
        for c in json.loads((b / 'cohort.json').read_bytes())['rows']:
            if c['status'] != 'no_valid_candidate':
                continue
            f, br = fixtures[c['id']], base[c['id']]
            rep = json.loads((Path(br['directory']) / 'result.json').read_bytes())
            causes = Counter(('refused: ' if x.get('status') == 'generation_refused' else 'link: ' if x.get('status') == 'refused' else '') + str(x.get('error') or x.get('status'))[:60]
                             for x in rep.get('attempts', {}).values())
            rec = dict(id=c['id'], function=c['function'], batch=b.name, causes=dict(causes), linked=False, exact=False)
            image = Path(br['directory']) / 'context/reference.elf'
            if 'context_sha256' not in rep or not image.exists():
                receipt.append(dict(rec, note='no link context'))
                continue
            row = dict(id=c['id'], project=c['project'], function=c['function'], flags=f['flags'], reference_elf=str(image),
                       context_sha256=f['context_sha256'], object=f['object'], object_sha256=f['object_sha256'])
            target = rel.Elf(image.read_bytes()).code(c['function'])
            row['target_words'] = [target[i:i + 4].hex() for i in range(0, len(target), 4)]
            row['listing'] = listing(binary_input(Path(f['object']).read_bytes(), c['function']))
            case = Case(row, a.work / f"{b.name}-{c['function'][:40]}", 16, 600)
            best = None
            for seed, x in rep.get('attempts', {}).items():
                if not x.get('directory') or not (Path(x['directory']) / 'candidate.c').exists():
                    continue
                source = (Path(x['directory']) / 'candidate.c').read_text()
                o = case.evaluate(source, f'seed-{seed}')
                if o['linked'] and (best is None or o['key'] < best[1]['key']):
                    best = (seed, o, source)
            if best is None and a.m2c:
                import fp_m2c
                import fp_jumptables  # noqa: F401  (switch candidates: tables placed at the target's)
                source, why = fp_m2c.draft(f['object'], c['function'], a.work / f"m2c-{b.name}-{c['function'][:40]}", f['flags'])
                rec['m2c'] = why
                if source is not None:
                    o = case.evaluate(source, 'm2c')
                    rec['m2c_compiled'], rec['m2c_linked'] = o['compiled'], o['linked']
                    if o['linked']:
                        best = ('m2c', o, source)
            if best:
                seed, o, source = best
                row['before'] = dict(source=source, source_sha256=env.text_sha(source), distance=o['key'][0], seed=seed)
                rec.update(linked=True, exact=o['exact'], seed=seed, key=list(o['key']), words=len(row['target_words']))
                if not o['exact']:
                    rows.append(row)
            receipt.append(rec)
            print(f"{c['function'][:32]:32} {dict(causes)} -> linked {rec['linked']} key {rec.get('key')} exact {rec['exact']}", flush=True)
    a.out.write_bytes(b''.join((json.dumps(r) + '\n').encode() for r in rows))
    summary = dict(no_valid_candidate=len(receipt), now_linked=sum(r['linked'] for r in receipt),
                   already_exact=sum(r['exact'] for r in receipt), repairable_rows=len(rows),
                   linkfix_fallbacks=len(fp_linkfix.RESOLVED), rows_sha256=env.sha(a.out.read_bytes()), functions=receipt)
    a.out.with_suffix('.receipt.json').write_text(json.dumps(summary, indent=1))
    print(json.dumps({k: v for k, v in summary.items() if k != 'functions'}))


if __name__ == '__main__':
    main()
