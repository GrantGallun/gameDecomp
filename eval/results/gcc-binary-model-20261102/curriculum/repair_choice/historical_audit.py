"""Evaluator-only source/body and exact/masked screening of all older row tables.

No C is returned or copied. New held-out originals are represented only by their
already frozen fixture hashes. This audit has no model/prompt write path.
"""
from collections import Counter
import gzip
import json
from pathlib import Path

from freeze_panel import CUR, OUT, old, prior, source_keys, check


def audit():
    selection = json.loads((OUT/'selection.json').read_bytes())
    fixtures = json.loads((OUT/'fixtures.json').read_bytes())['rows']
    source_keys_seen, body_keys_seen = set(), set()
    binary = {name:set() for name in ('symbol_bytes','relocation_masked_symbol_bytes')}
    cases, receipts, errors = {}, {}, []
    for name, receipt in selection['prior'].items():
        if not name.endswith(('rows.jsonl','panel.jsonl')):
            continue
        path = CUR.parent/name
        if not path.exists(): path = CUR/name
        check(path.exists() and old.hashed(path) == receipt['sha256'], 'Historical table changed: '+name)
        receipts[name] = receipt['sha256']
        for row in old.jsonl(path):
            cases.setdefault(row['id'],row)
            # Historical generated/normalized labels also count as consumed C.
            target = row.get('target')
            if isinstance(target,str) and row.get('function'):
                source_keys_seen.add(old.sha(target.encode()))
                try: body_keys_seen.add(source_keys(target,row['function'])[1])
                except ValueError as exc: errors.append(dict(id=row['id'],kind='historical_target_body',reason=str(exc)))
    counts = Counter()
    for identity,row in cases.items():
        function = row.get('function')
        if not function:
            errors.append(dict(id=identity,kind='missing_function'));continue
        trace = old.TRACES/(identity.partition(':')[0]+'.json.gz')
        if trace.exists():
            unit = json.loads(gzip.decompress(trace.read_bytes()))
            sk,bk = source_keys(unit['source'],function)
            source_keys_seen.add(sk); body_keys_seen.add(bk)
            counts['original_source_body'] += 1
        else:
            errors.append(dict(id=identity,kind='missing_corpus_trace'))
        if row.get('directory'):
            directory = Path(row['directory'])
            candidates = [directory/'reference.o',directory.parent/'reference.o']
            obj = next((p for p in candidates if p.exists() and old.hashed(p) == row.get('object_sha256')),None)
        else:
            obj = Path(row['object']) if row.get('object') else None
        if obj and obj.exists():
            for kind,value in prior.fingerprint_keys(obj,function).items(): binary[kind].add(value)
            counts['exact_masked_object'] += 1
        else:
            errors.append(dict(id=identity,kind='reference_object_not_resolved'))
    collisions = []
    for fixture in fixtures:
        found = []
        if fixture['source_sha256'] in source_keys_seen: found.append('source_sha256')
        if fixture['tokenized_body_sha256'] in body_keys_seen: found.append('tokenized_body_sha256')
        for kind,values in binary.items():
            if fixture[kind] in values: found.append(kind)
        if found: collisions.append(dict(id=fixture['id'],keys=found))
    result = dict(unique_prior_functions=len(cases),counts=counts,prior_receipts=receipts,
        distinct_source_keys=len(source_keys_seen),distinct_body_keys=len(body_keys_seen),
        distinct_binary_keys={k:len(v) for k,v in binary.items()},collisions=collisions,
        unresolved=errors,unresolved_categories=Counter(r['kind'] for r in errors),
        final_panel_functions=len(fixtures),selection_sha256=old.hashed(OUT/'selection.json'),
        fixtures_sha256=old.hashed(OUT/'fixtures.json'),code_sha256=old.hashed(Path(__file__)),
        new_heldout_source_opened=False,model_or_prompt_outputs_written=False)
    old.write(OUT/'historical-content-audit.json',result)
    print(json.dumps({k:result[k] for k in ('unique_prior_functions','counts','collisions','unresolved_categories')}),flush=True)
    check(not collisions, 'Historical cross-cohort content collision')


if __name__ == '__main__': audit()
