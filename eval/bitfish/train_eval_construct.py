"""Train & Evaluate Untied+ModeHead K1 v3 on Unified Repair + From-Scratch Construction Curriculum.

Combines:
  1. All 50.8k pre-compiled multi-repo repair + single-statement-deletion tasks (`canon_full_v3.pt`),
  2. Freshly harvested prefix-by-prefix from-scratch construction trajectories (`{ decls; }` -> `S_1`
     -> `S_2` -> ... -> `S_k`) across all ~8,700 train functions in `kmc_o2_v1.jsonl`,
and evaluates the best checkpoint on BOTH:
  - Benchmark A: Exact same 618 unseen-repo val tasks (apples-to-apples K1/K4/K16/P1+P2),
  - Benchmark B: From-scratch iterative construction starting from EMPTY `{ decls; }` on unseen
    repo functions (real KMC GCC byte-exact match + failure-mode breakdown).
"""
from __future__ import annotations

import argparse
import gc
import json
from pathlib import Path
import random
import sys
import time

import torch
import torch.nn.functional as F

REPO_ROOT = Path(__file__).resolve().parents[2]
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
for _p in (REPO_ROOT, _RELJ_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from eval.bitfish.canon_model import MAX_OUT_LEN  # noqa: E402
from eval.bitfish.canon_model_v3 import (  # noqa: E402
    CanonicalRelJv3,
    collate_canon_batch_v3,
    permute_canon_batch_v3_gpu,
)
from eval.bitfish.canonical_v3 import MASK_ID_V3  # noqa: E402
from eval.bitfish.construct_curriculum import (  # noqa: E402
    evaluate_from_scratch,
    harvest_construction_trajectories,
)
from eval.bitfish.effect_graph import ProbeBitDecoder  # noqa: E402
from eval.bitfish.train_eval_canon import build_family_batches  # noqa: E402
from eval.bitfish.train_eval_k1 import (  # noqa: E402
    build_k1_v3_feature,
    build_optimizer,
    eval_val_metrics,
    grade_gcc_v3,
)

RAW_BASE_CACHE = Path("/home/grant/decomp/bitfish-cache/canon_full_v3.pt")
RAW_CONSTRUCT_CACHE = Path("/home/grant/decomp/bitfish-cache/construct_raw_v1.pt")
RAW_SYNTH_CACHE = Path("/home/grant/decomp/bitfish-cache/synth_kmc_v1.pt")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--epochs", type=int, default=16)
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--lr", type=float, default=6e-4)
    ap.add_argument("--wd", type=float, default=0.05)
    ap.add_argument("--dropout", type=float, default=0.14)
    ap.add_argument("--synth-funcs", type=int, default=0)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--max-scratch-eval", type=int, default=120)
    ap.add_argument("--out-dir", type=str, default=str(REPO_ROOT / ".cache" / "bitfish-construct-v1-20261215"))
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Device: {device} | K1 v3 Untied+ModeHead + From-Scratch Construction | ep={args.epochs}", flush=True)

    # 1. Load pre-compiled base 50.8k repair/insert tasks + 618 unseen-repo val tasks
    t0 = time.time()
    raw_base = torch.load(RAW_BASE_CACHE, weights_only=False)
    base_train_tasks = raw_base["train_tasks"]
    val_tasks = raw_base["val_tasks"]
    del raw_base
    val_sigs = {t.target_sig for t in val_tasks} | {t.draft_sig for t in val_tasks}
    print(f"Loaded base cache in {time.time() - t0:.1f}s | base_train={len(base_train_tasks)} | val={len(val_tasks)}", flush=True)

    # 2. Harvest or load raw prefix construction trajectories (zero-leakage split!)
    if RAW_CONSTRUCT_CACHE.exists():
        t1 = time.time()
        rc = torch.load(RAW_CONSTRUCT_CACHE, weights_only=False)
        con_train_tasks = rc["con_train_tasks"]
        val_scratch_cases = rc["val_scratch_cases"]
        del rc
        print(
            f"Loaded construction cache in {time.time() - t1:.1f}s | "
            f"con_train={len(con_train_tasks)} | val_scratch_cases={len(val_scratch_cases)}",
            flush=True,
        )
    else:
        t1 = time.time()
        print("Harvesting unseen-repo val from-scratch cases...", flush=True)
        _con_val_tasks, val_scratch_cases, vc_stats = harvest_construction_trajectories(
            "val", max_functions=1800, seed=20261215, max_workers=args.workers,
        )
        val_sigs |= {c.target_sig for c in val_scratch_cases}
        print(f"Val scratch cases: {len(val_scratch_cases)} ({vc_stats}) [{time.time() - t1:.1f}s]", flush=True)

        t2 = time.time()
        print("Harvesting full-corpus train prefix construction trajectories...", flush=True)
        con_train_tasks, _tr_cases, tc_stats = harvest_construction_trajectories(
            "train", max_functions=8800, seed=20261215, max_workers=args.workers,
            forbidden_sigs=val_sigs,
        )
        print(f"Train construction tasks: {len(con_train_tasks)} ({tc_stats}) [{time.time() - t2:.1f}s]", flush=True)
        torch.save(
            {"con_train_tasks": con_train_tasks, "val_scratch_cases": val_scratch_cases},
            RAW_CONSTRUCT_CACHE,
        )
        print(f"Saved construction raw cache to {RAW_CONSTRUCT_CACHE}", flush=True)

    # 2b. Optionally harvest/load procedural KMC-compiled C89 functions to break the 7.4k-func ceiling!
    synth_train_tasks = []
    if args.synth_funcs > 0:
        if RAW_SYNTH_CACHE.exists():
            ts0 = time.time()
            sc = torch.load(RAW_SYNTH_CACHE, weights_only=False)
            synth_train_tasks = sc["synth_train_tasks"]
            del sc
            print(f"Loaded procedural cache in {time.time() - ts0:.1f}s | synth_train={len(synth_train_tasks)}", flush=True)
        else:
            from eval.bitfish.synth_c_gen import harvest_procedural_kmc_tasks
            ts0 = time.time()
            print(f"Generating & compiling {args.synth_funcs} procedural KMC C89 functions...", flush=True)
            synth_train_tasks, s_stats = harvest_procedural_kmc_tasks(
                n_funcs=args.synth_funcs, forbidden_sigs=val_sigs, seed=20261220, max_workers=args.workers,
            )
            print(f"Procedural tasks: {len(synth_train_tasks)} ({s_stats}) [{time.time() - ts0:.1f}s]", flush=True)
            torch.save({"synth_train_tasks": synth_train_tasks}, RAW_SYNTH_CACHE)

    # 3. Featurize unified curriculum into compact float16 numpy dicts (freeing raw tasks as we go)
    t3 = time.time()
    dec = ProbeBitDecoder()
    d_map, b_map, t_map = {}, {}, {}
    val_items = [build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=True) for t in val_tasks]
    all_train_raw = base_train_tasks + con_train_tasks + synth_train_tasks
    del base_train_tasks, con_train_tasks, synth_train_tasks
    gc.collect()

    train_items = []
    n_con_rep = 0
    while all_train_raw:
        t = all_train_raw.pop()
        it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
        if it["representable"]:
            train_items.append(it)
            if t.kind == "construct":
                n_con_rep += 1
    del all_train_raw
    gc.collect()
    rep_v = sum(1 for x in val_items if x["representable"])
    print(
        f"Featurized unified curriculum in {time.time() - t3:.1f}s: "
        f"train_rep={len(train_items)} (incl. {n_con_rep} construction steps) | "
        f"val_rep={rep_v}/{len(val_items)} ({100*rep_v/len(val_items):.1f}%)",
        flush=True,
    )

    # 4. Train Untied+ModeHead K1 v3 (~14.6M params)
    model = CanonicalRelJv3(dropout=args.dropout, looped=False).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"Model params: {n_params:,}", flush=True)

    opt = build_optimizer(model, lr=args.lr, weight_decay=args.wd)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.epochs, eta_min=args.lr * 0.1)

    rng = random.Random(20261215)
    best_score = -1.0
    best_ep = 0
    ckpt_path = out_dir / "k1_v3_construct.pt"
    history = []
    t_start = time.time()

    for ep in range(1, args.epochs + 1):
        model.train()
        batches = build_family_batches(train_items, args.batch_size, rng)
        tr_span_ok = tr_span_n = tr_tok_ok = tr_tok_n = 0

        for batch_items in batches:
            if len(batch_items) < 2:
                continue
            batch = permute_canon_batch_v3_gpu(collate_canon_batch_v3(batch_items, device))
            B = batch["site_target"].size(0)
            pos = torch.arange(MAX_OUT_LEN, device=device).unsqueeze(0)
            active = pos < batch["len_target"].unsqueeze(1)

            # 35% full-mask (p=1.0) directly trains Round-0 K1 synthesis; 65% random p in [0.15, 1.0]!
            p_mask = torch.rand((B, 1), device=device) * 0.85 + 0.15
            full_r0 = (torch.rand((B, 1), device=device) < 0.35)
            p_mask = torch.where(full_r0, torch.ones_like(p_mask), p_mask)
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
                loss = span_loss + 0.8 * len_loss + 1.2 * dec_loss + 0.20 * cr_loss

            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()

            tr_span_ok += int((flat_span.argmax(dim=-1) == span_tgt).sum().item())
            tr_span_n += B
            tr_tok_ok += int((logits[rand_m].argmax(dim=-1) == batch["out_target"][rand_m]).sum().item())
            tr_tok_n += int(rand_m.sum().item())

        sched.step()
        if ep == 1 or ep % 2 == 0 or ep == args.epochs:
            vm = eval_val_metrics(model, val_items, device)
            # Composite K1-first score with mild val_loss guard against late overfitting
            sel = (
                0.45 * vm["val_span_k1"]
                + 0.25 * vm["val_single_k1"]
                + 0.20 * vm["val_insert_tok_acc"]
                + 0.10 * vm["val_ins_len_acc"]
                - 0.015 * max(0.0, vm["val_loss"] - 3.6)
            )
            mark = ""
            if sel > best_score:
                best_score = sel
                best_ep = ep
                torch.save(model.state_dict(), ckpt_path)
                mark = " *BEST*"
            row = {"ep": ep, "tr_span": tr_span_ok / max(1, tr_span_n), "tr_tok": tr_tok_ok / max(1, tr_tok_n), **vm}
            history.append(row)
            print(
                f"  [ep {ep:02d}/{args.epochs}] tr_span={100*row['tr_span']:5.1f}% tr_tok={100*row['tr_tok']:5.1f}% | "
                f"VAL span_k1={100*vm['val_span_k1']:5.2f}% (k6={100*vm['val_span_k6']:5.2f}%) "
                f"single={100*vm['val_single_k1']:5.2f}% ins_len={100*vm['val_ins_len_acc']:5.2f}% "
                f"insert={100*vm['val_insert_tok_acc']:5.2f}% loss={vm['val_loss']:.3f} [{time.time()-t_start:.1f}s]{mark}",
                flush=True,
            )

    # Free training items before GCC eval to keep RAM low
    del train_items
    gc.collect()

    print(f"\n--- Benchmark A: Grading BEST-VAL (ep {best_ep}) on 618 unseen-repo tasks with real KMC GCC ---", flush=True)
    model.load_state_dict(torch.load(ckpt_path, weights_only=True))
    gcc = grade_gcc_v3(model, val_items, device, max_k=16, enable_pass2=True, max_workers=args.workers)
    print(
        f"  => BENCHMARK A (ep {best_ep}) REAL GCC ZERO-SHOT: "
        f"ALL k1={100*gcc['all_k1']:.1f}% k4={100*gcc['all_k4']:.1f}% k16={100*gcc['all_k16']:.1f}% P1+P2={100*gcc['all_p1p2']:.1f}% | "
        f"SINGLE k1={100*gcc['single_k1']:.1f}% k4={100*gcc['single_k4']:.1f}% k16={100*gcc['single_k16']:.1f}% | "
        f"INSERT k1={100*gcc['insert_k1']:.1f}% k4={100*gcc['insert_k4']:.1f}% k16={100*gcc['insert_k16']:.1f}% P1+P2={100*gcc['insert_p1p2']:.1f}%",
        flush=True,
    )
    for k, m in gcc["by_kind"].items():
        print(f"     {k:8s} (n={m['n']:3d}): k1={100*m['k1']:5.1f}%  k4={100*m['k4']:5.1f}%  k16={100*m['k16']:5.1f}%  P1+P2={100*m['p1p2']:5.1f}%", flush=True)

    eval_subset = val_scratch_cases[:args.max_scratch_eval]
    print(f"\n--- Benchmark B: FROM-SCRATCH Empty-Body Construction on {len(eval_subset)} unseen-repo functions ---", flush=True)
    scratch = evaluate_from_scratch(
        model, eval_subset, device, max_steps=8, beam_k=8, max_workers=args.workers,
    )
    print(
        f"  => BENCHMARK B (FROM EMPTY BODY): "
        f"EXACT MATCH (beam_k=8) = {scratch['solved_beam']}/{scratch['n_cases']} ({100*scratch['solved_beam_rate']:.1f}%) | "
        f"PURE K1-ONLY = {scratch['solved_k1_only']}/{scratch['n_cases']} ({100*scratch['solved_k1_only_rate']:.1f}%)",
        flush=True,
    )
    for ns, info in scratch["by_nstmts"].items():
        print(f"     n_stmts={ns}: {info['solved']:3d}/{info['n']:3d} ({100*info['rate']:5.1f}%)", flush=True)
    print(f"     fail_reasons: {scratch['fail_reasons']}", flush=True)

    res_path = out_dir / "construct_v1_results.json"
    res_path.write_text(json.dumps({"best_ep": best_ep, "history": history, "gcc": gcc, "scratch": scratch}, indent=2), encoding="utf8")
    print(f"Saved results to {res_path}", flush=True)


if __name__ == "__main__":
    main()
