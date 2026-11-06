"""Source-free release inputs, candidate traces/options and independent audits.

Held-out reference C is never opened here. Grading is a separate post-seal tool.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
import sys
import time

from freeze_panel import HERE, CUR, OUT, WORK, V2, module, prior, old, check, project_alias


def configure():
    prior.OUT, prior.WORK = OUT, WORK
    sys.path.insert(0, str(CUR/'trace_repair'))
    return prior


def baseline():
    release = configure().runtime()
    release.verify_release()
    fixtures = release.fixture_rows(OUT/'fixtures.json')
    previous = json.loads((V2/'release/baseline.json').read_bytes())
    old_fixtures = {r['id']:r for r in json.loads((V2/'fixtures.json').read_bytes())['rows']}
    check(previous['fixtures'] == old.hashed(V2/'fixtures.json'), 'V2 release fixture drift')
    previous_rows = {r['id']:r for r in previous['rows']}
    output, work = OUT/'release', WORK/'release'
    output.mkdir(exist_ok=False);work.mkdir(exist_ok=False)
    snapshot = Path('/mnt/c/Users/grant/.cache/huggingface/hub/models--HuggingFaceTB--SmolLM2-360M-Instruct/snapshots/a10cc1512eabd3dde888204e902eca88bddb4951')
    model, results, reused = None, [], 0
    started = time.monotonic()
    for i,f in enumerate(fixtures):
        if f['id'] in previous_rows:
            p, b = old_fixtures[f['id']], previous_rows[f['id']]
            check(f['object_sha256'] == p['object_sha256'] and f.get('context_sha256') == p.get('context_sha256'), 'Reused release inputs differ')
            if b.get('directory'):
                check(old.hashed(Path(b['directory'])/'result.json') == b['result'], 'Reused release receipt differs')
            results.append(dict(b,reused_from_baseline_sha256=old.hashed(V2/'release/baseline.json')))
            reused += 1
            continue
        if model is None: model = release.CallModel(snapshot)
        dest = work/f'{i:02}-base'
        r = release.decompile(Path(f['object']),f['function'],snapshot,dest,f['flags'],model=model)
        row = dict(id=f['id'],project=f['project'],function=f['function'],status=r['status'],exact=False,
            directory=str(dest),result=old.hashed(dest/'result.json'),model_ran=r['model_inference_ran'])
        check(r['input_sha256'] == f['object_sha256'], 'Replacement release object drift')
        if r['status'] == 'verified':
            ref = release.Elf((dest/'context/reference.elf').read_bytes())
            check(release.full_grade(ref,f['function'],r['attempts'][r['selected']]), 'Replacement release exactness failed')
            row['exact'] = True
        results.append(row)
    with (output/'baseline-attempts.jsonl').open('x') as stream:
        for row in results: stream.write(json.dumps(row)+'\n')
    old.write(output/'baseline.json',dict(release=release.RELEASE,fixtures=old.hashed(OUT/'fixtures.json'),rows=results,
        seconds=time.monotonic()-started,reused_unchanged_cases=reused,
        prior_baseline_sha256=old.hashed(V2/'release/baseline.json'),prior_baseline_seconds=previous['seconds']))
    print('Baseline complete32 slots;',reused,'unchanged cases reused',flush=True)


def inputs():
    configure().inputs()


def rows(path):
    return list(map(json.loads, Path(path).read_bytes().splitlines()))


def verify_input(row):
    prior.validate_input({k:row[k] for k in ('id','project','function','flags','listing','target_words','object','object_sha256','reference_elf','context_sha256','before','mismatches')})
    for key in ('after', 'answer', 'label', 'best', 'target_source', 'original_source'):
        check(key not in row, 'Evaluator field in fresh input: '+key)


def observer(row):
    td = module('choice_fresh_trace_data', CUR/'trace_repair/trace_data.py')
    # observe's default work_root is bound at definition, so pass it explicitly.
    # HERE controls receipt output only; CUR and REPO keep immutable dependencies.
    td.HERE = HERE
    return td.observe(row, work_root=WORK/'observer')


def traces(jobs=2):
    source = OUT/'inference.jsonl'
    data = rows(source)
    for row in data: verify_input(row)
    path = OUT/'traced.jsonl'
    start = time.monotonic()
    results, completed = [], {}
    previous = {r['id']:r for r in rows(V2/'traced.jsonl')}
    reused = []
    for row in data:
        p = previous.get(row['id'])
        if p is None: continue
        check(all(p.get(k) == v for k,v in row.items()), 'Prior source-free trace input changed')
        receipt = Path(p['trace_receipt'])
        check(old.hashed(receipt) == p['trace_receipt_sha256'], 'Reusable trace receipt drift')
        observed = json.loads(receipt.read_bytes())
        check(observed['full_object_bytes_equal'] and observed['linked_candidate_bytes_equal'] and observed['status'] == 'ok', 'Reusable trace not parity checked')
        completed[row['id']] = p
        reused.append(row['id'])
    pending = [r for r in data if r['id'] not in completed]
    with ProcessPoolExecutor(max_workers=min(jobs,2)) as pool:
        for row,result in zip(pending,pool.map(observer,pending),strict=True):
            completed[row['id']] = dict(row,**result)
    with path.open('xb') as stream:
        for row in data:
            output = completed[row['id']]
            verify_input(output)
            stream.write((json.dumps(output)+'\n').encode()); stream.flush()
            results.append(dict(id=row['id'], status=output['status'], receipt=output['receipt'], receipt_sha256=output['receipt_sha256']))
            print('Candidate trace', len(results), '/', len(data), output['status'], flush=True)
    old.write(OUT/'trace-receipt.json', dict(rows=results, statuses=Counter(r['status'] for r in results),
        input_sha256=old.hashed(source), output_sha256=old.hashed(path), seconds=time.monotonic()-start,
        observer_code_sha256=old.hashed(CUR/'trace_repair/trace_data.py'),
        native_work=str(WORK/'observer'), target_source_opened=False,
        reused_identical_inputs=reused, reused_traced_file_sha256=old.hashed(V2/'traced.jsonl'),
        new_observations=len(pending),new_compiler_starts=2*len(pending)))


def options(policy_path):
    """Only a root-sealed policy can create fresh choices; compile no mutations."""
    policy = json.loads(Path(policy_path).read_bytes())
    check(policy.get('frozen') is True, 'Policy is not frozen')
    check(policy['edits_sha256'] == old.hashed(HERE/'edits.py'), 'Policy code changed')
    from edits import proposals, apply_edit
    sys.path.insert(0, str(CUR/'call_arity'))
    from live_model import binary_input, canonical_facts
    source = OUT/'traced.jsonl'
    data, output = rows(source), []
    for row in data:
        verify_input(row)
        check(old.hashed(Path(row['object'])) == row['object_sha256'], 'Target object changed')
        facts = canonical_facts(binary_input(Path(row['object']).read_bytes(), row['function']))
        candidates = proposals(row['before']['source'], facts, limit=16)
        check(len(candidates) <= 16 and len({e['id'] for e in candidates}) == len(candidates), 'Invalid option pool')
        seen = {row['before']['source']}
        for edit in candidates:
            applied = apply_edit(row['before']['source'], edit)
            check(applied not in seen, 'Duplicate option source')
            seen.add(applied)
        output.append(dict(row, facts=facts, options=candidates))
    path = OUT/'inputs.jsonl'
    with path.open('xb') as stream:
        for row in output: stream.write((json.dumps(row)+'\n').encode())
    old.write(OUT/'options-receipt.json', dict(count=len(output), option_counts=Counter(len(r['options']) for r in output),
        input_sha256=old.hashed(source), output_sha256=old.hashed(path), policy_path=str(policy_path),
        policy_sha256=old.hashed(Path(policy_path)), edits_sha256=policy['edits_sha256'],
        source_only_mutations=True, mutation_compiler_starts=0, heldout_answers_opened=False,
        output_contract='options are mutations only; KEEP is explicit at model preparation'))
    print('Sealed candidate-only option pools', len(output), flush=True)


def audit():
    release = configure().runtime()
    reader = module('choice_panel_independent_gnu', CUR/'ledger_ceiling/audit.py')
    fixtures = json.loads((OUT/'fixtures.json').read_bytes())
    selection = json.loads((OUT/'selection.json').read_bytes())
    baseline = json.loads((OUT/'release/baseline.json').read_bytes())
    check(fixtures['selection'] == old.hashed(OUT/'selection.json'), 'Fixture selector drift')
    check(baseline['fixtures'] == old.hashed(OUT/'fixtures.json'), 'Baseline fixture drift')
    prior_projects, _, _, aliases = module('choice_panel_freezer_audit', HERE/'freeze_panel.py').prior_data()
    verified, candidate_checks = [], []
    for f,s,b in zip(fixtures['rows'], selection['rows'], baseline['rows'], strict=True):
        check(f['id'] == s['id'] == b['id'], 'Panel order changed')
        check(f['project'].casefold() not in prior_projects and project_alias(f['project']) not in aliases, 'Project/alias collision')
        check(old.hashed(Path(f['object'])) == f['object_sha256'], 'Fixture object drift')
        if not b['exact']: continue
        report_path = Path(b['directory'])/'result.json'
        check(old.hashed(report_path) == b['result'], 'Release result drift')
        report = json.loads(report_path.read_bytes())
        attempt = report['attempts'][report['selected']]
        image, linked = Path(b['directory'])/'context/reference.elf', Path(attempt['directory'])/'check/candidate.elf'
        check(old.hashed(image) == report['context_sha256'] and old.hashed(linked) == attempt['link']['output_sha256'], 'Release linked drift')
        address, target = reader.code(image, f['function'])
        other_address, candidate = reader.code(linked, f['function'])
        check(address == other_address and target == candidate, 'GNU release audit failed')
        check(release.full_grade(release.Elf(image.read_bytes()), f['function'], attempt), 'Release checker disagrees')
        verified.append(dict(id=f['id'], address=address, bytes=len(target), code_sha256=old.sha(target)))
    for row in rows(OUT/'inference.jsonl'):
        verify_input(row)
        b = row['before']
        target_address, target = reader.code(Path(row['reference_elf']), row['function'])
        address, candidate = reader.code(Path(b['linked']), row['function'])
        check(address == target_address and target != candidate, 'Repair candidate not same-address nonexact')
        check(candidate.hex() == b['code_hex'] and old.sha(candidate) == b['code_sha256'], 'Candidate independent bytes changed')
        check(target.hex() == ''.join(row['target_words']), 'Target independent bytes changed')
        candidate_checks.append(dict(id=row['id'], address=address, candidate_bytes=len(candidate), target_bytes=len(target)))
    old.write(OUT/'audit.json', dict(panel=len(fixtures['rows']), independently_verified_release=verified,
        independently_verified_nonexact_candidates=candidate_checks, duplicate_receipts=fixtures['prior_receipts'],
        files={name:old.hashed(OUT/name) for name in ('selection.json','fixtures.json','release/baseline.json','inference.jsonl','cohort.json')},
        reader_sha256=old.hashed(CUR/'ledger_ceiling/audit.py'), target_original_source_opened=False))
    print('GNU audit', len(verified), 'release exact;', len(candidate_checks), 'same-address nonexact candidates', flush=True)


def costs():
    """Actual pre-grading compiler starts, including both rejected cohorts."""
    totals, files = Counter(), {}
    for version in ('v1','v2','v3'):
        root = Path('/home/grant/decomp/experiments/repair-choice-panel-'+version)
        for path in sorted(root.rglob('compiler-attempts.jsonl')):
            category = 'fixtures' if path.relative_to(root).parts[0].startswith('fixture-') else 'release'
            n = len(path.read_bytes().splitlines())
            totals[category] += n
            files[str(path)] = dict(starts=n,sha256=old.hashed(path))
    traces = rows(OUT/'traced.jsonl')
    recorder = []
    for row in traces:
        path = Path(row['trace_receipt'])
        check(old.hashed(path) == row['trace_receipt_sha256'], 'Trace cost receipt changed')
        receipt = json.loads(path.read_bytes())
        check(receipt['status'] == 'ok' and not receipt['observer_reused'], 'Unexpected original recorder cost')
        recorder.append(dict(id=row['id'],receipt=str(path),receipt_sha256=old.hashed(path),
            compiler_starts=2,wall_seconds=receipt['wall_seconds'],native_unit=receipt['unit']))
    totals['candidate_trace_compiler_starts'] = sum(r['compiler_starts'] for r in recorder)
    totals['option_compiler_starts'] = 0
    baseline2 = json.loads((V2/'release/baseline.json').read_bytes())
    baseline3 = json.loads((OUT/'release/baseline.json').read_bytes())
    trace2 = json.loads((V2/'trace-receipt.json').read_bytes())
    trace3 = json.loads((OUT/'trace-receipt.json').read_bytes())
    old.write(OUT/'pregrade-costs.json',dict(compiler_starts=totals,compiler_journals=files,recorder_rows=recorder,
        release_wall_seconds=baseline2['seconds']+baseline3['seconds'],
        candidate_trace_wall_seconds=trace2['seconds']+trace3['seconds'],
        final_release_functions=32,release_evaluations_actually_started=33,reference_compiles_include_retained_rejections=True,
        compiler_definition='Two cc1 starts per new candidate recorder: instrumented assembly generation and stock object compilation; assembler/linker starts are separate.',
        code_sha256=old.hashed(Path(__file__))))
    print(json.dumps(totals),flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stage', choices=('baseline','inputs','traces','options','audit','costs'))
    p.add_argument('--jobs', type=int, default=2)
    p.add_argument('--policy', type=Path)
    args = p.parse_args()
    if args.stage == 'options': options(args.policy)
    elif args.stage == 'traces': traces(args.jobs)
    else: globals()[args.stage]()
