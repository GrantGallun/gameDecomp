"""Controlled Single-Variable A/B: `ARCanonicalRelJ` (Exact same 8.0M encoder + Causal AR Decoder).

Matches `train_eval_moldable.py` 1-for-1 (same 53.3k cached train tasks, same 12 epochs, same
`k1v4-stream` encoder warm-start, ALL 165/112/24 features & `mode_head` untouched — zero
confounding changes!). Only the decoder changes: 4-layer causal AR + exact batched beam search.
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
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
for _p in (REPO_ROOT, _RELJ_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from eval.bitfish.ar_decoder import ARCanonicalRelJ  # noqa: E402
from eval.bitfish.canon_data import UnifiedTask  # noqa: E402
from eval.bitfish.canon_model_v3 import (  # noqa: E402
    collate_canon_batch_v3,
    permute_canon_batch_v3_gpu,
)
from eval.bitfish.canonical_v3 import CanonicalTableV3, EOS_ID_V3, PAD_ID_V3  # noqa: E402
from eval.bitfish.construct_curriculum import ScratchEvalCase  # noqa: E402
from eval.bitfish.effect_graph import (  # noqa: E402
    ProbeBitDecoder,
    build_effect_graph_diff,
    normalize_corpus_relocs,
    normalize_corpus_words,
)
from eval.bitfish.expr_lifter import lift_insert_candidates  # noqa: E402
from eval.bitfish.realc_permuter import compile_unit_with_linemap  # noqa: E402
from eval.bitfish.train_eval_canon import build_family_batches  # noqa: E402
from eval.bitfish.train_eval_k1 import apply_canonical_edit, build_k1_v3_feature  # noqa: E402

RAW_BASE_CACHE = Path("/home/grant/decomp/bitfish-cache/canon_full_v3.pt")
RAW_CONSTRUCT_CACHE = Path("/home/grant/decomp/bitfish-cache/construct_raw_v1.pt")


def build_ar_optimizer(model: ARCanonicalRelJ, enc_lr: float, dec_lr: float, wd: float) -> torch.optim.AdamW:
    enc_d, enc_nd, dec_d, dec_nd, bias_gate_p = [], [], [], [], []
    for name, p in model.named_parameters():
        if not p.requires_grad:
            continue
        # Relational attention bias matrices & residual gates get zero weight decay and 20x LR
        # so multi-head specialization (j_w, dag_w, eff_bias_w, mid_bridge_gate) actually wakes up!
        if name == "mid_bridge_gate" or name.endswith((".j_w", ".dag_w", ".eff_bias_w")):
            bias_gate_p.append(p)
            continue
        is_dec = name.startswith("ar_dec.")
        is_nd = (p.ndim < 2 or "ln" in name.lower() or "norm" in name.lower() or "emb" in name.lower() or "logit_scale" in name)
        if is_dec:
            (dec_nd if is_nd else dec_d).append(p)
        else:
            (enc_nd if is_nd else enc_d).append(p)
    groups = [
        {"params": enc_d, "lr": enc_lr, "weight_decay": wd},
        {"params": enc_nd, "lr": enc_lr, "weight_decay": 0.0},
        {"params": dec_d, "lr": dec_lr, "weight_decay": wd},
        {"params": dec_nd, "lr": dec_lr, "weight_decay": 0.0},
    ]
    if bias_gate_p:
        groups.append({"params": bias_gate_p, "lr": enc_lr * 20.0, "weight_decay": 0.0})
    return torch.optim.AdamW(groups)


def prepare_ar_targets(out_target: torch.Tensor, len_target: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """Build shifted input `[BOS, t_0..t_{L-1}]`, target `[t_0..t_{L-1}, EOS]`, and boolean mask `[B, T]`."""
    B, T_max = out_target.shape
    dev = out_target.device
    max_l = int(len_target.max().item())
    T = min(max_l + 1, T_max)
    bos = torch.full((B, 1), PAD_ID_V3, dtype=torch.long, device=dev)
    in_ids = torch.cat([bos, out_target[:, : T - 1]], dim=1) if T > 1 else bos
    tgt_ids = torch.full((B, T), EOS_ID_V3, dtype=torch.long, device=dev)
    mask = torch.zeros((B, T), dtype=torch.bool, device=dev)
    for bi in range(B):
        L = min(int(len_target[bi].item()), T - 1)
        if L > 0:
            tgt_ids[bi, :L] = out_target[bi, :L]
        tgt_ids[bi, L] = EOS_ID_V3
        mask[bi, : L + 1] = True
    return in_ids, tgt_ids, mask


@torch.no_grad()
def eval_ar_val(model: ARCanonicalRelJ, val_items: list[dict], device: torch.device) -> dict:
    model.eval()
    rep = [x for x in val_items if x["representable"]]
    span_k1 = span_k6 = span_n = 0
    s_ok = s_n = 0
    ins_exact = ins_n = 0
    loss_sum = 0.0
    nb = 0

    for i in range(0, len(rep), 32):
        batch = collate_canon_batch_v3(rep[i : i + 32], device)
        B = batch["site_target"].size(0)
        in_ids, tgt_ids, mask = prepare_ar_targets(batch["out_target"], batch["len_target"])
        with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
            enc = model.encode(batch)
            flat_span = enc["span_logits"].reshape(B, -1)
            span_tgt = batch["site_target"] * 2 + batch["mode_target"]
            logits, _ = model.ar_dec(enc, batch["site_target"], batch["mode_target"], in_ids)
            ar_loss = F.cross_entropy(logits[mask].float(), tgt_ids[mask])

        loss_sum += float(ar_loss.item())
        nb += 1

        top6 = flat_span.topk(min(6, flat_span.size(1)), dim=-1).indices
        span_k1 += int((top6[:, 0] == span_tgt).sum().item())
        span_k6 += int((top6 == span_tgt.unsqueeze(1)).any(dim=1).sum().item())
        span_n += B

        # Single-token oracle K1
        s_m = (batch["mode_target"] == 1)
        if s_m.any():
            lp_s = logits[s_m, 0].clone()
            lp_s[:, EOS_ID_V3] = -1e4
            s_ok += int((lp_s.argmax(dim=-1) == tgt_ids[s_m, 0]).sum().item())
            s_n += int(s_m.sum().item())

        # Greedy AR exact match on all inserts (oracle site!)
        pred_t = logits.argmax(dim=-1)
        for bi in range(B):
            if int(batch["mode_target"][bi].item()) == 0:
                ins_n += 1
                L = int(batch["len_target"][bi].item())
                if L + 1 <= pred_t.size(1) and bool((pred_t[bi, : L + 1] == tgt_ids[bi, : L + 1]).all().item()):
                    ins_exact += 1

    return {
        "val_span_k1": span_k1 / max(1, span_n),
        "val_span_k6": span_k6 / max(1, span_n),
        "val_single_k1": s_ok / max(1, s_n),
        "val_ins_exact_tf": ins_exact / max(1, ins_n),
        "val_ar_loss": loss_sum / max(1, nb),
    }


@torch.inference_mode()
def grade_gcc_ar(
    model: ARCanonicalRelJ,
    val_items: list[dict],
    device: torch.device,
    max_k: int = 16,
    enable_pass2: bool = True,
    max_workers: int = 10,
    with_lifter: bool = False,
) -> dict:
    model.eval()
    dec = ProbeBitDecoder()
    per_kind: Counter[str] = Counter()
    hit_k1: Counter[str] = Counter()
    hit_k4: Counter[str] = Counter()
    hit_k16: Counter[str] = Counter()
    hit_p2: Counter[str] = Counter()
    winners: Counter[str] = Counter()

    jobs = []
    for idx, item in enumerate(val_items):
        t: UnifiedTask = item["task"]
        per_kind[t.kind] += 1
        batch = collate_canon_batch_v3([item], device)
        with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
            enc = model.encode(batch)
            raw = model.propose_edits_ar(enc, 0, top_spans=6, cands_per_replace=4, beam_size=5, max_out_toks=24)
        tbl: CanonicalTableV3 = item["table"]
        n_cands = []
        seen = {t.draft_src}
        for _sc, si, mi, cids in raw:
            src = apply_canonical_edit(t.draft_src, si, mi, tbl.decode_ids(cids))
            if src and src not in seen:
                seen.add(src)
                n_cands.append(("neural", src))
                if len(n_cands) >= max_k:
                    break

        if with_lifter and t.kind == "insert":
            eg = t.eg
            if eg is None or len(eg.nodes) >= 24:
                eg = build_effect_graph_diff(t.draft_words, t.draft_relocs, t.target_words, t.target_relocs, decoder=dec, max_nodes=64)
            lc = lift_insert_candidates(
                draft_src=t.draft_src, draft_words=t.draft_words, draft_relocs=t.draft_relocs,
                target_words=t.target_words, target_relocs=t.target_relocs,
                draft_line_to_asm=t.draft_line_to_asm, field_offsets=t.field_offsets,
                field_sizes=t.field_sizes, context_c=t.context_c, eg=eg,
                target_rodata=t.target_rodata, max_candidates=4,
            )
            merged = []
            sm = {t.draft_src}
            ni = li = 0
            for p in (["N", "L", "N", "L", "N", "N", "L", "L"] + ["N"] * 16):
                if len(merged) >= max_k:
                    break
                if p == "N" and ni < len(n_cands):
                    s = n_cands[ni][1]; ni += 1
                    if s not in sm:
                        sm.add(s); merged.append(("neural", s))
                elif p == "L" and li < len(lc):
                    s = lc[li][1]; li += 1
                    if s not in sm:
                        sm.add(s); merged.append(("lifter", s))
            while len(merged) < max_k and ni < len(n_cands):
                s = n_cands[ni][1]; ni += 1
                if s not in sm:
                    sm.add(s); merged.append(("neural", s))
            jobs.append((idx, t, merged))
        else:
            jobs.append((idx, t, n_cands))

    near_misses = []
    with tempfile.TemporaryDirectory(prefix="ar_gcc_") as td, ThreadPoolExecutor(max_workers=max_workers) as pool:
        work_p = Path(td)

        def eval_p1(entry):
            idx, t, cands = entry
            base_eg = build_effect_graph_diff(t.draft_words, t.draft_relocs, t.target_words, t.target_relocs, decoder=dec, max_nodes=48)
            best_dist = base_eg.fovea.distance_tuple()
            best_src = None
            for ri, (tag, src) in enumerate(cands, start=1):
                elf, _ = compile_unit_with_linemap(t.recipe, t.context_c, src, t.function, work_p, f"p1_{idx}_{ri}", with_lines=False)
                if elf is None:
                    continue
                if elf["byte_sig"] == t.target_sig:
                    return idx, t.kind, ri, tag, None
                if enable_pass2:
                    cw = normalize_corpus_words(elf["words"])
                    cr = normalize_corpus_relocs(elf["relocs"])
                    nd = build_effect_graph_diff(cw, cr, t.target_words, t.target_relocs, decoder=dec, max_nodes=48).fovea.distance_tuple()
                    if nd < best_dist:
                        best_dist = nd
                        best_src = src
            return idx, t.kind, 0, "", best_src

        for idx, kind, rank, tag, best_src in pool.map(eval_p1, jobs):
            if rank > 0:
                if rank == 1:
                    hit_k1[kind] += 1
                if rank <= 4:
                    hit_k4[kind] += 1
                hit_k16[kind] += 1
                hit_p2[kind] += 1
                if kind == "insert":
                    winners[tag] += 1
            elif best_src is not None:
                near_misses.append((idx, val_items[idx]["task"], best_src))

        if enable_pass2 and near_misses:
            p2_jobs = []
            for idx, orig_t, near_src in near_misses:
                ne, nl = compile_unit_with_linemap(orig_t.recipe, orig_t.context_c, near_src, orig_t.function, work_p, f"p2g_{idx}", with_lines=True)
                if ne is None:
                    continue
                p2_t = UnifiedTask(
                    task_id=f"p2_{idx}", split="val",
                    project=orig_t.project, function=orig_t.function, recipe=orig_t.recipe, kind=orig_t.kind,
                    context_c=orig_t.context_c, draft_src=near_src, target_src=orig_t.target_src,
                    site_idx=0, edit_mode=0, target_tokens=[],
                    draft_words=normalize_corpus_words(ne["words"]), draft_relocs=normalize_corpus_relocs(ne["relocs"]),
                    target_words=orig_t.target_words, target_relocs=orig_t.target_relocs,
                    draft_sig=ne["byte_sig"], target_sig=orig_t.target_sig,
                    group_draft_key="", group_bit_key="", family_key="",
                    draft_line_to_asm=nl, field_offsets=orig_t.field_offsets, field_sizes=orig_t.field_sizes,
                    draft_rodata=ne.get("rodata") or [], target_rodata=orig_t.target_rodata,
                )
                it2 = build_k1_v3_feature(
                    p2_t, dec, {}, {}, {}, keep_task=True,
                    include_rel_v2=(getattr(model, "n_rel_channels", 1) > 1),
                )
                b2 = collate_canon_batch_v3([it2], device, trim_pad=True)
                with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                    e2 = model.encode(b2)
                    r2 = model.propose_edits_ar(e2, 0, top_spans=6, cands_per_replace=4, beam_size=4, max_out_toks=24)
                tbl2: CanonicalTableV3 = it2["table"]
                seen2 = {near_src}
                cs = []
                for _sc, si, mi, cids in r2:
                    s = apply_canonical_edit(near_src, si, mi, tbl2.decode_ids(cids))
                    if s and s not in seen2:
                        seen2.add(s); cs.append(s)
                        if len(cs) >= 8:
                            break
                p2_jobs.append((idx, orig_t, cs))

            def eval_p2(entry):
                idx, orig_t, cs = entry
                for ri, s in enumerate(cs, start=1):
                    elf, _ = compile_unit_with_linemap(orig_t.recipe, orig_t.context_c, s, orig_t.function, work_p, f"p2_{idx}_{ri}", with_lines=False)
                    if elf and elf["byte_sig"] == orig_t.target_sig:
                        return orig_t.kind, True
                return orig_t.kind, False

            for kind, ok in pool.map(eval_p2, p2_jobs):
                if ok:
                    hit_p2[kind] += 1

    tot = sum(per_kind.values())
    s_kinds = [k for k in per_kind if k != "insert"]
    s_tot = sum(per_kind[k] for k in s_kinds)
    i_tot = per_kind["insert"]
    return {
        "n_val": tot,
        "all_k1": sum(hit_k1.values()) / max(1, tot),
        "all_k4": sum(hit_k4.values()) / max(1, tot),
        "all_k16": sum(hit_k16.values()) / max(1, tot),
        "all_p1p2": sum(hit_p2.values()) / max(1, tot),
        "single_k1": sum(hit_k1[k] for k in s_kinds) / max(1, s_tot),
        "single_k4": sum(hit_k4[k] for k in s_kinds) / max(1, s_tot),
        "single_k16": sum(hit_k16[k] for k in s_kinds) / max(1, s_tot),
        "insert_k1": hit_k1["insert"] / max(1, i_tot),
        "insert_k4": hit_k4["insert"] / max(1, i_tot),
        "insert_k16": hit_k16["insert"] / max(1, i_tot),
        "insert_p1p2": hit_p2["insert"] / max(1, i_tot),
        "insert_winners": dict(winners),
        "by_kind": {
            k: {
                "n": per_kind[k],
                "k1": hit_k1[k] / max(1, per_kind[k]),
                "k4": hit_k4[k] / max(1, per_kind[k]),
                "k16": hit_k16[k] / max(1, per_kind[k]),
                "p1p2": hit_p2[k] / max(1, per_kind[k]),
            }
            for k in sorted(per_kind)
        },
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--init-encoder", type=str, default=str(REPO_ROOT / ".cache/bitfish-k1v4-stream-20261216/k1_v3_stream_best.pt"))
    ap.add_argument("--epochs", type=int, default=12)
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--enc-lr", type=float, default=1.0e-4)
    ap.add_argument("--dec-lr", type=float, default=6.0e-4)
    ap.add_argument("--wd", type=float, default=0.05)
    ap.add_argument("--dropout", type=float, default=0.14)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--out-dir", type=str, default=str(REPO_ROOT / ".cache/bitfish-ar-v1-20261217"))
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
    del rc

    dec = ProbeBitDecoder()
    d_map, b_map, t_map = {}, {}, {}
    val_items = [build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=True) for t in val_tasks]
    all_raw = base_train + con_train
    del base_train, con_train
    gc.collect()

    train_items = []
    for t in all_raw:
        it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
        if it["representable"]:
            train_items.append(it)
    del all_raw
    gc.collect()

    model = ARCanonicalRelJ(d_model=288, n_heads=8, dropout=args.dropout).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    loaded, missing = model.load_encoder_warmstart(args.init_encoder, device)
    print(
        f"ARCanonicalRelJ ({n_params/1e6:.2f}M active params) | encoder warmstart loaded={loaded}, missing={missing} | "
        f"train={len(train_items)}, val={len(val_items)} [{time.time()-t0:.1f}s]",
        flush=True,
    )

    opt = build_ar_optimizer(model, enc_lr=args.enc_lr, dec_lr=args.dec_lr, wd=args.wd)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.epochs, eta_min=1.5e-5)

    rng = random.Random(20261217)
    best_score = -1.0
    best_ep = 0
    ckpt_path = out_dir / "ar_v1_best.pt"
    history = []

    for ep in range(1, args.epochs + 1):
        model.train()
        batches = build_family_batches(train_items, args.batch_size, rng)
        tr_span_ok = tr_span_n = 0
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

            tr_span_ok += int((flat_span.argmax(dim=-1) == span_tgt).sum().item())
            tr_span_n += B
            tr_loss += float(ar_loss.item())
            nb += 1

        sched.step()
        if ep == 1 or ep % 2 == 0 or ep == args.epochs:
            vm = eval_ar_val(model, val_items, device)
            sel = 0.35 * vm["val_span_k1"] + 0.30 * vm["val_single_k1"] + 0.35 * vm["val_ins_exact_tf"]
            mark = ""
            if sel > best_score:
                best_score = sel
                best_ep = ep
                torch.save(model.state_dict(), ckpt_path)
                mark = " *BEST*"
            row = {"ep": ep, "tr_span": tr_span_ok / max(1, tr_span_n), "tr_ar_loss": tr_loss / max(1, nb), **vm}
            history.append(row)
            print(
                f"  [ep {ep:02d}/{args.epochs}] tr_span={100*row['tr_span']:5.1f}% tr_loss={row['tr_ar_loss']:.3f} | "
                f"VAL span_k1={100*vm['val_span_k1']:5.2f}% (k6={100*vm['val_span_k6']:5.2f}%) "
                f"single={100*vm['val_single_k1']:5.2f}% ins_exact_tf={100*vm['val_ins_exact_tf']:5.2f}% "
                f"ar_loss={vm['val_ar_loss']:.3f} [{time.time()-t0:.1f}s]{mark}",
                flush=True,
            )

    del train_items
    gc.collect()
    torch.cuda.empty_cache()

    print(f"\n--- Grading BEST ARCanonicalRelJ (ep {best_ep}) on 618 unseen-repo tasks with real KMC GCC ---", flush=True)
    model.load_state_dict(torch.load(ckpt_path, map_location=device, weights_only=True), strict=True)
    gcc_std = grade_gcc_ar(model, val_items, device, max_k=16, enable_pass2=True, max_workers=args.workers, with_lifter=False)
    print(
        f"  => AR v1 (Standalone, ep {best_ep}) REAL GCC ZERO-SHOT:\n"
        f"     ALL k1={100*gcc_std['all_k1']:.1f}% k4={100*gcc_std['all_k4']:.1f}% k16={100*gcc_std['all_k16']:.1f}% P1+P2={100*gcc_std['all_p1p2']:.1f}% | "
        f"SINGLE k1={100*gcc_std['single_k1']:.1f}% k4={100*gcc_std['single_k4']:.1f}% k16={100*gcc_std['single_k16']:.1f}% | "
        f"INSERT k1={100*gcc_std['insert_k1']:.1f}% k4={100*gcc_std['insert_k4']:.1f}% k16={100*gcc_std['insert_k16']:.1f}% P1+P2={100*gcc_std['insert_p1p2']:.1f}%",
        flush=True,
    )
    for k, m in gcc_std["by_kind"].items():
        print(f"     {k:8s} (n={m['n']:3d}): k1={100*m['k1']:5.1f}%  k4={100*m['k4']:5.1f}%  k16={100*m['k16']:5.1f}%  P1+P2={100*m['p1p2']:5.1f}%", flush=True)

    gcc_hyb = grade_gcc_ar(model, [x for x in val_items if x["task"].kind == "insert"], device, max_k=16, enable_pass2=True, max_workers=args.workers, with_lifter=True)
    print(
        f"  => AR v1 + expr_lifter HYBRID (220 inserts): "
        f"K1={100*gcc_hyb['insert_k1']:.1f}% K4={100*gcc_hyb['insert_k4']:.1f}% K16={100*gcc_hyb['insert_k16']:.1f}% P1+P2={100*gcc_hyb['insert_p1p2']:.1f}% | winners={gcc_hyb['insert_winners']}",
        flush=True,
    )

    res_path = out_dir / "ar_v1_results.json"
    res_path.write_text(json.dumps({"best_ep": best_ep, "n_params": n_params, "history": history, "gcc_standalone": gcc_std, "gcc_hybrid_ins": gcc_hyb}, indent=2), encoding="utf8")
    print(f"Saved results to {res_path}", flush=True)


if __name__ == "__main__":
    main()
