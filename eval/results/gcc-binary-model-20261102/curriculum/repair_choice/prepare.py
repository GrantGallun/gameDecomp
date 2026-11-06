"""Build paired choice prompts without consulting compiler outcome labels."""
import argparse
import json
from pathlib import Path

from common import BASE,HERE,LABELS,LIMIT,label_tokens,rows,sha,text_sha,tokens,write_json,write_rows

FORBIDDEN={'after','answer','target_source','teacher','labels','best_ids','exact_ids','outcomes','positive_indices','exact_indices'}
EDIT_FIELDS={'id','family','start','end','before','after','line'}


def choice_order(row):
    identities=['KEEP']+[o['id'] for o in row['options']]
    return sorted(identities,key=lambda k:text_sha('choice-permutation-v1:'+row['id']+':'+k))


def accepted_indices(order,accepted):
    if not accepted or len(set(order))!=len(order) or not set(accepted)<=set(order):
        raise ValueError('Unknown or empty accepted choice set')
    return [i for i,k in enumerate(order) if k in set(accepted)]


def validate_input(row):
    if FORBIDDEN&set(row):raise ValueError('Evaluator fields in inference input')
    source=row['before']['source']
    if text_sha(source)!=row['before']['source_sha256']:raise ValueError('Changed source')
    if not isinstance(row.get('trace',''),str):raise ValueError('Trace must be rendered candidate text')
    if len(row['options'])>16:raise ValueError('Choice budget')
    ids=set();produced=set()
    for o in row['options']:
        if set(o)!=EDIT_FIELDS or o['id'] in ids or o['id']=='KEEP':raise ValueError('Invalid edit fields/identity')
        ids.add(o['id']);a,b=o['start'],o['end']
        if not (isinstance(a,int) and isinstance(b,int) and 0<=a<=b<=len(source)):
            raise ValueError('Invalid span')
        if source[a:b]!=o['before'] or o['after']==o['before']:raise ValueError('Edit before text differs/noop')
        if o['line']!=source.count('\n',0,a)+1:raise ValueError('Edit line differs')
        changed=source[:a]+o['after']+source[b:]
        if changed in produced:raise ValueError('Duplicate produced candidate')
        produced.add(changed)


def build_prompts(row):
    source=row['before']['source']
    options={o['id']:o for o in row['options']}
    text=('Choose ONE listed edit to make the candidate compile closer to the target with GCC2.7.2 MIPS o32. '
          'KEEP preserves the candidate. Prefer exact bytes, then fewer word/byte edits; avoid damaging correct code. '
          'Return only the option letter. The edit will be applied mechanically.\nFlags: '
          +' '.join(row['flags'])+'\nTarget instructions:\n'+'\n'.join(row['listing'])
          +'\nCurrent candidate C (complete):\n'+source)
    # The current candidate's entire linked instruction stream permits inspection
    # of every difference; shared compact region summaries are additional evidence.
    code=row['before'].get('code_hex','')
    if code:
        text+='\nCandidate words: '+' '.join(f'{i//8}:{code[i:i+8]}' for i in range(0,len(code),8))+'\n'
    if row.get('alignment'):
        text+='Aligned binary differences: '+json.dumps(row['alignment'][:8],separators=(',',':'))+'\n'
    text+='\nAvailable options (source character offsets):\n'
    for label,identity in zip(LABELS,choice_order(row)):
        if identity=='KEEP':text+=label+': KEEP current source unchanged\n'
        else:
            o=options[identity]
            text+=f"{label}: line{o['line']} chars[{o['start']}:{o['end']}] {o['family']}: "+json.dumps(o['before'])+' -> '+json.dumps(o['after'])+'\n'
    trace=text+'\nRecorded history of this candidate only:\n'+(row.get('trace') or 'No verified history available.')+'\n'
    return text,trace


def common_admission(plain,trace):return max(plain,trace)<=LIMIT


def prepared_sequences(row,tok,training=False):
    public={k:v for k,v in row.items() if not training or k not in ('positive_indices','exact_indices')}
    validate_input(public)
    order=choice_order(public)
    if row['choice_ids']!=order or row['choice_token_ids']!=label_tokens(tok)[:len(order)]:
        raise ValueError('Prepared choice identities/tokens drift')
    sequences={}
    for arm,prompt in zip(('plain','trace'),build_prompts(public)):
        if prompt!=row[arm+'_prompt'] or text_sha(prompt)!=row[arm+'_prompt_sha256']:
            raise ValueError('Prepared prompt drift')
        sequences[arm]=tokens(tok,prompt)
        if len(sequences[arm])!=row[arm+'_tokens']:raise ValueError('Prepared token counts drift')
    lengths=[len(sequences[a]) for a in ('plain','trace')]
    if row['pair_length']!=max(lengths) or row['admitted'] is not common_admission(*lengths):
        raise ValueError('Prepared admission drift')
    if training:
        positive=row['positive_indices'];exact=row['exact_indices']
        if not positive or len(positive)!=len(set(positive)) or any(type(i)!=int or not 0<=i<len(order) for i in positive):
            raise ValueError('Prepared accepted indices invalid')
        if not set(exact)<=set(positive):raise ValueError('Exact choices not in best set')
    return sequences


def prepare(inputs,output,labels=None):
    from transformers import AutoTokenizer
    tok=AutoTokenizer.from_pretrained(BASE,local_files_only=True)
    class_tokens=label_tokens(tok)
    source=rows(inputs)
    if len({r['id'] for r in source})!=len(source):raise ValueError('Duplicate example')
    targets={r['id']:r for r in rows(labels)} if labels else None
    if targets is not None and set(targets)!={r['id'] for r in source}:raise ValueError('Label/input identities differ')
    result=[]
    for row in source:
        validate_input(row);plain,trace=build_prompts(row);order=choice_order(row)
        p,t=len(tokens(tok,plain)),len(tokens(tok,trace))
        item=dict(row,plain_prompt=plain,trace_prompt=trace,plain_tokens=p,trace_tokens=t,
                  plain_prompt_sha256=text_sha(plain),trace_prompt_sha256=text_sha(trace),
                  choice_ids=order,choice_token_ids=class_tokens[:len(order)],
                  admitted=common_admission(p,t),pair_length=max(p,t))
        if targets is not None:
            target=targets[row['id']]
            item['positive_indices']=accepted_indices(order,target['best_ids'])
            item['exact_indices']=[i for i,k in enumerate(order) if k in target.get('exact_ids',[])]
            if item.get('partition') not in ('train','calibration'):raise ValueError('Missing frozen project partition')
        result.append(item)
    projects={}
    for r in result:
        if targets is not None:
            parts=projects.setdefault(r['project'],set());parts.add(r['partition'])
            if len(parts)!=1:raise ValueError('Project split leakage')
    write_rows(output,result)
    write_json(output.with_suffix('.seal.json'),dict(schema='repair-choice-paired-v1',inputs_sha256=sha(inputs),
        labels_sha256=sha(labels) if labels else None,output_sha256=sha(output),n=len(result),
        admitted=sum(r['admitted'] for r in result),refused=[r['id'] for r in result if not r['admitted']],
        code_sha256=sha(Path(__file__)),common_sha256=sha(HERE/'common.py'),
        edits_sha256=sha(HERE/'edits.py'),class_token_ids=class_tokens,limit=LIMIT))


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('inputs',type=Path);p.add_argument('output',type=Path);p.add_argument('--labels',type=Path)
    a=p.parse_args();prepare(a.inputs,a.output,a.labels)
