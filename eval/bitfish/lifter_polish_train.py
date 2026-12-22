"""Lifter-in-the-Loop Polish Trainer for 14.23M `ARCanonicalRelJ`.

Turns hard multi-token `INSERT` tasks into crisp 1-token `REPLACE` / short `INSERT` polish
tasks by harvesting real KMC-compiled `expr_lifter` Pass-1 near-misses (`ed = 1..2` from
ground truth) strictly on the `train` split (zero val/SBK2 leakage!).

No synthetic `synth_c_gen` `INSERT` dilution — 100% real C89 + `expr_lifter` polish pairs!
Warm-starts from `ar_v1_best.pt` (ALL 165/112/24 features & `mode_head` 100% untouched).
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import difflib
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
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
for _p in (REPO_ROOT, _RELJ_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import relj_tok as RT  # type: ignore  # noqa: E402
from eval.bitfish.ar_decoder import ARCanonicalRelJ  # noqa: E402
from eval.bitfish.canon_data import UnifiedTask  # noqa: E402
from eval.bitfish.canon_model_v3 import (  # noqa: E402
    collate_canon_batch_v3,
    permute_canon_batch_v3_gpu,
)
from eval.bitfish.canonical_v3 import CanonicalTableV3  # noqa: E402
from eval.bitfish.effect_graph import (  # noqa: E402
    ProbeBitDecoder,
    build_effect_graph_diff,
    normalize_corpus_relocs,
    normalize_corpus_words,
)
from eval.bitfish.effect_model import MAX_C_TOKS  # noqa: E402
from eval.bitfish.expr_lifter import lift_insert_candidates  # noqa: E402
from eval.bitfish.realc_permuter import compile_unit_with_linemap  # noqa: E402
from eval.bitfish.stream_ar_train import (  # noqa: E402
    grade_ar_hybrid_bench_b,
    grade_ar_hybrid_sbk2,
)
from eval.bitfish.train_eval_ar import (  # noqa: E402
    build_ar_optimizer,
    eval_ar_val,
    grade_gcc_ar,
    prepare_ar_targets,
)
from eval.bitfish.train_eval_canon import build_family_batches  # noqa: E402
from eval.bitfish.train_eval_k1 import apply_canonical_edit, build_k1_v3_feature  # noqa: E402

RAW_BASE_CACHE = Path("/home/grant/decomp/bitfish-cache/canon_full_v3.pt")
RAW_CONSTRUCT_CACHE = Path("/home/grant/decomp/bitfish-cache/construct_raw_v1.pt")
POLISH_CACHE = Path("/home/grant/decomp/bitfish-cache/lifter_polish_train_v2.pt")


def _single_span_diff(draft_toks: list[str], target_toks: list[str]) -> tuple[int, int, list[str]] | None:
    """Return a valid native `(site, mode, rep)` edit (`mode=1` 1-tok REPLACE or `mode=0` 1..4-tok INSERT)
    from `draft_toks` toward `target_toks` (supports `ed=1..2` by taking the first valid single-step edit!).
    """
    sm = difflib.SequenceMatcher(a=draft_toks, b=target_toks, autojunk=False)
    ops = [op for op in sm.get_opcodes() if op[0] != "equal"]
    if not ops or len(ops) > 3:
        return None
    for tag, i1, i2, j1, j2 in ops:
        if tag == "replace" and (i2 - i1) >= 1 and (j2 - j1) >= 1 and (i2 - i1) == (j2 - j1) and (i2 - i1) <= 3:
            # Take the first mismatched token in this equal-length replace span as a clean 1-tok REPLACE!
            return i1, 1, [target_toks[j1]]
        if tag == "insert" and 1 <= (j2 - j1) <= 4:
            return i1, 0, target_toks[j1:j2]
    return None


def harvest_lifter_polish_tasks(
    source_tasks: list[UnifiedTask],
    forbidden_sigs: set[str],
    dec: ProbeBitDecoder,
    split_name: str,
    max_workers: int = 10,
    max_compile_jobs: int = 8000,
) -> tuple[list[UnifiedTask], dict[str, int]]:
    """Run `expr_lifter` on `insert`/`construct` tasks and compile exact 1-tok REPLACE / short-INSERT near-misses."""
    t0 = time.time()
    stats: Counter[str] = Counter()
    candidates = [t for t in source_tasks if t.kind in ("insert", "construct") and t.target_sig not in forbidden_sigs]
    stats["eligible_src"] = len(candidates)

    jobs: list[tuple[int, UnifiedTask, str, str, int, int, list[str]]] = []
    seen_pairs: set[tuple[str, str]] = set()

    for idx, t in enumerate(candidates):
        if len(jobs) >= max_compile_jobs:
            break
        # Fix #1: diff against the 1-step `next_prefix` (not full `target_src`) so `construct` tasks participate!
        if t.kind == "construct" and t.target_tokens:
            next_src = apply_canonical_edit(t.draft_src, t.site_idx, t.edit_mode, t.target_tokens)
            if not next_src:
                continue
        else:
            next_src = t.target_src
        tgt_toks = [x.text for x in RT.lex_c(next_src)]

        eg = t.eg
        if eg is None:
            eg = build_effect_graph_diff(t.draft_words, t.draft_relocs, t.target_words, t.target_relocs, decoder=dec, max_nodes=48)
        lc = lift_insert_candidates(
            draft_src=t.draft_src, draft_words=t.draft_words, draft_relocs=t.draft_relocs,
            target_words=t.target_words, target_relocs=t.target_relocs,
            draft_line_to_asm=t.draft_line_to_asm, field_offsets=t.field_offsets,
            field_sizes=t.field_sizes, context_c=t.context_c, eg=eg,
            target_rodata=t.target_rodata, max_candidates=6,
        )
        if not lc:
            continue

        # Fix #2: try BOTH the lifter's own `patched_src` AND anchoring the lifted statement directly at `t.site_idx`
        # so valid `ed=1..2` statements aren't rejected just for being off by 1 line!
        found_for_task = False
        seen_stmts: set[str] = set()
        for stmt, patched_src in lc:
            if found_for_task:
                break
            stmt_toks = [x.text for x in RT.lex_c(stmt)]
            if not stmt_toks or stmt in seen_stmts:
                continue
            seen_stmts.add(stmt)

            trial_srcs = [patched_src]
            anchored = apply_canonical_edit(t.draft_src, t.site_idx, 0, stmt_toks)
            if anchored and anchored != patched_src:
                trial_srcs.append(anchored)

            for cand_src in trial_srcs:
                p_toks = [x.text for x in RT.lex_c(cand_src)]
                if len(p_toks) >= MAX_C_TOKS:
                    continue
                diff = _single_span_diff(p_toks, tgt_toks)
                if diff is None:
                    continue
                site_i, mode_i, rep_toks = diff
                key = (t.function, cand_src)
                if key in seen_pairs:
                    continue
                check_src = apply_canonical_edit(cand_src, site_i, mode_i, rep_toks)
                if not check_src or check_src == cand_src:
                    continue
                seen_pairs.add(key)
                jobs.append((len(jobs), t, stmt, cand_src, site_i, mode_i, rep_toks))
                stats[f"cand_mode_{mode_i}"] += 1
                stats[f"cand_kind_{t.kind}"] += 1
                found_for_task = True
                break

    stats["compile_jobs"] = len(jobs)
    harvested: list[UnifiedTask] = []

    if jobs:
        with tempfile.TemporaryDirectory(prefix=f"lpol_{split_name}_") as td, ThreadPoolExecutor(max_workers=max_workers) as pool:
            work_p = Path(td)

            def _compile(entry):
                ji, t, stmt, patched_src, site_i, mode_i, rep_toks = entry
                # Compile without lines first for exact `byte_sig` check
                elf_raw, _ = compile_unit_with_linemap(t.recipe, t.context_c, patched_src, t.function, work_p, f"r{ji}", with_lines=False)
                if elf_raw is None:
                    return None
                if elf_raw["byte_sig"] == t.target_sig or elf_raw["byte_sig"] == t.draft_sig:
                    return "skip_same"
                elf_g, lmap = compile_unit_with_linemap(t.recipe, t.context_c, patched_src, t.function, work_p, f"g{ji}", with_lines=True)
                if elf_g is None:
                    return None
                dw = normalize_corpus_words(elf_raw["words"])
                dr = normalize_corpus_relocs(elf_raw["relocs"])
                eg_new = build_effect_graph_diff(dw, dr, t.target_words, t.target_relocs, decoder=dec, max_nodes=64)
                if eg_new.fovea.is_exact_match() or not eg_new.nodes:
                    return "skip_same"
                return UnifiedTask(
                    task_id=f"lpol_{split_name}_{ji}",
                    split=split_name,
                    project=t.project,
                    function=t.function,
                    recipe=t.recipe,
                    kind="lifter_polish",
                    context_c=t.context_c,
                    draft_src=patched_src,
                    target_src=t.target_src,
                    site_idx=site_i,
                    edit_mode=mode_i,
                    target_tokens=list(rep_toks),
                    draft_words=dw,
                    draft_relocs=dr,
                    target_words=t.target_words,
                    target_relocs=t.target_relocs,
                    draft_sig=elf_raw["byte_sig"],
                    target_sig=t.target_sig,
                    group_draft_key=f"lpol:{t.function}:d={elf_raw['byte_sig']}",
                    group_bit_key=f"lpol:{t.function}:t={t.target_sig}",
                    family_key=f"lpol:{t.function}:{ji}",
                    draft_line_to_asm=lmap,
                    field_offsets=t.field_offsets,
                    field_sizes=t.field_sizes,
                    draft_rodata=elf_raw.get("rodata") or [],
                    target_rodata=t.target_rodata,
                    eg=eg_new,
                )

            for res in pool.map(_compile, jobs):
                if res is None:
                    stats["compile_fail"] += 1
                elif res == "skip_same":
                    stats["skip_same"] += 1
                else:
                    harvested.append(res)
                    stats[f"ok_mode_{res.edit_mode}"] += 1

    stats["harvested"] = len(harvested)
    stats["elapsed_s"] = int(time.time() - t0)
    return harvested, dict(stats)


@torch.inference_mode()
def eval_polish_val(model: ARCanonicalRelJ, polish_val_items: list[dict], device: torch.device) -> tuple[float, float, int]:
    """Measure exact K1 span & K1 token accuracy on unseen `expr_lifter` near-miss polish pairs."""
    rep = [x for x in polish_val_items if x["representable"]]
    if not rep:
        return 0.0, 0.0, 0
    model.eval()
    span_ok = e2e_ok = 0
    for i in range(0, len(rep), 32):
        sub = rep[i : i + 32]
        batch = collate_canon_batch_v3(sub, device)
        B = batch["site_target"].size(0)
        in_ids, tgt_ids, _m = prepare_ar_targets(batch["out_target"], batch["len_target"])
        with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
            enc = model.encode(batch)
            pf = enc["span_logits"].reshape(B, -1).argmax(dim=-1)
            lg, _ = model.ar_dec(enc, batch["site_target"], batch["mode_target"], in_ids)
        stgt = batch["site_target"] * 2 + batch["mode_target"]
        tp = lg.argmax(dim=-1)
        for bi in range(B):
            sok = (int(pf[bi].item()) == int(stgt[bi].item()))
            span_ok += int(sok)
            L = int(batch["len_target"][bi].item())
            if sok and L + 1 <= tp.size(1):
                if int(batch["mode_target"][bi].item()) == 1:
                    l0 = lg[bi, 0].clone()
                    cur_cid = int(batch["draft_ids"][bi, int(batch["site_target"][bi].item())].item())
                    if 0 <= cur_cid < l0.numel():
                        l0[cur_cid] = -1e4
                    e2e_ok += int(int(l0.argmax().item()) == int(tgt_ids[bi, 0].item()))
                else:
                    e2e_ok += int(bool((tp[bi, : L + 1] == tgt_ids[bi, : L + 1]).all().item()))
    return span_ok / len(rep), e2e_ok / len(rep), len(rep)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--init-ckpt", type=str, default=str(REPO_ROOT / ".cache/bitfish-ar-v1-20261217/ar_v1_best.pt"))
    ap.add_argument("--epochs", type=int, default=6)
    ap.add_argument("--polish-mult", type=int, default=2, help="Oversample multiplier for lifter_polish tasks per epoch")
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--enc-lr", type=float, default=6.0e-5)
    ap.add_argument("--dec-lr", type=float, default=1.5e-4)
    ap.add_argument("--wd", type=float, default=0.05)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--out-dir", type=str, default=str(REPO_ROOT / ".cache/bitfish-ar-lpolish-20261217"))
    ap.add_argument("--reharvest", action="store_true")
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    t0 = time.time()
    raw_base = torch.load(RAW_BASE_CACHE, weights_only=False)
    base_train = raw_base["train_tasks"]
    val_tasks = raw_base["val_tasks"]
    del raw_base
    rc = torch.load(RAW_CONSTRUCT_CACHE, weights_only=False)
    con_train = rc["con_train_tasks"]
    val_scratch_cases = rc["val_scratch_cases"]
    del rc

    val_sigs = {t.target_sig for t in val_tasks} | {c.target_sig for c in val_scratch_cases}
    dec = ProbeBitDecoder()

    # 1. Harvest (or load cached) real-train `expr_lifter` near-miss polish pairs!
    if POLISH_CACHE.exists() and not args.reharvest:
        pc = torch.load(POLISH_CACHE, weights_only=False)
        polish_train_raw = pc["train"]
        polish_val_raw = pc["val"]
        print(f"Loaded cached lifter_polish tasks: train={len(polish_train_raw)}, val={len(polish_val_raw)}", flush=True)
    else:
        print("Harvesting real-train `expr_lifter` near-miss polish pairs (strictly zero val/SBK2 leakage)...", flush=True)
        polish_train_raw, tr_st = harvest_lifter_polish_tasks(
            base_train + con_train, forbidden_sigs=val_sigs, dec=dec, split_name="train",
            max_workers=args.workers, max_compile_jobs=6000,
        )
        print(f"  TRAIN polish stats: {tr_st}", flush=True)
        polish_val_raw, va_st = harvest_lifter_polish_tasks(
            val_tasks, forbidden_sigs=set(), dec=dec, split_name="val",
            max_workers=args.workers, max_compile_jobs=500,
        )
        print(f"  VAL polish stats:   {va_st}", flush=True)
        torch.save({"train": polish_train_raw, "val": polish_val_raw}, POLISH_CACHE)
        print(f"  Cached to {POLISH_CACHE}", flush=True)

    d_map, b_map, t_map = {}, {}, {}
    val_items = [build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=True) for t in val_tasks]
    polish_val_items = [build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False) for t in polish_val_raw]

    train_items = []
    for t in (base_train + con_train):
        it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
        if it["representable"]:
            train_items.append(it)
    polish_train_items = []
    for t in polish_train_raw:
        it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
        if it["representable"]:
            polish_train_items.append(it)
    del base_train, con_train, polish_train_raw, polish_val_raw
    gc.collect()

    print(
        f"Featurized: base_train={len(train_items)}, polish_train={len(polish_train_items)} (x{args.polish_mult}), "
        f"val={len(val_items)}, polish_val={len(polish_val_items)} [{time.time()-t0:.1f}s]",
        flush=True,
    )

    model = ARCanonicalRelJ(d_model=288, n_heads=8, dropout=0.14).to(device)
    model.load_state_dict(torch.load(args.init_ckpt, map_location=device, weights_only=True), strict=True)
    opt = build_ar_optimizer(model, enc_lr=args.enc_lr, dec_lr=args.dec_lr, wd=args.wd)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.epochs, eta_min=1.0e-5)

    vm0 = eval_ar_val(model, val_items, device)
    ps0, pe0, pn0 = eval_polish_val(model, polish_val_items, device)
    print(
        f"  [E0 init] VAL span_k1={100*vm0['val_span_k1']:.2f}% single={100*vm0['val_single_k1']:.2f}% "
        f"ins_tf={100*vm0['val_ins_exact_tf']:.2f}% ar_loss={vm0['val_ar_loss']:.3f} | "
        f"POLISH_VAL (n={pn0}) span_k1={100*ps0:.1f}% e2e_k1={100*pe0:.1f}%",
        flush=True,
    )

    def _sel(vm: dict, pe: float) -> float:
        return 0.30 * vm["val_span_k1"] + 0.25 * vm["val_single_k1"] + 0.25 * vm["val_ins_exact_tf"] + 0.20 * pe

    best_score = _sel(vm0, pe0)
    best_ep = 0
    ckpt_path = out_dir / "ar_lpolish_best.pt"
    torch.save(model.state_dict(), ckpt_path)
    rng = random.Random(20261217)
    history = [{"ep": 0, **vm0, "polish_span_k1": ps0, "polish_e2e_k1": pe0}]

    for ep in range(1, args.epochs + 1):
        t_e = time.time()
        model.train()
        pool = train_items + polish_train_items * args.polish_mult
        batches = build_family_batches(pool, args.batch_size, rng)
        tr_loss = 0.0
        nb = 0
        for batch_items in batches:
            if len(batch_items) < 2:
                continue
            batch = permute_canon_batch_v3_gpu(collate_canon_batch_v3(batch_items, device))
            B = batch["site_target"].size(0)
            in_ids, tgt_ids, mask = prepare_ar_targets(batch["out_target"], batch["len_target"])

            opt.zero_grad(set_to_none=True)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                enc = model.encode(batch)
                flat_span = enc["span_logits"].reshape(B, -1)
                span_tgt = batch["site_target"] * 2 + batch["mode_target"]
                span_loss = F.cross_entropy(flat_span.float(), span_tgt)
                logits, z_edit = model.ar_dec(enc, batch["site_target"], batch["mode_target"], in_ids)
                ar_loss = F.cross_entropy(logits[mask].float(), tgt_ids[mask])
                cr_loss, _ = model.cross_rel.forward_loss(
                    z_edit.float(), enc["z_eff"].float(), enc["z_draft"].float(),
                    batch["draft_gids"], batch["bit_gids"], batch["tok_gids"],
                )
                loss = span_loss + 1.2 * ar_loss + 0.20 * cr_loss

            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
            tr_loss += float(ar_loss.item())
            nb += 1

        sched.step()
        vm = eval_ar_val(model, val_items, device)
        ps, pe, pn = eval_polish_val(model, polish_val_items, device)
        sc = _sel(vm, pe)
        mark = ""
        if sc > best_score:
            best_score = sc
            best_ep = ep
            torch.save(model.state_dict(), ckpt_path)
            mark = " *BEST*"
        history.append({"ep": ep, "tr_loss": tr_loss / max(1, nb), **vm, "polish_span_k1": ps, "polish_e2e_k1": pe})
        print(
            f"  [E{ep}/{args.epochs}] tr_loss={tr_loss/max(1,nb):.3f} | "
            f"VAL span_k1={100*vm['val_span_k1']:.2f}% single={100*vm['val_single_k1']:.2f}% "
            f"ins_tf={100*vm['val_ins_exact_tf']:.2f}% ar_loss={vm['val_ar_loss']:.3f} | "
            f"POLISH_VAL span_k1={100*ps:.1f}% e2e_k1={100*pe:.1f}% [{time.time()-t_e:.1f}s]{mark}",
            flush=True,
        )

    del train_items, polish_train_items
    gc.collect()
    torch.cuda.empty_cache()

    print(f"\n--- Grading BEST AR-LifterPolish (E{best_ep}) across ALL 3 Benchmarks ---", flush=True)
    model.load_state_dict(torch.load(ckpt_path, map_location=device, weights_only=True), strict=True)
    model.eval()

    gcc_std = grade_gcc_ar(model, val_items, device, max_k=16, enable_pass2=True, max_workers=args.workers, with_lifter=False)
    print(
        f"  => BENCHMARK A (Standalone AR-Polish E{best_ep}):\n"
        f"     ALL k1={100*gcc_std['all_k1']:.1f}% k4={100*gcc_std['all_k4']:.1f}% k16={100*gcc_std['all_k16']:.1f}% P1+P2={100*gcc_std['all_p1p2']:.1f}% | "
        f"SINGLE k1={100*gcc_std['single_k1']:.1f}% k4={100*gcc_std['single_k4']:.1f}% k16={100*gcc_std['single_k16']:.1f}% | "
        f"INSERT k1={100*gcc_std['insert_k1']:.1f}% k4={100*gcc_std['insert_k4']:.1f}% k16={100*gcc_std['insert_k16']:.1f}% P1+P2={100*gcc_std['insert_p1p2']:.1f}%",
        flush=True,
    )
    gcc_hyb = grade_gcc_ar(model, [x for x in val_items if x["task"].kind == "insert"], device, max_k=16, enable_pass2=True, max_workers=args.workers, with_lifter=True)
    print(
        f"  => BENCHMARK A (AR-Polish E{best_ep} + expr_lifter HYBRID, 220 inserts): "
        f"K1={100*gcc_hyb['insert_k1']:.1f}% K4={100*gcc_hyb['insert_k4']:.1f}% K16={100*gcc_hyb['insert_k16']:.1f}% "
        f"P1+P2={100*gcc_hyb['insert_p1p2']:.1f}% | winners={gcc_hyb['insert_winners']}",
        flush=True,
    )
    bench_b = grade_ar_hybrid_bench_b(model, val_scratch_cases[:120], dec, device, max_workers=args.workers)
    print(
        f"  => BENCHMARK B (120 Empty-Body From-Scratch — HYBRID AR-Polish E{best_ep} + Lifter, beam=3):\n"
        f"     MATCHED = {bench_b['matched']}/{bench_b['n']} ({100*bench_b['rate']:.1f}%) | "
        f"lifter_step1={bench_b['lifter_step1']} | by_nstmts={bench_b['by_nstmts']} [{bench_b['elapsed_s']}s]",
        flush=True,
    )
    bench_c = grade_ar_hybrid_sbk2(model, dec, device)
    print(
        f"  => BENCHMARK C (42 Real-N64 SBK2 Misses — HYBRID AR-Polish E{best_ep} + Lifter):\n"
        f"     P1={bench_c['solved_p1']}/{bench_c['n']} | P1+P2={bench_c['solved_p2']}/{bench_c['n']} | "
        f"Improved={bench_c['improved']}/{bench_c['n']} [{bench_c['elapsed_s']}s]",
        flush=True,
    )
    for nm, how, desc in bench_c["hits"]:
        print(f"       MATCH {nm} [{how}]: {desc}", flush=True)

    res_path = out_dir / "ar_lpolish_results.json"
    res_path.write_text(
        json.dumps({"best_ep": best_ep, "history": history, "bench_a_standalone": gcc_std, "bench_a_hybrid_ins": gcc_hyb, "bench_b_hybrid": bench_b, "bench_c_sbk2_hybrid": bench_c}, indent=2),
        encoding="utf8",
    )
    print(f"Saved results to {res_path}", flush=True)


if __name__ == "__main__":
    main()
