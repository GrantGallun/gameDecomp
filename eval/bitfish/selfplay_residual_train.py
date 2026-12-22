"""Pass-1 -> Pass-2 Self-Play Residual Training on the 14.6M Name-Free CanonicalRelJv3.

Teaches the 14.6M model to close its OWN Pass-1 near-miss compiler residuals (e.g., 1-2 XOR bit
near-misses where Pass 1 inserted a mostly-right statement that is off by 1 token, missing a
leading `return`, or needs a 1-token `REPLACE` / `INSERT` cleanup):
  1. Strictly zero-leakage: runs the current 14.6M model ONLY on `train` `insert` & `construct`
     tasks (never touching `val` repos or SBK2!).
  2. Compiles the model's actual Pass-1 proposals with real KMC GCC 2.7.2 (`with_lines=True`).
  3. On every compiling Pass-1 near-miss (`dist_p1 < dist_base` and `sig != target_sig`), computes
     the exact minimal C token diff from `draft_p1` -> `target_src`:
       - Exact 1-token `REPLACE` (e.g. `4 -> 8`, wrong var/field/op/const inside Pass-1 insert)
       - Exact 1..15-token `INSERT` (e.g. missing `return` in `UnityEnd(); -> return UnityEnd();`
         or next missing statement in multi-statement construction!)
  4. Runs 3 low-LR self-play polish rounds (50% real Pass-1->Pass-2 residuals + 50% base replay)
     so Pass 1 never regresses while Pass 2 learns surgical residual closure.
  5. Evaluates Benchmark A (618 unseen-repo tasks) and Benchmark B (120 empty-body functions,
     `beam_width=3`) with real KMC GCC.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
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
from eval.bitfish.canon_data import UnifiedTask  # noqa: E402
from eval.bitfish.canon_model import MAX_OUT_LEN  # noqa: E402
from eval.bitfish.canon_model_v3 import (  # noqa: E402
    CanonicalRelJv3,
    collate_canon_batch_v3,
    permute_canon_batch_v3_gpu,
)
from eval.bitfish.canonical_v3 import CanonicalTableV3, MASK_ID_V3  # noqa: E402
from eval.bitfish.construct_curriculum import evaluate_from_scratch  # noqa: E402
from eval.bitfish.effect_graph import (  # noqa: E402
    ProbeBitDecoder,
    build_effect_graph_diff,
    normalize_corpus_relocs,
    normalize_corpus_words,
)
from eval.bitfish.effect_model import MAX_C_TOKS  # noqa: E402
from eval.bitfish.realc_permuter import compile_unit_with_linemap  # noqa: E402
from eval.bitfish.train_eval_canon import build_family_batches  # noqa: E402
from eval.bitfish.train_eval_k1 import (  # noqa: E402
    apply_canonical_edit,
    build_k1_v3_feature,
    build_optimizer,
    eval_val_metrics,
    grade_gcc_v3,
)

RAW_BASE_CACHE = Path("/home/grant/decomp/bitfish-cache/canon_full_v3.pt")
RAW_CONSTRUCT_CACHE = Path("/home/grant/decomp/bitfish-cache/construct_raw_v1.pt")


def extract_minimal_residual_edit(p1_src: str, target_src: str) -> tuple[int, int, list[str]] | None:
    """Find the first clean single-token `REPLACE` or 1..15-token `INSERT` from `p1_src` -> `target_src`."""
    p_toks = [t.text for t in RT.lex_c(p1_src)]
    t_toks = [t.text for t in RT.lex_c(target_src)]
    if len(p_toks) >= MAX_C_TOKS or not p_toks or not t_toks:
        return None
    sm = SequenceMatcher(a=p_toks, b=t_toks, autojunk=False)
    ops = [op for op in sm.get_opcodes() if op[0] != "equal"]
    if not ops:
        return None
    # Prefer exact 1-op residual (pure Pass-2 closure!), or take the first clean replace/insert op if <=2 ops
    if len(ops) > 2:
        return None
    tag, i1, i2, j1, j2 = ops[0]
    if tag == "replace" and (i2 - i1) == 1 and (j2 - j1) == 1:
        return (1, i1, [t_toks[j1]])  # exact 1-token REPLACE!
    if tag == "insert" and 1 <= (j2 - j1) <= MAX_OUT_LEN - 1 and i1 < len(p_toks):
        return (0, i1, t_toks[j1:j2])  # exact INSERT!
    return None


def harvest_selfplay_residuals(
    model: CanonicalRelJv3,
    source_tasks: list[UnifiedTask],
    device: torch.device,
    max_source: int = 3200,
    top_k_try: int = 4,
    seed: int = 20261250,
    max_workers: int = 10,
) -> tuple[list[UnifiedTask], dict[str, int]]:
    """Run current model on `train` tasks, compile Pass-1 near-misses, and harvest exact Pass-2 targets."""
    rng = random.Random(seed)
    dec = ProbeBitDecoder()
    pool_tasks = list(source_tasks)
    rng.shuffle(pool_tasks)
    pool_tasks = pool_tasks[:max_source]

    model.eval()
    # Batch-propose top-K Pass-1 edits
    proposals: list[tuple[UnifiedTask, list[str]]] = []
    for st in range(0, len(pool_tasks), 16):
        chunk_t = pool_tasks[st:st + 16]
        chunk_items = [build_k1_v3_feature(t, dec, {}, {}, {}, keep_task=True) for t in chunk_t]
        batch = collate_canon_batch_v3(chunk_items, device)
        with torch.no_grad(), torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
            enc = model.encode(batch)
            for bi, item in enumerate(chunk_items):
                t: UnifiedTask = item["task"]
                tbl: CanonicalTableV3 = item["table"]
                raw = model.propose_edits(enc, bi, top_spans=6, cands_per_replace=3, len_branches=2, branches_per_len=2, n_rounds=4)
                seen = {t.draft_src}
                cands = []
                for _sc, si, mi, cids in raw:
                    ns = apply_canonical_edit(t.draft_src, si, mi, tbl.decode_ids(cids))
                    if ns and ns not in seen:
                        seen.add(ns)
                        cands.append(ns)
                        if len(cands) >= top_k_try:
                            break
                proposals.append((t, cands))

    stats = Counter()
    stats["source_tasks"] = len(proposals)
    residuals: list[UnifiedTask] = []

    with tempfile.TemporaryDirectory(prefix="selfplay_p2_") as work, ThreadPoolExecutor(max_workers=max_workers) as pool:
        work_p = Path(work)

        def eval_one(args):
            idx, (t, cands) = args
            base_dist = t.eg.fovea.distance_tuple() if t.eg else (999, 999, 999, 999)
            out_pairs = []
            for ri, ns in enumerate(cands):
                # Quick syntactic check: can we extract a clean minimal edit from `ns` -> `t.target_src`?
                edit = extract_minimal_residual_edit(ns, t.target_src)
                if edit is None:
                    continue
                elf, lmap = compile_unit_with_linemap(
                    t.recipe, t.context_c, ns, t.function, work_p, f"sp{idx}_r{ri}", with_lines=True,
                )
                if not elf:
                    continue
                if elf["byte_sig"] == t.target_sig:
                    return idx, "p1_exact", []
                dw = normalize_corpus_words(elf["words"])
                dr = normalize_corpus_relocs(elf["relocs"])
                eg = build_effect_graph_diff(
                    dw, dr, t.target_words, t.target_relocs, decoder=dec, max_nodes=64,
                    cur_rodata=elf.get("rodata"), tgt_rodata=t.target_rodata,
                )
                if eg.fovea.is_exact_match() or not eg.nodes:
                    continue
                d_new = eg.fovea.distance_tuple()
                # Keep near-misses that improved or stayed close (real Pass-2 distribution!)
                if d_new <= base_dist:
                    mode_r, site_r, toks_r = edit
                    out_pairs.append((mode_r, site_r, toks_r, ns, elf, lmap, dw, dr, eg))
                    if len(out_pairs) >= 2:
                        break
            return idx, "near_miss" if out_pairs else "skip", out_pairs

        for idx, status, out_pairs in pool.map(eval_one, enumerate(proposals)):
            stats[status] += 1
            if not out_pairs:
                continue
            t = proposals[idx][0]
            for pi, (mode_r, site_r, toks_r, ns, elf, lmap, dw, dr, eg) in enumerate(out_pairs):
                residuals.append(UnifiedTask(
                    task_id=f"{t.task_id}_sp2_{pi}",
                    project=t.project, function=t.function, split="train",
                    kind="selfplay_rep" if mode_r == 1 else "selfplay_ins",
                    edit_mode=mode_r, recipe=t.recipe, context_c=t.context_c,
                    draft_src=ns, target_src=t.target_src,
                    site_idx=site_r, target_tokens=toks_r,
                    draft_words=dw, draft_relocs=dr,
                    target_words=t.target_words, target_relocs=t.target_relocs,
                    draft_sig=elf["byte_sig"], target_sig=t.target_sig,
                    group_draft_key=f"{t.task_id}:sp{pi}:d={elf['byte_sig']}",
                    group_bit_key=f"{t.task_id}:sp{pi}:t={t.target_sig}",
                    family_key=f"{t.task_id}:sp{pi}",
                    draft_line_to_asm=lmap, field_offsets=t.field_offsets, field_sizes=t.field_sizes,
                    draft_rodata=elf.get("rodata") or [], target_rodata=t.target_rodata,
                    eg=eg,
                ))
                stats["sp_replace" if mode_r == 1 else "sp_insert"] += 1

    stats["total_residuals"] = len(residuals)
    return residuals, dict(stats)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--init-ckpt", type=str, default=str(REPO_ROOT / ".cache/bitfish-stream-scale-20261216/k1_v3_stream_best.pt"))
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--max-source", type=int, default=3200)
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--wd", type=float, default=0.05)
    ap.add_argument("--dropout", type=float, default=0.14)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--max-scratch-eval", type=int, default=120)
    ap.add_argument("--out-dir", type=str, default=str(REPO_ROOT / ".cache/bitfish-selfplay-p2-20261216"))
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Device: {device} | Pass-1->Pass-2 Self-Play Residual Training | init={args.init_ckpt}", flush=True)

    t0 = time.time()
    raw_base = torch.load(RAW_BASE_CACHE, weights_only=False)
    base_train_tasks = raw_base["train_tasks"]
    val_tasks = raw_base["val_tasks"]
    del raw_base
    rc = torch.load(RAW_CONSTRUCT_CACHE, weights_only=False)
    con_train_tasks = rc["con_train_tasks"]
    val_scratch_cases = rc["val_scratch_cases"]
    del rc

    # Keep raw `insert` + `construct` + `var` train tasks as self-play sources (free the rest after featurizing!)
    sp_sources = [t for t in (base_train_tasks + con_train_tasks) if t.edit_mode == 0 or t.kind == "var"]
    dec = ProbeBitDecoder()
    d_map, b_map, t_map = {}, {}, {}
    val_items = [build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=True) for t in val_tasks]

    # Featurize a 25k diverse base replay pool (keeps RAM < 3.5 GB so self-play + GCC never swaps!)
    rng_init = random.Random(20261250)
    all_raw = base_train_tasks + con_train_tasks
    del base_train_tasks, con_train_tasks
    rng_init.shuffle(all_raw)
    replay_items = []
    for t in all_raw[:28000]:
        it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
        if it["representable"]:
            replay_items.append(it)
    del all_raw
    gc.collect()
    print(
        f"Prepared {len(sp_sources)} self-play source tasks + {len(replay_items)} replay items + {len(val_items)} val "
        f"in {time.time() - t0:.1f}s",
        flush=True,
    )

    model = CanonicalRelJv3(dropout=args.dropout, looped=False).to(device)
    model.load_state_dict(torch.load(args.init_ckpt, map_location=device, weights_only=True))
    vm0 = eval_val_metrics(model, val_items, device)
    print(
        f"Init VAL: span_k1={100*vm0['val_span_k1']:.2f}% (k6={100*vm0['val_span_k6']:.2f}%) "
        f"single={100*vm0['val_single_k1']:.2f}% ins_len={100*vm0['val_ins_len_acc']:.2f}% "
        f"insert={100*vm0['val_insert_tok_acc']:.2f}% loss={vm0['val_loss']:.3f}",
        flush=True,
    )

    ckpt_path = out_dir / "k1_v3_selfplay_best.pt"
    torch.save(model.state_dict(), ckpt_path)
    lr_sched = [6.0e-5, 4.0e-5, 2.5e-5]
    round_logs = [{"round": 0, **vm0}]

    for r_i in range(1, args.rounds + 1):
        t_r = time.time()
        lr_r = lr_sched[min(r_i - 1, len(lr_sched) - 1)]
        rng = random.Random(20261250 + r_i * 313)
        print(f"\n================ SELF-PLAY RESIDUAL ROUND {r_i}/{args.rounds} (lr={lr_r:.1e}) ================", flush=True)

        sp_raw, sp_stats = harvest_selfplay_residuals(
            model, sp_sources, device, max_source=args.max_source, top_k_try=4,
            seed=20261250 + r_i * 313, max_workers=args.workers,
        )
        sp_items = []
        while sp_raw:
            t = sp_raw.pop()
            it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
            if it["representable"]:
                sp_items.append(it)
        del sp_raw
        gc.collect()
        print(f"  [SP R{r_i}] Harvested {len(sp_items)} real Pass-1->Pass-2 residuals ({sp_stats})", flush=True)
        if len(sp_items) < 32:
            print("  Too few residuals harvested; stopping early.", flush=True)
            break

        # 2x oversample real self-play residuals mixed with equal-size base replay!
        opt = build_optimizer(model, lr=lr_r, weight_decay=args.wd)
        model.train()
        sp_mix = sp_items + sp_items
        rep_slice = rng.sample(replay_items, min(len(replay_items), max(len(sp_mix), 8000)))
        ep_pool = sp_mix + rep_slice
        batches = build_family_batches(ep_pool, args.batch_size, rng)

        tr_span_ok = tr_span_n = tr_tok_ok = tr_tok_n = 0
        for batch_items in batches:
            if len(batch_items) < 2:
                continue
            batch = permute_canon_batch_v3_gpu(collate_canon_batch_v3(batch_items, device))
            B = batch["site_target"].size(0)
            pos = torch.arange(MAX_OUT_LEN, device=device).unsqueeze(0)
            active = pos < batch["len_target"].unsqueeze(1)

            p_mask = torch.rand((B, 1), device=device) * 0.85 + 0.15
            rand_m = (torch.rand((B, MAX_OUT_LEN), device=device) < p_mask) & active
            none_m = ~rand_m.any(dim=1)
            if none_m.any():
                rand_m[none_m, 0] = True
            rand_m[batch["mode_target"] == 1, 0] = True
            out_in = torch.where(rand_m, torch.full_like(batch["out_target"], MASK_ID_V3), batch["out_target"])

            opt.zero_grad(set_to_none=True)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                enc = model.encode(batch)
                flat_span = enc["span_logits"].reshape(B, -1)
                span_tgt = batch["site_target"] * 2 + batch["mode_target"]
                span_loss = F.cross_entropy(flat_span.float(), span_tgt)

                len_logits, z_edit = model.predict_length(enc, batch["site_target"], batch["mode_target"])
                len_loss = F.cross_entropy(len_logits.float(), batch["len_target"])

                logits, _ = model.decode_masked(
                    enc, batch["site_target"], batch["mode_target"], out_in, batch["len_target"], z_edit=z_edit,
                )
                dec_loss = F.cross_entropy(logits[rand_m].float(), batch["out_target"][rand_m])

                cr_loss, _ = model.cross_rel.forward_loss(
                    z_edit.float(), enc["z_eff"].float(), enc["z_draft"].float(),
                    batch["draft_gids"], batch["bit_gids"], batch["tok_gids"],
                )
                loss = span_loss + 0.5 * len_loss + 1.2 * dec_loss + 0.25 * cr_loss

            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()

            tr_span_ok += int((flat_span.argmax(dim=-1) == span_tgt).sum().item())
            tr_span_n += B
            tr_tok_ok += int((logits[rand_m].argmax(dim=-1) == batch["out_target"][rand_m]).sum().item())
            tr_tok_n += int(rand_m.sum().item())

        del sp_items, sp_mix, rep_slice, ep_pool
        gc.collect()

        vm = eval_val_metrics(model, val_items, device)
        torch.save(model.state_dict(), ckpt_path)
        row = {"round": r_i, "sp_stats": sp_stats, "tr_span": tr_span_ok / max(1, tr_span_n), "tr_tok": tr_tok_ok / max(1, tr_tok_n), **vm}
        round_logs.append(row)
        print(
            f"  [SP R{r_i} DONE {time.time()-t_r:.1f}s] tr_span={100*row['tr_span']:5.1f}% tr_tok={100*row['tr_tok']:5.1f}% | "
            f"VAL span_k1={100*vm['val_span_k1']:5.2f}% (k6={100*vm['val_span_k6']:5.2f}%) "
            f"single={100*vm['val_single_k1']:5.2f}% ins_len={100*vm['val_ins_len_acc']:5.2f}% "
            f"insert={100*vm['val_insert_tok_acc']:5.2f}% loss={vm['val_loss']:.3f}",
            flush=True,
        )

    del replay_items, sp_sources
    gc.collect()
    torch.cuda.empty_cache()

    print("\n--- Grading Self-Play Residual Polished 14.6M Model with real KMC GCC ---", flush=True)
    gcc = grade_gcc_v3(model, val_items, device, max_k=16, enable_pass2=True, max_workers=args.workers)
    print(
        f"  => BENCHMARK A (Self-Play P2) REAL GCC ZERO-SHOT: "
        f"ALL k1={100*gcc['all_k1']:.1f}% k4={100*gcc['all_k4']:.1f}% k16={100*gcc['all_k16']:.1f}% P1+P2={100*gcc['all_p1p2']:.1f}% | "
        f"SINGLE k1={100*gcc['single_k1']:.1f}% k4={100*gcc['single_k4']:.1f}% k16={100*gcc['single_k16']:.1f}% | "
        f"INSERT k1={100*gcc['insert_k1']:.1f}% k4={100*gcc['insert_k4']:.1f}% k16={100*gcc['insert_k16']:.1f}% P1+P2={100*gcc['insert_p1p2']:.1f}%",
        flush=True,
    )
    for k, m in gcc["by_kind"].items():
        print(f"     {k:8s} (n={m['n']:3d}): k1={100*m['k1']:5.1f}%  k4={100*m['k4']:5.1f}%  k16={100*m['k16']:5.1f}%  P1+P2={100*m['p1p2']:5.1f}%", flush=True)

    scratch = evaluate_from_scratch(
        model, val_scratch_cases[:args.max_scratch_eval], device, max_steps=8, beam_k=8, beam_width=3, max_workers=args.workers,
    )
    print(
        f"  => BENCHMARK B (DEAD-CODE-AWARE BEAM_WIDTH=3): "
        f"EXACT MATCH = {scratch['solved_beam']}/{scratch['n_cases']} ({100*scratch['solved_beam_rate']:.1f}%) | "
        f"PURE K1-ONLY = {scratch['solved_k1_only']}/{scratch['n_cases']} ({100*scratch['solved_k1_only_rate']:.1f}%)",
        flush=True,
    )
    for ns, info in scratch["by_nstmts"].items():
        print(f"     n_stmts={ns}: {info['solved']:3d}/{info['n']:3d} ({100*info['rate']:5.1f}%)", flush=True)
    print(f"     fail_reasons: {scratch['fail_reasons']}", flush=True)

    res_path = out_dir / "selfplay_p2_results.json"
    res_path.write_text(json.dumps({"rounds": round_logs, "gcc": gcc, "scratch": scratch}, indent=2), encoding="utf8")
    print(f"Saved results to {res_path}", flush=True)


if __name__ == "__main__":
    main()
