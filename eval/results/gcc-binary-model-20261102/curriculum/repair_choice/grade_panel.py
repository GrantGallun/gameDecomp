"""Grade fixed candidate pools only after all requested predictions are sealed.

Offline pool compiler cost is explicitly separate from each ranking's selected
budget. Failed/nonlinking variants remain outcomes. Reference C is never read.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import time


def classify(outcome):
    c = outcome.get('comparison')
    return (c['word_distance'], c['byte_distance']) if outcome.get('linked') and c else (float('inf'), float('inf'))


def best_ids(outcomes):
    best = min(map(classify, outcomes.values()))
    return [key for key,value in outcomes.items() if classify(value) == best]


def budget_choices(ranking, hashes, budget):
    """Primary one decision; larger budgets count distinct changed-source tries."""
    if budget < 1 or len(set(ranking)) != len(ranking) or not set(ranking) <= set(hashes):
        raise ValueError('Invalid ranking/budget')
    if budget == 1:
        return ranking[:1]
    selected, seen, starts = [], {hashes['KEEP']}, 0
    for identity in ranking:
        if identity == 'KEEP':
            selected.append(identity)
        elif hashes[identity] not in seen:
            selected.append(identity); starts += 1; seen.add(hashes[identity])
            if starts >= budget: break
    return selected


def score_ranking(ranking, outcomes, hashes, budget):
    chosen = budget_choices(ranking, hashes, budget)
    # Offline outcomes do not guide which candidate to try. Only normal online
    # verification may stop a budget walk when exact bytes have been reached.
    attempted, compiled, linked, observed = 0, 0, 0, []
    for identity in chosen:
        outcome = outcomes[identity]
        observed.append(identity)
        attempted += identity != 'KEEP' and not outcome.get('reused_baseline', False)
        is_new = identity != 'KEEP' and not outcome.get('reused_baseline', False)
        compiled += bool(outcome['compiled']) and is_new
        linked += bool(outcome['linked']) and is_new
        if outcome['strict_exact']: break
    if not observed: observed = ['KEEP']
    selected_best = min(observed, key=lambda identity:classify(outcomes[identity]))
    keep = outcomes['KEEP']
    accepted = selected_best if classify(outcomes[selected_best]) < classify(keep) else 'KEEP'
    best = best_ids(outcomes)
    top = outcomes[observed[0]]
    ceiling = classify(outcomes[best[0]])
    selected_score = classify(outcomes[selected_best])
    return dict(budget=budget, considered=observed, ranks=[ranking.index(x)+1 for x in observed if x in ranking],
        selected_compiler_starts=attempted, selected_compiled=compiled, selected_linked=linked,
        strict_exact=any(outcomes[x]['strict_exact'] for x in observed),
        primary_choice=observed[0], primary_compiled=top['compiled'], primary_linked=top['linked'],
        primary_comparison=top['comparison'], primary_change=top.get('change'),
        best_tested=selected_best, accepted_id=accepted, accepted_comparison=outcomes[accepted]['comparison'],
        best_tested_comparison=outcomes[selected_best]['comparison'],best_tested_change=outcomes[selected_best].get('change'),
        best_option_accuracy=observed[0] in best,
        regret_words=None if selected_score[0] == float('inf') else selected_score[0]-ceiling[0],
        regret_bytes=selected_score[1]-ceiling[1] if selected_score[0] == ceiling[0] else None,
        byte_delta_from_word_best=None if selected_score[1] == float('inf') else selected_score[1]-ceiling[1],
        no_op=observed[0] == 'KEEP', abstention=accepted == 'KEEP')


def summarize_scores(scored, release_exact):
    """Failures remain denominators; own-comparable metrics are labelled as such."""
    exact = sum(r['strict_exact'] for r in scored)
    common = [r for r in scored if r['primary_comparison'] is not None]
    changed = [r['primary_change'] for r in common if r.get('primary_change') is not None]
    prediction = [r for r in scored if r.get('input_status') == 'selected']
    calibration = [r for r in prediction if r.get('confidence') is not None]
    regrets = [r['regret_words'] for r in scored if r['regret_words'] is not None]
    bins = []
    for b in range(10):
        members = [r for r in calibration if min(9,int(10*r['confidence'])) == b]
        if members:
            bins.append(dict(bin=b,n=len(members),confidence=sum(r['confidence'] for r in members)/len(members),
                accuracy=sum(r['best_option_accuracy'] for r in members)/len(members)))
    return dict(eligible=len(scored),strict_exact=exact,deployment_union_exact=release_exact+exact,
        compiler_starts=sum(r['selected_compiler_starts'] for r in scored),
        compiled_new=sum(r['selected_compiled'] for r in scored),linked_new=sum(r['selected_linked'] for r in scored),
        input_statuses=Counter(r.get('input_status','static') for r in scored),
        best_option_correct=sum(r['best_option_accuracy'] for r in scored),
        selected_model_best_option_correct=sum(r['best_option_accuracy'] for r in prediction),
        no_op=sum(r['no_op'] for r in scored),abstention=sum(r['abstention'] for r in scored),
        own_comparable=dict(n=len(common),word_distance=sum(r['primary_comparison']['word_distance'] for r in common),
            byte_distance=sum(r['primary_comparison']['byte_distance'] for r in common),
            improved=sum(r['word_delta'] < 0 for r in changed),tied=sum(r['word_delta'] == 0 for r in changed),
            worse=sum(r['word_delta'] > 0 for r in changed),
            previously_equal_words=sum(r['previously_equal_words'] for r in changed),
            preserved_equal_target_words=sum(r['preserved_equal_target_words'] for r in changed)),
        mean_best_tested_word_regret=sum(regrets)/len(regrets) if regrets else None,
        noncomparable_regrets=sum(r['regret_words'] is None for r in scored),
        calibration=dict(n=len(calibration),accepted_set_mean_negative_log_probability=sum(r['best_set_nll'] for r in calibration)/len(calibration) if calibration else None,
            expected_calibration_error=sum(x['n']*abs(x['confidence']-x['accuracy']) for x in bins)/len(calibration) if calibration else None,bins=bins))


def gate(inputs, predictions):
    from common import sha, rows
    sources = {}
    if len(predictions) != 4:
        raise ValueError('All four pretrained/trained paired arms must seal before any pool grading')
    arm_kinds = set()
    for name,path in predictions.items():
        seal_path = path.with_suffix('.seal.json')
        seal = json.loads(seal_path.read_bytes())
        arm_kinds.add((seal['arm'],seal['base']))
        if seal.get('predictions_sha256') != sha(path):
            raise ValueError('Prediction seal changed: '+name)
        prepared_path = Path(seal['inputs'])
        if seal['inputs_sha256'] != sha(prepared_path):
            raise ValueError('Prepared input seal changed: '+name)
        prepared_seal = json.loads(prepared_path.with_suffix('.seal.json').read_bytes())
        if (prepared_seal['inputs_sha256'] != sha(inputs) or prepared_seal['output_sha256'] != sha(prepared_path)
                or prepared_seal.get('labels_sha256') is not None):
            raise ValueError('Raw input lineage differs: '+name)
        weights = Path(seal['model'])/'model.safetensors'
        if sha(weights) != seal['weights_sha256']:
            raise ValueError('Prediction weights changed: '+name)
        sources[name] = dict(path=str(path), sha256=sha(path), seal_path=str(seal_path), seal_sha256=sha(seal_path), rows=rows(path))
    if arm_kinds != {('plain',False),('plain',True),('trace',False),('trace',True)}:
        raise ValueError('Missing pretrained/trained paired prediction arm')
    return sources


def grade(inputs, predictions, family_order=None):
    from common import BASE, LIMIT, sha, rows, text_sha, tokens, write_json, write_rows
    from freeze_panel import CUR, HERE, OUT, WORK, old, module, check
    from panel import configure, verify_input
    from edits import proposals, apply_edit
    pred = gate(inputs, predictions)
    data = rows(inputs)
    check(not (OUT/'pool-grades.json').exists(), 'Pool already graded')
    option_seal = json.loads((OUT/'options-receipt.json').read_bytes())
    check(option_seal['output_sha256'] == sha(inputs) and option_seal['edits_sha256'] == sha(HERE/'edits.py'), 'Option seal changed')
    from transformers import AutoTokenizer
    tokenizer = AutoTokenizer.from_pretrained(BASE,local_files_only=True)
    for name, entry in pred.items():
        check([r['id'] for r in entry['rows']] == [r['id'] for r in data], 'Prediction order differs: '+name)
        seal = json.loads(Path(entry['seal_path']).read_bytes())
        prepared = rows(Path(seal['inputs']))
        for raw,p,ready in zip(data,entry['rows'],prepared,strict=True):
            # prepare.trace_tokens is the complete prompt count; raw.trace_tokens
            # is the observer fragment count. The literal trace remains identical.
            check(all(ready.get(k) == v for k,v in raw.items() if k != 'trace_tokens'), 'Prepared raw input changed')
            for arm in ('plain','trace'):
                check(ready[arm+'_tokens'] == len(tokens(tokenizer,ready[arm+'_prompt'])), 'Prepared prompt token count differs')
            check(ready['admitted'] == (max(ready['plain_tokens'],ready['trace_tokens']) <= LIMIT), 'Common input admission differs')
            check(p['before_source_sha256'] == raw['before']['source_sha256'], 'Prediction starting candidate drift')
            check(p['choice_ids'] == ready['choice_ids'] and p['prompt_sha256'] == ready[seal['arm']+'_prompt_sha256'], 'Prediction prompt/order drift')
    family = json.loads(Path(family_order).read_bytes()) if family_order else None
    # Every input and prediction is sealed before the first compiler starts.
    write_json(OUT/'grading-gate.json', dict(inputs_sha256=sha(inputs),
        predictions={name:{k:v for k,v in entry.items() if k != 'rows'} for name,entry in pred.items()},
        family_order_sha256=sha(family_order) if family_order else None,
        code_sha256=sha(Path(__file__)), policy_sha256=option_seal['edits_sha256']))
    release = configure().runtime()
    release.verify_release()
    metrics = module('choice_grade_metrics', CUR/'trace_repair/metrics.py')
    distances = module('choice_grade_distances', HERE/'collect.py')
    reader = module('choice_grade_independent_gnu', CUR/'ledger_ceiling/audit.py')
    dest = WORK/'pool-grade'; dest.mkdir(exist_ok=False)
    ck = release.Checker(dest, max(1,sum(len(r['options']) for r in data)), 1800)
    ck.linker.limit = 2*sum(len(r['options']) for r in data)+1
    def measure(target, candidate):
        words = lambda x:tuple(x[i:i+4] for i in range(0,len(x),4))
        aligned = metrics.align(words(target), words(candidate))
        return dict(word_distance=aligned['distance'], byte_distance=distances.distance(target,candidate),
            target_bytes=len(target), candidate_bytes=len(candidate), equal_target_words=[i for i,j in aligned['equal_pairs']], word_alignment=aligned)
    result, compiler_starts = [], 0
    started = time.monotonic()
    with (OUT/'pool-attempts.jsonl').open('xb') as log:
        for index,row in enumerate(data):
            verify_input(row)
            check(row['options'] == proposals(row['before']['source'],row['facts'],limit=16), 'Candidate-only pool replay differs')
            image = Path(row['reference_elf'])
            check(sha(image) == row['context_sha256'], 'Reference ELF changed')
            reference = release.Elf(image.read_bytes())
            target_address,target = reader.code(image,row['function'])
            check(target == reference.code(row['function']) and target.hex() == ''.join(row['target_words']), 'GNU target audit differs')
            before = row['before']
            check(sha(before['linked']) == before['linked_sha256'], 'Baseline linked file changed')
            address,current = reader.code(Path(before['linked']),row['function'])
            check(address == target_address and current.hex() == before['code_hex'], 'GNU baseline audit differs')
            baseline = measure(target,current)
            outcomes = {'KEEP':dict(id='KEEP',status='unchanged',compiled=True,linked=True,strict_exact=False,
                comparison=baseline,change=metrics.change(baseline,baseline),reused_baseline=True,source_sha256=before['source_sha256'])}
            check(baseline['word_distance'] > 0, 'Exact candidate entered repair panel')
            hashes = {'KEEP':before['source_sha256']}
            for ordinal,edit in enumerate(row['options']):
                source = apply_edit(before['source'],edit)
                source_sha = text_sha(source)
                check(source_sha not in hashes.values(), 'Duplicate source in sealed pool')
                hashes[edit['id']] = source_sha
                a = ck.attempt(source,row['function'],row['flags'],image,f'{index:02}-{ordinal:02}')
                compiler_starts += 1
                check(a['compile']['source_sha256'] == source_sha and a['compile']['flags'] == row['flags'], 'Option compile binding differs')
                exact = release.full_grade(reference,row['function'],a)
                g = dict(id=edit['id'],family=edit['family'],source_sha256=source_sha,status=a['status'],compiled=a['compile']['compiled'],
                    linked='comparison' in a,strict_exact=exact,comparison=None,change=None,attempt=a)
                if g['linked']:
                    linked = Path(a['directory'])/'check/candidate.elf'
                    check(sha(linked) == a['link']['output_sha256'], 'Option linked file drift')
                    candidate_address,candidate = reader.code(linked,row['function'])
                    check(candidate_address == target_address and a['comparison']['address_equal'], 'Option link address differs')
                    check(text_sha(candidate.hex()) == text_sha(release.Elf(linked.read_bytes()).code(row['function']).hex()), 'Independent bytes differ')
                    check(exact == (candidate == target), 'Independent exactness differs')
                    g['comparison'] = measure(target,candidate)
                    g['change'] = metrics.change(baseline,g['comparison'])
                    g['independent'] = dict(address=candidate_address,bytes=len(candidate),code_sha256=old.sha(candidate),
                        reference_sha256=sha(image),candidate_sha256=sha(linked))
                outcomes[edit['id']] = g
                log.write((json.dumps(dict(case_id=row['id'],**g))+'\n').encode());log.flush()
            rankings = {}
            for name,entry in pred.items():
                p = entry['rows'][index]
                if p['status'] in ('overlength','refused'):
                    rankings[name] = ['KEEP']
                else:
                    ranking = p['ranking']
                    check(set(ranking) == set(hashes) and len(ranking) == len(hashes), 'Incomplete prediction ranking')
                    check(p['selected_id'] == ranking[0], 'Primary prediction changed')
                    offered = before['source'] if ranking[0] == 'KEEP' else apply_edit(before['source'],next(e for e in row['options'] if e['id'] == ranking[0]))
                    check(p['source_sha256'] == text_sha(offered) and p['source'] == offered, 'Prediction edit application differs')
                    rankings[name] = ranking
            rankings['keep'] = ['KEEP']
            if family:
                order = {name:i for i,name in enumerate(family['families'])}
                rankings['train_family'] = [e['id'] for e in sorted(row['options'],key=lambda e:order.get(e['family'],len(order)))]+['KEEP']
            scored = {name:{str(k):score_ranking(ranking,outcomes,hashes,k) for k in (1,3,5)} for name,ranking in rankings.items()}
            accepted_set = set(best_ids(outcomes))
            for name,entry in pred.items():
                p = entry['rows'][index]
                extra = dict(input_status=p['status'],confidence=None,best_set_nll=None)
                if p['status'] == 'selected':
                    probabilities = dict(zip(p['choice_ids'],p['probabilities'],strict=True))
                    check(set(probabilities) == set(hashes) and all(math.isfinite(v) and 0 <= v <= 1 for v in probabilities.values()), 'Invalid sealed probabilities')
                    check(abs(sum(probabilities.values())-1) < 1e-5, 'Probability mass differs')
                    extra.update(confidence=probabilities[p['selected_id']],
                        best_set_nll=-math.log(max(1e-30,sum(probabilities[key] for key in accepted_set))))
                for k in ('1','3','5'): scored[name][k].update(extra)
            result.append(dict(id=row['id'],project=row['project'],function=row['function'],before=baseline,outcomes=outcomes,
                best_ids=best_ids(outcomes),exact_ids=[key for key,value in outcomes.items() if value['strict_exact']],
                pool_has_improvement=min(map(classify,outcomes.values())) < classify(outcomes['KEEP']),arms=scored))
            print('Pool graded',index+1,'/',len(data),'options',len(outcomes)-1,flush=True)
    release.toolchain.verify(ck.tools)
    cohort = json.loads((OUT/'cohort.json').read_bytes())
    release_exact = sum(r['baseline_exact'] for r in cohort['rows'])
    summary = dict(frozen_panel=len(cohort['rows']),cohort_statuses=cohort['statuses'],repairable=len(result),release_exact=release_exact,
        offline_pool_compiler_starts=compiler_starts,offline_pool_seconds=time.monotonic()-started,
        pool_exact_functions=sum(bool(r['exact_ids']) for r in result),pool_release_union_exact=release_exact+sum(bool(r['exact_ids']) for r in result),
        pool_improvable_functions=sum(r['pool_has_improvement'] for r in result),
        pool_outcomes=Counter(g['status'] for r in result for key,g in r['outcomes'].items() if key != 'KEEP'),arms={})
    for name in result[0]['arms'] if result else []:
        summary['arms'][name] = {}
        for k in ('1','3','5'):
            scored = [r['arms'][name][k] for r in result]
            summary['arms'][name][k] = summarize_scores(scored,release_exact)
    write_json(OUT/'pool-grades.json',dict(summary=summary,rows=result,gate_sha256=sha(OUT/'grading-gate.json'),
        scope='Strict same-address same-extent linked bytes. All-pool grades are offline coverage only; learned top1 and budget3/5 cost/outcomes are separate.'))
    print(json.dumps(summary,indent=2),flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--inputs',type=Path,required=True)
    p.add_argument('--predictions',nargs='+',required=True,help='name=path for every sealed model arm')
    p.add_argument('--family-order',type=Path)
    args = p.parse_args()
    grade(args.inputs,{value.partition('=')[0]:Path(value.partition('=')[2]) for value in args.predictions},args.family_order)
