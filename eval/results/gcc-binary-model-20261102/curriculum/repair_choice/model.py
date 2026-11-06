"""Constrained option scoring: source is applied externally, never generated."""
import math
import os
import random

os.environ.update(HF_HUB_OFFLINE='1',TOKENIZERS_PARALLELISM='false',OMP_NUM_THREADS='2',MKL_NUM_THREADS='2')
import psutil
import torch
import torch.nn.functional as F

from common import BASE,BASE_SHA,HERE,SEED,sha
MIB=2**20
BATCH=4


def choice_loss(logits,positives):
    ids=sorted(set(positives))
    if logits.ndim!=1 or not ids or ids[0]<0 or ids[-1]>=len(logits):raise ValueError('Invalid positive set')
    return torch.logsumexp(logits.float(),0)-torch.logsumexp(logits[ids].float(),0)


def valid_scores(hidden,head,token_ids):
    idx=torch.tensor(token_ids,device=hidden.device,dtype=torch.long)
    bias=head.bias.index_select(0,idx) if getattr(head,'bias',None) is not None else None
    return F.linear(hidden,head.weight.index_select(0,idx),bias).float()


def epoch_groups(data,epoch):
    rng=random.Random(SEED+epoch);order=sorted(data,key=lambda r:r['id']);rng.shuffle(order);result=[]
    for i in range(0,len(order),40):
        bucket=sorted(order[i:i+40],key=lambda r:(r['pair_length'],r['id']))
        result.extend(bucket[j:j+BATCH] for j in range(0,len(bucket),BATCH))
    rng.shuffle(result);return result


def guard():
    if (HERE/'STOP').exists():raise RuntimeError('User stop')
    if psutil.virtual_memory().available<1152*MIB:raise RuntimeError('Host memory reserve')
    if torch.cuda.mem_get_info()[0]<3072*MIB:raise RuntimeError('Shared GPU reserve')


def setup():
    torch.set_num_threads(2);torch.set_num_interop_threads(1);torch.manual_seed(SEED)
    if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():raise RuntimeError('BF16 GPU required')
    torch.cuda.set_per_process_memory_fraction(7936*MIB/torch.cuda.get_device_properties(0).total_memory)
    if sha(BASE/'model.safetensors')!=BASE_SHA:raise ValueError('Base checkpoint drift')
    guard()


def load_model(path,training):
    from transformers import AutoModelForCausalLM
    m=AutoModelForCausalLM.from_pretrained(path,local_files_only=True,
        dtype=torch.float32 if training else torch.bfloat16,attn_implementation='sdpa',device_map={'':'cuda:0'})
    m.config.use_cache=False
    if training:m.gradient_checkpointing_enable(gradient_checkpointing_kwargs={'use_reentrant':False});m.train()
    else:m.eval()
    return m


def scores(m,group):
    width=max(len(r['seq']) for r in group)
    ids=torch.full((len(group),width),m.config.eos_token_id,device='cuda',dtype=torch.long)
    mask=torch.zeros_like(ids)
    for i,r in enumerate(group):
        ids[i,:len(r['seq'])]=torch.tensor(r['seq'],device='cuda');mask[i,:len(r['seq'])]=1
    with torch.autocast('cuda',dtype=torch.bfloat16):
        h=m.model(input_ids=ids,attention_mask=mask,use_cache=False).last_hidden_state
        return [valid_scores(h[i,len(r['seq'])-1],m.lm_head,r['choice_token_ids']) for i,r in enumerate(group)]


def micros(group):
    pending=[]
    for r in group:
        if pending and max(len(x['seq']) for x in [*pending,r])*(len(pending)+1)>3000:
            yield pending;pending=[]
        pending.append(r)
    if pending:yield pending


def update(m,opt,group):
    guard();opt.zero_grad(set_to_none=True);total=0.
    for batch in micros(group):
        logits=scores(m,batch)
        loss=torch.stack([choice_loss(s,r['positive_indices']) for s,r in zip(logits,batch,strict=True)]).sum()/len(group)
        if not torch.isfinite(loss):raise ValueError('Nonfinite classification loss')
        loss.backward();total+=float(loss.detach())
    norm=float(torch.nn.utils.clip_grad_norm_(m.parameters(),1.,error_if_nonfinite=True))
    opt.step();return total,norm


@torch.no_grad()
def evaluate(m,data):
    was_training=m.training;m.eval();result=[]
    for r in data:
        guard();s=scores(m,[r])[0]
        if not torch.isfinite(s).all():raise ValueError('Nonfinite choice scores')
        predicted=int(s.argmax());positive=r['positive_indices']
        result.append(dict(id=r['id'],loss=float(choice_loss(s,positive)),correct=predicted in positive,
                           predicted=predicted,choices=len(s),accepted=len(positive),
                           uniform_accuracy=len(positive)/len(s),nonkeep_required=r['choice_ids'].index('KEEP') not in positive))
    m.train(was_training)
    if not result:raise ValueError('Empty evaluation')
    return dict(n=len(result),loss=sum(r['loss'] for r in result)/len(result),
                accuracy=sum(r['correct'] for r in result)/len(result),
                uniform_accuracy=sum(r['uniform_accuracy'] for r in result)/len(result),rows=result)
