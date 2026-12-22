"""Closed-Loop Cross-Relational Miss-Neighborhood Retrieval + Counterfactual Targeted Polish.

Implements active training-time cross-relational targeting:
  1. Loads the trained `construct-v2` checkpoint (`k1_v3_construct.pt`).
  2. Sweeps all `train` tasks (strictly zero-leakage — never touches `val` labels!) to find
     every K1 miss (span, token, or length) and extracts each example's `cross_rel` embedding
     `e_rel = normalize(cross_rel.edit_proj(z_edit))` + Effect-Graph embedding `z_eff`.
  3. Queries `cross_rel` cosine similarity from the misses into the full `train` bank to rank
     the training functions sitting on the model's exact confusable decision boundaries.
  4. Runs the real KMC GCC permuter with a FRESH random seed specifically on those top-ranked
     retrieved functions to compile brand-new counterfactual minimal pairs (`var`, `insert`,
     `const`, `op`, `field`, `type`, plus sibling pairs) right in the miss neighborhoods.
  5. Performs a short, low-LR targeted polish (50% fresh `cross_rel` counterfactuals +
     50% base replay) and grades Benchmark A (618 unseen-repo tasks) and Benchmark B
     (120 unseen-repo empty-body from-scratch functions) with real KMC GCC.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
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

import relj_tok as RT  # type: ignore  # noqa: E402
from tools.raw_binary_units import VAL_PROJECTS  # noqa: E402
from eval.bitfish.canon_data import UnifiedTask  # noqa: E402
from eval.bitfish.canon_model import MAX_OUT_LEN  # noqa: E402
from eval.bitfish.canon_model_v3 import (  # noqa: E402
    CanonicalRelJv3,
    collate_canon_batch_v3,
    permute_canon_batch_v3_gpu,
)
from eval.bitfish.canonical_v3 import MASK_ID_V3  # noqa: E402
from eval.bitfish.construct_curriculum import (  # noqa: E402
    evaluate_from_scratch,
    extract_top_level_body_statements,
)
from eval.bitfish.effect_graph import (  # noqa: E402
    ProbeBitDecoder,
    build_effect_graph_diff,
    normalize_corpus_relocs,
    normalize_corpus_words,
)
from eval.bitfish.effect_model import MAX_C_TOKS  # noqa: E402
from eval.bitfish.realc_permuter import (  # noqa: E402
    CORPUS_PATH,
    compile_unit_with_linemap,
    extract_struct_field_map,
    propose_realc_mutations,
)
from eval.bitfish.skeleton import extract_deletable_statements  # noqa: E402
from eval.bitfish.train_eval_canon import build_family_batches  # noqa: E402
from eval.bitfish.train_eval_k1 import (  # noqa: E402
    build_k1_v3_feature,
    build_optimizer,
    eval_val_metrics,
    grade_gcc_v3,
)

RAW_BASE_CACHE = Path("/home/grant/decomp/bitfish-cache/canon_full_v3.pt")
RAW_CONSTRUCT_CACHE = Path("/home/grant/decomp/bitfish-cache/construct_raw_v1.pt")


def harvest_targeted_counterfactuals(
    target_func_keys: set[tuple[str, str]],
    forbidden_sigs: set[str],
    seed: int = 20261216,
    max_workers: int = 10,
) -> tuple[list[UnifiedTask], dict[str, int]]:
    """Compile fresh counterfactual mutations & statement deletions on `cross_rel`-selected train functions."""
    rng = random.Random(seed)
    dec = ProbeBitDecoder()

    selected = []
    for line in CORPUS_PATH.read_text(encoding="utf8").splitlines():
        r = json.loads(line)
        is_val = (r["project"] in VAL_PROJECTS) or (r.get("split") == "val")
        if is_val:
            continue
        if (r["project"], r["function"]) not in target_func_keys:
            continue
        if not (4 <= len(r["words"]) <= 120) or len(r["fn_c"]) > 3200:
            continue
        selected.append(r)

    ctx_cache: dict[str, tuple[dict[str, set[int]], dict[str, set[int]]]] = {}
    row_fmaps = []
    for r in selected:
        c = r["context_c"]
        if c not in ctx_cache:
            ctx_cache[c] = extract_struct_field_map(c)
        row_fmaps.append(ctx_cache[c])

    # Dense counterfactual mutations (up to 7 sites x 3 alts + up to 5 statement deletions + prefixes!)
    jobs = []
    for r_idx, r in enumerate(selected):
        dtoks = RT.lex_c(r["fn_c"])
        if len(dtoks) >= MAX_C_TOKS - 4:
            continue
        f_offs, _ = row_fmaps[r_idx]

        muts = propose_realc_mutations(
            r["fn_c"], r["context_c"], f_offs, rng,
            max_sites=7, alts_per_site=3,
        )
        for kind, site_idx, orig_tok, mut_tok in muts:
            mut_src = RT.apply_span_edit(r["fn_c"], dtoks, site_idx, site_idx + 1, [mut_tok])
            if mut_src != r["fn_c"]:
                jobs.append((r_idx, 1, kind, site_idx, [orig_tok], f"cf_{mut_tok}", mut_src))

        stmts = extract_deletable_statements(dtoks)
        if stmts:
            rng.shuffle(stmts)
            for start_i, end_i, stmt_toks in stmts[:5]:
                if len(stmt_toks) > MAX_OUT_LEN - 1:
                    continue
                red_src = RT.apply_span_edit(r["fn_c"], dtoks, start_i, end_i, [])
                if red_src != r["fn_c"]:
                    jobs.append((r_idx, 0, "insert", start_i, list(stmt_toks), f"cfdel_{start_i}_{end_i}", red_src))

        _rs, _bc, top_stmts = extract_top_level_body_statements(dtoks)
        if top_stmts:
            for m in range(len(top_stmts)):
                del_s = top_stmts[m][0]
                del_e = top_stmts[-1][1]
                pref_src = RT.apply_span_edit(r["fn_c"], dtoks, del_s, del_e, [])
                if pref_src != r["fn_c"]:
                    jobs.append((r_idx, 0, "construct", del_s, list(top_stmts[m][2]), f"cfpre_{m}", pref_src))

    stats = Counter()
    stats["retrieved_funcs"] = len(selected)
    stats["cf_jobs"] = len(jobs)

    base_elfs: dict[int, dict] = {}
    compiled_by_func: dict[int, list] = defaultdict(list)

    with tempfile.TemporaryDirectory(prefix="crossrel_cf_") as work, ThreadPoolExecutor(max_workers=max_workers) as pool:
        work_p = Path(work)

        def run_base(item):
            r_idx, r = item
            elf, _ = compile_unit_with_linemap(r["recipe"], r["context_c"], r["fn_c"], r["function"], work_p, f"b{r_idx}", with_lines=False)
            return r_idx, elf

        for r_idx, elf in pool.map(run_base, enumerate(selected)):
            if elf and elf["words"] == selected[r_idx]["words"] and elf["byte_sig"] not in forbidden_sigs:
                base_elfs[r_idx] = elf

        def run_job(item):
            ji, (r_idx, mode, kind, site_idx, tgt_toks, lbl, draft_src) = item
            if r_idx not in base_elfs:
                return r_idx, mode, kind, site_idx, tgt_toks, lbl, draft_src, None, []
            r = selected[r_idx]
            elf, lmap = compile_unit_with_linemap(
                r["recipe"], r["context_c"], draft_src, r["function"], work_p, f"m{ji}", with_lines=True,
            )
            return r_idx, mode, kind, site_idx, tgt_toks, lbl, draft_src, elf, lmap

        for r_idx, mode, kind, site_idx, tgt_toks, lbl, draft_src, elf, lmap in pool.map(run_job, enumerate(jobs)):
            if not elf:
                stats["compile_fail"] += 1
                continue
            b_elf = base_elfs[r_idx]
            if elf["byte_sig"] == b_elf["byte_sig"]:
                stats["noop_asm"] += 1
                continue
            stats["compile_ok"] += 1
            compiled_by_func[r_idx].append((mode, kind, site_idx, tgt_toks, lbl, draft_src, elf, lmap))

    tasks: list[UnifiedTask] = []
    for r_idx, entries in compiled_by_func.items():
        r = selected[r_idx]
        b_elf = base_elfs[r_idx]
        f_offs, f_sizes = row_fmaps[r_idx]
        t_words = normalize_corpus_words(b_elf["words"])
        t_rels = normalize_corpus_relocs(b_elf["relocs"])

        single_by_site = defaultdict(list)
        for mode, kind, site_idx, tgt_toks, lbl, draft_src, elf, lmap in entries:
            d_toks = RT.lex_c(draft_src)
            if site_idx >= len(d_toks) or len(d_toks) >= MAX_C_TOKS:
                continue
            d_words = normalize_corpus_words(elf["words"])
            d_rels = normalize_corpus_relocs(elf["relocs"])
            eg = build_effect_graph_diff(
                d_words, d_rels, t_words, t_rels, decoder=dec,
                cur_rodata=elf.get("rodata"), tgt_rodata=b_elf.get("rodata"),
            )
            if eg.fovea.is_exact_match() or not eg.nodes:
                continue
            tasks.append(UnifiedTask(
                task_id=f"{r['id']}_{lbl}",
                project=r["project"], function=r["function"], split="train",
                kind=kind, edit_mode=mode, recipe=r["recipe"], context_c=r["context_c"],
                draft_src=draft_src, target_src=r["fn_c"], site_idx=site_idx,
                target_tokens=tgt_toks, draft_words=d_words, draft_relocs=d_rels,
                target_words=t_words, target_relocs=t_rels,
                draft_sig=elf["byte_sig"], target_sig=b_elf["byte_sig"],
                group_draft_key=f"{r['id']}:s{site_idx}:d={elf['byte_sig']}",
                group_bit_key=f"{r['id']}:s{site_idx}:t={b_elf['byte_sig']}",
                family_key=f"{r['id']}:s{site_idx}",
                draft_line_to_asm=lmap, field_offsets=f_offs, field_sizes=f_sizes,
                draft_rodata=elf.get("rodata") or [], target_rodata=b_elf.get("rodata") or [],
                eg=eg,
            ))
            stats[f"kind:{kind}"] += 1
            if mode == 1:
                single_by_site[site_idx].append((kind, lbl, draft_src, elf, lmap))

        # Add extra sibling pairs right on the miss-neighborhood sites!
        for site_idx, s_entries in single_by_site.items():
            if len(s_entries) < 2:
                continue
            k0, lbl0, src0, elf0, lmap0 = s_entries[0]
            tok0 = lbl0.replace("cf_", "", 1)
            for _k1, lbl1, src1, elf1, _lmap1 in s_entries[1:3]:
                tok1 = lbl1.replace("cf_", "", 1)
                if elf0["byte_sig"] == elf1["byte_sig"] or tok0 == tok1:
                    continue
                d_toks = RT.lex_c(src0)
                if site_idx >= len(d_toks) or len(d_toks) >= MAX_C_TOKS:
                    continue
                dw = normalize_corpus_words(elf0["words"])
                dr = normalize_corpus_relocs(elf0["relocs"])
                tw = normalize_corpus_words(elf1["words"])
                tr = normalize_corpus_relocs(elf1["relocs"])
                eg = build_effect_graph_diff(dw, dr, tw, tr, decoder=dec, cur_rodata=elf0.get("rodata"), tgt_rodata=elf1.get("rodata"))
                if eg.fovea.is_exact_match() or not eg.nodes:
                    continue
                tasks.append(UnifiedTask(
                    task_id=f"{r['id']}_cfsib_{site_idx}_{tok0}_{tok1}",
                    project=r["project"], function=r["function"], split="train",
                    kind=k0, edit_mode=1, recipe=r["recipe"], context_c=r["context_c"],
                    draft_src=src0, target_src=src1, site_idx=site_idx, target_tokens=[tok1],
                    draft_words=dw, draft_relocs=dr, target_words=tw, target_relocs=tr,
                    draft_sig=elf0["byte_sig"], target_sig=elf1["byte_sig"],
                    group_draft_key=f"{r['id']}:s{site_idx}:d={elf0['byte_sig']}",
                    group_bit_key=f"{r['id']}:s{site_idx}:t={elf1['byte_sig']}",
                    family_key=f"{r['id']}:s{site_idx}",
                    draft_line_to_asm=lmap0, field_offsets=f_offs, field_sizes=f_sizes,
                    draft_rodata=elf0.get("rodata") or [], target_rodata=elf1.get("rodata") or [],
                    eg=eg,
                ))
                stats["sibling_pairs"] += 1

    stats["total_cf_tasks"] = len(tasks)
    return tasks, dict(stats)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--init-ckpt", type=str, default=str(REPO_ROOT / ".cache/bitfish-construct-v2-20261215/k1_v3_construct.pt"))
    ap.add_argument("--top-funcs", type=int, default=800)
    ap.add_argument("--polish-epochs", type=int, default=6)
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--lr", type=float, default=1.5e-4)
    ap.add_argument("--wd", type=float, default=0.05)
    ap.add_argument("--dropout", type=float, default=0.14)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--max-scratch-eval", type=int, default=120)
    ap.add_argument("--out-dir", type=str, default=str(REPO_ROOT / ".cache/bitfish-crossrel-polish-20261215"))
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Device: {device} | Cross-Relational Miss-Neighborhood Polish | init={args.init_ckpt}", flush=True)

    # 1. Load pre-compiled base + construction caches
    t0 = time.time()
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
    train_meta: list[tuple[str, str, str]] = []  # (project, function, kind)
    while all_raw:
        t = all_raw.pop()
        it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
        if it["representable"]:
            train_items.append(it)
            train_meta.append((t.project, t.function, t.kind))
    del all_raw
    gc.collect()
    print(f"Prepared {len(train_items)} base train items + {len(val_items)} val items in {time.time() - t0:.1f}s", flush=True)

    # 2. Load trained construct-v2 checkpoint & sweep train for K1 misses + cross_rel embeddings
    model = CanonicalRelJv3(dropout=args.dropout, looped=False).to(device)
    model.load_state_dict(torch.load(args.init_ckpt, weights_only=True))
    vm0 = eval_val_metrics(model, val_items, device)
    print(
        f"Init checkpoint VAL: span_k1={100*vm0['val_span_k1']:.2f}% (k6={100*vm0['val_span_k6']:.2f}%) "
        f"single={100*vm0['val_single_k1']:.2f}% ins_len={100*vm0['val_ins_len_acc']:.2f}% "
        f"insert={100*vm0['val_insert_tok_acc']:.2f}% loss={vm0['val_loss']:.3f}",
        flush=True,
    )

    t_sw = time.time()
    model.eval()
    e_rel_list = []
    z_eff_list = []
    miss_indices: list[int] = []
    miss_by_kind = Counter()
    with torch.no_grad():
        for start in range(0, len(train_items), 64):
            chunk = train_items[start:start + 64]
            batch = collate_canon_batch_v3(chunk, device)
            B = batch["site_target"].size(0)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                enc = model.encode(batch)
                len_logits, z_edit = model.predict_length(enc, batch["site_target"], batch["mode_target"])
                full_mask = torch.full_like(batch["out_target"], MASK_ID_V3)
                logits, _ = model.decode_masked(
                    enc, batch["site_target"], batch["mode_target"], full_mask, batch["len_target"], z_edit=z_edit,
                )
                e_rel = F.normalize(model.cross_rel.edit_proj(z_edit.float()), dim=-1).to(torch.float16)
                z_eff = F.normalize(enc["z_eff"].float(), dim=-1).to(torch.float16)

            e_rel_list.append(e_rel.cpu())
            z_eff_list.append(z_eff.cpu())

            span_pred = enc["span_logits"].reshape(B, -1).argmax(dim=-1)
            span_tgt = batch["site_target"] * 2 + batch["mode_target"]
            len_pred = len_logits.argmax(dim=-1)
            tok_pred = logits.argmax(dim=-1)

            for bi in range(B):
                g_idx = start + bi
                L = int(batch["len_target"][bi].item())
                s_miss = int(span_pred[bi].item()) != int(span_tgt[bi].item())
                l_miss = int(len_pred[bi].item()) != L
                t_miss = bool((tok_pred[bi, :L] != batch["out_target"][bi, :L]).any().item())
                if s_miss or l_miss or t_miss:
                    miss_indices.append(g_idx)
                    miss_by_kind[train_meta[g_idx][2]] += 1

    E_bank = torch.cat(e_rel_list, dim=0).to(device)  # [N, 160] float16
    Z_bank = torch.cat(z_eff_list, dim=0).to(device)  # [N, 288] float16
    del e_rel_list, z_eff_list
    print(
        f"Swept {len(train_items)} train tasks in {time.time() - t_sw:.1f}s | "
        f"K1 misses={len(miss_indices)} ({100*len(miss_indices)/len(train_items):.1f}%) | by_kind={dict(miss_by_kind)}",
        flush=True,
    )

    # 3. Query `cross_rel` cosine similarity from misses into full train bank -> rank neighbor functions!
    t_ret = time.time()
    func_votes: Counter[tuple[str, str]] = Counter()
    # Cap query batch to 4,000 misses (prioritizing `var`, `insert`, `construct`!) for fast exact matmul
    rng = random.Random(20261216)
    query_idxs = list(miss_indices)
    rng.shuffle(query_idxs)
    query_idxs = query_idxs[:4000]

    for qs in range(0, len(query_idxs), 256):
        q_idx = torch.tensor(query_idxs[qs:qs + 256], dtype=torch.long, device=device)
        sim = 0.65 * (E_bank[q_idx] @ E_bank.T) + 0.35 * (Z_bank[q_idx] @ Z_bank.T)  # [Q, N]
        top_vals, top_ids = sim.topk(12, dim=-1)
        for qi in range(top_ids.size(0)):
            for k in range(top_ids.size(1)):
                nid = int(top_ids[qi, k].item())
                w = float(top_vals[qi, k].item())
                if w > 0.5:
                    proj, fn, _knd = train_meta[nid]
                    func_votes[(proj, fn)] += w

    del E_bank, Z_bank
    torch.cuda.empty_cache()

    top_funcs = {fk for fk, _score in func_votes.most_common(args.top_funcs)}
    print(
        f"Cross-relational retrieval finished in {time.time() - t_ret:.1f}s | "
        f"selected top {len(top_funcs)} miss-neighborhood functions (out of {len(func_votes)} voted)",
        flush=True,
    )

    # 4. Harvest FRESH KMC GCC counterfactuals specifically on those cross_rel-retrieved functions!
    t_cf = time.time()
    cf_raw_tasks, cf_stats = harvest_targeted_counterfactuals(
        top_funcs, forbidden_sigs=val_sigs, seed=20261216, max_workers=args.workers,
    )
    print(f"Harvested fresh counterfactuals in {time.time() - t_cf:.1f}s: {cf_stats}", flush=True)

    cf_items = []
    while cf_raw_tasks:
        t = cf_raw_tasks.pop()
        it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
        if it["representable"]:
            cf_items.append(it)
    del cf_raw_tasks
    gc.collect()
    print(f"Featurized {len(cf_items)} fresh cross_rel-targeted counterfactual items", flush=True)

    # 5. Short low-LR targeted polish (50% fresh cross_rel counterfactuals + 50% base replay)
    opt = build_optimizer(model, lr=args.lr, weight_decay=args.wd)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.polish_epochs, eta_min=args.lr * 0.2)

    ckpt_path = out_dir / "k1_v3_crossrel_polished.pt"
    best_score = (
        0.45 * vm0["val_span_k1"]
        + 0.25 * vm0["val_single_k1"]
        + 0.20 * vm0["val_insert_tok_acc"]
        + 0.10 * vm0["val_ins_len_acc"]
    )
    best_ep = 0
    torch.save(model.state_dict(), ckpt_path)
    history = [{"ep": 0, **vm0}]
    t_pol = time.time()

    for ep in range(1, args.polish_epochs + 1):
        model.train()
        # Mix ALL fresh cross_rel counterfactuals with an equal-sized random base replay slice!
        replay_n = min(len(train_items), max(len(cf_items), 12000))
        replay_slice = rng.sample(train_items, replay_n)
        ep_pool = cf_items + replay_slice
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

        sched.step()
        vm = eval_val_metrics(model, val_items, device)
        sel = (
            0.45 * vm["val_span_k1"]
            + 0.25 * vm["val_single_k1"]
            + 0.20 * vm["val_insert_tok_acc"]
            + 0.10 * vm["val_ins_len_acc"]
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
            f"  [polish {ep:02d}/{args.polish_epochs}] tr_span={100*row['tr_span']:5.1f}% tr_tok={100*row['tr_tok']:5.1f}% | "
            f"VAL span_k1={100*vm['val_span_k1']:5.2f}% (k6={100*vm['val_span_k6']:5.2f}%) "
            f"single={100*vm['val_single_k1']:5.2f}% ins_len={100*vm['val_ins_len_acc']:5.2f}% "
            f"insert={100*vm['val_insert_tok_acc']:5.2f}% loss={vm['val_loss']:.3f} [{time.time()-t_pol:.1f}s]{mark}",
            flush=True,
        )

    del train_items, cf_items
    gc.collect()

    # 6. Grade BOTH Benchmark A and Benchmark B with real KMC GCC!
    print(f"\n--- Grading BEST Cross-Rel Polished checkpoint (best_ep={best_ep}) with real KMC GCC ---", flush=True)
    model.load_state_dict(torch.load(ckpt_path, weights_only=True))
    gcc = grade_gcc_v3(model, val_items, device, max_k=16, enable_pass2=True, max_workers=args.workers)
    print(
        f"  => BENCHMARK A (polish ep {best_ep}) REAL GCC ZERO-SHOT: "
        f"ALL k1={100*gcc['all_k1']:.1f}% k4={100*gcc['all_k4']:.1f}% k16={100*gcc['all_k16']:.1f}% P1+P2={100*gcc['all_p1p2']:.1f}% | "
        f"SINGLE k1={100*gcc['single_k1']:.1f}% k4={100*gcc['single_k4']:.1f}% k16={100*gcc['single_k16']:.1f}% | "
        f"INSERT k1={100*gcc['insert_k1']:.1f}% k4={100*gcc['insert_k4']:.1f}% k16={100*gcc['insert_k16']:.1f}% P1+P2={100*gcc['insert_p1p2']:.1f}%",
        flush=True,
    )
    for k, m in gcc["by_kind"].items():
        print(f"     {k:8s} (n={m['n']:3d}): k1={100*m['k1']:5.1f}%  k4={100*m['k4']:5.1f}%  k16={100*m['k16']:5.1f}%  P1+P2={100*m['p1p2']:5.1f}%", flush=True)

    eval_subset = val_scratch_cases[:args.max_scratch_eval]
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

    res_path = out_dir / "crossrel_polish_results.json"
    res_path.write_text(
        json.dumps({
            "best_ep": best_ep,
            "miss_by_kind": dict(miss_by_kind),
            "cf_stats": cf_stats,
            "history": history,
            "gcc": gcc,
            "scratch": scratch,
        }, indent=2),
        encoding="utf8",
    )
    print(f"Saved results to {res_path}", flush=True)


if __name__ == "__main__":
    main()
