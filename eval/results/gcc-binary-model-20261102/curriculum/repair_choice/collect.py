"""Compiler-label TRAIN choices, with candidate-only inputs and separate labels.

Only authenticated TRAIN bank sources are opened. Strictly recompiled exact
bases admit synthetic corruptions. Historical immutable-data-assisted labels
are never assumed strict; refusals and every failed variant remain in receipts.
"""
from __future__ import annotations
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
CUR = HERE.parent
WORK = Path('/home/grant/decomp/experiments/repair-choice-data-v1')


def sha(blob):
    return hashlib.sha256(blob).hexdigest()


def load_module(name, path):
    s = importlib.util.spec_from_file_location(name,path)
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


edits = load_module('repair_choice_edits',HERE/'edits.py')


def distance(left,right):
    """Exact unit-cost Levenshtein using bit-parallel dynamic programming."""
    if not left:
        return len(right)
    masks = {}
    for i, token in enumerate(left):
        masks[token] = masks.get(token,0) | (1 << i)
    positive, negative, score = ~0, 0, len(left)
    last = 1 << (len(left)-1)
    for token in right:
        equal = masks.get(token,0)
        x = equal | negative
        diag = (((equal & positive)+positive)^positive) | equal
        plus = negative | ~(diag | positive)
        minus = positive & diag
        score += bool(plus & last) - bool(minus & last)
        plus = (plus << 1) | 1
        minus <<= 1
        positive = minus | ~(x | plus)
        negative = plus & x
    return score


def label_set(grades):
    valid = [g for g in grades if g['linked']]
    if not valid:
        raise ValueError('KEEP must have a comparable linked candidate')
    best = min((g['word_distance'],g['byte_distance']) for g in valid)
    return dict(best_ids=[g['id'] for g in valid if (g['word_distance'],g['byte_distance']) == best],
                exact_ids=[g['id'] for g in valid if g['strict_exact']],best_distance=list(best))


def partitions(bank):
    projects = sorted({r['project'] for r in bank},key=lambda p:sha(('trace-repair-cal-v1:'+p).encode()))
    calibration = set(projects[:max(1,len(projects)//6)])
    return {p:'calibration' if p in calibration else 'train' for p in projects}


def input_row(bank,identity,partition,before,options):
    repair_io=load_module('repair_choice_io',CUR/'miss_repair/repair_io.py')
    return dict(id=identity,project=bank['project'],function=bank['function'],flags=bank['flags'],
                facts=bank['facts'],listing=repair_io.listing(bank['facts']),
                reference_elf=bank['reference_elf'],context_sha256=bank['context_sha256'],
                partition=partition,before=before,options=options,
                options_sha256=sha(json.dumps(options,sort_keys=True,separators=(',',':')).encode()),
                policy_sha256=sha((HERE/'edits.py').read_bytes()))


def write(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('x',encoding='utf8') as f:
        json.dump(value,f,indent=2)
        f.write('\n')


def append(path,value):
    with path.open('a',encoding='utf8') as f:
        f.write(json.dumps(value,separators=(',',':'))+'\n')


def authenticated_bank():
    p = CUR/'miss_repair/bank'
    receipt = json.loads((p/'receipt.json').read_bytes())
    blob = (p/'rows.jsonl').read_bytes()
    if sha(blob) != receipt['files']['rows.jsonl']:
        raise ValueError('TRAIN bank changed')
    bank = list(map(json.loads,blob.splitlines()))
    if len(bank) != 100 or len({r['project'] for r in bank}) != 100:
        raise ValueError('Expected authenticated 100-project pool')
    for r in bank:
        if r['split'] != 'train' or sha(r['after']['source'].encode()) != r['after']['source_sha256']:
            raise ValueError('Not a verified TRAIN source')
    return bank,dict(path=str(p/'rows.jsonl'),sha256=sha(blob),receipt_sha256=sha((p/'receipt.json').read_bytes()))


def real_patches():
    p=CUR/'miss_repair/actions/minimized/local'
    receipt=json.loads((p/'verified.json').read_bytes())
    blob=(p/'verified-patches.jsonl').read_bytes()
    if sha(blob)!=receipt['patches_sha256']:
        raise ValueError('TRAIN local repairs changed')
    return list(map(json.loads,blob.splitlines()))


def validate_real(patch,bank):
    if (patch['split']!='train' or any(patch[k]!=bank[k] for k in ('id','project','function'))
            or sha(patch['before'].encode())!=patch['before_receipt']['source_sha256']):
        raise ValueError('Real TRAIN repair candidate authentication failed')
    return patch['before']


class Collector:
    def __init__(self,stage,limit,seconds,resume=False):
        if os.name != 'posix' or str(WORK).startswith('/mnt/'):
            raise ValueError('Compile only in WSL native filesystem')
        os.environ.update(CUDA_VISIBLE_DEVICES='',OMP_NUM_THREADS='2',OPENBLAS_NUM_THREADS='2',TOKENIZERS_PARALLELISM='false')
        sys.path.insert(0,str(CUR/'miss_repair'))
        bankmod=load_module('repair_choice_bank',CUR/'miss_repair/bank.py')
        self.panel=bankmod.runtime()
        self.root=WORK/stage
        self.out=HERE/'data'/stage
        self.root.mkdir(parents=True,exist_ok=resume)
        self.out.mkdir(parents=True,exist_ok=resume)
        if (self.out/'receipt.json').exists():
            raise ValueError('Completed collections are sealed')
        self.started=time.monotonic()
        self.deadline=self.started+seconds
        self.limit=limit
        self.ck=self.panel.Checker(self.root,limit,seconds)
        self.cache={}
        self.inputs=[]
        self.labels=[]
        self.reserved_traces=0
        self.attempts=0
        self.refusals=[]
        if resume:
            for r in map(json.loads,(self.out/'attempts.jsonl').read_bytes().splitlines()):
                self.cache[(r.pop('bank_id'),r['source_sha256'])]=r
            self.attempts=len(self.ck.compiler.journal.read_bytes().splitlines())
            self.inputs=list(map(json.loads,(self.out/'inputs-untraced.jsonl').read_bytes().splitlines()))
            self.labels=list(map(json.loads,(self.out/'labels.jsonl').read_bytes().splitlines()))
            self.reserved_traces=2*len(self.inputs)

    def available(self,n=1):
        return self.attempts+self.reserved_traces+n <= self.limit and time.monotonic() < self.deadline

    def grade(self,bank,source):
        cachekey=(bank['id'],sha(source.encode()))
        if cachekey in self.cache:
            return self.cache[cachekey]
        if not self.available():
            raise RuntimeError('collection ceiling')
        label=f'c{self.attempts:04d}'
        self.attempts+=1
        image=Path(bank['reference_elf'])
        if sha(image.read_bytes())!=bank['context_sha256']:
            raise ValueError('Changed frozen target ELF')
        a=self.ck.attempt(source,bank['function'],bank['flags'],image,label)
        g=dict(compiled=a['compile']['compiled'],linked='comparison' in a,
               strict_exact=False,word_distance=None,byte_distance=None,
               source_sha256=cachekey[1],directory=a['directory'],attempt=a)
        if g['linked']:
            target=self.panel.Elf(image.read_bytes()).code(bank['function'])
            objpath=Path(a['directory'])/'check/candidate.elf'
            cand=self.panel.Elf(objpath.read_bytes()).code(bank['function'])
            strict=self.panel.full_grade(self.panel.Elf(image.read_bytes()),bank['function'],a)
            if not a['comparison']['address_equal']:
                raise ValueError('Link address mismatch')
            word=lambda b:tuple(b[i:i+4] for i in range(0,len(b),4))
            g.update(strict_exact=strict,word_distance=distance(word(target),word(cand)),byte_distance=distance(target,cand),
                     code_hex=cand.hex(),code_sha256=sha(cand),target_code_sha256=sha(target),
                     address=a['comparison']['address'],target_bytes=len(target),candidate_bytes=len(cand))
            if strict != (target==cand):
                raise ValueError('Independent bytes disagree with compiler grade')
        append(self.out/'attempts.jsonl',dict(bank_id=bank['id'],**g))
        self.cache[cachekey]=g
        return g

    def add(self,bank,source,kind,partition,provenance):
        identity=bank['id']+'@'+sha(source.encode())[:12]
        if any(r['id']==identity for r in self.inputs):
            return True
        options=edits.proposals(source)
        # Reserve every option plus both GCC recorder compilations. No label-based pool pruning.
        if not self.available(len(options)+3):
            self.refusals.append(dict(id=bank['id'],kind=kind,reason='collection_ceiling'))
            return False
        keep=self.grade(bank,source)
        if not keep['linked']:
            self.refusals.append(dict(id=bank['id'],kind=kind,reason='KEEP_not_linkable',grade=keep))
            return False
        self.reserved_traces+=2
        grades=[dict(keep,id='KEEP')]
        for e in options:
            grades.append(dict(self.grade(bank,edits.apply_edit(source,e)),id=e['id']))
        d=Path(keep['directory'])
        before=dict(source=source,source_sha256=sha(source.encode()),directory=str(d),source_path=str(d/'candidate.c'),
                    object=str(d/'candidate.o'),object_sha256=keep['attempt']['compile']['object_sha256'],
                    linked=str(d/'check/candidate.elf'),linked_sha256=keep['attempt']['link']['output_sha256'],
                    code_hex=keep['code_hex'],code_sha256=keep['code_sha256'],distance=keep['word_distance'],
                    words=keep['candidate_bytes']//4,address=keep['address'])
        row=input_row(bank,identity,partition,before,options)
        target=self.panel.Elf(Path(bank['reference_elf']).read_bytes()).code(bank['function'])
        row['target_words']=[target[i:i+4].hex() for i in range(0,len(target),4)]
        label=dict(id=identity,bank_id=bank['id'],project=bank['project'],kind=kind,partition=partition,
                   provenance=provenance,outcomes=grades,**label_set(grades))
        self.inputs.append(row)
        self.labels.append(label)
        append(self.out/'inputs-untraced.jsonl',row)
        append(self.out/'labels.jsonl',label)
        return True


def trace_one(job):
    row,out,root,deadline=job
    if time.monotonic()>=deadline:
        return dict(id=row['id'],trace='',trace_status='ceiling',status='error',error='CPU wall ceiling before trace start',trace_tokens=0)
    # Reuse immutable observer implementation but isolate all new trace receipts.
    observer=load_module('repair_choice_observer',CUR/'trace_repair/trace_data.py')
    observer.HERE=Path(out)
    result=observer.observe(row,work_root=Path(root),max_tokens=1500)
    return dict(result,id=row['id'])


def run(stage,functions=100,corruptions=2,limit=5000,seconds=1800,resume=False):
    bank,parent=authenticated_bank()
    split=partitions(bank)
    c=Collector(stage,limit,seconds,resume)
    policy=sha((HERE/'edits.py').read_bytes())
    ordered=sorted(bank,key=lambda r:sha(('repair-choice-data-order-v1:'+r['id']).encode()))
    # Include the known motivating source in the bounded pilot without consulting fresh data.
    if functions<100:
        ordered=sorted(ordered,key=lambda r:r['function']!='list_sort')
    chosen=ordered[:functions]
    selection=dict(parent=parent,policy_sha256=policy,projects=split,
          rows=[dict(id=r['id'],project=r['project']) for r in chosen],limit=limit,seconds=seconds,
          max_corruptions=corruptions,corruption_rule='First compile/link nonexact variants in family-diverse source-only proposal order; retain whether inverse is absent.')
    if resume:
        if json.loads((c.out/'selection.json').read_bytes())!=selection:
            raise ValueError('Cannot resume a different frozen selection or policy')
    else:
        write(c.out/'selection.json',selection)
    base_summary=[]
    for i,b in enumerate(chosen):
        if not c.available(20):
            c.refusals.append(dict(id=b['id'],reason='collection_ceiling_before_base'))
            continue
        source=b['after']['source']
        base=c.grade(b,source)
        entry=dict(id=b['id'],strict_exact=base['strict_exact'],compiled=base['compiled'],linked=base['linked'],
                   historical_origin=b['after']['origin'],historical_constant_data=bool(b.get('proof',{}).get('constant_data')),
                   base_source_sha256=sha(source.encode()),base_directory=base['directory'],accepted_corruptions=0,probes=[])
        base_summary.append(entry)
        if not base['strict_exact']:
            c.refusals.append(dict(id=b['id'],reason='base_not_strict_exact',grade=base))
            continue
        partition=split[b['project']]
        if i%5==0:
            c.add(b,source,'keep_control',partition,dict(base_directory=base['directory']))
        candidates=edits.proposals(source)
        # One from each family first, rotated by a source-only ID hash; then remaining edits.
        families=['hardreg','comparison','arithmetic','signedness','literal']
        rotation=int(sha(b['id'].encode())[:4],16)%len(families)
        families=families[rotation:]+families[:rotation]
        diversified=[next(e for e in candidates if e['family']==f) for f in families if any(e['family']==f for e in candidates)]
        diversified += [e for e in candidates if e not in diversified]
        for e in diversified:
            if entry['accepted_corruptions']>=corruptions or not c.available(20):
                break
            corrupt=edits.apply_edit(source,e)
            grade=c.grade(b,corrupt)
            entry['probes'].append(dict(edit=e,directory=grade['directory'],compiled=grade['compiled'],linked=grade['linked'],strict_exact=grade['strict_exact']))
            if grade['linked'] and not grade['strict_exact']:
                inverse=any(edits.apply_edit(corrupt,undo)==source for undo in edits.proposals(corrupt))
                if c.add(b,corrupt,'synthetic_corruption',partition,dict(base_source_sha256=sha(source.encode()),base_directory=base['directory'],corruption=e,inverse_naturally_present=inverse)):
                    entry['accepted_corruptions']+=1
        print(json.dumps(dict(stage=stage,function=i+1,id=b['id'],rows=len(c.inputs),starts=c.attempts,trace_starts_reserved=c.reserved_traces,strict_base=base['strict_exact'])),flush=True)
    # Real local TRAIN residuals are retained even when the frozen grammar cannot repair them.
    chosen_ids={r['id'] for r in chosen}
    byid={r['id']:r for r in bank}
    real_coverage=[]
    for p in real_patches():
        if p['id'] not in chosen_ids:
            continue
        b=byid[p['id']]
        validate_real(p,b)
        covered=any(edits.apply_edit(p['before'],e)==p['after'] for e in edits.proposals(p['before']))
        real_coverage.append(dict(id=p['id'],literal_verified_repair_covered=covered))
        c.add(b,p['before'],'real_repair',split[b['project']],dict(local_repair_source_sha256=p['after_receipt']['source_sha256'],literal_verified_repair_covered=covered))
    write(c.out/'collection.json',dict(bases=base_summary,refusals=c.refusals,real_coverage=real_coverage))
    traces=[]
    with ProcessPoolExecutor(max_workers=2) as pool:
        jobs=[(r,str(c.out),str(c.root/'traces'),c.deadline) for r in c.inputs]
        for row,result in zip(c.inputs,pool.map(trace_one,jobs)):
            # Observer output is candidate/binary-only; no teacher field copied.
            exported=dict(row,**{k:v for k,v in result.items() if k!='id'})
            append(c.out/'inputs.jsonl',exported)
            traces.append(result)
            print(json.dumps(dict(stage=stage,trace=len(traces),total=len(c.inputs),status=result['status'],id=row['id'])),flush=True)
    trace_receipts=[json.loads(Path(r['trace_receipt']).read_bytes()) for r in traces if r.get('trace_receipt')]
    trace_starts=sum(0 if r.get('observer_reused') else 2 for r in trace_receipts)
    summary=dict(schema='repair-choice-training-v1',stage=stage,parent=parent,policy_sha256=policy,
                 code_sha256=sha(Path(__file__).read_bytes()),function_pool=functions,base_strict_exact=sum(r['strict_exact'] for r in base_summary),
                 row_count=len(c.inputs),kinds=dict(Counter(r['kind'] for r in c.labels)),partitions=dict(Counter(r['partition'] for r in c.labels)),
                 rows_with_exact_option=sum(bool(r['exact_ids']) for r in c.labels),multiple_best_rows=sum(len(r['best_ids'])>1 for r in c.labels),
                 synthetic_inverse_covered=sum(r['provenance'].get('inverse_naturally_present',False) for r in c.labels),
                 option_family_counts=dict(Counter(e['family'] for r in c.inputs for e in r['options'])),
                 best_family_counts=dict(Counter('KEEP' if x=='KEEP' else next(e['family'] for e in row['options'] if e['id']==x) for row,label in zip(c.inputs,c.labels) for x in label['best_ids'])),
                 compiler_starts=c.attempts,trace_compiler_starts=trace_starts,total_compiler_starts=c.attempts+trace_starts,
                 trace_statuses=dict(Counter(r['status'] for r in traces)),trace_full_object_parity=sum(r.get('full_object_bytes_equal',False) for r in trace_receipts),
                 trace_linked_parity=sum(r.get('linked_candidate_bytes_equal',False) for r in trace_receipts),
                 wall_seconds=time.monotonic()-c.started,ceiling=limit,wall_ceiling=seconds,
                 resumed_partial_collection=resume,
                 files={p.name:sha(p.read_bytes()) for p in c.out.glob('*.json*')},native_root=str(c.root))
    write(c.out/'receipt.json',summary)
    print(json.dumps(summary),flush=True)
    return summary


if __name__=='__main__':
    ap=argparse.ArgumentParser()
    ap.add_argument('--stage',required=True)
    ap.add_argument('--functions',type=int,default=100)
    ap.add_argument('--corruptions',type=int,default=2)
    ap.add_argument('--limit',type=int,default=5000)
    ap.add_argument('--seconds',type=int,default=1800)
    ap.add_argument('--resume',action='store_true')
    a=ap.parse_args()
    run(a.stage,a.functions,a.corruptions,a.limit,a.seconds,a.resume)
