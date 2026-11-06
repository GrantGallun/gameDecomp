"""Independent CPU-only choice audit. Never compiles, trains or reads fresh C.

Reopens ELF symbols with a separate ELF32 reader, regenerates option pools,
checks every TRAIN label, and numerically compares all saved model parameters.
Only --output is written, using exclusive creation.
"""
from __future__ import annotations
import argparse
import ast
from collections import Counter
from functools import lru_cache
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import random
import struct
import sys
import time

os.environ.update(CUDA_VISIBLE_DEVICES='', HF_HUB_OFFLINE='1', TOKENIZERS_PARALLELISM='false')
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import BASE, BASE_SHA, LABELS


def check(value, message):
    if not value:
        raise ValueError(message)


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def load(path):
    return json.loads(Path(path).read_bytes())


def rows(path):
    data = list(map(json.loads, Path(path).read_bytes().splitlines()))
    check(len(data) == len({r['id'] for r in data}), 'Duplicate identities: '+str(path))
    return data


def authenticate(path, expected):
    actual = sha(path)
    check(actual == expected, 'Hash differs: '+str(path))
    return actual


@lru_cache(maxsize=8192)
def elf_code(path, function):
    """Read defined ELF32 symbol extent directly, independently of the checker."""
    data = Path(path).read_bytes()
    check(data[:5] == b'\x7fELF\x01' and data[5] in (1, 2), 'Expected ELF32')
    order = '<' if data[5] == 1 else '>'
    hdr = struct.unpack_from(order+'HHIIIIIHHHHHH', data, 16)
    shoff, shentsize, shnum = hdr[5], hdr[10], hdr[11]
    check(shentsize == 40 and shnum > 0, 'Unsupported ELF section table')
    sections = [struct.unpack_from(order+'10I', data, shoff+i*shentsize) for i in range(shnum)]
    found = []
    for section in sections:
        if section[1] != 2:
            continue
        strings = sections[section[6]]
        names = data[strings[4]:strings[4]+strings[5]]
        check(section[9] == 16, 'Bad ELF symbol size')
        for pos in range(section[4], section[4]+section[5], 16):
            name, address, size, info, other, index = struct.unpack_from(order+'IIIBBH', data, pos)
            spelling = names[name:names.find(b'\0', name)].decode('utf8', 'surrogateescape')
            if spelling != function or not (0 < index < shnum):
                continue
            owner = sections[index]
            start = owner[4]+address-owner[3]
            check(size > 0 and owner[4] <= start <= start+size <= owner[4]+owner[5], 'Invalid symbol extent')
            found.append((address, data[start:start+size]))
    check(len(found) == 1, 'Ambiguous or missing function symbol: '+function)
    return found[0]


def edit_distance(left, right):
    """Bit-vector unit-cost distance, checked against a separate DP in audit_test."""
    if len(left) > len(right):
        left, right = right, left
    if not left:
        return len(right)
    matches = {}
    for position, item in enumerate(left):
        matches[item] = matches.get(item, 0) | (1 << position)
    mask = (1 << len(left))-1
    high = 1 << (len(left)-1)
    vp, vn, score = mask, 0, len(left)
    for item in right:
        eq = matches.get(item, 0)
        xv = eq | vn
        xh = (((eq & vp)+vp) ^ vp) | eq
        hp, hn = vn | ~(xh | vp), vp & xh
        score += int(bool(hp & high))-int(bool(hn & high))
        hp, hn = ((hp << 1) | 1) & mask, (hn << 1) & mask
        vp, vn = (hn | ~(xv | hp)) & mask, hp & xv
    return score


def words(data):
    return tuple(data[i:i+4] for i in range(0, len(data), 4))


def applied(source, edit):
    a, b = edit['start'], edit['end']
    check(type(a) is int and type(b) is int and 0 <= a <= b <= len(source), 'Invalid edit span')
    check(source[a:b] == edit['before'], 'Stale edit span')
    return source[:a]+edit['after']+source[b:]


def trace_audit(data):
    from transformers import AutoTokenizer
    observer_path = HERE.parent/'trace_repair/trace_data.py'
    spec = importlib.util.spec_from_file_location('choice_trace_audit', observer_path)
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    tok = AutoTokenizer.from_pretrained(BASE, local_files_only=True)
    count = lambda text:len(tok(text, add_special_tokens=False).input_ids)
    verified = 0
    for row in data:
        receipt_path = Path(row['trace_receipt'])
        authenticate(receipt_path,row['trace_receipt_sha256'])
        receipt = load(receipt_path)
        authenticate(observer_path,receipt['code_sha256'])
        check(receipt['observer_input'] == observer.observer_input(row), 'Trace candidate/target ownership differs')
        check(receipt['target_source_opened'] is False and receipt['target_trace_opened'] is False, 'Target teacher trace used')
        if receipt['status'] != 'ok':
            check(row['trace'] == '', 'Unverified trace supplied')
            continue
        unit = Path(receipt['unit'])
        for name in ('u.c','u.o','observed.elf'):
            authenticate(unit/name,receipt['file_hashes'][name])
        check((unit/'u.c').read_bytes() == row['before']['source'].encode(), 'Recorded source differs')
        check((unit/'u.o').read_bytes() == Path(row['before']['object']).read_bytes(), 'Recorder full object differs')
        candidate = elf_code(row['before']['linked'],row['function'])
        target = elf_code(row['reference_elf'],row['function'])
        check(elf_code(str(unit/'observed.elf'),row['function']) == candidate, 'Recorded linked code differs')
        target_words = [x.hex() for x in words(target[1])]
        candidate_words = [x.hex() for x in words(candidate[1])]
        alignment, selected = observer.select_slice(target_words,candidate_words)
        check(receipt['alignment'] == alignment and receipt['selected_candidate_indices'] == selected, 'Binary-only trace selection differs')
        check(receipt['target_words'] == target_words and receipt['candidate_words'] == candidate_words, 'Trace binary evidence differs')
        rendered, included = observer.render_trace(alignment,receipt['observations'],count,1500)
        check(rendered == receipt['trace'] == row['trace'] and count(rendered) <= 1500, 'Candidate trace rendering differs')
        check(included == receipt['rendered_candidate_indices'], 'Trace selected words differ')
        verified += 1
    return dict(rows=len(data),independent_source_object_link_parity=verified,
        observer_code_sha256=sha(observer_path),target_original_source_opened=False)


def audited_outcome(row, source, grade):
    attempt = grade['attempt']
    folder = Path(attempt['directory'])
    check(grade['source_sha256'] == digest(source) == attempt['compile']['source_sha256'], 'Source/compile binding changed')
    check(attempt['compile']['flags'] == row['flags'], 'Compile flags changed')
    authenticate(folder/'candidate.c', digest(source))
    check(grade['compiled'] == attempt['compile']['compiled'], 'Compile outcome changed')
    check(grade['linked'] == ('comparison' in attempt), 'Link outcome changed')
    if grade['compiled']:
        authenticate(folder/'candidate.o', attempt['compile']['object_sha256'])
    if not grade['linked']:
        check(not grade['strict_exact'], 'Failed compile/link marked exact')
        return None
    authenticate(row['reference_elf'], row['context_sha256'])
    authenticate(folder/'check/candidate.elf', attempt['link']['output_sha256'])
    address, target = elf_code(row['reference_elf'], row['function'])
    location, code = elf_code(str(folder/'check/candidate.elf'), row['function'])
    check(address == location, 'Wrong linked address')
    check(grade['strict_exact'] == (code == target), 'Incorrect strict byte/extent exactness')
    comparison = grade.get('comparison') or grade
    measured = edit_distance(words(target), words(code)), edit_distance(target, code)
    check(measured == (comparison['word_distance'], comparison['byte_distance']), 'Distance differs from independent bytes')
    if 'code_hex' in grade:
        check(code.hex() == grade['code_hex'], 'Stored candidate bytes changed')
    return measured


def source_audit(directory):
    from edits import proposals
    receipt = load(directory/'receipt.json')
    for filename, identity in receipt['files'].items():
        authenticate(directory/filename, identity)
    authenticate(HERE/'edits.py', receipt['policy_sha256'])
    authenticate(HERE/'collect.py', receipt['code_sha256'])
    policy = load(HERE/'policy.json')
    authenticate(HERE/'edits.py', policy['edits_sha256'])
    selection = load(directory/'selection.json')
    bank_path = Path(selection['parent']['path'])
    authenticate(bank_path, selection['parent']['sha256'])
    bank = {r['id']:r for r in rows(bank_path)}
    check(len(bank) == len({r['project'] for r in bank.values()}) == 100, 'Bank not 100 distinct TRAIN projects')
    project_order = sorted({r['project'] for r in bank.values()}, key=lambda x:digest('trace-repair-cal-v1:'+x))
    calibration = set(project_order[:16])
    expected = {p:'calibration' if p in calibration else 'train' for p in project_order}
    check(selection['projects'] == expected, 'Frozen project split changed')
    inputs, labels = rows(directory/'inputs.jsonl'), rows(directory/'labels.jsonl')
    check([r['id'] for r in inputs] == [r['id'] for r in labels], 'Input/label alignment differs')
    checked, by_kind, failed, nonlinked = 0, Counter(), 0, 0
    for row, target in zip(inputs, labels, strict=True):
        check(row['partition'] == target['partition'] == expected[row['project']], 'Variant project split differs')
        origin = bank[target['bank_id']]
        check(origin['split'] == 'train' and origin['project'] == row['project'], 'Non-TRAIN origin')
        check(row['options'] == proposals(row['before']['source']), 'Pool not candidate-only replay')
        check(digest(row['before']['source']) == row['before']['source_sha256'], 'Candidate source changed')
        if target['kind'] == 'synthetic_corruption':
            check(applied(origin['after']['source'], target['provenance']['corruption']) == row['before']['source'], 'Corruption provenance differs')
            base_address, base_bytes = elf_code(str(Path(target['provenance']['base_directory'])/'check/candidate.elf'), row['function'])
            check((base_address, base_bytes) == elf_code(row['reference_elf'], row['function']), 'Synthetic base not strict exact')
        sources = {'KEEP':row['before']['source']}
        sources.update({e['id']:applied(row['before']['source'], e) for e in row['options']})
        check(len(sources) <= 17 and len(sources) == len(set(sources.values())), 'Duplicate/big choice pool')
        check([g['id'] for g in target['outcomes']] == list(sources), 'Option outcome coverage changed')
        scores, exact = {}, []
        for grade in target['outcomes']:
            score = audited_outcome(row, sources[grade['id']], grade)
            checked += 1
            failed += not grade['compiled']
            nonlinked += grade['compiled'] and not grade['linked']
            if score is not None:
                scores[grade['id']] = score
                if score == (0, 0):
                    exact.append(grade['id'])
        minimum = min(scores.values())
        check(target['best_ids'] == [k for k,v in scores.items() if v == minimum], 'Best option labels differ')
        check(target['exact_ids'] == exact and target['best_distance'] == list(minimum), 'Exact/distance labels differ')
        by_kind[target['kind']] += 1
    return dict(rows=len(inputs), kinds=dict(by_kind), compiler_outcomes_reopened=checked,
        failed_compiles_retained=failed, failed_links_retained=nonlinked,
        exact_option_rows=sum(bool(r['exact_ids']) for r in labels),
        receipt_sha256=sha(directory/'receipt.json'), label_sha256=sha(directory/'labels.jsonl'),
        input_sha256=sha(directory/'inputs.jsonl'))


def prepared_audit(path, raw_path, label_path=None):
    from transformers import AutoTokenizer
    from prepare import build_prompts
    from edits import proposals
    seal = load(path.with_suffix('.seal.json'))
    authenticate(path, seal['output_sha256'])
    authenticate(raw_path, seal['inputs_sha256'])
    authenticate(HERE/'prepare.py', seal['code_sha256'])
    authenticate(HERE/'common.py', seal['common_sha256'])
    authenticate(HERE/'edits.py', seal['edits_sha256'])
    tok = AutoTokenizer.from_pretrained(BASE, local_files_only=True)
    label_ids = [tok(label, add_special_tokens=False).input_ids for label in LABELS]
    check(all(len(x) == 1 for x in label_ids), 'Choice token is not singular')
    token_ids = [x[0] for x in label_ids]
    check(token_ids == seal['class_token_ids'] and len(set(token_ids)) == 17, 'Class token mapping differs')
    raw, data = rows(raw_path), rows(path)
    check([r['id'] for r in raw] == [r['id'] for r in data], 'Prepared identities differ')
    labels = {r['id']:r for r in rows(label_path)} if label_path else None
    if labels is not None:
        authenticate(label_path, seal['labels_sha256'])
    else:
        check(seal['labels_sha256'] is None, 'Fresh preparation opened labels')
    for original, row in zip(raw, data, strict=True):
        # The observer's bounded-trace count is replaced with full prompt length.
        check(all(row[k] == v for k,v in original.items() if k != 'trace_tokens'), 'Prepared source fields changed')
        check(row['options'] == proposals(row['before']['source']), 'Prepared options cannot replay')
        order = sorted(['KEEP']+[e['id'] for e in row['options']], key=lambda x:digest('choice-permutation-v1:'+row['id']+':'+x))
        check(row['choice_ids'] == order and row['choice_token_ids'] == token_ids[:len(order)], 'Option permutation/token mapping differs')
        prompts = build_prompts(original)
        check(prompts[1].startswith(prompts[0]), 'Trace is not sole prompt difference')
        check(original['before']['source'] in prompts[0] and '\n'.join(original['listing']) in prompts[0], 'Whole C/listing missing')
        for arm, prompt in zip(('plain','trace'), prompts):
            frame = tok.apply_chat_template([dict(role='user', content=prompt)], tokenize=False, add_generation_prompt=True)
            seq = tok(frame, add_special_tokens=False).input_ids
            check(row[arm+'_prompt'] == prompt and row[arm+'_prompt_sha256'] == digest(prompt), 'Prompt regeneration differs')
            check(row[arm+'_tokens'] == len(seq), 'Prompt tokenization differs')
        length = max(row['plain_tokens'], row['trace_tokens'])
        check(row['admitted'] == (length <= 8192) and row['pair_length'] == length, 'Common whole-input admission differs')
        if labels is not None:
            target = labels[row['id']]
            check(row['positive_indices'] == [i for i,k in enumerate(order) if k in target['best_ids']], 'Accepted labels changed')
            check(row['exact_indices'] == [i for i,k in enumerate(order) if k in target['exact_ids']], 'Exact labels changed')
        else:
            check(not {'positive_indices','exact_indices','after','answer','teacher','best_ids','outcomes'} & row.keys(), 'Teacher fields in fresh input')
    return data, dict(rows=len(data), admitted=sum(r['admitted'] for r in data),
        partitions=dict(Counter(r.get('partition','fresh') for r in data if r['admitted'])),
        input_sha256=sha(raw_path), prepared_sha256=sha(path), seal_sha256=sha(path.with_suffix('.seal.json')))


def scheduled_order(data, epochs, seed, batch):
    result = []
    for epoch in range(1, epochs+1):
        rng = random.Random(seed+epoch)
        shuffled = sorted(data, key=lambda r:r['id'])
        rng.shuffle(shuffled)
        groups = []
        for offset in range(0,len(shuffled),40):
            bucket = sorted(shuffled[offset:offset+40], key=lambda r:(r['pair_length'],r['id']))
            groups.extend([[r['id'] for r in bucket[i:i+batch]] for i in range(0,len(bucket),batch)])
        rng.shuffle(groups)
        result.append(groups)
    return result


def training_audit(run, prepared, data, arms=('plain','trace')):
    prior_path = HERE.parent/'trace_repair/audit_training_snapshot.py'
    spec = importlib.util.spec_from_file_location('choice_prior_weight_audit',prior_path)
    prior = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prior)
    admissions = {arm:load(run/arm/'admission.json') for arm in arms}
    shared = ('base_sha256','inputs_sha256','input_seal_sha256','protocol_sha256','code_sha256',
              'model_code_sha256','prepare_sha256','common_sha256','seed','epochs','batch','learning_rate',
              'train_ids','calibration_ids','order_sha256','allocator','loss','sample_weighting')
    if len(arms) == 2:
        for key in shared:
            check(admissions['plain'][key] == admissions['trace'][key], 'Paired setting differs: '+key)
    train = [r for r in data if r['admitted'] and r['partition'] == 'train']
    cal = [r for r in data if r['admitted'] and r['partition'] == 'calibration']
    check(not {r['project'] for r in train} & {r['project'] for r in cal}, 'Project split overlap')
    metadata = admissions[arms[0]]
    protocol = load(HERE/'protocol.json')
    check(metadata['train_ids'] == [r['id'] for r in train] and metadata['calibration_ids'] == [r['id'] for r in cal], 'Training identities changed')
    for a,b in [('epochs','epochs'),('seed','seed'),('batch','effective_batch'),('learning_rate','learning_rate')]:
        check(metadata[a] == protocol['training'][b], 'Schedule differs from protocol')
    order = scheduled_order(train, metadata['epochs'],metadata['seed'],metadata['batch'])
    check(metadata['order_sha256'] == digest(json.dumps(order)), 'Actual paired schedule differs')
    authenticate(BASE/'model.safetensors', metadata['base_sha256'])
    authenticate(prepared, metadata['inputs_sha256'])
    authenticate(prepared.with_suffix('.seal.json'),metadata['input_seal_sha256'])
    for filename,key in [('train.py','code_sha256'),('model.py','model_code_sha256'),('prepare.py','prepare_sha256'),('common.py','common_sha256'),('protocol.json','protocol_sha256')]:
        authenticate(HERE/filename,metadata[key])
    result = dict(paired=len(arms)==2,shared={k:metadata[k] for k in shared}, expected_updates=sum(map(len,order)),
        weight_audit_dependency_sha256=sha(prior_path), arms={})
    for arm in admissions:
        folder = run/arm
        complete = load(folder/'complete.json')
        authenticate(folder/'admission.json',complete['admission_sha256'])
        authenticate(folder/'epochs.jsonl',complete['epochs_sha256'])
        authenticate(folder/'checkpoints.jsonl',complete['checkpoints_sha256'])
        curve = list(map(json.loads,(folder/'epochs.jsonl').read_bytes().splitlines()))
        saved = list(map(json.loads,(folder/'checkpoints.jsonl').read_bytes().splitlines()))
        check([r['epoch'] for r in curve] == list(range(1,metadata['epochs']+1)), 'Missing completed epoch')
        check([r['step'] for r in curve] == [sum(map(len,order[:i])) for i in range(1,len(order)+1)], 'Epoch update counts differ')
        check(complete['updates'] == result['expected_updates'], 'Training updates incomplete')
        expected_saves, minimum = [], float('inf')
        for point in curve:
            check(math.isfinite(point['train_loss']) and math.isfinite(point['calibration']['loss']), 'Nonfinite curve')
            if point['calibration']['loss'] < minimum:
                expected_saves.append(point['epoch'])
                minimum = point['calibration']['loss']
        check([s['epoch'] for s in saved] == expected_saves, 'Missing actual improving checkpoint')
        check(complete['best'] == saved[-1], 'Chosen checkpoint not earliest minimum calibration')
        for checkpoint in saved:
            point = curve[checkpoint['epoch']-1]
            check(checkpoint['calibration'] == point['calibration'] and checkpoint['step'] == point['step'], 'Checkpoint/curve binding differs')
            authenticate(Path(checkpoint['path'])/'model.safetensors',checkpoint['weights_sha256'])
        gradient = complete['first_nonzero_gradient']
        check(0 < gradient['norm'] < float('inf') and math.isfinite(gradient['loss']), 'No finite classifier gradient')
        flattened = [group for epoch in order for group in epoch]
        check(1 <= gradient['step'] <= len(flattened) and gradient['ids'] == flattened[gradient['step']-1], 'Gradient evidence is outside scheduled examples')
        changes = prior.tensor_changes(BASE/'model.safetensors',Path(complete['best']['path'])/'model.safetensors')
        check(changes['elements'] == 361821120 and changes['changed_tensors'] == changes['tested_tensors'], 'Incomplete numeric model updates')
        result['arms'][arm] = dict(best=complete['best'], completed_updates=complete['updates'],
            first_nonzero_gradient=gradient, initial=load(folder/'initial.json'),final_fit=complete['final_fit'],
            seconds=complete['seconds'],peak_mib=complete['peak_mib'],weights=changes,
            complete_sha256=sha(folder/'complete.json'),prompt_tokens_per_epoch=admissions[arm]['prompt_tokens_per_epoch'])
    return result


def prediction_audit(path):
    seal = load(path.with_suffix('.seal.json'))
    authenticate(path,seal['predictions_sha256'])
    prepared = Path(seal['inputs'])
    authenticate(prepared,seal['inputs_sha256'])
    authenticate(prepared.with_suffix('.seal.json'),seal['input_seal_sha256'])
    authenticate(Path(seal['model'])/'model.safetensors',seal['weights_sha256'])
    for filename,key in [('predict.py','code_sha256'),('model.py','model_code_sha256'),('prepare.py','prepare_sha256'),('common.py','common_sha256'),('edits.py','edits_sha256'),('protocol.json','protocol_sha256')]:
        authenticate(HERE/filename,seal[key])
    data,predicted = rows(prepared),rows(path)
    check([r['id'] for r in data] == [r['id'] for r in predicted], 'Prediction identities differ')
    for row,p in zip(data,predicted,strict=True):
        check(p['prompt_sha256'] == digest(row[seal['arm']+'_prompt']), 'Prediction prompt differs')
        check(p['choice_ids'] == row['choice_ids'] and p['before_source_sha256'] == row['before']['source_sha256'], 'Prediction candidate differs')
        if not row['admitted']:
            check(p['status'] == 'overlength' and not p['scores'] and not p['ranking'] and p['selected_id'] is None, 'Refusal disappeared')
            source = row['before']['source']
        else:
            check(p['status'] == 'selected' and len(p['scores']) == len(row['choice_ids']) and all(math.isfinite(s) for s in p['scores']), 'Invalid classification')
            indices = sorted(range(len(p['scores'])),key=lambda i:(-p['scores'][i],i))
            check(p['ranking'] == [row['choice_ids'][i] for i in indices] and p['selected_id'] == p['ranking'][0], 'Prediction rank differs')
            shifted = [math.exp(s-max(p['scores'])) for s in p['scores']]
            check(all(abs(a-b/sum(shifted)) < 1e-6 for a,b in zip(p['probabilities'],shifted,strict=True)), 'Class probability differs')
            chosen = p['selected_id']
            source = row['before']['source'] if chosen == 'KEEP' else applied(row['before']['source'],next(e for e in row['options'] if e['id'] == chosen))
        check(p['source'] == source and p['source_sha256'] == digest(source), 'Applied choice/source preservation differs')
    return dict(rows=len(predicted),statuses=dict(Counter(p['status'] for p in predicted)),
        predictions_sha256=sha(path),seal_sha256=sha(path.with_suffix('.seal.json')),weights_sha256=seal['weights_sha256'])


def panel_audit(directory):
    selection = load(directory/'selection.json')
    receipt = load(directory/'selection-receipt.json')
    fixtures = load(directory/'fixtures.json')
    history = load(directory/'historical-content-audit.json')
    authenticate(directory/'selection.json',receipt['selection_sha256'])
    authenticate(directory/'selection.json',fixtures['selection'])
    authenticate(directory/'selection.json',history['selection_sha256'])
    authenticate(directory/'fixtures.json',history['fixtures_sha256'])
    authenticate(HERE/'historical_audit.py',history['code_sha256'])
    snapshot = HERE/'snapshots/freeze_panel-selection-v3.py'
    authenticate(snapshot,receipt['wrapper_sha256'])
    function_trees = lambda path:{n.name:ast.dump(n) for n in ast.parse(Path(path).read_text()).body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))}
    frozen,current = function_trees(snapshot),function_trees(HERE/'freeze_panel.py')
    changed = [name for name,tree in frozen.items() if current.get(name) != tree]
    check(set(changed) <= {'fixtures'}, 'Selection logic changed after freeze')
    check(not history['collisions'] and not history['unresolved'], 'Historical content overlap/unresolved evidence')
    check(history['unique_prior_functions'] == 875, 'Historical exclusion coverage differs')
    for relative,expected in history['prior_receipts'].items():
        candidates = [HERE.parent.parent/relative,HERE.parent/relative]
        check(any(path.exists() and sha(path) == expected for path in candidates),'Historical receipt changed: '+relative)
    check(receipt['selection_sha256'] in load(HERE/'protocol.json')['fresh'], 'Protocol identifies another fresh selection')
    alias = lambda value:value.replace('\\','/').rstrip('/').casefold().split('/')[-1].removeprefix('general-').removesuffix('.git')
    selected = selection['rows']
    check(len(selected) == len({alias(r['project']) for r in selected}) == 32, 'Panel not 32 distinct project aliases')
    excluded = {alias(r['project']) for r in rows(HERE.parent/'miss_repair/bank/rows.jsonl')}
    for root in ('opstack','miss_repair','ledger_retrain','trace_repair','call_arity','loop_choice','source511'):
        for path in (HERE.parent/root).rglob('*selection.json'):
            value = load(path)
            if isinstance(value,dict):
                excluded.update(alias(r['project']) for r in value.get('rows',[]) if isinstance(r,dict) and r.get('project'))
    check(not {alias(r['project']) for r in selected} & excluded,'TRAIN/prior panel project alias overlap')
    check([r['id'] for r in fixtures['rows']] == [r['id'] for r in selected], 'Fixture identities differ')
    for fixture in fixtures['rows']:
        check(fixture['status'] == 'ready' and not fixture.get('duplicate_collisions'),'Ineligible fixture retained')
        authenticate(fixture['object'],fixture['object_sha256'])
        elf_code(fixture['object'],fixture['function'])
    cohort = load(directory/'cohort.json')
    check(len(cohort['rows']) == 32 and {r['id'] for r in cohort['rows']} == {r['id'] for r in selected},'Fresh denominator changed')
    return dict(selection_sha256=sha(directory/'selection.json'),fixtures_sha256=sha(directory/'fixtures.json'),
        history_sha256=sha(directory/'historical-content-audit.json'),selection_code_snapshot_sha256=sha(snapshot),
        post_selection_changed_functions=changed,unique_fresh_projects=32,historical_functions_screened=875,
        known_project_overlap=0,historical_content_collisions=0,cohort_sha256=sha(directory/'cohort.json'),
        heldout_original_source_opened=False)


def pool_audit(directory):
    pool = load(directory/'pool-grades.json')
    gate = load(directory/'grading-gate.json')
    authenticate(directory/'grading-gate.json',pool['gate_sha256'])
    inputs_path = directory/'inputs.jsonl'
    authenticate(inputs_path,gate['inputs_sha256'])
    authenticate(HERE/'grade_panel.py',gate['code_sha256'])
    authenticate(HERE/'edits.py',gate['policy_sha256'])
    inputs = rows(inputs_path)
    data = {r['id']:r for r in inputs}
    check([r['id'] for r in pool['rows']] == list(data), 'Graded cohort differs')
    predictions = {}
    for name,binding in gate['predictions'].items():
        path = Path(binding['path'])
        authenticate(path,binding['sha256'])
        authenticate(binding['seal_path'],binding['seal_sha256'])
        predictions[name] = {r['id']:r for r in rows(path)}
    starts,exact_rows = 0,0
    for result in pool['rows']:
        row = data[result['id']]
        sources = {'KEEP':row['before']['source']}
        sources.update({e['id']:applied(row['before']['source'],e) for e in row['options']})
        check(set(result['outcomes']) == set(sources), 'Incomplete graded pool')
        scores,exact = {},[]
        address,target = elf_code(row['reference_elf'],row['function'])
        location,original = elf_code(row['before']['linked'],row['function'])
        check(address == location and target != original,'Invalid fresh baseline')
        baseline = edit_distance(words(target),words(original)),edit_distance(target,original)
        scores['KEEP'] = baseline
        check(result['before']['word_distance'] == baseline[0] and result['before']['byte_distance'] == baseline[1], 'Baseline distance differs')
        for identity,grade in result['outcomes'].items():
            if identity == 'KEEP':
                continue
            starts += 1
            measured = audited_outcome(row,sources[identity],grade)
            scores[identity] = measured or (float('inf'),float('inf'))
            if measured == (0,0):
                exact.append(identity)
        check(set(result['exact_ids']) == set(exact), 'Pool exact labels differ')
        best = min(scores.values())
        check(set(result['best_ids']) == {k for k,v in scores.items() if v == best}, 'Pool best labels differ')
        exact_rows += bool(exact)
        for arm,scored in result['arms'].items():
            if arm not in predictions and arm != 'keep':
                continue
            prediction = predictions.get(arm,{}).get(row['id'])
            ranking = prediction['ranking'] if prediction and prediction['status'] == 'selected' else ['KEEP']
            for budget,measurement in scored.items():
                limit = int(budget)
                considered,used = [],0
                for identity in ranking:
                    considered.append(identity)
                    used += identity != 'KEEP'
                    if identity in exact or limit == 1 or used == limit:
                        break
                check(measurement['considered'] == considered, 'Budget uses oracle-dependent ranking')
                check(measurement['selected_compiler_starts'] == sum(x != 'KEEP' for x in considered), 'Selected compile cost differs')
                check(measurement['strict_exact'] == any(x in exact for x in considered), 'Ranked exactness differs')
                check(measurement['best_option_accuracy'] == (considered[0] in result['best_ids']), 'Choice accuracy differs')
                selected = min(considered,key=lambda x:scores[x])
                accepted = selected if scores[selected] < baseline else 'KEEP'
                check(measurement['accepted_id'] == accepted, 'Deployment guard differs')
    check(pool['summary']['offline_pool_compiler_starts'] == starts,'Offline compiler cost differs')
    check(pool['summary']['pool_exact_functions'] == exact_rows,'Pool ceiling differs')
    for arm,by_budget in pool['summary']['arms'].items():
        for budget,summary in by_budget.items():
            metrics = [r['arms'][arm][budget] for r in pool['rows']]
            count = sum(r['strict_exact'] for r in metrics)
            check(summary['strict_exact'] == count and summary['deployment_union_exact'] == pool['summary']['release_exact']+count,'Summary exact union differs')
            check(summary['compiler_starts'] == sum(r['selected_compiler_starts'] for r in metrics),'Summary selected compiler cost differs')
    return dict(verified_cases=len(data),verified_mutation_outcomes=starts,strict_pool_exact_functions=exact_rows,
        pool_sha256=sha(directory/'pool-grades.json'),gate_sha256=sha(directory/'grading-gate.json'),summary=pool['summary'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir',type=Path)
    parser.add_argument('--prepared',type=Path)
    parser.add_argument('--raw',type=Path)
    parser.add_argument('--labels',type=Path)
    parser.add_argument('--run',type=Path)
    parser.add_argument('--training-arm',choices=('plain','trace'),help='Audit one completed arm; omit for required final paired audit')
    parser.add_argument('--prediction',type=Path,action='append',default=[])
    parser.add_argument('--traces',type=Path)
    parser.add_argument('--pool',type=Path)
    parser.add_argument('--panel',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args = parser.parse_args()
    check(not args.output.exists(),'Audit output exists')
    started = time.monotonic()
    result = dict(schema='repair-choice-independent-audit-v1',cpu_only=True,audit_sha256=sha(Path(__file__)))
    if args.data_dir:
        result['source_data'] = source_audit(args.data_dir)
    if args.traces:
        result['traces'] = trace_audit(rows(args.traces))
    if args.prepared:
        check(args.raw is not None,'--raw required with --prepared')
        data,result['prepared'] = prepared_audit(args.prepared,args.raw,args.labels)
    if args.run:
        check(args.prepared is not None and args.labels is not None,'Training audit needs prepared data and labels')
        result['training'] = training_audit(args.run,args.prepared,data,(args.training_arm,) if args.training_arm else ('plain','trace'))
    result['predictions'] = {str(path):prediction_audit(path) for path in args.prediction}
    if args.pool:
        result['pool'] = pool_audit(args.pool)
    if args.panel:
        result['panel'] = panel_audit(args.panel)
    result['seconds'] = time.monotonic()-started
    with args.output.open('x',encoding='utf8') as stream:
        json.dump(result,stream,indent=2)
        stream.write('\n')
    print(json.dumps(dict(output=str(args.output),sha256=sha(args.output),seconds=result['seconds'])),flush=True)


if __name__ == '__main__':
    main()
