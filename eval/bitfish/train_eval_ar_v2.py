"""Pretraining-Engineered 100% Real-C Trainer for `ARCanonicalRelJ` v2.

Combines three orthogonal, domain-specific upgrades over Stage 3 (`train_eval_ar_realscale.py`):
  1. Architecture (~14.56M active params, zero-shock warm-start from Stage 3 `14.23M`):
     - 5-channel Multi-Head Relational Attention Biases (`j_rel`: -g line, reg liveness/role,
       imm/field offset, op/type/reloc, $sp stack-slot/root) so each head specializes cleanly.
     - 5-channel Transitive SSA Closure on `eff_adj` (shortest-path decay 0.5^(d-1) for d >= 2)
       so 4 EffectGraph layers resolve 10+ hop register cascades in 1 hop.
     - 2nd gated `draft_eff_attn_mid` cross-attention bridge between draft layers 2 and 3.
  2. Effective-Compute Pretraining Engineering:
     - Length-bucketed dynamic batch-max pad trimming (`trim_pad=True`): ~2.5-3x fewer attention FLOPs.
     - Async CPU-harvest / GPU-train prefetching: overlaps next-round harvesting with GPU training.
  3. Similarity-Head (`model.cross_rel`) Online Weakness Targeting (strictly train-only, zero val leakage):
     - Maintains a rolling `WeaknessBank` of `cross_rel.bit_key(z_eff)` embeddings from recent
       learnable training failures (loss in [0.35, 6.0], capping outliers).
     - On each super-batch (`2x` batch_size), runs a cheap `no_grad` encoder-only triage pass
       scoring every candidate by `clamp(span_loss, 0, 5) + sim_w * relu(max_cos(k_bit, bank) - 0.5)`
       and runs full AR decoder + backward ONLY on the top `85%` prioritized + `15%` random floor.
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
import time

import torch
import torch.nn.functional as F

REPO_ROOT = Path(__file__).resolve().parents[2]
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
for _p in (REPO_ROOT, _RELJ_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from eval.bitfish.ar_decoder import ARCanonicalRelJ  # noqa: E402
from eval.bitfish.canon_model_v3 import (  # noqa: E402
    collate_canon_batch_v3,
    permute_canon_batch_v3_gpu,
)
from eval.bitfish.crossrel_online_loop import harvest_round_counterfactuals  # noqa: E402
from eval.bitfish.effect_graph import ProbeBitDecoder  # noqa: E402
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
from eval.bitfish.train_eval_ar_realscale import (  # noqa: E402
    RAW_BASE_CACHE,
    RAW_CONSTRUCT_CACHE,
    load_new_real_corpus_index,
)
from eval.bitfish.train_eval_k1 import build_k1_v3_feature  # noqa: E402


class SimilarityWeaknessBank:
    """Rolling GPU bank of normalized `cross_rel.bit_key(z_eff)` embeddings for learnable training misses."""

    def __init__(self, capacity: int = 1024, dim: int = 160, device: torch.device | str = "cuda"):
        self.capacity = capacity
        self.dim = dim
        self.device = torch.device(device)
        self.keys = torch.zeros((capacity, dim), dtype=torch.float32, device=self.device)
        self.losses = torch.zeros((capacity,), dtype=torch.float32, device=self.device)
        self.size = 0
        self.ptr = 0

    @torch.no_grad()
    def update(self, z_eff: torch.Tensor, cross_rel, per_ex_loss: torch.Tensor, is_wrong: torch.Tensor) -> int:
        """Insert learnable training misses (wrong prediction & loss in [0.35, 6.0]) into the rolling bank."""
        learnable = is_wrong & (per_ex_loss >= 0.35) & (per_ex_loss <= 6.0)
        idx = torch.nonzero(learnable, as_tuple=False).squeeze(-1)
        if idx.numel() == 0:
            return 0
        k = F.normalize(cross_rel.bit_key(z_eff[idx].float()), dim=-1)
        lv = per_ex_loss[idx].float()
        n = k.size(0)
        if n >= self.capacity:
            self.keys.copy_(k[-self.capacity:])
            self.losses.copy_(lv[-self.capacity:])
            self.size = self.capacity
            self.ptr = 0
            return self.capacity
        end = self.ptr + n
        if end <= self.capacity:
            self.keys[self.ptr:end].copy_(k)
            self.losses[self.ptr:end].copy_(lv)
        else:
            first = self.capacity - self.ptr
            self.keys[self.ptr:].copy_(k[:first])
            self.losses[self.ptr:].copy_(lv[:first])
            rem = n - first
            self.keys[:rem].copy_(k[first:])
            self.losses[:rem].copy_(lv[first:])
        self.ptr = end % self.capacity
        self.size = min(self.capacity, self.size + n)
        return int(n)

    @torch.no_grad()
    def max_similarity(self, z_eff: torch.Tensor, cross_rel) -> torch.Tensor:
        """Return max cosine similarity [B] between each candidate's `bit_key(z_eff)` and current weaknesses."""
        if self.size == 0:
            return torch.zeros((z_eff.size(0),), dtype=torch.float32, device=z_eff.device)
        k = F.normalize(cross_rel.bit_key(z_eff.float()), dim=-1)  # [B, P]
        sim = torch.matmul(k, self.keys[:self.size].transpose(0, 1))  # [B, M]
        return sim.max(dim=-1).values


def build_length_bucketed_family_batches(
    items: list[dict],
    batch_size: int,
    rng: random.Random,
) -> list[list[dict]]:
    """Group by `family_key` (for `cross_rel` hard negatives) AND bucket by C-token length for tight pad trimming."""
    fams: dict[str, list[dict]] = {}
    for it in items:
        fams.setdefault(it["family_key"], []).append(it)
    fam_list = list(fams.values())
    rng.shuffle(fam_list)
    # Sort within megabuckets of 64 families by mean draft length so `trim_pad=True` cuts ~2.5-3x FLOPs
    # while keeping full cross-repo diversity across rounds.
    ordered_items: list[dict] = []
    chunk_sz = 64
    for i in range(0, len(fam_list), chunk_sz):
        sub = fam_list[i:i + chunk_sz]
        sub.sort(key=lambda grp: int(grp[0]["draft_mask"].sum()))
        for grp in sub:
            rng.shuffle(grp)
            ordered_items.extend(grp)
    batches = [ordered_items[i:i + batch_size] for i in range(0, len(ordered_items), batch_size)]
    rng.shuffle(batches)
    return batches


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--init-ckpt",
        type=str,
        default=str(REPO_ROOT / ".cache/bitfish-ar-realscale-s3-20261217/ar_realscale_best.pt"),
    )
    ap.add_argument("--rounds", type=int, default=12)
    ap.add_argument("--funcs-per-round", type=int, default=1200)
    ap.add_argument("--replay-size", type=int, default=8000)
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--enc-lr", type=float, default=8.0e-5)
    ap.add_argument("--dec-lr", type=float, default=1.8e-4)
    ap.add_argument("--wd", type=float, default=0.05)
    ap.add_argument("--dropout", type=float, default=0.14)
    ap.add_argument("--extra-glob", type=str, default="kmc_o2_gccbatch*.jsonl")
    ap.add_argument("--start-cursor", type=int, default=0, help="Starting index into shuffled new_keys (for disjoint continuation).")
    ap.add_argument("--seed", type=int, default=20261219)
    ap.add_argument("--save-every", type=int, default=4)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--prefetch", action="store_true", default=False, help="Overlap next-round CPU harvest (uses ~1.5GB more RAM).")
    ap.add_argument("--rel-v2", action="store_true", default=True, help="Enable 5-ch relational biases, transitive SSA, 2 bridges.")
    ap.add_argument("--no-rel-v2", dest="rel_v2", action="store_false")
    ap.add_argument("--use-sim-target", action="store_true", default=True, help="Enable cross_rel similarity-guided weakness triage.")
    ap.add_argument("--no-sim-target", dest="use_sim_target", action="store_false")
    ap.add_argument("--super-mult", type=int, default=2, help="Super-batch multiplier for cheap encoder triage (2 = keep 50%%).")
    ap.add_argument("--random-floor", type=float, default=0.15, help="Fraction of batch kept uniformly at random to prevent forgetting.")
    ap.add_argument("--sim-weight", type=float, default=1.5, help="Weight of WeaknessBank cosine similarity in triage score.")
    ap.add_argument("--out-dir", type=str, default=str(REPO_ROOT / ".cache/bitfish-ar-v2-20261219"))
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
    v1_train_sigs = {t.target_sig for t in base_train} | {t.target_sig for t in con_train}

    new_idx, new_keys = load_new_real_corpus_index(val_sigs, v1_train_sigs, extra_glob=args.extra_glob)
    rng = random.Random(args.seed)
    rng.shuffle(new_keys)

    dec = ProbeBitDecoder()
    d_map, b_map, t_map = {}, {}, {}
    val_items = []
    for t in val_tasks:
        it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=True, include_rel_v2=args.rel_v2)
        if args.rel_v2:
            it.pop("j_ce", None)
        val_items.append(it)

    # Pre-sample replay pool BEFORE featurizing so RAM stays low (~1.2GB instead of ~7GB!)
    all_v1_raw = base_train + con_train
    del base_train, con_train
    rng.shuffle(all_v1_raw)
    v1_cap = min(len(all_v1_raw), int(args.replay_size * 1.15))
    train_items = []
    for t in all_v1_raw[:v1_cap]:
        it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False, include_rel_v2=args.rel_v2)
        if it["representable"]:
            if args.rel_v2:
                it.pop("j_ce", None)
            train_items.append(it)
            if len(train_items) >= args.replay_size:
                break
    del all_v1_raw
    gc.collect()

    model = ARCanonicalRelJ(
        d_model=288,
        n_heads=8,
        dropout=args.dropout,
        n_adj_channels=(5 if args.rel_v2 else 3),
        n_rel_channels=(5 if args.rel_v2 else 1),
        n_bridges=(2 if args.rel_v2 else 1),
    ).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    if args.rel_v2:
        n_ld, n_new_p = model.load_stage3_warmstart(args.init_ckpt, device)
        ws_tag = f"stage3_warmstart(loaded={n_ld}, new={n_new_p})"
    else:
        model.load_state_dict(torch.load(args.init_ckpt, map_location=device, weights_only=True), strict=True)
        ws_tag = "strict_ckpt"

    print(
        f"ARCanonicalRelJ-v2 ({n_params/1e6:.2f}M active params | rel_v2={args.rel_v2} | "
        f"sim_target={args.use_sim_target} super={args.super_mult}x | {ws_tag}) | "
        f"v1_replay={len(train_items)}, new_real_funcs={len(new_keys)}, val={len(val_items)} [{time.time()-t0:.1f}s]",
        flush=True,
    )

    opt = build_ar_optimizer(model, enc_lr=args.enc_lr, dec_lr=args.dec_lr, wd=args.wd)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.rounds, eta_min=1.5e-5)
    weak_bank = SimilarityWeaknessBank(capacity=1024, dim=160, device=device)

    def _sel(vm: dict) -> float:
        return 0.35 * vm["val_span_k1"] + 0.30 * vm["val_single_k1"] + 0.35 * vm["val_ins_exact_tf"]

    vm0 = eval_ar_val(model, val_items, device)
    best_score = _sel(vm0)
    best_round = 0
    ckpt_path = out_dir / "ar_v2_best.pt"
    torch.save(model.state_dict(), ckpt_path)
    print(
        f"  [R0 init] VAL span_k1={100*vm0['val_span_k1']:.2f}% (k6={100*vm0['val_span_k6']:.2f}%) "
        f"single={100*vm0['val_single_k1']:.2f}% ins_exact_tf={100*vm0['val_ins_exact_tf']:.2f}% ar_loss={vm0['val_ar_loss']:.3f}",
        flush=True,
    )

    round_logs = [{"round": 0, **vm0}]
    total_new_tasks = 0
    total_new_funcs_used = 0
    cursor = args.start_cursor % max(1, len(new_keys))

    def _harvest_and_featurize(chunk_keys: set[tuple[str, str]], rnd_idx: int) -> tuple[list[dict], float]:
        t_h = time.time()
        raw_new, _h_stats = harvest_round_counterfactuals(
            new_idx, chunk_keys, forbidden_sigs=val_sigs, seed=20285000 + rnd_idx * 997, max_workers=args.workers,
        )
        local_d, local_b, local_t = {}, {}, {}
        out_items = []
        while raw_new:
            t = raw_new.pop()
            it = build_k1_v3_feature(t, dec, local_d, local_b, local_t, keep_task=False, include_rel_v2=args.rel_v2)
            if it["representable"]:
                if args.rel_v2:
                    it.pop("j_ce", None)
                out_items.append(it)
        del raw_new
        return out_items, time.time() - t_h

    def _next_chunk() -> set[tuple[str, str]]:
        nonlocal cursor
        if cursor >= len(new_keys):
            rng.shuffle(new_keys)
            cursor = 0
        ck = set(new_keys[cursor : cursor + args.funcs_per_round])
        cursor += len(ck)
        return ck

    # Optional async prefetch (disabled by default to keep peak WSL RAM low)
    with ThreadPoolExecutor(max_workers=1) as prefetch_pool:
        cur_chunk = _next_chunk()
        cur_future = prefetch_pool.submit(_harvest_and_featurize, cur_chunk, 1) if args.prefetch else None

        for rnd in range(1, args.rounds + 1):
            t_r = time.time()
            if args.prefetch and cur_future is not None:
                new_items, h_sec = cur_future.result()
                total_new_funcs_used += len(cur_chunk)
                if rnd < args.rounds:
                    cur_chunk = _next_chunk()
                    cur_future = prefetch_pool.submit(_harvest_and_featurize, cur_chunk, rnd + 1)
            else:
                if rnd > 1:
                    cur_chunk = _next_chunk()
                new_items, h_sec = _harvest_and_featurize(cur_chunk, rnd)
                total_new_funcs_used += len(cur_chunk)
            total_new_tasks += len(new_items)

            replay_slice = rng.sample(train_items, min(args.replay_size, len(train_items)))
            ep_pool = new_items + replay_slice
            t_gpu0 = time.time()
            model.train()

            super_bs = args.batch_size * (args.super_mult if args.use_sim_target else 1)
            batches = build_length_bucketed_family_batches(ep_pool, super_bs, rng)

            tr_span_ok = tr_span_n = 0
            tr_loss = 0.0
            nb = 0
            n_triaged = 0
            n_trained = 0
            n_bank_adds = 0
            avg_max_l = 0.0
            avg_max_k = 0.0

            for batch_items in batches:
                if len(batch_items) < 4:
                    continue

                # Step 1: Optional cheap encoder-only similarity-guided weakness triage (no backward!)
                if args.use_sim_target and len(batch_items) > args.batch_size:
                    n_triaged += len(batch_items)
                    with torch.no_grad():
                        sb = collate_canon_batch_v3(batch_items, device, trim_pad=True)
                        with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                            enc_s = model.encode(sb)
                        B_s = sb["site_target"].size(0)
                        flat_s = enc_s["span_logits"].reshape(B_s, -1).float()
                        tgt_s = sb["site_target"] * 2 + sb["mode_target"]
                        span_l_s = F.cross_entropy(flat_s, tgt_s, reduction="none")
                        sim_w = weak_bank.max_similarity(enc_s["z_eff"], model.cross_rel)
                        prio = (
                            span_l_s.clamp(max=5.0)
                            + args.sim_weight * F.relu(sim_w - 0.5)
                        )
                        # Always keep 100% of INSERT tasks (encoder span_loss doesn't capture AR decoder
                        # hardness!) and apply similarity + span_loss triage strictly to SINGLE tasks.
                        is_ins = (sb["mode_target"] == 0)
                        ins_idx = torch.nonzero(is_ins, as_tuple=False).squeeze(-1).tolist()
                        sng_idx = torch.nonzero(~is_ins, as_tuple=False).squeeze(-1).tolist()
                        k_keep = args.batch_size
                        if len(ins_idx) >= k_keep:
                            sel_idx = ins_idx[:k_keep]
                        else:
                            rem_k = k_keep - len(ins_idx)
                            if len(sng_idx) <= rem_k:
                                sel_idx = ins_idx + sng_idx
                            else:
                                k_rand = max(2, int(round(rem_k * args.random_floor)))
                                k_top = max(0, rem_k - k_rand)
                                sng_prio = prio[sng_idx]
                                top_local = sng_prio.topk(k_top).indices.tolist() if k_top > 0 else []
                                top_global = [sng_idx[i] for i in top_local]
                                top_set = set(top_global)
                                rem_sng = [i for i in sng_idx if i not in top_set]
                                rand_global = rng.sample(rem_sng, min(k_rand, len(rem_sng)))
                                sel_idx = ins_idx + top_global + rand_global
                        sel_items = [batch_items[i] for i in sel_idx]
                else:
                    sel_items = batch_items
                    n_triaged += len(batch_items)

                n_trained += len(sel_items)
                batch = permute_canon_batch_v3_gpu(collate_canon_batch_v3(sel_items, device, trim_pad=True))
                avg_max_l += float(batch["draft_ids"].size(1))
                avg_max_k += float(batch["eff_feats"].size(1))

                B = batch["site_target"].size(0)
                in_ids, tgt_ids, mask = prepare_ar_targets(batch["out_target"], batch["len_target"])

                opt.zero_grad(set_to_none=True)
                with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                    enc = model.encode(batch)
                    flat_span = enc["span_logits"].reshape(B, -1)
                    span_tgt = batch["site_target"] * 2 + batch["mode_target"]
                    span_loss_vec = F.cross_entropy(flat_span.float(), span_tgt, reduction="none")
                    span_loss = span_loss_vec.mean()

                    logits, z_edit = model.ar_dec(enc, batch["site_target"], batch["mode_target"], in_ids)
                    ar_loss = F.cross_entropy(logits[mask].float(), tgt_ids[mask])

                    cr_loss, _ = model.cross_rel.forward_loss(
                        z_edit.float(), enc["z_eff"].float(), enc["z_draft"].float(),
                        batch["draft_gids"], batch["bit_gids"], batch["tok_gids"],
                    )
                    loss = span_loss + 1.2 * ar_loss + 0.25 * cr_loss

                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                opt.step()

                if args.use_sim_target:
                    with torch.no_grad():
                        span_wrong = (flat_span.argmax(dim=-1) != span_tgt)
                        tok_loss_mat = F.cross_entropy(
                            logits.float().reshape(-1, logits.size(-1)),
                            tgt_ids.reshape(-1),
                            reduction="none",
                        ).view(B, -1)
                        tok_cnt = mask.float().sum(dim=1).clamp(min=1.0)
                        ar_loss_vec = (tok_loss_mat * mask.float()).sum(dim=1) / tok_cnt
                        per_ex_loss = span_loss_vec.detach() + 1.2 * ar_loss_vec.detach()
                        tok_wrong = ((logits.argmax(dim=-1) != tgt_ids) & mask).any(dim=1)
                        n_bank_adds += weak_bank.update(enc["z_eff"].detach(), model.cross_rel, per_ex_loss, span_wrong | tok_wrong)

                tr_span_ok += int((flat_span.argmax(dim=-1) == span_tgt).sum().item())
                tr_span_n += B
                tr_loss += float(ar_loss.item())
                nb += 1

            sched.step()
            gpu_sec = time.time() - t_gpu0
            n_new = len(new_items)
            del new_items, replay_slice, ep_pool
            gc.collect()
            torch.cuda.empty_cache()

            vm = eval_ar_val(model, val_items, device)
            sc = _sel(vm)
            mark = ""
            if sc > best_score:
                best_score = sc
                best_round = rnd
                torch.save(model.state_dict(), ckpt_path)
                mark = " *BEST*"
            if args.save_every > 0 and rnd % args.save_every == 0:
                torch.save(model.state_dict(), out_dir / f"ar_v2_r{rnd}.pt")
            gate_val = float(model.mid_bridge_gate.item()) if hasattr(model, "mid_bridge_gate") else 0.0
            row = {
                "round": rnd,
                "new_tasks": n_new,
                "triaged": n_triaged,
                "trained": n_trained,
                "bank_size": weak_bank.size,
                "bank_adds": n_bank_adds,
                "avg_max_l": avg_max_l / max(1, nb),
                "avg_max_k": avg_max_k / max(1, nb),
                "mid_gate": gate_val,
                "harvest_s": round(h_sec, 1),
                "gpu_s": round(gpu_sec, 1),
                "tr_span": tr_span_ok / max(1, tr_span_n),
                "tr_ar_loss": tr_loss / max(1, nb),
                **vm,
            }
            round_logs.append(row)
            print(
                f"  [R{rnd}/{args.rounds}] new={n_new} trained={n_trained}/{n_triaged} bank={weak_bank.size} "
                f"pad=({row['avg_max_l']:.0f},{row['avg_max_k']:.0f}) gate={gate_val:+.3f} | "
                f"tr_span={100*row['tr_span']:5.1f}% tr_loss={row['tr_ar_loss']:.3f} | "
                f"VAL span_k1={100*vm['val_span_k1']:5.2f}% (k6={100*vm['val_span_k6']:5.2f}%) "
                f"single={100*vm['val_single_k1']:5.2f}% ins_tf={100*vm['val_ins_exact_tf']:.2f}% "
                f"ar_loss={vm['val_ar_loss']:.3f} [h={h_sec:.1f}s g={gpu_sec:.1f}s tot={time.time()-t_r:.1f}s]{mark}",
                flush=True,
            )

    del train_items, new_idx, new_keys
    gc.collect()
    torch.cuda.empty_cache()

    print(
        f"\n--- Grading BEST AR-v2 (R{best_round}, {n_params/1e6:.2f}M params, "
        f"new_funcs={total_new_funcs_used}, new_real_tasks={total_new_tasks}) ---",
        flush=True,
    )
    model.load_state_dict(torch.load(ckpt_path, map_location=device, weights_only=True), strict=True)
    model.eval()

    gcc_std = grade_gcc_ar(model, val_items, device, max_k=16, enable_pass2=True, max_workers=args.workers, with_lifter=False)
    print(
        f"  => BENCHMARK A (Standalone AR-v2 R{best_round}) REAL GCC ZERO-SHOT:\n"
        f"     ALL k1={100*gcc_std['all_k1']:.1f}% k4={100*gcc_std['all_k4']:.1f}% k16={100*gcc_std['all_k16']:.1f}% P1+P2={100*gcc_std['all_p1p2']:.1f}% | "
        f"SINGLE k1={100*gcc_std['single_k1']:.1f}% k4={100*gcc_std['single_k4']:.1f}% k16={100*gcc_std['single_k16']:.1f}% | "
        f"INSERT k1={100*gcc_std['insert_k1']:.1f}% k4={100*gcc_std['insert_k4']:.1f}% k16={100*gcc_std['insert_k16']:.1f}% P1+P2={100*gcc_std['insert_p1p2']:.1f}%",
        flush=True,
    )
    for k, m in gcc_std["by_kind"].items():
        print(f"     {k:8s} (n={m['n']:3d}): k1={100*m['k1']:5.1f}%  k4={100*m['k4']:5.1f}%  k16={100*m['k16']:5.1f}%  P1+P2={100*m['p1p2']:5.1f}%", flush=True)

    gcc_hyb = grade_gcc_ar(model, [x for x in val_items if x["task"].kind == "insert"], device, max_k=16, enable_pass2=True, max_workers=args.workers, with_lifter=True)
    print(
        f"  => BENCHMARK A (AR-v2 R{best_round} + expr_lifter HYBRID, 220 inserts): "
        f"K1={100*gcc_hyb['insert_k1']:.1f}% K4={100*gcc_hyb['insert_k4']:.1f}% K16={100*gcc_hyb['insert_k16']:.1f}% "
        f"P1+P2={100*gcc_hyb['insert_p1p2']:.1f}% | winners={gcc_hyb['insert_winners']}",
        flush=True,
    )

    bench_b = grade_ar_hybrid_bench_b(model, val_scratch_cases[:120], dec, device, max_workers=args.workers)
    print(
        f"  => BENCHMARK B (120 Empty-Body From-Scratch — HYBRID AR-v2 R{best_round} + Lifter, beam=3):\n"
        f"     MATCHED = {bench_b['matched']}/{bench_b['n']} ({100*bench_b['rate']:.1f}%) | "
        f"lifter_step1={bench_b['lifter_step1']} | by_nstmts={bench_b['by_nstmts']} [{bench_b['elapsed_s']}s]",
        flush=True,
    )

    bench_c = grade_ar_hybrid_sbk2(model, dec, device)
    print(
        f"  => BENCHMARK C (42 Real-N64 SBK2 Misses — HYBRID AR-v2 R{best_round} + Lifter):\n"
        f"     P1={bench_c['solved_p1']}/{bench_c['n']} | P1+P2={bench_c['solved_p2']}/{bench_c['n']} | "
        f"Improved={bench_c['improved']}/{bench_c['n']} [{bench_c['elapsed_s']}s]",
        flush=True,
    )
    for nm, how, desc in bench_c["hits"]:
        print(f"       MATCH {nm} [{how}]: {desc}", flush=True)

    res_path = out_dir / "ar_v2_results.json"
    res_path.write_text(
        json.dumps(
            {
                "n_params": n_params,
                "rel_v2": args.rel_v2,
                "use_sim_target": args.use_sim_target,
                "best_round": best_round,
                "total_new_funcs_used": total_new_funcs_used,
                "total_new_tasks": total_new_tasks,
                "round_logs": round_logs,
                "bench_a_standalone": gcc_std,
                "bench_a_hybrid_insert": gcc_hyb,
                "bench_b_scratch": bench_b,
                "bench_c_sbk2": bench_c,
            },
            indent=2,
        ),
        encoding="utf8",
    )
    print(f"\nSaved full AR-v2 results to {res_path}", flush=True)


if __name__ == "__main__":
    main()
