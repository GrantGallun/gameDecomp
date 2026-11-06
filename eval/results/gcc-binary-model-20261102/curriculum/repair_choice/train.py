"""Paired full-weight option classifiers with actual best checkpoints retained."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import time

import torch
from transformers import AutoTokenizer

from common import BASE,BASE_SHA,HERE,RUN,SEED,append,rows,sha,tokens,write_json
from model import BATCH,MIB,epoch_groups,evaluate,load_model,setup,update
from prepare import prepared_sequences

EPOCHS=8
LR=5e-5


def load_data(path,arm,tok):
    seal=json.loads(path.with_suffix('.seal.json').read_bytes())
    if sha(path)!=seal['output_sha256']:raise ValueError('Prepared data drift')
    result=[]
    for r in rows(path):
        sequences=prepared_sequences(r,tok,training=True)
        if not r['admitted']:continue
        seq=sequences[arm]
        result.append(dict(r,seq=seq))
    train=[r for r in result if r['partition']=='train']
    cal=[r for r in result if r['partition']=='calibration']
    if not train or not cal:raise ValueError('Empty fitting/calibration partition')
    if {r['project'] for r in train}&{r['project'] for r in cal}:raise ValueError('Split leakage')
    return train,cal


def _save_checkpoint(m,folder,epoch,step,calibration):
    folder.mkdir(parents=True,exist_ok=False)
    m.save_pretrained(folder,safe_serialization=True)
    return dict(path=str(folder),epoch=epoch,step=step,calibration=calibration,
                weights_sha256=sha(folder/'model.safetensors'))


def fit(arm,inputs,run=RUN,probe=False):
    setup();started=time.monotonic()
    out=run/(f'probe-{arm}' if probe else arm)
    out.mkdir(parents=True,exist_ok=False)
    tok=AutoTokenizer.from_pretrained(BASE,local_files_only=True)
    train,cal=load_data(inputs,arm,tok)
    dataset_order=[[[r['id'] for r in g] for g in epoch_groups(train,e)] for e in range(1,EPOCHS+1)]
    metadata=dict(arm=arm,probe=probe,base_sha256=BASE_SHA,inputs=str(inputs),inputs_sha256=sha(inputs),
        input_seal_sha256=sha(inputs.with_suffix('.seal.json')),protocol_sha256=sha(HERE/'protocol.json'),
        code_sha256=sha(Path(__file__)),model_code_sha256=sha(HERE/'model.py'),prepare_sha256=sha(HERE/'prepare.py'),common_sha256=sha(HERE/'common.py'),
        seed=SEED,epochs=EPOCHS,batch=BATCH,learning_rate=LR,train_ids=[r['id'] for r in train],
        calibration_ids=[r['id'] for r in cal],prompt_tokens_per_epoch=sum(len(r['seq']) for r in train),
        order_sha256=hashlib.sha256(json.dumps(dataset_order).encode()).hexdigest(),
        allocator='expandable_segments:True',loss='Negative log probability mass of all best valid options, normalized over listed choices only',
        sample_weighting='Equal weight per admitted example; variants remain grouped by project for split')
    write_json(out/'admission.json',metadata)
    m=load_model(BASE,True)
    if sum(p.numel() for p in m.parameters())!=361821120 or not all(p.requires_grad and p.dtype==torch.float32 for p in m.parameters()):
        raise ValueError('Not a full-weight360M model')
    opt=torch.optim.AdamW(m.parameters(),lr=LR,weight_decay=.01,fused=True)
    informative=[r for r in train if len(r['positive_indices'])<len(r['choice_ids'])]
    if len(informative)<4:raise ValueError('Insufficient informative training decisions')
    fit_sample=sorted(informative,key=lambda r:hashlib.sha256(('choice-fit:'+r['id']).encode()).digest())[:8]
    initial=evaluate(m,fit_sample)
    write_json(out/'initial.json',dict(fitting=initial,calibration=evaluate(m,cal)))
    step=0;first_gradient=None;best=None
    if probe:
        longest=sorted(informative,key=lambda r:len(r['seq']),reverse=True)[:2]
        for group in ([fit_sample[0]],[longest[0]],[longest[1]]):
            loss,norm=update(m,opt,group);step+=1
            append(out/'progress.jsonl',dict(step=step,loss=loss,gradient=norm,stage='memory'))
        small=sorted(informative,key=lambda r:(len(r['seq']),r['id']))[:4]
        opt.param_groups[0]['lr']=1e-4
        before=evaluate(m,small)
        for _ in range(48):
            if time.monotonic()-started>240:raise TimeoutError('Pilot budget')
            loss,norm=update(m,opt,small);step+=1
            append(out/'progress.jsonl',dict(step=step,loss=loss,gradient=norm,stage='fit'))
        after=evaluate(m,small)
        write_json(out/'complete.json',dict(probe=True,updates=step,before=before,after=after,
            seconds=time.monotonic()-started,peak_mib=torch.cuda.max_memory_reserved()/MIB,
            passed=after['accuracy']==1. and after['loss']<before['loss'],model_saved=False))
        print(json.dumps(dict(pilot_before=before['accuracy'],pilot_after=after['accuracy'],loss=after['loss'])),flush=True)
        if after['accuracy']!=1. or after['loss']>=before['loss']:raise RuntimeError('Tiny-fit gate failed')
        return
    total_steps=sum(len(epoch_groups(train,e)) for e in range(1,EPOCHS+1))
    for epoch in range(1,EPOCHS+1):
        total=0.;count=0
        for group in epoch_groups(train,epoch):
            if time.monotonic()-started>1800:raise TimeoutError('Training budget')
            step+=1;warm=max(1,int(.05*total_steps))
            scale=step/warm if step<=warm else .2+.4*(1+math.cos(math.pi*(step-warm)/(total_steps-warm)))
            opt.param_groups[0]['lr']=LR*scale
            loss,norm=update(m,opt,group)
            if first_gradient is None and norm>0:first_gradient=dict(step=step,norm=norm,loss=loss,ids=[r['id'] for r in group])
            count+=len(group);total+=loss*len(group)
            if step%20==0:append(out/'progress.jsonl',dict(epoch=epoch,step=step,loss=loss,gradient=norm,seconds=time.monotonic()-started,peak_mib=torch.cuda.max_memory_reserved()/MIB))
        validation=evaluate(m,cal)
        curve=dict(epoch=epoch,step=step,train_loss=total/count,calibration=validation,seconds=time.monotonic()-started)
        append(out/'epochs.jsonl',curve)
        if best is None or validation['loss']<best['calibration']['loss']:
            best=_save_checkpoint(m,out/f'checkpoint-e{epoch:02}',epoch,step,validation)
            append(out/'checkpoints.jsonl',best)
        print(arm,epoch,step,'train',total/count,'cal',validation['loss'],'accuracy',validation['accuracy'],flush=True)
    if first_gradient is None:raise RuntimeError('No classification gradient observed')
    final_fit=evaluate(m,fit_sample)
    write_json(out/'complete.json',dict(arm=arm,updates=step,epochs=EPOCHS,best=best,final_fit=final_fit,
        first_nonzero_gradient=first_gradient,seconds=time.monotonic()-started,
        peak_mib=torch.cuda.max_memory_reserved()/MIB,admission_sha256=sha(out/'admission.json'),
        epochs_sha256=sha(out/'epochs.jsonl'),checkpoints_sha256=sha(out/'checkpoints.jsonl')))


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('arm',choices=('plain','trace'))
    p.add_argument('inputs',type=Path);p.add_argument('--run',type=Path,default=RUN);p.add_argument('--probe',action='store_true')
    a=p.parse_args();fit(a.arm,a.inputs,a.run,a.probe)
