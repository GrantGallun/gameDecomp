"""Score fixed options once, then apply the chosen exact source span."""
import argparse
import json
import math
from pathlib import Path
import time

import torch
from transformers import AutoTokenizer

from common import BASE,BASE_SHA,HERE,RUN,append,rows,sha,text_sha,tokens,write_json,write_rows
from edits import apply_edit
from model import MIB,guard,load_model,scores,setup
from prepare import prepared_sequences


def ranking(values,ids):
    if not values or len(values)!=len(ids) or len(set(ids))!=len(ids) or not all(math.isfinite(x) for x in values):
        raise ValueError('Invalid choice scores')
    return [ids[i] for i in sorted(range(len(ids)),key=lambda i:(-values[i],i))]


def selected_source(row,identity):
    source=row['before']['source']
    if identity=='KEEP':return source
    found=[o for o in row['options'] if o['id']==identity]
    if len(found)!=1:raise ValueError('Unknown/duplicate selected edit')
    return apply_edit(source,found[0])


@torch.inference_mode()
def predict(arm,inputs,output,run=RUN,base=False):
    setup();start=time.monotonic()
    inputseal=json.loads(inputs.with_suffix('.seal.json').read_bytes())
    if sha(inputs)!=inputseal['output_sha256']:raise ValueError('Prepared input drift')
    tok=AutoTokenizer.from_pretrained(BASE,local_files_only=True)
    path=BASE;complete=None
    if not base:
        complete=json.loads((run/arm/'complete.json').read_bytes())
        path=Path(complete['best']['path'])
        if sha(path/'model.safetensors')!=complete['best']['weights_sha256']:raise ValueError('Checkpoint drift')
    launch=dict(arm=arm,base=base,model=str(path),weights_sha256=sha(path/'model.safetensors'),
        inputs=str(inputs),inputs_sha256=sha(inputs),input_seal_sha256=sha(inputs.with_suffix('.seal.json')),
        complete_sha256=sha(run/arm/'complete.json') if not base else None,
        best_epoch=complete['best']['epoch'] if complete else None,
        best_step=complete['best']['step'] if complete else None,
        code_sha256=sha(Path(__file__)),model_code_sha256=sha(HERE/'model.py'),
        prepare_sha256=sha(HERE/'prepare.py'),common_sha256=sha(HERE/'common.py'),
        edits_sha256=sha(HERE/'edits.py'),protocol_sha256=sha(HERE/'protocol.json'))
    write_json(output.with_suffix('.launch.json'),launch)
    data=rows(inputs)
    if len({r['id'] for r in data})!=len(data):raise ValueError('Duplicate input')
    work=[];result={}
    for r in data:
        seq=prepared_sequences(r,tok)[arm]
        common=dict(id=r['id'],prompt_sha256=text_sha(r[arm+'_prompt']),prompt_tokens=len(seq),
                    choice_ids=r['choice_ids'],before_source_sha256=r['before']['source_sha256'])
        if not r['admitted']:
            result[r['id']]=dict(common,status='overlength',ranking=[],scores=[],selected_id=None,
                                  source=r['before']['source'],source_sha256=r['before']['source_sha256'],seconds=0.)
        else:work.append((r,dict(r,seq=seq),common))
    m=load_model(path,False)
    for r,prepared,common in work:
        guard()
        if time.monotonic()-start>600:raise TimeoutError('Choice inference budget')
        tick=time.monotonic();s=scores(m,[prepared])[0];values=s.float().cpu().tolist()
        order=ranking(values,r['choice_ids']);source=selected_source(r,order[0])
        prediction=dict(common,status='selected',ranking=order,scores=values,
            probabilities=s.float().softmax(0).cpu().tolist(),selected_id=order[0],
            source=source,source_sha256=text_sha(source),seconds=time.monotonic()-tick)
        result[r['id']]=prediction;append(output.with_suffix('.partial.jsonl'),prediction)
    write_rows(output,[result[r['id']] for r in data])
    write_json(output.with_suffix('.seal.json'),dict(launch,n=len(data),
        admitted=len(work),predictions_sha256=sha(output),seconds=time.monotonic()-start,
        peak_mib=torch.cuda.max_memory_reserved()/MIB,generated_c_tokens=0,
        scope='Constrained option classification; application and source preservation are mechanical, not generated C success'))
    print(arm,'base' if base else 'trained','selected',len(work),'/',len(data),flush=True)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('arm',choices=('plain','trace'))
    p.add_argument('inputs',type=Path);p.add_argument('output',type=Path)
    p.add_argument('--run',type=Path,default=RUN);p.add_argument('--base',action='store_true')
    a=p.parse_args();predict(a.arm,a.inputs,a.output,a.run,a.base)
