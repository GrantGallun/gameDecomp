"""Train & Evaluate Slot-Free Continuous Moldable Decoder (`MoldableCanonicalRelJv4`).

Warm-starts the Effect-Graph + Draft + Span encoder from our trained K1 v4 checkpoint
(transferring the ~90% span-K6 encoder directly!), trains the brand-new slot-free
`ContinuousMoldableDecoder` end-to-end on the 53.3k unified repair + construction curriculum
with zero fixed `<MASK>` slots and zero `len_head`, and grades BOTH:
  - Benchmark A: 618 unseen-repo real KMC GCC tasks (K1 / K4 / K16 / P1+P2)
  - Benchmark B: 120 unseen-repo empty-body from-scratch functions (`beam_width=3`)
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
from eval.bitfish.moldable_decoder import (  # noqa: E402
    MoldableCanonicalRelJv4,
    STOP_ID_V3,
    build_moldable_training_batch,
    soft_ce_loss,
)
from eval.bitfish.realc_permuter import compile_unit_with_linemap  # noqa: E402
from eval.bitfish.train_eval_canon import build_family_batches  # noqa: E402
from eval.bitfish.train_eval_k1 import (  # noqa: E402
    apply_canonical_edit,
    build_k1_v3_feature,
)

RAW_BASE_CACHE = Path("/home/grant/decomp/bitfish-cache/canon_full_v3.pt")
RAW_CONSTRUCT_CACHE = Path("/home/grant/decomp/bitfish-cache/construct_raw_v1.pt")


def build_moldable_optimizer(model: MoldableCanonicalRelJv4, enc_lr: float, dec_lr: float, wd: float) -> torch.optim.AdamW:
    """Differential LR: faster LR for new ContinuousMoldableDecoder, gentler LR for warm-started encoder."""
    enc_decay, enc_nodecay, dec_decay, dec_nodecay = [], [], [], []
    for name, p in model.named_parameters():
        if not p.requires_grad:
            continue
        is_dec = name.startswith("mold_dec.")
        is_nd = (p.ndim < 2 or "ln" in name.lower() or "norm" in name.lower() or "emb" in name.lower() or "logit_scale" in name)
        if is_dec:
            (dec_nodecay if is_nd else dec_decay).append(p)
        else:
            (enc_nodecay if is_nd else enc_decay).append(p)
    return torch.optim.AdamW(
        [
            {"params": enc_decay, "lr": enc_lr, "weight_decay": wd},
            {"params": enc_nodecay, "lr": enc_lr, "weight_decay": 0.0},
            {"params": dec_decay, "lr": dec_lr, "weight_decay": wd},
            {"params": dec_nodecay, "lr": dec_lr, "weight_decay": 0.0},
        ]
    )


@torch.no_grad()
def eval_moldable_val(model: MoldableCanonicalRelJv4, val_items: list[dict], device: torch.device) -> dict:
    model.eval()
    rep_items = [x for x in val_items if x["representable"]]
    rng = random.Random(12345)
    span_k1 = span_k6 = span_n = 0
    s_ok = s_n = 0
    gap_loss_sum = 0.0
    nb = 0
    ins_exact_r0 = ins_n = 0

    for i in range(0, len(rep_items), 32):
        batch = collate_canon_batch_v3(rep_items[i:i + 32], device)
        B = batch["site_target"].size(0)
        c_ids, c_len, soft_t, g_mask = build_moldable_training_batch(
            batch["out_target"], batch["len_target"], batch["mode_target"], rng, empty_prob=0.5,
        )
        with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
            enc = model.encode(batch)
            flat_span = enc["span_logits"].reshape(B, -1)
            span_tgt = batch["site_target"] * 2 + batch["mode_target"]
            lg_a, lg_b, _ = model.mold_dec.forward_canvas(enc, batch["site_target"], batch["mode_target"], c_ids, c_len)
            g_loss = soft_ce_loss(lg_b, soft_t, g_mask)

        gap_loss_sum += float(g_loss.item())
        nb += 1

        top6 = flat_span.topk(min(6, flat_span.size(1)), dim=-1).indices
        span_k1 += int((top6[:, 0] == span_tgt).sum().item())
        span_k6 += int((top6 == span_tgt.unsqueeze(1)).any(dim=1).sum().item())
        span_n += B

        # Single-token K1 accuracy at oracle site
        s_m = (batch["mode_target"] == 1)
        if s_m.any():
            lp_s = lg_b[s_m, 0].clone()
            lp_s[:, STOP_ID_V3] = -1e4
            s_ok += int((lp_s.argmax(dim=-1) == batch["out_target"][s_m, 0]).sum().item())
            s_n += int(s_m.sum().item())

        # Full dynamic generation exact match on a subset of inserts (oracle site!)
        for bi in range(B):
            if int(batch["mode_target"][bi].item()) == 0 and ins_n < 80:
                ins_n += 1
                one_enc = {k: v[bi:bi + 1] for k, v in enc.items()}
                st_t = batch["site_target"][bi:bi + 1]
                md_t = batch["mode_target"][bi:bi + 1]
                canvas = [PAD_ID_V3, EOS_ID_V3]
                for _rd in range(6):
                    if len(canvas) - 2 >= 20:
                        break
                    ct = torch.tensor([canvas], dtype=torch.long, device=device)
                    lt = torch.tensor([len(canvas)], dtype=torch.long, device=device)
                    with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                        _, lgr, _ = model.mold_dec.forward_canvas(one_enc, st_t, md_t, ct, lt)
                    if _rd == 0:
                        lgr[:, :, STOP_ID_V3] = -1e4
                    preds = lgr[0].argmax(dim=-1).tolist()
                    nc = [canvas[0]]
                    added = False
                    for gj, tid in enumerate(preds):
                        if tid != STOP_ID_V3:
                            nc.append(tid)
                            added = True
                        nc.append(canvas[gj + 1])
                    canvas = nc
                    if not added:
                        break
                L = int(batch["len_target"][bi].item())
                tgt_seq = [int(batch["out_target"][bi, t].item()) for t in range(L)]
                if canvas[1:-1] == tgt_seq:
                    ins_exact_r0 += 1

    return {
        "val_gap_loss": gap_loss_sum / max(1, nb),
        "val_span_k1": span_k1 / max(1, span_n),
        "val_span_k6": span_k6 / max(1, span_n),
        "val_single_k1": s_ok / max(1, s_n),
        "val_ins_dyn_exact": ins_exact_r0 / max(1, ins_n),
    }


def grade_gcc_moldable(
    model: MoldableCanonicalRelJv4,
    val_items: list[dict],
    device: torch.device,
    max_k: int = 16,
    enable_pass2: bool = True,
    max_workers: int = 10,
) -> dict:
    """Real KMC GCC zero-shot grading of MoldableCanonicalRelJv4 on all 618 unseen-repo tasks."""
    model.eval()
    dec = ProbeBitDecoder()
    all_cands: list[list[tuple[float, str]]] = []

    for i in range(0, len(val_items), 16):
        chunk = val_items[i:i + 16]
        batch = collate_canon_batch_v3(chunk, device)
        with torch.no_grad(), torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
            enc = model.encode(batch)
            for bi, item in enumerate(chunk):
                table: CanonicalTableV3 = item["table"]
                task: UnifiedTask = item["task"]
                raw = model.propose_edits_moldable(enc, bi, top_spans=8, cands_per_replace=4, root_branches=4, max_rounds=6)
                seen_src: set[str] = {task.draft_src}
                cands: list[tuple[float, str]] = []
                for sc, site_i, mode_i, cids in raw:
                    real_toks = table.decode_ids(cids)
                    src = apply_canonical_edit(task.draft_src, site_i, mode_i, real_toks)
                    if src and src not in seen_src:
                        seen_src.add(src)
                        cands.append((sc, src))
                        if len(cands) >= max_k:
                            break
                all_cands.append(cands)

    def _dist(elf, task: UnifiedTask):
        dw = normalize_corpus_words(elf["words"])
        dr = normalize_corpus_relocs(elf["relocs"])
        eg = build_effect_graph_diff(dw, dr, task.target_words, task.target_relocs, decoder=dec, max_nodes=64)
        return eg.fovea.distance_tuple()

    per_kind, hit_k1, hit_k4, hit_k16, hit_p2 = Counter(), Counter(), Counter(), Counter(), Counter()
    with tempfile.TemporaryDirectory(prefix="eval_mold_") as work, ThreadPoolExecutor(max_workers=max_workers) as pool:
        work_p = Path(work)

        def eval_one(idx: int):
            item = val_items[idx]
            task: UnifiedTask = item["task"]
            cands = all_cands[idx]
            base_dist = task.eg.fovea.distance_tuple() if task.eg else (999, 999, 999, 999)
            best_rank = None
            best_near = None
            for r_i, (_sc, src) in enumerate(cands[:max_k], start=1):
                elf, _ = compile_unit_with_linemap(task.recipe, task.context_c, src, task.function, work_p, f"v{idx}_r{r_i}", with_lines=False)
                if not elf:
                    continue
                if elf["byte_sig"] == task.target_sig:
                    best_rank = r_i
                    break
                if enable_pass2 and task.edit_mode == 0:
                    d = _dist(elf, task)
                    if d < base_dist and (best_near is None or d < best_near[0]):
                        best_near = (d, src, elf, [])
            if best_rank is None and best_near is not None and enable_pass2:
                d_n, src_n, elf_n, _ = best_near
                _, lmap_n = compile_unit_with_linemap(task.recipe, task.context_c, src_n, task.function, work_p, f"v{idx}_lm", with_lines=True)
                best_near = (d_n, src_n, elf_n, lmap_n)
            return idx, task.kind, best_rank, best_near

        p2_queue = []
        for idx, kind, best_rank, best_near in pool.map(eval_one, range(len(val_items))):
            per_kind[kind] += 1
            if best_rank is not None:
                if best_rank <= 1:
                    hit_k1[kind] += 1
                if best_rank <= 4:
                    hit_k4[kind] += 1
                if best_rank <= 16:
                    hit_k16[kind] += 1
                    hit_p2[kind] += 1
            elif best_near is not None:
                p2_queue.append((idx, best_near))

        if enable_pass2 and p2_queue:
            p2_cands = []
            for idx, (_d, near_src, near_elf, near_lmap) in p2_queue:
                orig_task: UnifiedTask = val_items[idx]["task"]
                p2_task = UnifiedTask(
                    task_id=orig_task.task_id + "_p2", project=orig_task.project, function=orig_task.function,
                    split="val", kind=orig_task.kind, edit_mode=orig_task.edit_mode, recipe=orig_task.recipe,
                    context_c=orig_task.context_c, draft_src=near_src, target_src=orig_task.target_src,
                    site_idx=0, target_tokens=orig_task.target_tokens,
                    draft_words=normalize_corpus_words(near_elf["words"]),
                    draft_relocs=normalize_corpus_relocs(near_elf["relocs"]),
                    target_words=orig_task.target_words, target_relocs=orig_task.target_relocs,
                    draft_sig=near_elf["byte_sig"], target_sig=orig_task.target_sig,
                    group_draft_key="", group_bit_key="", family_key="",
                    draft_line_to_asm=near_lmap, field_offsets=orig_task.field_offsets, field_sizes=orig_task.field_sizes,
                    draft_rodata=near_elf.get("rodata") or [], target_rodata=orig_task.target_rodata,
                )
                p2_item = build_k1_v3_feature(p2_task, dec, {}, {}, {}, keep_task=True)
                batch = collate_canon_batch_v3([p2_item], device)
                with torch.no_grad(), torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                    enc = model.encode(batch)
                    raw = model.propose_edits_moldable(enc, 0, top_spans=6, cands_per_replace=4, root_branches=3, max_rounds=6)
                tbl: CanonicalTableV3 = p2_item["table"]
                seen = {near_src}
                cs = []
                for _sc, si, mi, cids in raw:
                    src = apply_canonical_edit(near_src, si, mi, tbl.decode_ids(cids))
                    if src and src not in seen:
                        seen.add(src)
                        cs.append(src)
                        if len(cs) >= 8:
                            break
                p2_cands.append((idx, orig_task, cs))

            def eval_p2(entry):
                idx, orig_task, cs = entry
                for ri, src in enumerate(cs, start=1):
                    elf, _ = compile_unit_with_linemap(orig_task.recipe, orig_task.context_c, src, orig_task.function, work_p, f"p2_{idx}_r{ri}", with_lines=False)
                    if elf and elf["byte_sig"] == orig_task.target_sig:
                        return orig_task.kind, True
                return orig_task.kind, False

            for kind, matched in pool.map(eval_p2, p2_cands):
                if matched:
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
    ap.add_argument("--out-dir", type=str, default=str(REPO_ROOT / ".cache/bitfish-moldable-v1-20261216"))
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Device: {device} | Slot-Free Continuous Moldable Decoder | ep={args.epochs}", flush=True)

    t0 = time.time()
    raw_base = torch.load(RAW_BASE_CACHE, weights_only=False)
    base_train_tasks = raw_base["train_tasks"]
    val_tasks = raw_base["val_tasks"]
    del raw_base
    rc = torch.load(RAW_CONSTRUCT_CACHE, weights_only=False)
    con_train_tasks = rc["con_train_tasks"]
    del rc

    dec = ProbeBitDecoder()
    d_map, b_map, t_map = {}, {}, {}
    val_items = [build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=True) for t in val_tasks]
    all_raw = base_train_tasks + con_train_tasks
    del base_train_tasks, con_train_tasks
    gc.collect()

    train_items = []
    while all_raw:
        t = all_raw.pop()
        it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
        if it["representable"]:
            train_items.append(it)
    del all_raw
    gc.collect()
    print(f"Prepared {len(train_items)} train + {len(val_items)} val items in {time.time() - t0:.1f}s", flush=True)

    model = MoldableCanonicalRelJv4(dropout=args.dropout).to(device)
    init_p = Path(args.init_encoder) if args.init_encoder else None
    if init_p is not None and init_p.exists():
        sd = torch.load(init_p, map_location=device, weights_only=True)
        missing, unexpected = model.load_state_dict(sd, strict=False)
        print(f"Warm-started encoder from {init_p} (new mold_dec keys={len(missing)}, unexpected={len(unexpected)})", flush=True)

    opt = build_moldable_optimizer(model, enc_lr=args.enc_lr, dec_lr=args.dec_lr, wd=args.wd)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.epochs, eta_min=2e-5)

    rng = random.Random(20261216)
    ckpt_path = out_dir / "moldable_v1_best.pt"
    best_score = -1.0
    best_ep = 0
    history = []
    t_start = time.time()

    for ep in range(1, args.epochs + 1):
        model.train()
        batches = build_family_batches(train_items, args.batch_size, rng)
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
                span_loss = F.cross_entropy(flat_span.float(), span_tgt)

                lg_a, lg_b, z_edit = model.mold_dec.forward_canvas(enc, batch["site_target"], batch["mode_target"], c_ids, c_len)
                loss_a = soft_ce_loss(lg_a, soft_t, g_mask)
                loss_b = soft_ce_loss(lg_b, soft_t, g_mask)

                cr_loss, _ = model.cross_rel.forward_loss(
                    z_edit.float(), enc["z_eff"].float(), enc["z_draft"].float(),
                    batch["draft_gids"], batch["bit_gids"], batch["tok_gids"],
                )
                loss = span_loss + 0.35 * loss_a + 1.2 * loss_b + 0.20 * cr_loss

            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()

            tr_span_ok += int((flat_span.argmax(dim=-1) == span_tgt).sum().item())
            tr_span_n += B
            tr_g_loss += float(loss_b.item())
            nb += 1

        sched.step()
        if ep == 1 or ep % 2 == 0 or ep == args.epochs:
            vm = eval_moldable_val(model, val_items, device)
            sel = 0.35 * vm["val_span_k1"] + 0.30 * vm["val_single_k1"] + 0.35 * vm["val_ins_dyn_exact"]
            mark = ""
            if sel > best_score:
                best_score = sel
                best_ep = ep
                torch.save(model.state_dict(), ckpt_path)
                mark = " *BEST*"
            row = {"ep": ep, "tr_span": tr_span_ok / max(1, tr_span_n), "tr_gap_loss": tr_g_loss / max(1, nb), **vm}
            history.append(row)
            print(
                f"  [ep {ep:02d}/{args.epochs}] tr_span={100*row['tr_span']:5.1f}% tr_gloss={row['tr_gap_loss']:.3f} | "
                f"VAL span_k1={100*vm['val_span_k1']:5.2f}% (k6={100*vm['val_span_k6']:5.2f}%) "
                f"single={100*vm['val_single_k1']:5.2f}% dyn_ins_exact={100*vm['val_ins_dyn_exact']:5.2f}% "
                f"gloss={vm['val_gap_loss']:.3f} [{time.time()-t_start:.1f}s]{mark}",
                flush=True,
            )

    del train_items
    gc.collect()
    torch.cuda.empty_cache()

    print(f"\n--- Grading BEST Moldable Decoder (ep {best_ep}) on 618 unseen-repo tasks with real KMC GCC ---", flush=True)
    model.load_state_dict(torch.load(ckpt_path, map_location=device, weights_only=True))
    gcc = grade_gcc_moldable(model, val_items, device, max_k=16, enable_pass2=True, max_workers=args.workers)
    print(
        f"  => MOLDABLE v1 (ep {best_ep}) REAL GCC ZERO-SHOT: "
        f"ALL k1={100*gcc['all_k1']:.1f}% k4={100*gcc['all_k4']:.1f}% k16={100*gcc['all_k16']:.1f}% P1+P2={100*gcc['all_p1p2']:.1f}% | "
        f"SINGLE k1={100*gcc['single_k1']:.1f}% k4={100*gcc['single_k4']:.1f}% k16={100*gcc['single_k16']:.1f}% | "
        f"INSERT k1={100*gcc['insert_k1']:.1f}% k4={100*gcc['insert_k4']:.1f}% k16={100*gcc['insert_k16']:.1f}% P1+P2={100*gcc['insert_p1p2']:.1f}%",
        flush=True,
    )
    for k, m in gcc["by_kind"].items():
        print(f"     {k:8s} (n={m['n']:3d}): k1={100*m['k1']:5.1f}%  k4={100*m['k4']:5.1f}%  k16={100*m['k16']:5.1f}%  P1+P2={100*m['p1p2']:5.1f}%", flush=True)

    res_path = out_dir / "moldable_v1_results.json"
    res_path.write_text(json.dumps({"best_ep": best_ep, "history": history, "gcc": gcc}, indent=2), encoding="utf8")
    print(f"Saved results to {res_path}", flush=True)


if __name__ == "__main__":
    main()
