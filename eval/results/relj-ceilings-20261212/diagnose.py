"""Evaluation-only search ceilings. Never edit the archived model or fit a parameter."""
import sys, inspect, textwrap, hashlib, json, time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from mix import ROOT,HERE,CACHE,records,read,known,csvrows,LOW
sys.path.insert(0,str(HERE.with_name(LOW.name)))
from replay import PRIOR,torch,RT,RM,network,grade,device,Audit,budget


def wide_decoder():
    # Use the pinned local decoder with exactly three independent limits raised.
    function=inspect.unwrap(RM.RelJDecomp.propose_edits_batch)
    source=textwrap.dedent(inspect.getsource(function))
    for old,new in (("k_exp = min(8, B_tot)","k_exp = min(32, B_tot)"),
                    ("BW_ins = 6","BW_ins = 24"),
                    ("_prune_span_beams(next_gbeams[b], B_tot, 8, site_bonus)",
                     "_prune_span_beams(next_gbeams[b], B_tot, 32, site_bonus)")):
        assert source.count(old)==1
        source=source.replace(old,new)
    namespace=dict(vars(RM))
    exec(compile(source,"<frozen wider decoder>","exec"),namespace)
    return namespace[function.__name__]


def digest(row,words):
    source=RT.apply_span_edit(row["draft_src"],RT.lex_c(row["draft_src"]),*words)
    return hashlib.sha256(source.encode()).hexdigest()


def contexts():
    rows,inputs=torch.load(PRIOR/"evaluation-only.pt",map_location="cpu",weights_only=False)
    lookup=[(name,rows[name][i][0],e) for name,examples in inputs.items() for i,e in enumerate(examples)]
    assert len(lookup)==326
    audits=json.loads((CACHE.parent/"relj-mistake-curriculum-20261210"/"audit41.json").read_text())
    refs={(r["panel"],r["draft"],r["target"]):r["ref"] for r in audits if r["confirmed"]}
    for meta,control,new in records():
        if control["rank"] is not None:
            continue
        i=meta["i"]
        name,row,obs=lookup[i]
        assert obs.gt_repl_vocab is None and obs.gt_repl_copy is None and obs.gt_start==-1
        assert (name,row["name"],row["draft_sig"],row["target_sig"])==tuple(
            meta[k] for k in ("panel","name","draft","target"))
        ref=refs.get((name,meta["draft"],meta["target"]),row.get("gt_edit"))
        assert ref is not None
        yield meta,control,new,row,obs,ref


def control_call(m,batch,limits,counts):
    return m.propose_edits_batch(batch,device,top_k_spans=8,beam_per_span=3,max_steps=24,
        allocation_feedback=False,learned_order=False,force_w2w=True,insertion_limits=limits,
        search_counts=counts)[0]


def search(m,obs,mode,limit,shape=None):
    audit=Audit([obs])
    m.prefix_audit=audit
    counts=[Counter()]
    try:
        if mode=="wide":
            edits=wide_decoder()(m,[obs],device,top_k_spans=8,beam_per_span=16,max_steps=24,
                allocation_feedback=False,learned_order=False,force_w2w=True,insertion_limits=[tuple(4*x for x in limit)],
                search_counts=counts)[0]
        elif mode=="replay":
            edits=control_call(m,[obs],[limit],counts)
        else:
            from grammar import constrained
            with constrained(m,shape):
                edits=control_call(m,[obs],[limit],counts)
        return audit,counts[0],edits
    finally:
        m.prefix_audit=None


def validate_ref(pool,row,ref):
    test=grade(pool,row,[(*ref,0.)],{})
    assert test["rank"]==1
    return test["order"][0]


@torch.inference_mode()
def main(mode,count=None):
    assert mode in ("wide","syntax","replay")
    torch.use_deterministic_algorithms(True)
    torch.set_num_threads(2)
    m=network("frozen")
    assert not m.oled and not m.ins_oled
    destination=CACHE/(mode+".jsonl")
    done={r["i"] for r in read(destination)} if destination.exists() else set()
    cases=list(contexts())
    assert len(cases)==42
    with ThreadPoolExecutor(4) as pool,destination.open("a",buffering=1) as out:
        for meta,control,new,row,obs,ref in cases[:count]:
            i=meta["i"]
            if i in done:
                continue
            t=time.monotonic()
            shape=None
            if mode=="syntax":
                from grammar import skeleton
                shape=skeleton(RT.to_exec_order(list(ref[2])))
            audit,work,edits=search(m,obs,mode,budget(control["work"]),shape)
            # Only frozen hypotheses go to the grade cache. No answer in the wide search.
            hashes=[digest(row,e[:3]) for e in edits]
            ver=known(control,new)
            if mode=="replay":
                assert len(hashes)>=16
            if mode=="syntax":
                wide=next(x for x in read(CACHE/"wide.jsonl") if x["i"]==i)
                for h,s in zip(wide["order"],wide["compiled"],strict=True):
                    assert ver.setdefault(h,s)==s
            order=[]
            novel={}
            cap=128 if mode=="wide" else 16
            for j in range(0,min(len(edits),cap),16):
                g=grade(pool,row,edits[j:min(j+16,cap)],ver)
                order.extend(g["order"])
                novel.update(g["new"])
            assert order==hashes[:cap]
            sigs=[ver[h] for h in order]
            rank=next((j for j,s in enumerate(sigs,1) if s==meta["target"]),None)
            refhash=validate_ref(pool,row,ref) if mode=="wide" else digest(row,ref)
            if mode=="syntax":
                assert refhash==wide["reference_hash"]
            a,z,w=ref
            assert (a,z)==(control["detail"]["reference"]["site"],control["detail"]["reference"]["end"])
            stages={r:audit.path(0,r,a,z,w)[0] for r in ("AB" if a==z else "A")}
            result=dict(**meta,rank=rank,work=work,order=order,compiled=sigs,new=novel,
                        exact_order=order[:16]==control["order"],reference_hash=refhash,
                        reference_rank=hashes.index(refhash)+1 if refhash in hashes else None,
                        stages=stages,proposals=len(edits),elapsed=time.monotonic()-t)
            out.write(json.dumps(result,allow_nan=False)+"\n")
            done.add(i)
            print(mode,len(done),i,rank,stages,round(result["elapsed"],2),flush=True)


if __name__=="__main__":
    main(sys.argv[1],int(sys.argv[2]) if len(sys.argv)>2 else None)
