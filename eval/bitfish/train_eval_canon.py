"""Train Name-Free CanonicalRelJv2 (~10M params) on Multi-Repo Real C & Benchmark Zero-Shot.

Trains strictly on `train` repos (~40 open-source repos in `kmc_o2_v1.jsonl`, zero SBK2)
covering BOTH:
  - Single-token precision repairs (`const`, `op`, `var`, `field`, `type` + counterfactual siblings)
  - Real multi-token statement insertions (`insert`, deleted real C statements, up to 15 tokens)

With:
  - Per-epoch random canonical ID permutation (`v0..v63`, `f0..f63`, `fn0..fn31`, `c0..c31`)
  - Discrete masked-diffusion non-AR parallel decoding (4 confidence-first rounds at inference)
  - Detached training-only `CrossRelationalHead`
  - 2-Pass 'Compile -> Fish Residual Bits -> Polish' loop on multi-token insertions using the
    exact same model!

Evaluates 100% zero-shot on unseen repos (`Quake`, `cJSON`, `zlib`, `openlibm`, `tiny-AES-c`,
`microui`) with real KMC GCC 2.7.2 exact byte-signature verification.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import gc
import json
from pathlib import Path
import random
import sys
import tempfile
import time
from typing import Sequence

import torch
import torch.nn.functional as F

REPO_ROOT = Path(__file__).resolve().parents[2]
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
for _p in (REPO_ROOT, _RELJ_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import relj_tok as RT  # type: ignore  # noqa: E402
from tools.raw_binary_units import compile_and_extract_unit  # noqa: E402
from eval.bitfish.canonical import (  # noqa: E402
    EOS_ID,
    FIXED_TOKENS,
    MASK_ID,
    N_CONSTS,
    N_FIELDS,
    N_FUNCS,
    N_VARS,
    PAD_ID,
    VOCAB_SIZE,
)
from eval.bitfish.canon_data import (  # noqa: E402
    UnifiedTask,
    build_canon_feature,
    harvest_unified_realc,
)
from eval.bitfish.canon_model import (  # noqa: E402
    MAX_OUT_LEN,
    CanonicalRelJv2,
    collate_canon_batch,
)
from eval.bitfish.effect_graph import (  # noqa: E402
    ProbeBitDecoder,
    build_effect_graph_diff,
    normalize_corpus_relocs,
    normalize_corpus_words,
)
from eval.bitfish.realc_permuter import compile_unit_with_linemap  # noqa: E402

OUT_DIR = REPO_ROOT / ".cache" / "bitfish-canon-scaled-20261215"
OUT_DIR.mkdir(parents=True, exist_ok=True)
WSL_CACHE_DIR = Path("/home/grant/decomp/bitfish-cache")
WSL_CACHE_DIR.mkdir(parents=True, exist_ok=True)


def make_masked_inputs(
    out_target: torch.Tensor,   # [B, T]
    mode_target: torch.Tensor,  # [B] (0=INSERT, 1=REPLACE)
    rng: random.Random,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Build discrete masked-diffusion decoder inputs and loss supervision mask."""
    B, T = out_target.shape
    dev = out_target.device
    out_in = out_target.clone()
    sup_mask = torch.zeros((B, T), dtype=torch.bool, device=dev)

    for b in range(B):
        if int(mode_target[b].item()) == 1:
            # Single-token REPLACE: mask slot 0 only, rest are EOS
            out_in[b, 0] = MASK_ID
            sup_mask[b, 0] = True
        else:
            # Multi-token INSERT: find content length + first EOS
            eos_pos = (out_target[b] == EOS_ID).nonzero(as_tuple=False)
            active_end = min(T, int(eos_pos[0].item()) + 2) if eos_pos.numel() > 0 else T
            if rng.random() < 0.45:
                # 45% full mask (trains Round-0 from-scratch parallel generation!)
                out_in[b, :] = MASK_ID
                sup_mask[b, :active_end] = True
            else:
                # 55% partial mask (trains bidirectional refinement from arbitrary partial locks!)
                p = rng.uniform(0.20, 0.90)
                rand_m = torch.rand(T, device=dev) < p
                if not rand_m[:active_end].any():
                    rand_m[rng.randrange(max(1, active_end))] = True
                out_in[b, rand_m] = MASK_ID
                sup_mask[b, :active_end] = rand_m[:active_end]
    return out_in, sup_mask


def build_family_batches(items: list[dict], batch_size: int, rng: random.Random) -> list[list[dict]]:
    by_fam: dict[str, list[dict]] = defaultdict(list)
    for x in items:
        fkey = x["family_key"] if "family_key" in x else x["task"].family_key
        by_fam[fkey].append(x)
    fams = list(by_fam.values())
    rng.shuffle(fams)
    batches: list[list[dict]] = []
    cur: list[dict] = []
    for fam in fams:
        rng.shuffle(fam)
        for item in fam:
            cur.append(item)
            if len(cur) >= batch_size:
                batches.append(cur)
                cur = []
    if cur:
        batches.append(cur)
    return batches


def permute_canon_batch_gpu(b: dict[str, torch.Tensor]) -> dict[str, torch.Tensor]:
    """Randomly permute v0..v63, f0..f63, fn0..fn31, c0..c31 slot IDs on GPU per batch (<0.1ms!)."""
    dev = b["sym_meta"].device
    old_to_new = torch.arange(VOCAB_SIZE, device=dev)
    offset = len(FIXED_TOKENS)
    for size in (N_VARS, N_FIELDS, N_FUNCS, N_CONSTS):
        perm = torch.randperm(size, device=dev) + offset
        old_to_new[offset:offset + size] = perm
        offset += size
    new_to_old = torch.argsort(old_to_new)
    return {
        **b,
        "sym_meta": b["sym_meta"][:, new_to_old, :],
        "draft_ids": old_to_new[b["draft_ids"]],
        "out_target": old_to_new[b["out_target"]],
    }


def train_canonical(
    train_tasks: Sequence[UnifiedTask],
    decoder: ProbeBitDecoder,
    device: torch.device,
    epochs: int = 24,
    batch_size: int = 64,
    seed: int = 20261215,
) -> tuple[CanonicalRelJv2, dict]:
    torch.manual_seed(seed)
    rng = random.Random(seed)

    # Build ONE compact float16 numpy-backed view, releasing raw tasks as we go to keep RAM < 4.5 GB!
    d_map, b_map, t_map = {}, {}, {}
    t_prep = time.time()
    n_total_tasks = len(train_tasks)
    items: list[dict] = []
    train_list = list(train_tasks)
    for idx in range(len(train_list)):
        task = train_list[idx]
        train_list[idx] = None  # allow GC during featurization
        item, _ = build_canon_feature(task, decoder, d_map, b_map, t_map, permute_rng=None)
        if item is not None and item["representable"]:
            item["family_key"] = task.family_key
            item.pop("table", None)
            item.pop("task", None)
            items.append(item)
    del train_list
    gc.collect()
    n_rep = len(items)
    print(
        f"Prepared compact float16 tensor dataset ({n_rep}/{n_total_tasks} = "
        f"{100.0 * n_rep / max(1, n_total_tasks):.1f}% representable) in {time.time() - t_prep:.1f}s",
        flush=True,
    )

    model = CanonicalRelJv2(
        d_model=288, n_heads=8, n_eff_layers=4, n_draft_layers=4, n_dec_layers=4, dropout=0.08,
    ).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"CanonicalRelJv2 params: {n_params:,}", flush=True)

    opt = torch.optim.AdamW(model.parameters(), lr=6e-4, weight_decay=1e-2)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs, eta_min=5e-5)
    use_amp = (device.type == "cuda")

    t0 = time.time()
    last_stats = {}
    for ep in range(epochs):
        model.train()
        batches = build_family_batches(items, batch_size, rng)
        tot_span = tot_dec = tot_cr = 0.0
        span_ok = tok_ok = tok_tot = n_tot = 0

        for chunk in batches:
            b = collate_canon_batch(chunk, device)
            b = permute_canon_batch_gpu(b)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=use_amp):
                enc = model.encode(b)

                # Joint (site_idx, edit_mode) loss over [B, L * 2]
                span_tgt = b["site_target"] * 2 + b["mode_target"]
                span_loss = F.cross_entropy(enc["span_logits"].reshape(b["draft_ids"].size(0), -1).float(), span_tgt)

                # Discrete masked-diffusion parallel decoder loss
                out_in, sup_mask = make_masked_inputs(b["out_target"], b["mode_target"], rng)
                dec_logits, z_edit = model.decode_masked(enc, b["site_target"], b["mode_target"], out_in)
                dec_loss = F.cross_entropy(dec_logits[sup_mask].float(), b["out_target"][sup_mask])

                # Detached training-only cross-relational contrastive loss
                cr_loss, _ = model.cross_rel.forward_loss(
                    z_edit.float(), enc["z_eff"].float(), enc["z_draft"].float(),
                    b["draft_gids"], b["bit_gids"], b["tok_gids"],
                )
                loss = span_loss + 1.2 * dec_loss + 0.20 * cr_loss

            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()

            span_pred = enc["span_logits"].reshape(b["draft_ids"].size(0), -1).argmax(dim=-1)
            span_ok += int((span_pred == span_tgt).sum().item())
            tok_pred = dec_logits[sup_mask].argmax(dim=-1)
            tok_ok += int((tok_pred == b["out_target"][sup_mask]).sum().item())
            tok_tot += int(sup_mask.sum().item())
            n_tot += len(chunk)
            tot_span += float(span_loss.detach()) * len(chunk)
            tot_dec += float(dec_loss.detach()) * len(chunk)
            tot_cr += float(cr_loss.detach()) * len(chunk)

        sched.step()
        last_stats = {
            "epoch": ep + 1,
            "span_loss": round(tot_span / max(1, n_tot), 4),
            "dec_loss": round(tot_dec / max(1, n_tot), 4),
            "cr_loss": round(tot_cr / max(1, n_tot), 4),
            "train_span_acc": round(100.0 * span_ok / max(1, n_tot), 2),
            "train_masked_tok_acc": round(100.0 * tok_ok / max(1, tok_tot), 2),
            "train_seconds": round(time.time() - t0, 1),
        }
        if (ep + 1) in (1, 4, 8, 12, 18, epochs):
            print(f"  [ep {ep + 1:02d}/{epochs}] {last_stats}", flush=True)

    return model, {"params": n_params, "train_representable": f"{n_rep}/{n_total_tasks}", **last_stats}


@torch.no_grad()
def evaluate_zero_shot_canon(
    model: CanonicalRelJv2,
    val_tasks: Sequence[UnifiedTask],
    decoder: ProbeBitDecoder,
    device: torch.device,
    max_workers: int = 10,
) -> dict:
    """Strictly blind zero-shot eval on unseen repos (Pass 1 + Pass 2 compile-and-polish on inserts!)."""
    model.eval()
    d_map, b_map, t_map = {}, {}, {}
    val_items = []
    rep_by_kind = Counter()
    tot_by_kind = Counter()
    for tsk in val_tasks:
        item, _ = build_canon_feature(tsk, decoder, d_map, b_map, t_map, permute_rng=None)
        if item is None:
            continue
        val_items.append(item)
        tot_by_kind[tsk.kind] += 1
        if item["representable"]:
            rep_by_kind[tsk.kind] += 1

    # --- Pass 1: Parallel masked decoding (up to 16 distinct C proposals per task) ---
    p1_proposals: list[list[tuple[int, int, str]]] = []
    span_k1 = span_k6 = 0
    for start in range(0, len(val_items), 24):
        chunk = val_items[start:start + 24]
        b = collate_canon_batch(chunk, device)
        enc = model.encode(b)
        for bi, item in enumerate(chunk):
            tsk: UnifiedTask = item["task"]
            tbl = item["table"]
            dtoks = RT.lex_c(tsk.draft_src)

            flat = enc["span_logits"][bi].reshape(-1)
            tgt_flat = item["site_target"] * 2 + item["mode_target"]
            top6 = flat.topk(min(6, flat.numel())).indices.tolist()
            if top6[0] == tgt_flat:
                span_k1 += 1
            if tgt_flat in top6:
                span_k6 += 1

            raw_props = model.propose_edits(
                enc, bi, top_spans=6, cands_per_replace=4, branches_per_insert=4, n_rounds=4,
            )
            seen_src = {tsk.draft_src}
            clean_props: list[tuple[int, int, str]] = []
            for _score, site_i, mode_i, canon_ids in raw_props:
                if site_i >= len(dtoks):
                    continue
                real_toks = tbl.decode_ids(canon_ids)
                if not real_toks:
                    continue
                end_i = site_i + 1 if mode_i == 1 else site_i
                ns = RT.apply_span_edit(tsk.draft_src, dtoks, site_i, end_i, real_toks)
                if ns not in seen_src:
                    seen_src.add(ns)
                    clean_props.append((site_i, mode_i, ns))
                    if len(clean_props) >= 16:
                        break
            p1_proposals.append(clean_props)

    # Grade Pass 1 proposals with real KMC GCC 2.7.2 (capturing compiled ELF for Pass 2 on inserts!)
    flat_jobs: list[tuple[int, int, str]] = []
    for idx, props in enumerate(p1_proposals):
        for r_i, (_si, _mi, ns) in enumerate(props):
            flat_jobs.append((idx, r_i, ns))

    p1_hits: dict[int, int] = {}
    p1_close_inserts: dict[int, tuple[tuple[int, int, int, int], str, dict]] = {}

    with tempfile.TemporaryDirectory(prefix="eval_canon_p1_") as work, ThreadPoolExecutor(max_workers=max_workers) as pool:
        work_p = Path(work)

        def grade_p1(job):
            ji, (idx, r_i, ns) = job
            tsk: UnifiedTask = val_items[idx]["task"]
            elf = compile_and_extract_unit(tsk.recipe, tsk.context_c, ns, tsk.function, work_p, f"p1_{ji}")
            return idx, r_i + 1, ns, elf

        for idx, rank1, ns, elf in pool.map(grade_p1, enumerate(flat_jobs)):
            if not elf:
                continue
            tsk: UnifiedTask = val_items[idx]["task"]
            if elf["byte_sig"] == tsk.target_sig:
                prev = p1_hits.get(idx)
                if prev is None or rank1 < prev:
                    p1_hits[idx] = rank1
            elif tsk.edit_mode == 0 and idx not in p1_hits:
                # Track strictly closest compiling Pass-1 draft for 2-pass compile-and-polish!
                base_dist = tsk.eg.fovea.distance_tuple() if tsk.eg else (999, 999, 999, 999)
                cw = normalize_corpus_words(elf["words"])
                cr = normalize_corpus_relocs(elf["relocs"])
                eg1 = build_effect_graph_diff(
                    cw, cr, tsk.target_words, tsk.target_relocs,
                    decoder=decoder, cur_rodata=elf.get("rodata"), tgt_rodata=tsk.target_rodata,
                )
                nd = eg1.fovea.distance_tuple()
                if nd < base_dist:
                    prev_best = p1_close_inserts.get(idx)
                    if prev_best is None or nd < prev_best[0]:
                        p1_close_inserts[idx] = (nd, ns, elf)

    # --- Pass 2: Compile -> Fish Residual Bits -> Polish on close Pass-1 insert misses! ---
    p2_hits: set[int] = set()
    p2_candidates_to_grade: list[tuple[int, str]] = []
    if p1_close_inserts:
        # Compile each close Pass-1 draft once with `-g` to get live `J_SA` for the newly inserted statement!
        close_items = [(idx, ns) for idx, (_nd, ns, _elf) in p1_close_inserts.items() if idx not in p1_hits]
        with tempfile.TemporaryDirectory(prefix="eval_canon_p2g_") as work_g, ThreadPoolExecutor(max_workers=max_workers) as pool:
            wg = Path(work_g)

            def get_p2_lmap(pair):
                ji, (idx, ns) = pair
                tsk: UnifiedTask = val_items[idx]["task"]
                elf, lmap = compile_unit_with_linemap(
                    tsk.recipe, tsk.context_c, ns, tsk.function, wg, f"g{ji}", with_lines=True,
                )
                return idx, ns, elf, lmap

            p2_tasks: list[tuple[int, dict]] = []
            for idx, ns, elf, lmap in pool.map(get_p2_lmap, enumerate(close_items)):
                if not elf:
                    continue
                orig: UnifiedTask = val_items[idx]["task"]
                cw = normalize_corpus_words(elf["words"])
                cr = normalize_corpus_relocs(elf["relocs"])
                eg2 = build_effect_graph_diff(
                    cw, cr, orig.target_words, orig.target_relocs,
                    decoder=decoder, cur_rodata=elf.get("rodata"), tgt_rodata=orig.target_rodata,
                )
                if eg2.fovea.is_exact_match() or not eg2.nodes:
                    continue
                p2_tsk = UnifiedTask(
                    task_id=orig.task_id + "_p2",
                    project=orig.project, function=orig.function, split="val", kind="insert",
                    edit_mode=1, recipe=orig.recipe, context_c=orig.context_c,
                    draft_src=ns, target_src=orig.target_src, site_idx=0, target_tokens=[""],
                    draft_words=cw, draft_relocs=cr,
                    target_words=orig.target_words, target_relocs=orig.target_relocs,
                    draft_sig=elf["byte_sig"], target_sig=orig.target_sig,
                    group_draft_key="", group_bit_key="", family_key="",
                    draft_line_to_asm=lmap, field_offsets=orig.field_offsets, field_sizes=orig.field_sizes,
                    draft_rodata=elf.get("rodata") or [], target_rodata=orig.target_rodata, eg=eg2,
                )
                it2, _ = build_canon_feature(p2_tsk, decoder, d_map, b_map, t_map, permute_rng=None)
                if it2 is not None:
                    p2_tasks.append((idx, it2))

        for start in range(0, len(p2_tasks), 24):
            chunk = p2_tasks[start:start + 24]
            b2 = collate_canon_batch([it for _, it in chunk], device)
            enc2 = model.encode(b2)
            for bi, (orig_idx, it2) in enumerate(chunk):
                p2_tsk = it2["task"]
                tbl2 = it2["table"]
                dtoks2 = RT.lex_c(p2_tsk.draft_src)
                raw2 = model.propose_edits(
                    enc2, bi, top_spans=4, cands_per_replace=4, branches_per_insert=2, n_rounds=3,
                )
                seen2 = {p2_tsk.draft_src}
                added = 0
                for _sc, si, mi, cids in raw2:
                    if si >= len(dtoks2):
                        continue
                    rtoks = tbl2.decode_ids(cids)
                    if not rtoks:
                        continue
                    ns2 = RT.apply_span_edit(p2_tsk.draft_src, dtoks2, si, si + 1 if mi == 1 else si, rtoks)
                    if ns2 not in seen2:
                        seen2.add(ns2)
                        p2_candidates_to_grade.append((orig_idx, ns2))
                        added += 1
                        if added >= 8:
                            break

        if p2_candidates_to_grade:
            with tempfile.TemporaryDirectory(prefix="eval_canon_p2_") as work2, ThreadPoolExecutor(max_workers=max_workers) as pool:
                w2 = Path(work2)

                def grade_p2(job):
                    ji, (orig_idx, ns2) = job
                    tsk: UnifiedTask = val_items[orig_idx]["task"]
                    elf = compile_and_extract_unit(tsk.recipe, tsk.context_c, ns2, tsk.function, w2, f"p2_{ji}")
                    return orig_idx, bool(elf and elf["byte_sig"] == tsk.target_sig)

                for orig_idx, exact in pool.map(grade_p2, enumerate(p2_candidates_to_grade)):
                    if exact:
                        p2_hits.add(orig_idx)

    def summarize(indices: Sequence[int], include_p2: bool = False) -> dict:
        n = max(1, len(indices))
        out = {"n": len(indices)}
        for K in (1, 4, 8, 16):
            cnt = sum(1 for i in indices if i in p1_hits and p1_hits[i] <= K)
            out[f"k{K}"] = round(100.0 * cnt / n, 1)
        if include_p2:
            cnt2 = sum(1 for i in indices if (i in p1_hits and p1_hits[i] <= 16) or (i in p2_hits))
            out["p1_plus_p2"] = round(100.0 * cnt2 / n, 1)
        return out

    all_i = list(range(len(val_items)))
    single_i = [i for i, x in enumerate(val_items) if x["task"].edit_mode == 1]
    insert_i = [i for i, x in enumerate(val_items) if x["task"].edit_mode == 0]
    by_kind = defaultdict(list)
    by_proj = defaultdict(list)
    for i, x in enumerate(val_items):
        by_kind[x["task"].kind].append(i)
        by_proj[x["task"].project].append(i)

    n_all = max(1, len(val_items))
    return {
        "n_val_tasks": len(val_items),
        "val_representable_by_kind": {
            k: f"{rep_by_kind[k]}/{tot_by_kind[k]} ({100.0 * rep_by_kind[k] / max(1, tot_by_kind[k]):.1f}%)"
            for k in sorted(tot_by_kind)
        },
        "blind_span_acc": {
            "k1": round(100.0 * span_k1 / n_all, 1),
            "k6": round(100.0 * span_k6 / n_all, 1),
        },
        "all_tasks_gcc_exact": summarize(all_i, include_p2=True),
        "single_token_gcc_exact": summarize(single_i),
        "multi_token_insert_gcc_exact": summarize(insert_i, include_p2=True),
        "insert_p1_improved_count": f"{len(p1_close_inserts)}/{len(insert_i)}",
        "insert_p2_new_matches": len(p2_hits - set(p1_hits)),
        "by_kind_gcc_exact": {k: summarize(v, include_p2=(k == "insert")) for k, v in sorted(by_kind.items())},
        "by_unseen_repo_gcc_exact": {k: summarize(v, include_p2=True) for k, v in sorted(by_proj.items())},
        "p1_gcc_compiles": len(flat_jobs),
        "p2_gcc_compiles": len(p2_candidates_to_grade),
    }


def main() -> None:
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Device: {device}", flush=True)
    decoder = ProbeBitDecoder()

    cache_file = WSL_CACHE_DIR / "canon_full_v3.pt"
    t0 = time.time()
    if cache_file.exists():
        print(f"Loading cached multi-repo dataset from {cache_file}...", flush=True)
        blob = torch.load(cache_file, weights_only=False, map_location="cpu")
        train_tasks, train_stats = blob["train_tasks"], blob["train_stats"]
        val_tasks, val_stats = blob["val_tasks"], blob["val_stats"]
    else:
        val_tasks, val_stats = harvest_unified_realc(
            "val", max_functions=160, single_sites_per_func=4, single_alts_per_site=1,
            inserts_per_func=2, add_sibling_pairs=False, seed=20261215, max_workers=12,
        )
        val_sigs = {t.target_sig for t in val_tasks} | {t.draft_sig for t in val_tasks}
        train_tasks, train_stats = harvest_unified_realc(
            "train", max_functions=6500, single_sites_per_func=4, single_alts_per_site=2,
            inserts_per_func=4, add_sibling_pairs=True, seed=20261215, max_workers=12, forbidden_sigs=val_sigs,
        )
        torch.save(
            {"train_tasks": train_tasks, "train_stats": train_stats, "val_tasks": val_tasks, "val_stats": val_stats},
            cache_file,
        )
        print(f"Cached full harvested dataset to {cache_file}", flush=True)

    val_sigs = {t.target_sig for t in val_tasks} | {t.draft_sig for t in val_tasks}
    val_projs = {t.project for t in val_tasks}
    train_projs = {t.project for t in train_tasks}
    assert not (train_projs & val_projs), "Project leakage!"
    assert not ({t.target_sig for t in train_tasks} & val_sigs), "Signature leakage!"

    print(
        f"Ready in {time.time() - t0:.1f}s | "
        f"Train: {len(train_tasks)} tasks across {len(train_projs)} repos | "
        f"Unseen Val: {len(val_tasks)} tasks across {sorted(val_projs)}",
        flush=True,
    )
    print("Train stats:", train_stats, flush=True)
    print("Val stats:", val_stats, flush=True)

    model, tr_stats = train_canonical(train_tasks, decoder, device, epochs=24, batch_size=96, seed=20261215)
    del train_tasks
    gc.collect()
    torch.save(model.state_dict(), OUT_DIR / "canonical_relj_v2_scaled.pt")

    print("\n--- Evaluating 100% ZERO-SHOT on unseen repos (Pass 1 + Pass 2 GCC verified) ---", flush=True)
    ev = evaluate_zero_shot_canon(model, val_tasks, decoder, device, max_workers=12)
    summary = {"train_stats": tr_stats, "zero_shot_unseen_repos": ev}
    (OUT_DIR / "canon_v2_scaled_results.json").write_text(json.dumps(summary, indent=2), encoding="utf8")
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
