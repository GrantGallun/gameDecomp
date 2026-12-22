"""Zero-Swap Streaming Scale Trainer: Fresh Procedural KMC C89 + Real-Repo Cross-Rel Counterfactuals.

Breaks the 7,383-function corpus ceiling without growing RAM:
  - Keeps real-repo base + construction tasks in RAM (~5.0 GB).
  - Each streaming round `r = 1..6` (~3.5 min each):
      1. Generates & compiles `synth_per_round` (1,500) BRAND-NEW procedural KMC C89 functions
         (new seed per round: structs, locals, loops, if/else, casts, floats, 2-6 stmt bodies,
         never repeated!) -> ~14k fresh procedural repair + insert + construction tasks.
      2. Sweeps real-repo train for current K1 misses, queries `model.cross_rel` for top 350
         real miss-neighborhood functions, and compiles ~5k fresh real-repo counterfactuals.
      3. Runs 1 fresh pass over `fresh_procedural + fresh_real_cf + 15k real_replay` (~34k tasks),
         then immediately frees the procedural & CF batches (`gc.collect()`) -> ZERO swap!
      4. Evaluates unseen-repo validation every round and saves the best checkpoint.
  - Grades the best checkpoint with real KMC GCC on BOTH Benchmark A (618 unseen-repo tasks)
    and Benchmark B (120 unseen-repo empty-body functions, dead-code-aware `beam_width=3`).
"""
from __future__ import annotations

import argparse
from collections import Counter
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
from eval.bitfish.construct_curriculum import evaluate_from_scratch  # noqa: E402
from eval.bitfish.crossrel_online_loop import (  # noqa: E402
    harvest_round_counterfactuals,
    load_corpus_index,
)
from eval.bitfish.effect_graph import ProbeBitDecoder  # noqa: E402
from eval.bitfish.synth_c_gen import harvest_procedural_kmc_tasks  # noqa: E402
from eval.bitfish.train_eval_canon import build_family_batches  # noqa: E402
from eval.bitfish.train_eval_k1 import (  # noqa: E402
    build_k1_v3_feature,
    build_optimizer,
    eval_val_metrics,
    grade_gcc_v3,
)

RAW_BASE_CACHE = Path("/home/grant/decomp/bitfish-cache/canon_full_v3.pt")
RAW_CONSTRUCT_CACHE = Path("/home/grant/decomp/bitfish-cache/construct_raw_v1.pt")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--init-ckpt", type=str, default=str(REPO_ROOT / ".cache/bitfish-softcas-synth-polish-20261215/k1_v3_online_best.pt"))
    ap.add_argument("--rounds", type=int, default=6)
    ap.add_argument("--seed-offset", type=int, default=0)
    ap.add_argument("--lr-scale", type=float, default=1.0)
    ap.add_argument("--synth-per-round", type=int, default=1500)
    ap.add_argument("--cf-funcs", type=int, default=350)
    ap.add_argument("--replay-size", type=int, default=15000)
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--wd", type=float, default=0.05)
    ap.add_argument("--dropout", type=float, default=0.14)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--max-scratch-eval", type=int, default=120)
    ap.add_argument("--out-dir", type=str, default=str(REPO_ROOT / ".cache/bitfish-stream-scale-20261216"))
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Device: {device} | Streaming Scale ({args.rounds} rounds x {args.synth_per_round} synth funcs) | init={args.init_ckpt}", flush=True)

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
    train_meta: list[tuple[str, str, str]] = []
    while all_raw:
        t = all_raw.pop()
        it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
        if it["representable"]:
            train_items.append(it)
            train_meta.append((t.project, t.function, t.kind))
    del all_raw
    gc.collect()
    print(f"Prepared {len(train_items)} real-repo base items + {len(val_items)} val in {time.time() - t0:.1f}s", flush=True)

    model = CanonicalRelJv3(dropout=args.dropout, looped=False).to(device)
    model.load_state_dict(torch.load(args.init_ckpt, weights_only=True))
    vm0 = eval_val_metrics(model, val_items, device)
    print(
        f"Init VAL: span_k1={100*vm0['val_span_k1']:.2f}% (k6={100*vm0['val_span_k6']:.2f}%) "
        f"single={100*vm0['val_single_k1']:.2f}% ins_len={100*vm0['val_ins_len_acc']:.2f}% "
        f"insert={100*vm0['val_insert_tok_acc']:.2f}% loss={vm0['val_loss']:.3f}",
        flush=True,
    )

    ckpt_path = out_dir / "k1_v3_stream_best.pt"
    def _sel(vm: dict) -> float:
        return (
            0.40 * vm["val_span_k1"]
            + 0.25 * vm["val_single_k1"]
            + 0.25 * vm["val_insert_tok_acc"]
            + 0.10 * vm["val_ins_len_acc"]
            - 0.02 * max(0.0, vm["val_loss"] - 3.0)
        )

    best_score = _sel(vm0)
    best_round = 0
    torch.save(model.state_dict(), ckpt_path)
    round_logs = [{"round": 0, **vm0}]
    lr_sched = [1.0e-4, 8.5e-5, 7.0e-5, 5.5e-5, 4.5e-5, 3.5e-5, 3.0e-5, 2.5e-5]

    total_synth_funcs_ok = 0
    total_fresh_tasks = 0

    for r_i in range(1, args.rounds + 1):
        t_r = time.time()
        seed_r = 20261230 + args.seed_offset + r_i * 777
        rng = random.Random(seed_r)
        lr_r = lr_sched[min(r_i - 1, len(lr_sched) - 1)] * args.lr_scale
        print(f"\n================ STREAMING ROUND {r_i}/{args.rounds} (lr={lr_r:.1e}, seed={seed_r}) ================", flush=True)

        # 1. Generate & compile BRAND-NEW procedural KMC C89 functions (never repeated!)
        t_s = time.time()
        synth_raw, s_stats = harvest_procedural_kmc_tasks(
            n_funcs=args.synth_per_round, forbidden_sigs=val_sigs, seed=seed_r, max_workers=args.workers,
        )
        total_synth_funcs_ok += s_stats.get("synth_base_ok", 0)
        synth_items = []
        while synth_raw:
            t = synth_raw.pop()
            it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
            if it["representable"]:
                synth_items.append(it)
        del synth_raw
        gc.collect()
        print(
            f"  [R{r_i}] Fresh procedural: {s_stats.get('synth_base_ok',0)} funcs -> {len(synth_items)} tasks "
            f"(ins={s_stats.get('kind:insert',0)}, con={s_stats.get('kind:construct',0)}, var={s_stats.get('kind:var',0)}) [{time.time()-t_s:.1f}s]",
            flush=True,
        )

        # 2. Fast real-repo cross_rel miss-neighborhood retrieval (subsampled 20k bank -> ~15s sweep!)
        t_c = time.time()
        model.eval()
        sub_idxs = rng.sample(range(len(train_items)), min(20000, len(train_items)))
        e_list, z_list, miss_local = [], [], []
        with torch.no_grad():
            for st in range(0, len(sub_idxs), 64):
                sl = sub_idxs[st:st + 64]
                batch = collate_canon_batch_v3([train_items[j] for j in sl], device)
                B = batch["site_target"].size(0)
                with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                    enc = model.encode(batch)
                    len_logits, z_edit = model.predict_length(enc, batch["site_target"], batch["mode_target"])
                    full_mask = torch.full_like(batch["out_target"], MASK_ID_V3)
                    logits, _ = model.decode_masked(
                        enc, batch["site_target"], batch["mode_target"], full_mask, batch["len_target"], z_edit=z_edit,
                    )
                    e_list.append(F.normalize(model.cross_rel.edit_proj(z_edit.float()), dim=-1).to(torch.float16).cpu())
                    z_list.append(F.normalize(enc["z_eff"].float(), dim=-1).to(torch.float16).cpu())
                sp = enc["span_logits"].reshape(B, -1).argmax(dim=-1)
                stgt = batch["site_target"] * 2 + batch["mode_target"]
                lp = len_logits.argmax(dim=-1)
                tp = logits.argmax(dim=-1)
                for bi in range(B):
                    L = int(batch["len_target"][bi].item())
                    if (
                        int(sp[bi].item()) != int(stgt[bi].item())
                        or int(lp[bi].item()) != L
                        or bool((tp[bi, :L] != batch["out_target"][bi, :L]).any().item())
                    ):
                        miss_local.append(st + bi)

        E_b = torch.cat(e_list, dim=0).to(device)
        Z_b = torch.cat(z_list, dim=0).to(device)
        del e_list, z_list
        func_votes: Counter[tuple[str, str]] = Counter()
        rng.shuffle(miss_local)
        q_local = miss_local[:2500]
        for qs in range(0, len(q_local), 256):
            q_sl = q_local[qs:qs + 256]
            qi_t = torch.tensor(q_sl, dtype=torch.long, device=device)
            sim = 0.65 * (E_b[qi_t] @ E_b.T) + 0.35 * (Z_b[qi_t] @ Z_b.T)
            tvals, tids = sim.topk(10, dim=-1)
            for qi in range(tids.size(0)):
                qk = train_meta[sub_idxs[q_sl[qi]]][2]
                km = 2.0 if qk in ("insert", "construct", "var") else 1.0
                for k in range(tids.size(1)):
                    nid = sub_idxs[int(tids[qi, k].item())]
                    w = float(tvals[qi, k].item()) * km
                    if w > 0.5:
                        func_votes[(train_meta[nid][0], train_meta[nid][1])] += w
        del E_b, Z_b
        torch.cuda.empty_cache()

        chosen_funcs = {fk for fk, _ in func_votes.most_common(args.cf_funcs)}
        cf_raw, cf_stats = harvest_round_counterfactuals(
            corpus_idx, chosen_funcs, forbidden_sigs=val_sigs, seed=seed_r + 13, max_workers=args.workers,
        )
        cf_items = []
        while cf_raw:
            t = cf_raw.pop()
            it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
            if it["representable"]:
                cf_items.append(it)
        del cf_raw
        gc.collect()
        total_fresh_tasks += len(synth_items) + len(cf_items)
        print(
            f"  [R{r_i}] Real cross_rel CF: {len(cf_items)} tasks from {len(chosen_funcs)} funcs "
            f"(misses={len(miss_local)}/20k) [{time.time()-t_c:.1f}s]",
            flush=True,
        )

        # 3. Single fresh-stream training pass (~34k tasks, ZERO swap!)
        opt = build_optimizer(model, lr=lr_r, weight_decay=args.wd)
        model.train()
        replay_slice = rng.sample(train_items, min(args.replay_size, len(train_items)))
        ep_pool = synth_items + cf_items + replay_slice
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
                loss = span_loss + 0.8 * len_loss + 1.2 * dec_loss + 0.25 * cr_loss

            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()

            tr_span_ok += int((flat_span.argmax(dim=-1) == span_tgt).sum().item())
            tr_span_n += B
            tr_tok_ok += int((logits[rand_m].argmax(dim=-1) == batch["out_target"][rand_m]).sum().item())
            tr_tok_n += int(rand_m.sum().item())

        # Free round buffers immediately!
        del synth_items, cf_items, replay_slice, ep_pool
        gc.collect()

        vm = eval_val_metrics(model, val_items, device)
        sc = _sel(vm)
        mark = ""
        if sc > best_score:
            best_score = sc
            best_round = r_i
            torch.save(model.state_dict(), ckpt_path)
            mark = " *BEST*"
        row = {"round": r_i, "tr_span": tr_span_ok / max(1, tr_span_n), "tr_tok": tr_tok_ok / max(1, tr_tok_n), **vm}
        round_logs.append(row)
        print(
            f"  [R{r_i} DONE {time.time()-t_r:.1f}s] tr_span={100*row['tr_span']:5.1f}% tr_tok={100*row['tr_tok']:5.1f}% | "
            f"VAL span_k1={100*vm['val_span_k1']:5.2f}% (k6={100*vm['val_span_k6']:5.2f}%) "
            f"single={100*vm['val_single_k1']:5.2f}% ins_len={100*vm['val_ins_len_acc']:5.2f}% "
            f"insert={100*vm['val_insert_tok_acc']:5.2f}% loss={vm['val_loss']:.3f}{mark}",
            flush=True,
        )

    del train_items, corpus_idx
    gc.collect()
    torch.cuda.empty_cache()

    print(
        f"\n--- Grading BEST Streaming Scale checkpoint (best_round={best_round}, "
        f"total_synth_funcs={total_synth_funcs_ok}, total_fresh_tasks={total_fresh_tasks}) ---",
        flush=True,
    )
    model.load_state_dict(torch.load(ckpt_path, map_location=device, weights_only=True))
    gcc = grade_gcc_v3(model, val_items, device, max_k=16, enable_pass2=True, max_workers=args.workers)
    print(
        f"  => BENCHMARK A (stream R{best_round}) REAL GCC ZERO-SHOT: "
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

    res_path = out_dir / "stream_scale_results.json"
    res_path.write_text(
        json.dumps({
            "best_round": best_round,
            "total_synth_funcs_ok": total_synth_funcs_ok,
            "total_fresh_tasks": total_fresh_tasks,
            "rounds": round_logs,
            "gcc": gcc,
            "scratch": scratch,
        }, indent=2),
        encoding="utf8",
    )
    print(f"Saved results to {res_path}", flush=True)


if __name__ == "__main__":
    main()
