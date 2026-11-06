"""Freeze fresh identities; only fixtures() opens held-out original C.

Prior selectors remain immutable dependencies. New selection, fixtures and native
builds are isolated from every earlier experiment.
"""
from __future__ import annotations

import argparse
from collections import Counter
import gzip
import importlib.util
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
CUR = HERE.parent
V1 = HERE / 'panel'
V2 = V1 / 'v2'
OUT = V1 / 'v3'
WORK = Path('/home/grant/decomp/experiments/repair-choice-panel-v3')
SALT = 'gcc-fixed-local-repair-choice-fresh-project-20261105-v1:'


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec)
    sys.modules[name] = value
    spec.loader.exec_module(value)
    return value


prior = module('choice_prior_trace_panel', CUR/'trace_repair/fresh_panel.py')
freeze, old, check = prior.freeze, prior.old, prior.check
ORIGINAL_PRIOR_DATA = freeze.prior_data
ORIGINAL_BINARY_KEYS = old.keys


def masked_trimmed_key(facts):
    """Source-free relocation masking, insensitive to trailing alignment NOPs."""
    words = [int(w,16) for w in facts['words']]
    for offset,kind,_symbol in facts['relocs']:
        check(0 <= offset < len(words), 'Relocation outside projected function')
        if kind == 'R_MIPS_26': words[offset] &= 0xfc000000
        elif kind in ('R_MIPS_16','R_MIPS_HI16','R_MIPS_LO16','R_MIPS_GPREL16','R_MIPS_LITERAL','R_MIPS_GOT16','R_MIPS_PC16','R_MIPS_CALL16'):
            words[offset] &= 0xffff0000
        else:
            check(kind in ('R_MIPS_32','R_MIPS_REL32','R_MIPS_GPREL32'), 'Unsupported relocation in duplicate key')
            words[offset] = 0
    return 'relocation-masked-trimmed:'+freeze.word_key([f'{w:08x}' for w in words])


def binary_keys(facts):
    return dict(ORIGINAL_BINARY_KEYS(facts), masked_trimmed_key=masked_trimmed_key(facts))


# The inherited selector/exclusion machinery obtains every prior row's projected
# binary input via old.keys(). Extend that deterministic key before selection,
# without opening any source C or using a baseline/compiler success.
old.keys = binary_keys


def project_alias(project):
    return project.replace('\\', '/').rstrip('/').casefold().split('/')[-1].removeprefix('general-').removesuffix('.git')


def panel_selections():
    """Known prior selectors plus any frozen cohort added to this experiment tree."""
    roots = (CUR/'opstack', CUR/'miss_repair', CUR/'ledger_retrain', CUR/'trace_repair',
             CUR/'call_arity', CUR/'loop_choice', CUR/'source511')
    return sorted({p for root in roots for p in root.rglob('*selection.json')})


def prior_data():
    projects, keys, history, aliases = ORIGINAL_PRIOR_DATA()
    for path in panel_selections():
        obj = json.loads(path.read_bytes())
        rows = obj.get('rows', []) if isinstance(obj, dict) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get('project'):
                projects.add(row['project'].casefold())
            keys.update(row[k] for k in (*freeze.previous.KEYS, 'word_key') if k in row)
        history[str(path.relative_to(CUR))] = dict(rows=len(rows), sha256=old.hashed(path))
    bank = CUR/'miss_repair/bank'
    receipt = json.loads((bank/'receipt.json').read_bytes())
    check(old.hashed(bank/'rows.jsonl') == receipt['files']['rows.jsonl'], 'TRAIN bank changed')
    for row in old.jsonl(bank/'rows.jsonl'):
        check(row['split'] == 'train', 'Non-TRAIN bank entry')
        projects.add(row['project'].casefold())
    aliases.update(project_alias(p) for p in projects)
    history['miss_repair/bank/rows.jsonl'] = dict(rows=100, sha256=old.hashed(bank/'rows.jsonl'))
    return projects, keys, history, aliases


def select():
    original = json.loads((V1/'selection.json').read_bytes())
    initial = json.loads((V1/'fixtures.json').read_bytes())
    rejected = [r for r in initial['rows'] if r.get('duplicate_collisions')]
    prior_v2 = json.loads((V2/'selection.json').read_bytes())
    historic = json.loads((V2/'historical-content-audit.json').read_bytes())
    v2_fixtures = {r['id']:r for r in json.loads((V2/'fixtures.json').read_bytes())['rows']}
    for collision in historic['collisions']:
        r = dict(v2_fixtures[collision['id']])
        r.update(status='duplicate_ineligible',duplicate_collisions={k:r[k] for k in collision['keys']})
        rejected.append(r)
    check(rejected and all(r['status'] == 'duplicate_ineligible' for r in rejected), 'Expected collision-only replacement')
    check(not (V1/'release').exists(), 'Cannot replace after baseline outcomes')
    # Policy frozen before seeing any release or option grade: re-run the exact
    # salted selection with only collision project/content excluded. Every other
    # identity must survive; replacements must preserve the original strata.
    def expanded():
        projects, keys, history, aliases = prior_data()
        for r in rejected:
            projects.add(r['project'].casefold()); aliases.add(project_alias(r['project']))
        for r in original['rows']:
            if r['id'] in {x['id'] for x in rejected}:
                keys.update(r[k] for k in (*freeze.previous.KEYS, 'word_key') if k in r)
        history['repair_choice/v1_collision_rejection'] = dict(selection_sha256=old.hashed(V1/'selection.json'),
            fixtures_sha256=old.hashed(V1/'fixtures.json'), rejected_ids=[r['id'] for r in rejected])
        return projects, keys, history, aliases
    freeze.OUT = OUT
    freeze.SALT = SALT
    freeze.prior_data = expanded
    freeze.select()
    final = json.loads((OUT/'selection.json').read_bytes())
    retained = {r['id'] for r in original['rows']} - {r['id'] for r in rejected}
    check(retained <= {r['id'] for r in final['rows']}, 'Collision replacement changed another identity')
    check(({r['id'] for r in prior_v2['rows']} - {r['id'] for r in rejected}) <= {r['id'] for r in final['rows']}, 'V2 noncollision identity changed')
    replacements = [r['id'] for r in final['rows'] if r['id'] not in retained]
    # Additional wrapper lineage does not alter the selected cohort.
    old.write(OUT/'selection-receipt.json', dict(selection_sha256=old.hashed(OUT/'selection.json'),
        wrapper_sha256=old.hashed(Path(__file__)), salt=SALT,
        heldout_source_opened=False, heldout_compiler_outcomes_opened=False,
        revision='v3 collision-only replacement with expanded historical binary keys; no model updates or option outcomes used',
        prior_selection_sha256=old.hashed(V1/'selection.json'), prior_fixtures_sha256=old.hashed(V1/'fixtures.json'),
        v2_selection_sha256=old.hashed(V2/'selection.json'), v2_historical_audit_sha256=old.hashed(V2/'historical-content-audit.json'),
        rejected=[dict(id=r['id'],project=r['project'],collisions=r['duplicate_collisions']) for r in rejected],
        retained_count=len(retained), replacements=replacements, unique_screened_final_candidates=32+len(rejected)))


def source_keys(source, function):
    return old.sha(source.encode('utf8', 'surrogateescape')), freeze.body_key(source, function)


def prior_content():
    """Evaluator-only duplicate reader. No returned C enters solver inputs."""
    aux = module('choice_duplicate_aux', CUR/'ledger_retrain/aux_panel.py')
    identities = aux.train_identity()
    sources, bodies, receipts = set(), set(), {}
    names = {tuple(r['key'][:2]): r['key'][2] for r in freeze.train_rows('inputs')}
    for row in freeze.train_rows('teacher.sources'):
        src = row['c'].encode('latin1').decode('utf8', 'surrogateescape')
        sk, bk = source_keys(src, names[tuple(row['key'])])
        sources.add(sk); bodies.add(bk)
    # Both actual consumed answers and original bank certifications are TRAIN.
    for path in (CUR/'miss_repair/bank/rows.jsonl', CUR/'miss_repair/model_data/train.jsonl'):
        receipts[str(path.relative_to(CUR))] = old.hashed(path)
        for row in old.jsonl(path):
            check(row['split'] == 'train', 'Consumed repair source not TRAIN')
            for side in ('before', 'after'):
                sk, bk = source_keys(row[side]['source'], row['function'])
                sources.add(sk); bodies.add(bk)
            if row.get('object'):
                for kind, value in prior.fingerprint_keys(Path(row['object']), row['function']).items():
                    identities[kind].setdefault(value, set()).add(row['id'])
    # Every prior frozen corpus selection participates in source/body screening.
    # Original C is opened only in this evaluator fixture stage.
    checked_traces = set()
    for path in panel_selections():
        obj = json.loads(path.read_bytes())
        rows = obj.get('rows', []) if isinstance(obj, dict) else []
        receipts[str(path.relative_to(CUR))] = old.hashed(path)
        for row in rows:
            if not isinstance(row, dict) or not row.get('function') or not row.get('id'):
                continue
            trace = old.TRACES/(row['id'].partition(':')[0]+'.json.gz')
            key = (str(trace), row['function'])
            if key in checked_traces or not trace.exists():
                continue
            blob = trace.read_bytes()
            if row.get('trace_sha256'):
                check(old.sha(blob) == row['trace_sha256'], 'Prior trace changed')
            unit = json.loads(gzip.decompress(blob))
            sk, bk = source_keys(unit['source'], row['function'])
            sources.add(sk); bodies.add(bk); checked_traces.add(key)
    for root in ('opstack', 'miss_repair', 'ledger_retrain', 'trace_repair'):
        for path in sorted((CUR/root).rglob('fixtures.json')):
            obj = json.loads(path.read_bytes())
            receipts[str(path.relative_to(CUR))] = old.hashed(path)
            for row in obj.get('rows', []):
                if row.get('source_sha256'): sources.add(row['source_sha256'])
                if row.get('tokenized_body_sha256'): bodies.add(row['tokenized_body_sha256'])
                if not row.get('object'): continue
                check(old.hashed(Path(row['object'])) == row['object_sha256'], 'Prior fixture changed')
                for kind, value in prior.fingerprint_keys(Path(row['object']), row['function']).items():
                    identities[kind].setdefault(value, set()).add(row['id'])
    return sources, bodies, identities, receipts, len(checked_traces)


def fixtures():
    sys.path.insert(0, str(CUR/'call_arity'))
    from live_model import binary_input, canonical_facts
    from object_grade import Checker, verify_compile
    seal = json.loads((OUT/'selection.json').read_bytes())
    receipt = json.loads((OUT/'selection-receipt.json').read_bytes())
    check(old.hashed(OUT/'selection.json') == receipt['selection_sha256'], 'Selection drift')
    check(len(seal['rows']) == len({project_alias(r['project']) for r in seal['rows']}) == 32, 'Invalid panel aliases')
    sources, bodies, identities, receipts, trace_count = prior_content()
    previous_fixtures = {r['id']:r for r in json.loads((V2/'fixtures.json').read_bytes())['rows']}
    WORK.mkdir(parents=True, exist_ok=True)
    rows, seen, seen_sources, seen_bodies = [], {}, set(), set()
    for i, row in enumerate(seal['rows']):
        if row['id'] in previous_fixtures:
            f = previous_fixtures[row['id']]
            obj = Path(f['object'])
            check(f['status'] == 'ready' and old.hashed(obj) == f['object_sha256'], 'Reusable V2 fixture drift')
            facts = canonical_facts(binary_input(obj.read_bytes(),row['function']))
            check(all(row[k] == v for k,v in old.keys(facts).items()), 'Reused fixture binary differs')
            check(f['source_sha256'] not in sources | seen_sources and f['tokenized_body_sha256'] not in bodies | seen_bodies, 'Reused source/body collision')
            seen_sources.add(f['source_sha256']);seen_bodies.add(f['tokenized_body_sha256'])
            for kind,value in prior.fingerprint_keys(obj,row['function']).items():
                check(value not in identities[kind] and value not in seen.setdefault(kind,set()), 'Reused exact/masked collision')
                seen[kind].add(value)
            if f.get('context'):
                check(old.hashed(Path(f['context'])) == f['context_sha256'], 'Reusable V2 context drift')
            rows.append(dict(f,reused_from_fixture_sha256=old.hashed(V2/'fixtures.json')))
            print('Reused fixture',i+1,'/32',row['function'],flush=True)
            continue
        blob = (old.TRACES/(row['id'].partition(':')[0]+'.json.gz')).read_bytes()
        check(old.sha(blob) == row['trace_sha256'], 'Fixture source identity changed')
        unit = json.loads(gzip.decompress(blob))
        check(unit['id'] == row['unit'], 'Fixture unit changed')
        source = unit['source']
        source_sha, body_sha = source_keys(source, row['function'])
        collisions = {}
        if source_sha in sources | seen_sources: collisions['literal_source'] = source_sha
        if body_sha in bodies | seen_bodies: collisions['tokenized_body'] = body_sha
        seen_sources.add(source_sha); seen_bodies.add(body_sha)
        dest = WORK/f'fixture-{i:02}'
        dest.mkdir(exist_ok=True)
        ck = Checker(dest, 1, 60)
        obj, journal = dest/'reference.o', dest/'compiler/compile-0001.json'
        built = json.loads(journal.read_bytes()) if journal.exists() else ck.compiler.compile(source, unit['flags'], row['unit'], obj)
        check(built['compiled'], 'Fixture compilation failed')
        verify_compile(built, source_sha, old.hashed(obj), unit['flags'])
        facts = canonical_facts(binary_input(obj.read_bytes(), row['function']))
        check(all(row[k] == v for k,v in old.keys(facts).items()) and freeze.word_key(facts['words']) == row['word_key'], 'Fixture binary drift')
        binary_keys = prior.fingerprint_keys(obj, row['function'])
        for kind, value in binary_keys.items():
            if value in identities[kind] or value in seen.setdefault(kind, set()):
                collisions[kind] = dict(key=value, prior=sorted(identities[kind].get(value, set())), within_panel=value in seen[kind])
            seen[kind].add(value)
        image, context_fields = dest/'context/reference.elf', {}
        try:
            if (dest/'context').exists() and not image.exists():
                raise ValueError('Prior test context refused; retained incomplete directory')
            if not image.exists(): ck.linker.image(obj, dest/'context')
        except ValueError as error:
            context_fields.update(context_status='refused', context_error=str(error))
        else:
            context = json.loads((dest/'context/context.json').read_bytes())
            check(context['source_object_sha256'] == old.hashed(obj) and context['link']['output_sha256'] == old.hashed(image), 'Fixture context drift')
            context_fields.update(context=str(image), context_sha256=old.hashed(image), context_status='linked')
        rows.append(dict(**{k:row[k] for k in ('id','project','function','stratum','words')}, status='duplicate_ineligible' if collisions else 'ready',
            flags=unit['flags'], object=str(obj), object_sha256=old.hashed(obj), source_sha256=source_sha,
            tokenized_body_sha256=body_sha, duplicate_collisions=collisions, **binary_keys, **context_fields))
        print('Fixture', i+1, '/32', row['function'], flush=True)
    old.write(OUT/'fixtures.json', dict(selection=old.hashed(OUT/'selection.json'), rows=rows,
        ledger_train=397, repair_train=100, prior_frozen_functions_source_checked=trace_count,
        source_keys=len(sources), body_keys=len(bodies), prior_receipts=receipts,
        cross_project_source_body_binary_masked_collisions=sum(bool(r['duplicate_collisions']) for r in rows),
        statuses=Counter(r['status'] for r in rows),
        limits='All historical project exclusions; basename aliases; earlier frozen fixtures and TRAIN exact/masked binary, literal C and tokenized body. Semantic clones and unrecognized repository aliases remain possible.'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('select', 'fixtures'))
    globals()[parser.parse_args().stage]()
