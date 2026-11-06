"""Source-free fitting inference and CPU scoring of saved best checkpoints.

This diagnostic never reads fresh outcomes and never trains a model. Its
inference rows come from raw candidate-only inputs; separate TRAIN labels are
opened only for scoring. Compiler failures stay failures, with unknown regret.
"""
from __future__ import annotations
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import sys

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
from common import rows,sha,text_sha,write_json,write_rows
from edits import apply_edit
from prepare import FORBIDDEN,choice_order,prepare,validate_input


def select_fitting(raw,prepared):
    chosen=[r for r in prepared if r['partition']=='train' and r['admitted']]
    source={r['id']:r for r in raw}
    if len(source)!=len(raw) or len({r['id'] for r in chosen})!=len(chosen):
        raise ValueError('Duplicate diagnostic identity')
    result=[]
    for r in chosen:
        original=source[r['id']]
        if FORBIDDEN&set(original) or original['partition']!='train':
            raise ValueError('Diagnostic input contains teacher fields or non-fitting source')
        for k in ('project','function','before','options','flags','facts','listing','trace'):
            if k in original and original[k]!=r.get(k):
                raise ValueError('Raw and prepared input identities differ: '+k)
        result.append(dict(original))
    return result


def build():
    data=HERE/'data'
    rawpath=data/'full-v1/inputs.jsonl'
    trainpath=data/'paired-train.jsonl'
    trainseal=trainpath.with_suffix('.seal.json')
    rawreceipt=data/'full-v1/receipt.json'
    receipt=json.loads(rawreceipt.read_bytes());seal=json.loads(trainseal.read_bytes())
    if sha(rawpath)!=receipt['files']['inputs.jsonl'] or sha(trainpath)!=seal['output_sha256']:
        raise ValueError('Training/raw input receipt mismatch')
    original=rows(trainpath)
    selected=select_fitting(rows(rawpath),original)
    if len(selected)!=135:
        raise ValueError('Expected all 135 admitted fitting rows')
    for r in selected:validate_input(r)
    inputs=data/'fitting-diagnostic-inputs.jsonl'
    output=data/'fitting-diagnostic-paired.jsonl'
    write_rows(inputs,selected)
    prepare(inputs,output)
    prepared=rows(output)
    byid={r['id']:r for r in original}
    for r in prepared:
        previous=byid[r['id']]
        if not r['admitted'] or FORBIDDEN&set(r):
            raise ValueError('Fitting diagnostic input admission or source boundary changed')
        for key in ('choice_ids','choice_token_ids','plain_prompt_sha256','trace_prompt_sha256','plain_tokens','trace_tokens'):
            if r[key]!=previous[key]:
                raise ValueError('Prepared diagnostic changed original fitting presentation: '+key)
    lineage=dict(schema='repair-choice-fitting-diagnostic-lineage-v1',n=len(prepared),
        scope='All admitted fitting examples, copied from raw source-free inputs; no calibration or fresh rows.',
        raw_full_inputs_sha256=sha(rawpath),raw_full_receipt_sha256=sha(rawreceipt),
        original_paired_training_sha256=sha(trainpath),original_paired_training_seal_sha256=sha(trainseal),
        selected_inputs_sha256=sha(inputs),prepared_inputs_sha256=sha(output),
        prepared_seal_sha256=sha(output.with_suffix('.seal.json')),selected_ids=[r['id'] for r in prepared],
        selected_ids_sha256=text_sha(json.dumps([r['id'] for r in prepared],separators=(',',':'))),
        source='raw full-v1 inputs only',supervised_indices_in_inputs=False,
        all_original_choices_and_prompts_preserved=True,all_common_admitted=True,
        code_sha256=sha(Path(__file__)),prepare_sha256=sha(HERE/'prepare.py'),common_sha256=sha(HERE/'common.py'))
    write_json(data/'fitting-diagnostic-lineage.json',lineage)
    print(json.dumps(lineage),flush=True)


def logsumexp(values):
    high=max(values)
    return high+math.log(sum(math.exp(x-high) for x in values))


def score_case(row,label,prediction):
    ids=row['choice_ids'];scores=prediction['scores']
    if (row['id']!=label['id'] or row['id']!=prediction['id'] or prediction['status']!='selected'
            or prediction['choice_ids']!=ids or len(scores)!=len(ids) or not all(math.isfinite(x) for x in scores)):
        raise ValueError('Prediction identity, admission or finite score mismatch')
    order=[ids[i] for i in sorted(range(len(ids)),key=lambda i:(-scores[i],i))]
    if prediction['ranking']!=order or prediction['selected_id']!=order[0]:
        raise ValueError('Selected option or ranking disagrees with scores')
    grades={g['id']:g for g in label['outcomes']}
    best=set(label['best_ids']);exact=set(label['exact_ids'])
    if set(grades)!=set(ids) or not best or not best<=set(ids) or not exact<=best:
        raise ValueError('Compiler label option mismatch')
    normalizer=logsumexp(scores)
    probs=[math.exp(s-normalizer) for s in scores]
    if 'probabilities' in prediction and (len(prediction['probabilities'])!=len(ids) or any(abs(a-b)>1e-5 for a,b in zip(prediction['probabilities'],probs))):
        raise ValueError('Stored option probabilities disagree with logits')
    keep=grades['KEEP'];chosen=grades[order[0]]
    valid=[g for g in grades.values() if g['linked']]
    optimum=min((g['word_distance'],g['byte_distance']) for g in valid)
    if not keep['linked']:
        raise ValueError('KEEP lost its valid baseline')
    accepted_nll=normalizer-logsumexp([scores[i] for i,k in enumerate(ids) if k in best])
    selected_pair=(chosen['word_distance'],chosen['byte_distance']) if chosen['linked'] else None
    keep_pair=(keep['word_distance'],keep['byte_distance'])
    return dict(id=row['id'],project=row['project'],function=row.get('function'),kind=label['kind'],
        selected_id=order[0],choices=len(ids),best_count=len(best),exact_count=len(exact),
        nonKEEP_required='KEEP' not in best,best_correct=order[0] in best,exact_correct=order[0] in exact,
        compiled=chosen['compiled'],linked=chosen['linked'],best_distance=list(optimum),
        selected_distance=list(selected_pair) if selected_pair is not None else None,
        word_regret=chosen['word_distance']-optimum[0] if chosen['linked'] else None,
        byte_regret_at_best_word=(chosen['byte_distance']-optimum[1] if chosen['linked'] and chosen['word_distance']==optimum[0] else None),
        word_delta_vs_KEEP=chosen['word_distance']-keep['word_distance'] if chosen['linked'] else None,
        distance_outcome_vs_KEEP=('improved' if selected_pair<keep_pair else 'tied' if selected_pair==keep_pair else 'worse') if selected_pair is not None else 'invalid',
        accepted_set_nll=accepted_nll,accepted_probability=math.exp(-accepted_nll),
        uniform_accepted_set_nll=math.log(len(ids)/len(best)),
        KEEP=dict(best_correct='KEEP' in best,exact_correct='KEEP' in exact,
                  word_regret=keep['word_distance']-optimum[0],accepted_set_nll=0. if 'KEEP' in best else 'infinite'),
        uniform=dict(best_accuracy=len(best)/len(ids),exact_accuracy=len(exact)/len(ids),
            invalid_probability=1-len(valid)/len(ids),
            word_regret_conditioned_on_link=sum(g['word_distance']-optimum[0] for g in valid)/len(valid)))


def average(values):
    return sum(values)/len(values) if values else None


def summarize(cases):
    comparable=[r for r in cases if r['linked']]
    same_word=[r for r in cases if r['byte_regret_at_best_word'] is not None]
    nonkeep=sum(r['nonKEEP_required'] for r in cases)
    return dict(n=len(cases),projects=len({r['project'] for r in cases}),
        best_accuracy=average([r['best_correct'] for r in cases]),exact_accuracy=average([r['exact_correct'] for r in cases]),
        best_correct=sum(r['best_correct'] for r in cases),exact_correct=sum(r['exact_correct'] for r in cases),
        nonKEEP_required=nonkeep,unique_best=sum(r['best_count']==1 for r in cases),multiple_best=sum(r['best_count']>1 for r in cases),
        compiled=sum(r['compiled'] for r in cases),linked=len(comparable),invalid=len(cases)-len(comparable),
        accepted_set_nll=average([r['accepted_set_nll'] for r in cases]),
        uniform_accepted_set_nll=average([r['uniform_accepted_set_nll'] for r in cases]),
        KEEP_accepted_set_nll='infinite' if nonkeep else (0. if cases else None),
        KEEP_best_accuracy=average([r['KEEP']['best_correct'] for r in cases]),KEEP_exact_accuracy=average([r['KEEP']['exact_correct'] for r in cases]),
        uniform_best_accuracy=average([r['uniform']['best_accuracy'] for r in cases]),uniform_exact_accuracy=average([r['uniform']['exact_accuracy'] for r in cases]),
        uniform_expected_invalid= sum(r['uniform']['invalid_probability'] for r in cases),
        selected_KEEP=sum(r['selected_id']=='KEEP' for r in cases),distance_outcomes_vs_KEEP=dict(Counter(r['distance_outcome_vs_KEEP'] for r in cases)),
        regret=dict(comparable=len(comparable),mean_word_regret=average([r['word_regret'] for r in comparable]),
            KEEP_mean_word_regret_all=average([r['KEEP']['word_regret'] for r in cases]),
            KEEP_mean_word_regret_on_model_comparable=average([r['KEEP']['word_regret'] for r in comparable]),
            uniform_mean_word_regret_conditioned_on_link=average([r['uniform']['word_regret_conditioned_on_link'] for r in cases]),
            mean_word_delta_vs_KEEP=average([r['word_delta_vs_KEEP'] for r in comparable]),
            best_word_comparable=len(same_word),mean_byte_regret_at_best_word=average([r['byte_regret_at_best_word'] for r in same_word])))


def analyze(prediction_paths,output):
    inputs=HERE/'data/fitting-diagnostic-paired.jsonl'
    source=rows(inputs);inputseal=json.loads(inputs.with_suffix('.seal.json').read_bytes())
    if sha(inputs)!=inputseal['output_sha256']:
        raise ValueError('Diagnostic prepared input changed')
    labels_path=HERE/'data/full-v1/labels.jsonl'
    label_receipt=json.loads((labels_path.parent/'receipt.json').read_bytes())
    if sha(labels_path)!=label_receipt['files']['labels.jsonl']:
        raise ValueError('TRAIN labels changed')
    selected_ids={r['id'] for r in source}
    labels={r['id']:r for r in rows(labels_path) if r['id'] in selected_ids}
    if any(r['partition']!='train' or not r['admitted'] or FORBIDDEN&set(r) for r in source):
        raise ValueError('Diagnostic scope/input boundary changed')
    result=dict(schema='repair-choice-best-checkpoint-fitting-diagnostic-v1',scope='TRAIN fitting diagnostic of actual saved minimum-calibration-loss checkpoints; no fresh outcomes read.',
        inputs_sha256=sha(inputs),labels_sha256=sha(labels_path),code_sha256=sha(Path(__file__)),
        loss='Negative log softmax probability mass assigned to every accepted best choice. Uniform loss is log(number of choices / number of best choices). Deterministic KEEP has infinite loss when a non-KEEP decision is required.',
        regret='Word distance above the best valid option. Invalid/nonlinking choices have unknown regret and remain failures in accuracy denominators. Byte regret is reported only when word distance already equals the optimum. Uniform regret conditions on a linked choice; its invalid probability is reported separately.',arms={})
    for path in prediction_paths:
        path=Path(path);seal=json.loads(path.with_suffix('.seal.json').read_bytes())
        if sha(path)!=seal['predictions_sha256'] or seal['inputs_sha256']!=sha(inputs) or seal['base']:
            raise ValueError('Prediction seal does not bind these trained fitting inputs')
        checkpoint=Path(seal['model']);complete_path=checkpoint.parent/'complete.json'
        complete=json.loads(complete_path.read_bytes())
        if (sha(complete_path)!=seal['complete_sha256'] or complete['best']['weights_sha256']!=seal['weights_sha256']
                or complete['best']['epoch']!=seal['best_epoch'] or complete['best']['step']!=seal['best_step']
                or sha(checkpoint/'model.safetensors')!=seal['weights_sha256']):
            raise ValueError('Prediction did not use the actual saved best checkpoint')
        predictions=rows(path)
        if [p['id'] for p in predictions]!=[r['id'] for r in source]:
            raise ValueError('Missing, duplicate or reordered fitting prediction')
        cases=[]
        for row,pred in zip(source,predictions):
            if pred['before_source_sha256']!=row['before']['source_sha256'] or pred['prompt_sha256']!=row[seal['arm']+'_prompt_sha256']:
                raise ValueError('Prediction prompt/source changed')
            identity=pred['selected_id'];candidate=row['before']['source']
            if identity!='KEEP':candidate=apply_edit(candidate,next(e for e in row['options'] if e['id']==identity))
            if pred['source']!=candidate or pred['source_sha256']!=text_sha(candidate):
                raise ValueError('Predicted source was not the exact listed edit')
            cases.append(score_case(row,labels[row['id']],pred))
        arm=seal['arm']
        if arm in result['arms']:raise ValueError('Duplicate prediction arm')
        result['arms'][arm]=dict(predictions_sha256=sha(path),prediction_seal_sha256=sha(path.with_suffix('.seal.json')),
            weights_sha256=seal['weights_sha256'],best_epoch=seal['best_epoch'],best_step=seal['best_step'],
            overall=summarize(cases),by_kind={k:summarize([r for r in cases if r['kind']==k]) for k in sorted({r['kind'] for r in cases})},
            unique_best=summarize([r for r in cases if r['best_count']==1]),multiple_best=summarize([r for r in cases if r['best_count']>1]),
            nonKEEP_required=summarize([r for r in cases if r['nonKEEP_required']]),KEEP_accepted=summarize([r for r in cases if not r['nonKEEP_required']]),
            exact_option_subset=summarize([r for r in cases if r['exact_count']]),rows=cases)
    write_json(output,result)
    print(json.dumps({k:v['overall'] for k,v in result['arms'].items()}),flush=True)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    s=p.add_subparsers(dest='command',required=True);s.add_parser('build')
    a=s.add_parser('analyze');a.add_argument('predictions',nargs='+',type=Path);a.add_argument('--output',type=Path,default=HERE/'results/fitting-diagnostic.json')
    args=p.parse_args()
    if args.command=='build':build()
    else:analyze(args.predictions,args.output)
