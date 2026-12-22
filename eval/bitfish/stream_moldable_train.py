"""Unified Streaming Trainer & 3-Benchmark Hybrid Evaluator for Consolidated 14.75M `UnifiedMoldableRelJ`.

Consolidates all verified wins into ONE clean single-stack pipeline:
  1. `UnifiedMoldableRelJ` (14.75M active params; strips 6.68M dead fixed-slot v3 decoder params
     and prunes 7 zero-signal `draft_aux` + 4 unused `sym_meta` param_slot channels).
  2. Balanced 50/50 `REPLACE`/`INSERT` `span_loss` weighting so `mode_head` never drifts with
     training mixture changes.
  3. Zero-swap 6-round streaming scale: 1,500 fresh procedural KMC C89 functions + 350 active
     `cross_rel` miss-neighborhood real functions + 15k real replay per round.
  4. Real KMC GCC verification across ALL 3 benchmarks:
       - Benchmark A: 618 unseen-repo tasks (Standalone + Hybrid `expr_lifter`)
       - Benchmark B: 120 unseen-repo empty-body `{ decls; }` functions (Hybrid `beam_width=3`)
       - Benchmark C: 42 real-N64 SBK2 frozen-control misses (strictly blind Hybrid P1+P2)
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import gc
import json
from pathlib import Path
import random
import sys
import tempfile
import time

import torch
import torch.nn.functional as F

REPO_ROOT = Path(__file__).resolve().parents[2]
_CEIL_DIR = REPO_ROOT / "eval" / "results" / "relj-ceilings-20261212"
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
_GCC_REAL_DIR = REPO_ROOT / "eval" / "results" / "gcc-realgame-20261204"
for _p in (REPO_ROOT, _CEIL_DIR, _RELJ_DIR, _GCC_REAL_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import diagnose as DIAG  # type: ignore  # noqa: E402
from eval.bitfish.canon_data import UnifiedTask  # noqa: E402
from eval.bitfish.canon_model_v3 import (  # noqa: E402
    collate_canon_batch_v3,
    permute_canon_batch_v3_gpu,
)
from eval.bitfish.canonical_v3 import CanonicalTableV3, EOS_ID_V3, PAD_ID_V3  # noqa: E402
from eval.bitfish.construct_curriculum import ScratchEvalCase  # noqa: E402
from eval.bitfish.crossrel_online_loop import (  # noqa: E402
    harvest_round_counterfactuals,
    load_corpus_index,
)
from eval.bitfish.effect_graph import (  # noqa: E402
    ProbeBitDecoder,
    build_effect_graph_diff,
    normalize_corpus_relocs,
    normalize_corpus_words,
)
from eval.bitfish.expr_lifter import lift_insert_candidates  # noqa: E402
from eval.bitfish.moldable_decoder import (  # noqa: E402
    STOP_ID_V3,
    UnifiedMoldableRelJ,
    build_moldable_training_batch,
    soft_ce_loss,
)
from eval.bitfish.realc_permuter import compile_unit_with_linemap, extract_struct_field_map  # noqa: E402
from eval.bitfish.synth_c_gen import harvest_procedural_kmc_tasks  # noqa: E402
from eval.bitfish.train_eval_canon import build_family_batches  # noqa: E402
from eval.bitfish.train_eval_k1 import apply_canonical_edit, build_k1_v3_feature  # noqa: E402
from eval.bitfish.train_eval_moldable import (  # noqa: E402
    build_moldable_optimizer,
    eval_moldable_val,
    grade_gcc_moldable,
)
from eval.bitfish.two_pass_sbk2 import CACHE_RES, compile_sbk2_with_words  # noqa: E402

RAW_BASE_CACHE = Path("/home/grant/decomp/bitfish-cache/canon_full_v3.pt")
RAW_CONSTRUCT_CACHE = Path("/home/grant/decomp/bitfish-cache/construct_raw_v1.pt")


def balanced_span_loss(flat_span: torch.Tensor, span_tgt: torch.Tensor, mode_tgt: torch.Tensor) -> torch.Tensor:
    """50/50 mode-balanced span cross-entropy so `mode_head` never drifts with mixture ratios."""
    per_ex = F.cross_entropy(flat_span.float(), span_tgt, reduction="none")
    ins_m = (mode_tgt == 0)
    rep_m = (mode_tgt == 1)
    if ins_m.any() and rep_m.any():
        return 0.5 * per_ex[ins_m].mean() + 0.5 * per_ex[rep_m].mean()
    return per_ex.mean()


@torch.inference_mode()
def grade_hybrid_bench_b(
    model: UnifiedMoldableRelJ,
    cases: list[ScratchEvalCase],
    dec: ProbeBitDecoder,
    device: torch.device,
    max_steps: int = 6,
    beam_width: int = 3,
    max_workers: int = 10,
) -> dict:
    """Benchmark B: Empty-body `{ decls; }` from-scratch construction with Hybrid Lifter + UnifiedMoldableRelJ."""
    t0 = time.time()
    matched = 0
    matched_lifter_step1 = 0
    by_nstmts: Counter[int] = Counter()
    hit_by_nstmts: Counter[int] = Counter()

    with tempfile.TemporaryDirectory(prefix="umold_scr_") as td, ThreadPoolExecutor(max_workers=max_workers) as pool:
        work_p = Path(td)
        for ci, case in enumerate(cases):
            by_nstmts[case.n_stmts] += 1
            base_elf, base_lmap = compile_unit_with_linemap(
                case.recipe, case.context_c, case.empty_src, case.function, work_p, f"s{ci}_0", with_lines=True,
            )
            if base_elf is None:
                continue
            bw = normalize_corpus_words(base_elf["words"])
            br = normalize_corpus_relocs(base_elf["relocs"])
            beg = build_effect_graph_diff(bw, br, case.target_words, case.target_relocs, decoder=dec, max_nodes=64)
            beam = [(beg.fovea.distance_tuple(), case.empty_src, bw, br, base_elf["byte_sig"], base_lmap, base_elf.get("rodata") or [])]
            visited = {case.empty_src}
            solved = False

            for step in range(max_steps):
                cand_pool: list[tuple[str, str, int]] = []
                for bi_idx, (_bdist, cur_src, cw, cr, csig, clmap, crod) in enumerate(beam):
                    eg = build_effect_graph_diff(
                        cw, cr, case.target_words, case.target_relocs, decoder=dec, max_nodes=64,
                        cur_rodata=crod, tgt_rodata=case.target_rodata,
                    )
                    # 1. Symbolic Lifter (top 4)
                    lc = lift_insert_candidates(
                        draft_src=cur_src, draft_words=cw, draft_relocs=cr,
                        target_words=case.target_words, target_relocs=case.target_relocs,
                        draft_line_to_asm=clmap, field_offsets=case.field_offsets,
                        field_sizes=case.field_sizes, context_c=case.context_c, eg=eg,
                        target_rodata=case.target_rodata, max_candidates=4,
                    )
                    for _st, ns in lc:
                        if ns not in visited:
                            visited.add(ns)
                            cand_pool.append(("lifter", ns, 0))

                    # 2. UnifiedMoldableRelJ neural (top 8)
                    t_obj = UnifiedTask(
                        task_id=f"sc_{ci}_{step}_{bi_idx}", split="val",
                        project=case.project, function=case.function, recipe=case.recipe, kind="insert",
                        context_c=case.context_c, draft_src=cur_src, target_src=case.target_src,
                        site_idx=0, edit_mode=0, target_tokens=[],
                        draft_words=cw, draft_relocs=cr, target_words=case.target_words, target_relocs=case.target_relocs,
                        draft_sig=csig, target_sig=case.target_sig,
                        group_draft_key="", group_bit_key="", family_key="",
                        draft_line_to_asm=clmap, field_offsets=case.field_offsets, field_sizes=case.field_sizes,
                        draft_rodata=crod, target_rodata=case.target_rodata, eg=eg,
                    )
                    item = build_k1_v3_feature(t_obj, dec, {}, {}, {}, keep_task=True)
                    batch = collate_canon_batch_v3([item], device)
                    with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                        enc = model.encode(batch)
                        raw = model.propose_edits_moldable(enc, 0, top_spans=5, cands_per_replace=3, root_branches=3, max_rounds=6)
                    tbl: CanonicalTableV3 = item["table"]
                    added_n = 0
                    for _sc, si, mi, cids in raw:
                        ns = apply_canonical_edit(cur_src, si, mi, tbl.decode_ids(cids))
                        if ns and ns not in visited:
                            visited.add(ns)
                            cand_pool.append(("neural", ns, mi))
                            added_n += 1
                            if added_n >= 8:
                                break

                if not cand_pool:
                    break

                def _compile_cand(arg):
                    k_i, (tag, ns, mi) = arg
                    elf, _ = compile_unit_with_linemap(case.recipe, case.context_c, ns, case.function, work_p, f"s{ci}_{step}_{k_i}", with_lines=False)
                    if elf is None:
                        return None
                    if elf["byte_sig"] == case.target_sig:
                        return ("MATCH", tag, ns, elf)
                    nw = normalize_corpus_words(elf["words"])
                    nr = normalize_corpus_relocs(elf["relocs"])
                    neg = build_effect_graph_diff(nw, nr, case.target_words, case.target_relocs, decoder=dec, max_nodes=48)
                    return (neg.fovea.distance_tuple(), tag, ns, elf, mi)

                compiled_next = []
                for out in pool.map(_compile_cand, enumerate(cand_pool)):
                    if out is None:
                        continue
                    if out[0] == "MATCH":
                        solved = True
                        if step == 0 and out[1] == "lifter":
                            matched_lifter_step1 += 1
                        break
                    compiled_next.append(out)
                if solved or not compiled_next:
                    break

                cur_best_dist = beam[0][0]
                compiled_next.sort(key=lambda x: x[0])
                chosen = []
                neutral_ins = None
                for nd, _tag, ns, _elf, mi in compiled_next:
                    if nd < cur_best_dist and len(chosen) < beam_width:
                        chosen.append((nd, ns))
                    elif nd == cur_best_dist and mi == 0 and neutral_ins is None:
                        neutral_ins = (nd, ns)
                if neutral_ins is not None and len(chosen) < beam_width:
                    chosen.append(neutral_ins)
                if not chosen:
                    break

                new_beam = []
                for bi_j, (nd, ns) in enumerate(chosen):
                    g_elf, g_lmap = compile_unit_with_linemap(case.recipe, case.context_c, ns, case.function, work_p, f"sg{ci}_{step}_{bi_j}", with_lines=True)
                    if g_elf is not None:
                        new_beam.append((
                            nd, ns, normalize_corpus_words(g_elf["words"]), normalize_corpus_relocs(g_elf["relocs"]),
                            g_elf["byte_sig"], g_lmap, g_elf.get("rodata") or [],
                        ))
                if not new_beam:
                    break
                beam = new_beam

            if solved:
                matched += 1
                hit_by_nstmts[case.n_stmts] += 1

    return {
        "n": len(cases),
        "matched": matched,
        "rate": matched / max(1, len(cases)),
        "lifter_step1": matched_lifter_step1,
        "by_nstmts": {str(k): f"{hit_by_nstmts[k]}/{by_nstmts[k]}" for k in sorted(by_nstmts)},
        "elapsed_s": round(time.time() - t0, 1),
    }


@torch.inference_mode()
def grade_hybrid_sbk2(model: UnifiedMoldableRelJ, dec: ProbeBitDecoder, device: torch.device) -> dict:
    """Benchmark C: Strictly blind zero-shot evaluation on all 42 real-N64 SBK2 frozen-control misses."""
    t0 = time.time()
    target_bank: dict[str, dict] = {}
    for line in (CACHE_RES / "game-words.jsonl").read_text(encoding="utf8").splitlines():
        rec = json.loads(line)
        if rec.get("sig"):
            target_bank[rec["sig"]] = rec

    cases = list(DIAG.contexts())
    solved_p1 = solved_p2 = improved = 0
    hits = []

    for idx, (_meta, _ctrl, _new, row, _obs, _ref_unused) in enumerate(cases, 1):
        target_sig = row["target_sig"]
        trec = target_bank.get(target_sig)
        if trec is None:
            continue
        tgt_words = normalize_corpus_words(trec["words"])
        tgt_rel = normalize_corpus_relocs(trec["rel"])
        base_bin = compile_sbk2_with_words(row, row["draft_src"], with_lines=True)
        if base_bin is None:
            continue
        f_offs, f_sizes = extract_struct_field_map(row.get("prefix", ""))
        base_eg = build_effect_graph_diff(base_bin.words, base_bin.rel, tgt_words, tgt_rel, decoder=dec, max_nodes=64)
        base_dist = base_eg.fovea.distance_tuple()

        cands: list[tuple[str, str, str]] = []
        seen = {row["draft_src"]}

        t_obj = UnifiedTask(
            task_id=f"sbk2_{idx}", project="sbk2", function=row["name"], split="val",
            kind="unknown", edit_mode=0, recipe="kmc-O2",
            context_c=row.get("prefix", ""), draft_src=row["draft_src"], target_src="",
            site_idx=0, target_tokens=["0"],
            draft_words=base_bin.words, draft_relocs=base_bin.rel,
            target_words=tgt_words, target_relocs=tgt_rel,
            draft_sig=base_bin.sig, target_sig=target_sig,
            group_draft_key="", group_bit_key="", family_key="",
            draft_line_to_asm=base_bin.line_to_asm, field_offsets=f_offs, field_sizes=f_sizes, eg=base_eg,
        )
        item = build_k1_v3_feature(t_obj, dec, {}, {}, {}, keep_task=True)
        batch = collate_canon_batch_v3([item], device)
        with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
            enc = model.encode(batch)
            raw = model.propose_edits_moldable(enc, 0, top_spans=8, cands_per_replace=4, root_branches=4, max_rounds=6)
        tbl: CanonicalTableV3 = item["table"]
        for _sc, si, mi, cids in raw:
            toks = tbl.decode_ids(cids)
            ns = apply_canonical_edit(row["draft_src"], si, mi, toks)
            if ns and ns not in seen:
                seen.add(ns)
                cands.append(("neural", " ".join(toks), ns))
                if len(cands) >= 12:
                    break

        lc = lift_insert_candidates(
            draft_src=row["draft_src"], draft_words=base_bin.words, draft_relocs=base_bin.rel,
            target_words=tgt_words, target_relocs=tgt_rel,
            draft_line_to_asm=base_bin.line_to_asm, field_offsets=f_offs, field_sizes=f_sizes,
            context_c=row.get("prefix", ""), eg=base_eg, max_candidates=4,
        )
        for st, ns in lc:
            if ns not in seen:
                seen.add(ns)
                cands.append(("lifter", st, ns))

        matched_here = False
        best_dist = base_dist
        best_src = None
        for ri, (tag, desc, ns) in enumerate(cands, start=1):
            cb = compile_sbk2_with_words(row, ns, with_lines=False)
            if cb is None:
                continue
            if cb.sig == target_sig:
                solved_p1 += 1
                solved_p2 += 1
                matched_here = True
                hits.append((row["name"], f"P1@{ri}({tag})", desc))
                break
            neg = build_effect_graph_diff(cb.words, cb.rel, tgt_words, tgt_rel, decoder=dec, max_nodes=48)
            nd = neg.fovea.distance_tuple()
            if nd < best_dist:
                best_dist = nd
                best_src = ns

        if not matched_here and best_src is not None:
            improved += 1
            cb2 = compile_sbk2_with_words(row, best_src, with_lines=True)
            if cb2 is not None:
                eg2 = build_effect_graph_diff(cb2.words, cb2.rel, tgt_words, tgt_rel, decoder=dec, max_nodes=64)
                t2 = UnifiedTask(
                    task_id=f"sbk2p2_{idx}", project="sbk2", function=row["name"], split="val",
                    kind="unknown", edit_mode=0, recipe="kmc-O2",
                    context_c=row.get("prefix", ""), draft_src=best_src, target_src="",
                    site_idx=0, target_tokens=["0"],
                    draft_words=cb2.words, draft_relocs=cb2.rel,
                    target_words=tgt_words, target_relocs=tgt_rel,
                    draft_sig=cb2.sig, target_sig=target_sig,
                    group_draft_key="", group_bit_key="", family_key="",
                    draft_line_to_asm=cb2.line_to_asm, field_offsets=f_offs, field_sizes=f_sizes, eg=eg2,
                )
                it2 = build_k1_v3_feature(t2, dec, {}, {}, {}, keep_task=True)
                b2 = collate_canon_batch_v3([it2], device)
                with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                    e2 = model.encode(b2)
                    r2 = model.propose_edits_moldable(e2, 0, top_spans=6, cands_per_replace=4, root_branches=3, max_rounds=6)
                tbl2: CanonicalTableV3 = it2["table"]
                seen2 = {best_src}
                k2 = 0
                for _sc, si, mi, cids in r2:
                    toks = tbl2.decode_ids(cids)
                    ns2 = apply_canonical_edit(best_src, si, mi, toks)
                    if ns2 and ns2 not in seen2:
                        seen2.add(ns2)
                        k2 += 1
                        cb3 = compile_sbk2_with_words(row, ns2, with_lines=False)
                        if cb3 and cb3.sig == target_sig:
                            solved_p2 += 1
                            hits.append((row["name"], f"P2@{k2}", " ".join(toks)))
                            break
                        if k2 >= 8:
                            break

    return {
        "n": len(cases),
        "solved_p1": solved_p1,
        "solved_p2": solved_p2,
        "improved": improved,
        "hits": hits,
        "elapsed_s": round(time.time() - t0, 1),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--init-ckpt", type=str, default=str(REPO_ROOT / ".cache/bitfish-moldable-v1-20261216/moldable_v1_best.pt"))
    ap.add_argument("--rounds", type=int, default=6)
    ap.add_argument("--synth-per-round", type=int, default=1500)
    ap.add_argument("--cf-funcs", type=int, default=350)
    ap.add_argument("--replay-size", type=int, default=15000)
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--enc-lr", type=float, default=1.0e-4)
    ap.add_argument("--dec-lr", type=float, default=2.2e-4)
    ap.add_argument("--wd", type=float, default=0.05)
    ap.add_argument("--dropout", type=float, default=0.14)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--max-scratch-eval", type=int, default=120)
    ap.add_argument("--out-dir", type=str, default=str(REPO_ROOT / ".cache/bitfish-unified-moldable-20261216"))
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    t0 = time.time()
    corpus_idx = load_corpus_index()
    raw_base = torch.load(RAW_BASE_CACHE, weights_only=False)
    base_train_tasks = raw_base["train_tasks"]
    val_tasks = raw_base["val_tasks"]
    del raw_base
    rc = torch.load(RAW_CONSTRUCT_CACHE, weights_only=False)
    con_train_tasks = rc["con_train_tasks"]
    val_scratch_cases = rc["val_scratch_cases"]
    del rc

    val_sigs = {t.target_sig for t in val_tasks} | {c.target_sig for c in val_scratch_cases}
    dec = ProbeBitDecoder()
    d_map, b_map, t_map = {}, {}, {}
    val_items = [build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=True) for t in val_tasks]

    all_raw = base_train_tasks + con_train_tasks
    del base_train_tasks, con_train_tasks
    gc.collect()

    train_items = []
    train_meta: list[tuple[str, str]] = []
    for t in all_raw:
        it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
        if it["representable"]:
            train_items.append(it)
            train_meta.append((t.project, t.function))
    del all_raw
    gc.collect()

    model = UnifiedMoldableRelJ(d_model=288, n_heads=8, dropout=args.dropout).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    n_loaded, n_missing = model.load_warmstart(args.init_ckpt, device)
    print(
        f"UnifiedMoldableRelJ ({n_params/1e6:.2f}M active params — 0 dead v3 decoder params!) | "
        f"warmstart loaded={n_loaded}, missing={n_missing} | train={len(train_items)}, val={len(val_items)} [{time.time()-t0:.1f}s]",
        flush=True,
    )

    opt = build_moldable_optimizer(model, enc_lr=args.enc_lr, dec_lr=args.dec_lr, wd=args.wd)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.rounds, eta_min=1.5e-5)

    def _sel(vm: dict) -> float:
        return 0.35 * vm["val_span_k1"] + 0.30 * vm["val_single_k1"] + 0.35 * vm["val_ins_dyn_exact"]

    vm0 = eval_moldable_val(model, val_items, device)
    best_score = _sel(vm0)
    best_round = 0
    ckpt_path = out_dir / "unified_moldable_best.pt"
    torch.save(model.state_dict(), ckpt_path)
    print(
        f"  [R0 init] VAL span_k1={100*vm0['val_span_k1']:.2f}% (k6={100*vm0['val_span_k6']:.2f}%) "
        f"single={100*vm0['val_single_k1']:.2f}% dyn_ins_exact={100*vm0['val_ins_dyn_exact']:.2f}% gloss={vm0['val_gap_loss']:.3f}",
        flush=True,
    )

    rng = random.Random(20261217)
    round_logs = [{"round": 0, **vm0}]
    total_synth_funcs = 0
    total_fresh_tasks = 0

    for rnd in range(1, args.rounds + 1):
        t_r = time.time()
        # 1. Stream fresh procedural KMC C89 functions
        synth_seed = 20269000 + rnd * 1009
        synth_raw, s_stats = harvest_procedural_kmc_tasks(
            n_funcs=args.synth_per_round, forbidden_sigs=val_sigs, seed=synth_seed, max_workers=args.workers,
        )
        synth_items = []
        while synth_raw:
            t = synth_raw.pop()
            it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
            if it["representable"]:
                synth_items.append(it)
        del synth_raw
        gc.collect()
        total_synth_funcs += int(s_stats.get("synth_base_ok", 0))
        total_fresh_tasks += len(synth_items)

        # 2. Active real-repo `cross_rel` miss-neighborhood retrieval (20k subsample)
        model.eval()
        sub_idxs = rng.sample(range(len(train_items)), min(20000, len(train_items)))
        e_list, z_list, miss_local = [], [], []
        with torch.no_grad():
            for st in range(0, len(sub_idxs), 64):
                sl = sub_idxs[st:st + 64]
                batch = collate_canon_batch_v3([train_items[j] for j in sl], device)
                B = batch["site_target"].size(0)
                c0 = torch.tensor([[PAD_ID_V3, EOS_ID_V3]], dtype=torch.long, device=device).expand(B, 2)
                l0 = torch.full((B,), 2, dtype=torch.long, device=device)
                with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                    enc = model.encode(batch)
                    _, lg_b, z_edit = model.mold_dec.forward_canvas(enc, batch["site_target"], batch["mode_target"], c0, l0)
                    e_list.append(F.normalize(model.cross_rel.edit_proj(z_edit.float()), dim=-1).to(torch.float16).cpu())
                    z_list.append(F.normalize(enc["z_eff"].float(), dim=-1).to(torch.float16).cpu())
                sp = enc["span_logits"].reshape(B, -1).argmax(dim=-1)
                stgt = batch["site_target"] * 2 + batch["mode_target"]
                lp0 = lg_b[:, 0].clone()
                lp0[:, STOP_ID_V3] = -1e4
                top0 = lp0.argmax(dim=-1)
                for bi in range(B):
                    is_miss = (int(sp[bi].item()) != int(stgt[bi].item()))
                    if not is_miss and int(batch["mode_target"][bi].item()) == 1:
                        is_miss = (int(top0[bi].item()) != int(batch["out_target"][bi, 0].item()))
                    if is_miss:
                        miss_local.append(st + bi)

        E_b = torch.cat(e_list, dim=0).to(device)
        Z_b = torch.cat(z_list, dim=0).to(device)
        del e_list, z_list
        func_votes: Counter[tuple[str, str]] = Counter()
        rng.shuffle(miss_local)
        q_local = miss_local[:2500]
        with torch.no_grad():
            for st in range(0, len(q_local), 256):
                q_t = torch.tensor(q_local[st:st + 256], device=device)
                sim = 0.65 * (E_b[q_t] @ E_b.T) + 0.35 * (Z_b[q_t] @ Z_b.T)
                sim.scatter_(1, q_t.unsqueeze(1), -1e4)
                top_n = sim.topk(6, dim=1).indices.cpu().tolist()
                for nbs in top_n:
                    for nb_loc in nbs:
                        func_votes[train_meta[sub_idxs[nb_loc]]] += 1
        del E_b, Z_b
        torch.cuda.empty_cache()

        chosen_funcs = {k for k, _ in func_votes.most_common(args.cf_funcs)}
        cf_raw, _cf_stats = harvest_round_counterfactuals(
            corpus_idx, chosen_funcs, forbidden_sigs=val_sigs, seed=synth_seed + 13, max_workers=args.workers,
        )
        cf_items = []
        while cf_raw:
            t = cf_raw.pop()
            it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
            if it["representable"]:
                cf_items.append(it)
        del cf_raw
        gc.collect()
        total_fresh_tasks += len(cf_items)

        # 3. Train 1 fresh streaming pass with 50/50 mode-balanced `span_loss`!
        replay_slice = rng.sample(train_items, min(args.replay_size, len(train_items)))
        ep_pool = synth_items + cf_items + replay_slice
        model.train()
        batches = build_family_batches(ep_pool, args.batch_size, rng)
        tr_span_ok = tr_span_n = 0
        tr_g_loss = 0.0
        nb = 0

        for batch_items in batches:
            if len(batch_items) < 2:
                continue
            batch = permute_canon_batch_v3_gpu(collate_canon_batch_v3(batch_items, device))
            B = batch["site_target"].size(0)
            c_ids, c_len, soft_t, g_mask = build_moldable_training_batch(
                batch["out_target"], batch["len_target"], batch["mode_target"], rng, empty_prob=0.35,
            )

            opt.zero_grad(set_to_none=True)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                enc = model.encode(batch)
                flat_span = enc["span_logits"].reshape(B, -1)
                span_tgt = batch["site_target"] * 2 + batch["mode_target"]
                span_loss = balanced_span_loss(flat_span, span_tgt, batch["mode_target"])

                lg_a, lg_b, z_edit = model.mold_dec.forward_canvas(enc, batch["site_target"], batch["mode_target"], c_ids, c_len)
                loss_a = soft_ce_loss(lg_a, soft_t, g_mask)
                loss_b = soft_ce_loss(lg_b, soft_t, g_mask)

                cr_loss, _ = model.cross_rel.forward_loss(
                    z_edit.float(), enc["z_eff"].float(), enc["z_draft"].float(),
                    batch["draft_gids"], batch["bit_gids"], batch["tok_gids"],
                )
                loss = span_loss + 0.35 * loss_a + 1.2 * loss_b + 0.25 * cr_loss

            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()

            tr_span_ok += int((flat_span.argmax(dim=-1) == span_tgt).sum().item())
            tr_span_n += B
            tr_g_loss += float(loss_b.item())
            nb += 1

        sched.step()
        n_syn, n_cf = len(synth_items), len(cf_items)
        del synth_items, cf_items, replay_slice, ep_pool
        gc.collect()
        torch.cuda.empty_cache()

        vm = eval_moldable_val(model, val_items, device)
        sc = _sel(vm)
        mark = ""
        if sc > best_score:
            best_score = sc
            best_round = rnd
            torch.save(model.state_dict(), ckpt_path)
            mark = " *BEST*"
        row = {"round": rnd, "synth": n_syn, "cf": n_cf, "tr_span": tr_span_ok / max(1, tr_span_n), "tr_gloss": tr_g_loss / max(1, nb), **vm}
        round_logs.append(row)
        print(
            f"  [R{rnd}/{args.rounds}] synth={n_syn} cf={n_cf} | tr_span={100*row['tr_span']:5.1f}% | "
            f"VAL span_k1={100*vm['val_span_k1']:5.2f}% (k6={100*vm['val_span_k6']:5.2f}%) "
            f"single={100*vm['val_single_k1']:5.2f}% dyn_ins_exact={100*vm['val_ins_dyn_exact']:5.2f}% "
            f"gloss={vm['val_gap_loss']:.3f} [{time.time()-t_r:.1f}s]{mark}",
            flush=True,
        )

    # Free training memory before real KMC GCC grading
    del train_items, train_meta, corpus_idx
    gc.collect()
    torch.cuda.empty_cache()

    print(
        f"\n--- Grading BEST UnifiedMoldableRelJ (R{best_round}, {n_params/1e6:.2f}M params, "
        f"synth_funcs={total_synth_funcs}, fresh_tasks={total_fresh_tasks}) ---",
        flush=True,
    )
    model.load_state_dict(torch.load(ckpt_path, map_location=device, weights_only=True), strict=True)
    model.eval()

    gcc = grade_gcc_moldable(model, val_items, device, max_k=16, enable_pass2=True, max_workers=args.workers)
    print(
        f"  => BENCHMARK A (Standalone UnifiedMoldableRelJ R{best_round}) REAL GCC ZERO-SHOT:\n"
        f"     ALL k1={100*gcc['all_k1']:.1f}% k4={100*gcc['all_k4']:.1f}% k16={100*gcc['all_k16']:.1f}% P1+P2={100*gcc['all_p1p2']:.1f}% | "
        f"SINGLE k1={100*gcc['single_k1']:.1f}% k4={100*gcc['single_k4']:.1f}% k16={100*gcc['single_k16']:.1f}% | "
        f"INSERT k1={100*gcc['insert_k1']:.1f}% k4={100*gcc['insert_k4']:.1f}% k16={100*gcc['insert_k16']:.1f}% P1+P2={100*gcc['insert_p1p2']:.1f}%",
        flush=True,
    )
    for k, m in gcc["by_kind"].items():
        print(f"     {k:8s} (n={m['n']:3d}): k1={100*m['k1']:5.1f}%  k4={100*m['k4']:5.1f}%  k16={100*m['k16']:5.1f}%  P1+P2={100*m['p1p2']:5.1f}%", flush=True)

    bench_b = grade_hybrid_bench_b(model, val_scratch_cases[:args.max_scratch_eval], dec, device, max_workers=args.workers)
    print(
        f"  => BENCHMARK B (120 Empty-Body From-Scratch — HYBRID UnifiedMoldableRelJ + Lifter, beam=3):\n"
        f"     MATCHED = {bench_b['matched']}/{bench_b['n']} ({100*bench_b['rate']:.1f}%) | "
        f"lifter_step1={bench_b['lifter_step1']} | by_nstmts={bench_b['by_nstmts']} [{bench_b['elapsed_s']}s]",
        flush=True,
    )

    bench_c = grade_hybrid_sbk2(model, dec, device)
    print(
        f"  => BENCHMARK C (42 Real-N64 SBK2 Misses — HYBRID UnifiedMoldableRelJ + Lifter):\n"
        f"     P1={bench_c['solved_p1']}/{bench_c['n']} | P1+P2={bench_c['solved_p2']}/{bench_c['n']} | "
        f"Improved={bench_c['improved']}/{bench_c['n']} [{bench_c['elapsed_s']}s]",
        flush=True,
    )
    for nm, how, desc in bench_c["hits"]:
        print(f"       MATCH {nm} [{how}]: {desc}", flush=True)

    res_path = out_dir / "unified_moldable_results.json"
    res_path.write_text(
        json.dumps(
            {
                "n_params": n_params,
                "best_round": best_round,
                "total_synth_funcs": total_synth_funcs,
                "total_fresh_tasks": total_fresh_tasks,
                "rounds": round_logs,
                "bench_a_standalone": gcc,
                "bench_b_hybrid": bench_b,
                "bench_c_sbk2_hybrid": bench_c,
            },
            indent=2,
        ),
        encoding="utf8",
    )
    print(f"Saved full results to {res_path}", flush=True)


if __name__ == "__main__":
    main()
