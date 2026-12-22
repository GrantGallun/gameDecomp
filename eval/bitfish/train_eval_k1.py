"""Train & Evaluate K1-First Canonical RelJ v3 on Multi-Repo Real C + Real KMC GCC Verification.

Apples-to-apples A/B against v2 on the exact same 618 unseen-repo val tasks (`Quake`, `cJSON`,
`zlib`, `openlibm`, `tiny-AES-c`), upgrading:
  1. Token-level semantic attribution (`j_ce` + 16-dim `draft_aux`) + direct skip into `span_head`.
  2. Local PC-window register liveness & `$sp` stack-slot liveness (`SYM_META_DIM_V3 = 112`).
  3. Typedef `<T0..15>` + `true`/`false` slots (`96.1% -> ~98.5%+` representability).
  4. Explicit Effect-Graph-attending `len_head` + length-conditioned parallel masked-edit decoder
     (hard `<EOS>` boundary clamping at `t >= L`, supervising active slots `0..L-1` only).
  5. Proper AdamW decay grouping (no weight decay on biases, LayerNorm, embeddings, `logit_scale`)
     + best-val checkpoint selection every 2 epochs.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import sys
import tempfile
import time

import numpy as np
import torch
import torch.nn.functional as F

REPO_ROOT = Path(__file__).resolve().parents[2]
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
for _p in (REPO_ROOT, _RELJ_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import relj_tok as RT  # type: ignore  # noqa: E402
from eval.bitfish.canon_data import UnifiedTask, harvest_unified_realc  # noqa: E402
from eval.bitfish.canon_model import MAX_OUT_LEN  # noqa: E402
from eval.bitfish.canon_model_v3 import (  # noqa: E402
    CanonicalRelJv3,
    collate_canon_batch_v3,
    permute_canon_batch_v3_gpu,
)
from eval.bitfish.canonical_v3 import (  # noqa: E402
    EOS_ID_V3,
    MASK_ID_V3,
    PAD_ID_V3,
    CanonicalTableV3,
    canonicalize_instance_v3,
    compute_token_attribution,
)
from eval.bitfish.cascade import MAX_EFF_NODES_V3, decompose_cascades  # noqa: E402
from eval.bitfish.dep_slice import extract_dependency_slice  # noqa: E402
from eval.bitfish.effect_graph import (  # noqa: E402
    EffectGraphDiff,
    ProbeBitDecoder,
    build_effect_graph_diff,
    normalize_corpus_relocs,
    normalize_corpus_words,
)
from eval.bitfish.effect_model import MAX_C_TOKS, MAX_EFF_NODES, featurize_effect_graph  # noqa: E402
from eval.bitfish.realc_permuter import compile_unit_with_linemap  # noqa: E402

CACHE_PATH_V3 = Path("/home/grant/decomp/bitfish-cache/canon_k1_v3.pt")


def build_k1_v3_feature(
    task: UnifiedTask,
    decoder: ProbeBitDecoder,
    d_map: dict[str, int],
    b_map: dict[str, int],
    t_map: dict[str, int],
    keep_task: bool = False,
    include_rel_v2: bool = False,
) -> dict:
    dtoks = RT.lex_c(task.draft_src)
    # Re-lift with 64-node budget whenever cached `eg` hit the old 24-node cap so cascades never truncate root diffs!
    if task.eg is None or len(task.eg.nodes) >= 24:
        eg = build_effect_graph_diff(
            task.draft_words, task.draft_relocs, task.target_words, task.target_relocs,
            decoder=decoder, max_nodes=64, cur_rodata=task.draft_rodata, tgt_rodata=task.target_rodata,
        )
    else:
        eg = task.eg

    cv = decompose_cascades(eg, task.draft_words, task.target_words, max_nodes=MAX_EFF_NODES_V3)

    table = canonicalize_instance_v3(
        task.draft_src,
        dtoks,
        eg,
        draft_words=task.draft_words,
        draft_line_to_asm=task.draft_line_to_asm,
        field_offsets=task.field_offsets,
        field_sizes=task.field_sizes,
        context_c=task.context_c,
    )
    tgt_canon = table.encode_tokens(task.target_tokens)
    representable = (tgt_canon is not None and 1 <= len(tgt_canon) < MAX_OUT_LEN)
    if representable:
        out_target = list(tgt_canon) + [EOS_ID_V3] * (MAX_OUT_LEN - len(tgt_canon))
        len_target = len(tgt_canon)
    else:
        out_target = [PAD_ID_V3] * MAX_OUT_LEN
        len_target = 1

    last_def: dict[int, int] = {}
    dag_edges: list[tuple[int, int]] = []
    for ni, node in enumerate(cv.nodes):
        if node.diff_kind != 2:
            for r in node.reads_tgt:
                if r in last_def:
                    dag_edges.append((ni, last_def[r]))
            if node.write_tgt is not None:
                last_def[node.write_tgt] = ni

    eg_view = EffectGraphDiff(
        fovea=eg.fovea, nodes=cv.nodes, dag_edges=dag_edges,
        n_semantic_nodes=cv.n_root, n_frame_spill_nodes=cv.n_cascade,
        n_probe_matched=eg.n_probe_matched, n_opaque=eg.n_opaque,
        fished_muls=eg.fished_muls, fished_relocs=eg.fished_relocs,
        fished_rodata_floats=eg.fished_rodata_floats, fished_folded_ints=eg.fished_folded_ints,
    )
    ef = featurize_effect_graph(eg_view, use_effect_graph=True, max_nodes=MAX_EFF_NODES_V3)
    n_v = len(cv.nodes)
    for k in range(MAX_EFF_NODES_V3):
        if k < n_v:
            ef["eff_feats"][k][155] = 1.0 if cv.is_cascade[k] else 0.0
            ef["eff_feats"][k].extend(cv.cascade_flags[k])
        else:
            ef["eff_feats"][k].extend((0.0, 0.0, 0.0, 0.0))
    if cv.n_root > 0:
        for i in range(n_v):
            for j in range(n_v):
                ef["eff_adj"][2][i][j] = 1.0 if (not cv.is_cascade[i] and not cv.is_cascade[j]) else 0.0

    if include_rel_v2:
        # Channels 3 & 4: Transitive SSA closure (d >= 2 shortest-path decay 0.5^(d-1))
        # Allows a 4-layer EffectGraph encoder to trace 10+ hop register cascades in 1 hop!
        ch3 = [[0.0] * MAX_EFF_NODES_V3 for _ in range(MAX_EFF_NODES_V3)]
        ch4 = [[0.0] * MAX_EFF_NODES_V3 for _ in range(MAX_EFF_NODES_V3)]
        parents: list[list[int]] = [[] for _ in range(n_v)]
        for u, d in dag_edges:
            if 0 <= u < n_v and 0 <= d < n_v and u != d:
                parents[u].append(d)
        for src in range(n_v):
            if not parents[src]:
                continue
            dist: dict[int, int] = {}
            frontier = [(p, 1) for p in parents[src]]
            for p, d_hop in frontier:
                if p not in dist:
                    dist[p] = d_hop
            qi = 0
            while qi < len(frontier):
                cur_n, d_hop = frontier[qi]
                qi += 1
                if d_hop >= 8:
                    continue
                for nxt_p in parents[cur_n]:
                    if nxt_p not in dist and nxt_p != src:
                        nd = d_hop + 1
                        dist[nxt_p] = nd
                        frontier.append((nxt_p, nd))
            for anc, d_hop in dist.items():
                if d_hop >= 2:
                    w = 0.5 ** (d_hop - 1)
                    ch3[src][anc] = w
                    ch4[anc][src] = w
        ef["eff_adj"].append(ch3)
        ef["eff_adj"].append(ch4)

    n_tok = min(len(table.draft_canon_ids), MAX_C_TOKS)
    draft_ids = list(table.draft_canon_ids[:n_tok]) + [PAD_ID_V3] * (MAX_C_TOKS - n_tok)
    draft_mask = [True] * n_tok + [False] * (MAX_C_TOKS - n_tok)

    if include_rel_v2:
        j_ce, draft_aux, j_rel_coo = compute_token_attribution(
            task.draft_src, dtoks, table, eg,
            task.draft_line_to_asm, task.field_offsets,
            MAX_C_TOKS, MAX_EFF_NODES_V3,
            cascade_view=cv,
            return_rel_channels=True,
        )
    else:
        j_ce, draft_aux = compute_token_attribution(
            task.draft_src, dtoks, table, eg,
            task.draft_line_to_asm, task.field_offsets,
            MAX_C_TOKS, MAX_EFF_NODES_V3,
            cascade_view=cv,
        )
        j_rel_coo = None

    item = {
        "eff_feats": np.asarray(ef["eff_feats"], dtype=np.float16),
        "form_cur": np.asarray(ef["form_cur"], dtype=np.int16),
        "form_tgt": np.asarray(ef["form_tgt"], dtype=np.int16),
        "op_cur": np.asarray(ef["op_cur"], dtype=np.int16),
        "op_tgt": np.asarray(ef["op_tgt"], dtype=np.int16),
        "eff_mask": np.asarray(ef["eff_mask"], dtype=np.bool_),
        "eff_adj": np.asarray(ef["eff_adj"], dtype=np.float16),
        "sym_meta": np.asarray(table.sym_meta, dtype=np.float16),
        "draft_ids": np.asarray(draft_ids, dtype=np.int16),
        "draft_aux": np.asarray(draft_aux, dtype=np.float16),
        "draft_mask": np.asarray(draft_mask, dtype=np.bool_),
        "j_ce": np.asarray(j_ce, dtype=np.float16),
        "site_target": min(task.site_idx, n_tok - 1),
        "mode_target": task.edit_mode,
        "len_target": len_target,
        "out_target": np.asarray(out_target, dtype=np.int16),
        "representable": representable,
        "draft_gid": d_map.setdefault(task.group_draft_key, len(d_map)),
        "bit_gid": b_map.setdefault(task.group_bit_key, len(b_map)),
        "tok_gid": t_map.setdefault(" ".join(task.target_tokens), len(t_map)),
        "family_key": task.family_key,
    }
    if include_rel_v2:
        if j_rel_coo:
            item["j_rel_idx"] = np.asarray(
                [[c for c, _, _, _ in j_rel_coo], [t for _, t, _, _ in j_rel_coo], [k for _, _, k, _ in j_rel_coo]],
                dtype=np.int16,
            )
            item["j_rel_val"] = np.asarray([v for _, _, _, v in j_rel_coo], dtype=np.float16)
        else:
            item["j_rel_idx"] = np.zeros((3, 0), dtype=np.int16)
            item["j_rel_val"] = np.zeros((0,), dtype=np.float16)
    if keep_task:
        item["task"] = task
        item["table"] = table
    return item


def build_optimizer(model: CanonicalRelJv3, lr: float, weight_decay: float) -> torch.optim.AdamW:
    """Apply weight decay ONLY to 2D+ linear weights (never biases, LayerNorm, embeddings, logit_scale)."""
    decay, no_decay = [], []
    for name, p in model.named_parameters():
        if not p.requires_grad:
            continue
        if p.ndim < 2 or "ln" in name.lower() or "norm" in name.lower() or "emb" in name.lower() or "logit_scale" in name:
            no_decay.append(p)
        else:
            decay.append(p)
    return torch.optim.AdamW(
        [{"params": decay, "weight_decay": weight_decay}, {"params": no_decay, "weight_decay": 0.0}],
        lr=lr,
    )


@torch.no_grad()
def eval_val_metrics(model: CanonicalRelJv3, val_items: list[dict], device: torch.device, batch_size: int = 32) -> dict:
    model.eval()
    rep_items = [x for x in val_items if x["representable"]]
    span_k1 = span_k6 = span_n = 0
    len_ok = len_n = 0
    ins_len_ok = ins_len_n = 0
    s_ok = s_n = 0
    ins_tok_ok = ins_tok_n = 0
    total_loss = 0.0
    nb = 0

    for i in range(0, len(rep_items), batch_size):
        batch = collate_canon_batch_v3(rep_items[i:i + batch_size], device)
        B = batch["site_target"].size(0)
        with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
            enc = model.encode(batch)
            flat_span = enc["span_logits"].reshape(B, -1)
            span_tgt = batch["site_target"] * 2 + batch["mode_target"]
            span_loss = F.cross_entropy(flat_span, span_tgt)

            len_logits, z_edit = model.predict_length(enc, batch["site_target"], batch["mode_target"])
            len_loss = F.cross_entropy(len_logits, batch["len_target"])

            full_mask = torch.full_like(batch["out_target"], MASK_ID_V3)
            logits, _ = model.decode_masked(
                enc, batch["site_target"], batch["mode_target"], full_mask, batch["len_target"], z_edit=z_edit,
            )
            pos = torch.arange(MAX_OUT_LEN, device=device).unsqueeze(0)
            active = pos < batch["len_target"].unsqueeze(1)
            dec_loss = F.cross_entropy(logits[active], batch["out_target"][active])

        total_loss += float((span_loss + 0.5 * len_loss + dec_loss).item())
        nb += 1

        top6 = flat_span.topk(min(6, flat_span.size(1)), dim=-1).indices
        span_k1 += int((top6[:, 0] == span_tgt).sum().item())
        span_k6 += int((top6 == span_tgt.unsqueeze(1)).any(dim=1).sum().item())
        span_n += B

        pred_len = len_logits.argmax(dim=-1)
        len_ok += int((pred_len == batch["len_target"]).sum().item())
        len_n += B

        ins_m = (batch["mode_target"] == 0)
        if ins_m.any():
            ins_len_ok += int((pred_len[ins_m] == batch["len_target"][ins_m]).sum().item())
            ins_len_n += int(ins_m.sum().item())

        pred_tok = logits.argmax(dim=-1)
        s_m = (batch["mode_target"] == 1)
        if s_m.any():
            s_ok += int((pred_tok[s_m, 0] == batch["out_target"][s_m, 0]).sum().item())
            s_n += int(s_m.sum().item())
        if ins_m.any():
            ins_active = active & ins_m.unsqueeze(1)
            if ins_active.any():
                ins_tok_ok += int((pred_tok[ins_active] == batch["out_target"][ins_active]).sum().item())
                ins_tok_n += int(ins_active.sum().item())

    return {
        "val_loss": total_loss / max(1, nb),
        "val_span_k1": span_k1 / max(1, span_n),
        "val_span_k6": span_k6 / max(1, span_n),
        "val_len_acc": len_ok / max(1, len_n),
        "val_ins_len_acc": ins_len_ok / max(1, ins_len_n),
        "val_single_k1": s_ok / max(1, s_n),
        "val_insert_tok_acc": ins_tok_ok / max(1, ins_tok_n),
    }


def is_plausible_c_insert(real_toks: list[str]) -> bool:
    """Fast syntactic filter rejecting obviously non-compiling C statements before consuming a beam slot."""
    if len(real_toks) < 2 or real_toks[-1] != ";":
        return False
    p_depth = 0
    b_depth = 0
    bad_before_semi = {"(", "[", ",", "=", "+=", "-=", "*=", "/=", "&=", "|=", "^=", "->", ".", "?", ":"}
    if real_toks[-2] in bad_before_semi:
        return False
    for idx, tok in enumerate(real_toks):
        if tok == "(":
            p_depth += 1
        elif tok == ")":
            p_depth -= 1
            if p_depth < 0:
                return False
        elif tok == "[":
            b_depth += 1
        elif tok == "]":
            b_depth -= 1
            if b_depth < 0:
                return False
        if idx > 0:
            prev = real_toks[idx - 1]
            if prev == ")" and tok == "(":
                return False
            if prev in ("->", ".") and tok in ("->", ".", ";", ")", "]", ","):
                return False
            if prev == "(" and tok in (";", ",", "->", "."):
                return False
    return p_depth == 0 and b_depth == 0


def apply_canonical_edit(draft_src: str, site_idx: int, edit_mode: int, real_toks: list[str]) -> str | None:
    dtoks = RT.lex_c(draft_src)
    if site_idx < 0 or site_idx >= len(dtoks) or not real_toks:
        return None
    if edit_mode == 1:
        return RT.apply_span_edit(draft_src, dtoks, site_idx, site_idx + 1, real_toks[:1])
    if not is_plausible_c_insert(real_toks):
        return None
    return RT.apply_span_edit(draft_src, dtoks, site_idx, site_idx, real_toks)


def grade_gcc_v3(
    model: CanonicalRelJv3,
    val_items: list[dict],
    device: torch.device,
    max_k: int = 16,
    enable_pass2: bool = True,
    max_workers: int = 10,
) -> dict:
    """Real KMC GCC zero-shot evaluation on all 618 unseen-repo tasks (K1, K4, K16, Pass 1 + Pass 2)."""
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
                raw = model.propose_edits(enc, bi, top_spans=8, cands_per_replace=4, len_branches=3, branches_per_len=3, n_rounds=4)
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

    def _dist(elf, task: UnifiedTask) -> tuple[int, int, int, int]:
        dw = normalize_corpus_words(elf["words"])
        dr = normalize_corpus_relocs(elf["relocs"])
        eg = build_effect_graph_diff(dw, dr, task.target_words, task.target_relocs, decoder=dec)
        return eg.fovea.distance_tuple()

    per_kind = Counter()
    hit_k1 = Counter()
    hit_k4 = Counter()
    hit_k16 = Counter()
    hit_p2 = Counter()
    p1_improved = Counter()

    with tempfile.TemporaryDirectory(prefix="eval_k1_v3_") as work, ThreadPoolExecutor(max_workers=max_workers) as pool:
        work_p = Path(work)

        def eval_one(idx: int):
            item = val_items[idx]
            task: UnifiedTask = item["task"]
            cands = all_cands[idx]
            base_dist = task.eg.fovea.distance_tuple() if task.eg else (999, 999, 999, 999)
            best_rank = None
            best_near = None  # (dist, src, elf, lmap)

            for r_i, (_sc, src) in enumerate(cands[:max_k], start=1):
                elf, _ = compile_unit_with_linemap(
                    task.recipe, task.context_c, src, task.function,
                    work_p, f"v{idx}_r{r_i}", with_lines=False,
                )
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
                _, lmap_n = compile_unit_with_linemap(
                    task.recipe, task.context_c, src_n, task.function,
                    work_p, f"v{idx}_lm", with_lines=True,
                )
                best_near = (d_n, src_n, elf_n, lmap_n)
            return idx, task.kind, task.edit_mode, best_rank, best_near

        p2_queue = []
        for idx, kind, mode, best_rank, best_near in pool.map(eval_one, range(len(val_items))):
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
                p1_improved[kind] += 1
                p2_queue.append((idx, best_near))

        # Pass 2 compile-and-polish on improved Pass-1 misses
        if enable_pass2 and p2_queue:
            p2_cands = []
            for idx, (_d, near_src, near_elf, near_lmap) in p2_queue:
                orig_task: UnifiedTask = val_items[idx]["task"]
                p2_task = UnifiedTask(
                    task_id=orig_task.task_id + "_p2",
                    project=orig_task.project, function=orig_task.function, split="val",
                    kind=orig_task.kind, edit_mode=orig_task.edit_mode, recipe=orig_task.recipe,
                    context_c=orig_task.context_c, draft_src=near_src, target_src=orig_task.target_src,
                    site_idx=0, target_tokens=orig_task.target_tokens,
                    draft_words=normalize_corpus_words(near_elf["words"]),
                    draft_relocs=normalize_corpus_relocs(near_elf["relocs"]),
                    target_words=orig_task.target_words, target_relocs=orig_task.target_relocs,
                    draft_sig=near_elf["byte_sig"], target_sig=orig_task.target_sig,
                    group_draft_key="", group_bit_key="", family_key="",
                    draft_line_to_asm=near_lmap,
                    field_offsets=orig_task.field_offsets, field_sizes=orig_task.field_sizes,
                    draft_rodata=near_elf.get("rodata") or [], target_rodata=orig_task.target_rodata,
                )
                p2_item = build_k1_v3_feature(p2_task, dec, {}, {}, {}, keep_task=True)
                batch = collate_canon_batch_v3([p2_item], device)
                with torch.no_grad(), torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                    enc = model.encode(batch)
                    raw = model.propose_edits(enc, 0, top_spans=6, cands_per_replace=4, len_branches=2, branches_per_len=2, n_rounds=4)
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
                    elf, _ = compile_unit_with_linemap(
                        orig_task.recipe, orig_task.context_c, src, orig_task.function,
                        work_p, f"p2_{idx}_r{ri}", with_lines=False,
                    )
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

    summary = {
        "n_val": tot,
        "all_k1": sum(hit_k1.values()) / max(1, tot),
        "all_k4": sum(hit_k4.values()) / max(1, tot),
        "all_k16": sum(hit_k16.values()) / max(1, tot),
        "all_p1p2": sum(hit_p2.values()) / max(1, tot),
        "single_n": s_tot,
        "single_k1": sum(hit_k1[k] for k in s_kinds) / max(1, s_tot),
        "single_k4": sum(hit_k4[k] for k in s_kinds) / max(1, s_tot),
        "single_k16": sum(hit_k16[k] for k in s_kinds) / max(1, s_tot),
        "insert_n": i_tot,
        "insert_k1": hit_k1["insert"] / max(1, i_tot),
        "insert_k4": hit_k4["insert"] / max(1, i_tot),
        "insert_k16": hit_k16["insert"] / max(1, i_tot),
        "insert_p1p2": hit_p2["insert"] / max(1, i_tot),
        "insert_p1_improved": p1_improved["insert"],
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
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--train-funcs", type=int, default=6500)
    ap.add_argument("--val-funcs", type=int, default=180)
    ap.add_argument("--epochs", type=int, default=18)
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--lr", type=float, default=6e-4)
    ap.add_argument("--wd", type=float, default=0.05)
    ap.add_argument("--dropout", type=float, default=0.12)
    ap.add_argument("--ls", type=float, default=0.03)
    ap.add_argument("--looped", action="store_true")
    ap.add_argument("--eval-only", action="store_true")
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--out-dir", type=str, default=str(REPO_ROOT / ".cache" / "bitfish-k1-v3-20261215"))
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    CACHE_PATH_V3.parent.mkdir(parents=True, exist_ok=True)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Device: {device} | K1 v3 | looped={args.looped} | ep={args.epochs} | wd={args.wd}", flush=True)

    RAW_TASK_CACHE = Path("/home/grant/decomp/bitfish-cache/canon_full_v3.pt")
    if args.eval_only:
        t0 = time.time()
        raw = torch.load(RAW_TASK_CACHE, weights_only=False)
        val_tasks = raw["val_tasks"]
        del raw
        dec = ProbeBitDecoder()
        val_items = [build_k1_v3_feature(t, dec, {}, {}, {}, keep_task=True) for t in val_tasks]
        model = CanonicalRelJv3(dropout=args.dropout, looped=args.looped).to(device)
        ckpt_path = out_dir / ("k1_v3_looped.pt" if args.looped else "k1_v3_untied.pt")
        model.load_state_dict(torch.load(ckpt_path, weights_only=True))
        print(f"Loaded {ckpt_path} in {time.time()-t0:.1f}s | Grading {len(val_items)} unseen-repo val tasks...", flush=True)
        gcc = grade_gcc_v3(model, val_items, device, max_k=16, enable_pass2=True, max_workers=args.workers)
        print(
            f"  => K1 v3 REAL GCC ZERO-SHOT: "
            f"ALL k1={100*gcc['all_k1']:.1f}% k4={100*gcc['all_k4']:.1f}% k16={100*gcc['all_k16']:.1f}% P1+P2={100*gcc['all_p1p2']:.1f}% | "
            f"SINGLE k1={100*gcc['single_k1']:.1f}% k4={100*gcc['single_k4']:.1f}% k16={100*gcc['single_k16']:.1f}% | "
            f"INSERT k1={100*gcc['insert_k1']:.1f}% k4={100*gcc['insert_k4']:.1f}% k16={100*gcc['insert_k16']:.1f}% P1+P2={100*gcc['insert_p1p2']:.1f}%",
            flush=True,
        )
        for k, m in gcc["by_kind"].items():
            print(f"     {k:8s} (n={m['n']:3d}): k1={100*m['k1']:5.1f}%  k4={100*m['k4']:5.1f}%  k16={100*m['k16']:5.1f}%  P1+P2={100*m['p1p2']:5.1f}%", flush=True)
        res_path = out_dir / ("k1_v3_looped_results.json" if args.looped else "k1_v3_untied_results.json")
        res_path.write_text(json.dumps({"gcc": gcc}, indent=2), encoding="utf8")
        print(f"Saved results to {res_path}", flush=True)
        return

    if CACHE_PATH_V3.exists():
        t0 = time.time()
        print(f"Loading cached K1 v3 features from {CACHE_PATH_V3}...", flush=True)
        cache = torch.load(CACHE_PATH_V3, weights_only=False)
        train_items = cache["train_items"]
        val_items = cache["val_items"]
        print(f"Loaded in {time.time() - t0:.1f}s | train={len(train_items)} | val={len(val_items)}", flush=True)
    else:
        t0 = time.time()
        if RAW_TASK_CACHE.exists():
            print(f"Loading pre-compiled tasks from {RAW_TASK_CACHE} (zero recompilation!)...", flush=True)
            raw = torch.load(RAW_TASK_CACHE, weights_only=False)
            train_tasks = raw["train_tasks"]
            val_tasks = raw["val_tasks"]
            del raw
            print(f"Loaded raw tasks in {time.time() - t0:.1f}s | train={len(train_tasks)} | val={len(val_tasks)}", flush=True)
        else:
            print("Harvesting unseen-repo val split (exact seed=20261215)...", flush=True)
            val_tasks, val_stats = harvest_unified_realc(
                "val", max_functions=args.val_funcs, single_sites_per_func=3, single_alts_per_site=2,
                inserts_per_func=2, add_sibling_pairs=False, seed=20261215, max_workers=args.workers,
            )
            val_sigs = {t.target_sig for t in val_tasks} | {t.draft_sig for t in val_tasks}
            print(f"Val tasks: {len(val_tasks)} ({val_stats}) [{time.time() - t0:.1f}s]", flush=True)

            t1 = time.time()
            print(f"Harvesting train split ({args.train_funcs} funcs)...", flush=True)
            train_tasks, train_stats = harvest_unified_realc(
                "train", max_functions=args.train_funcs, single_sites_per_func=4, single_alts_per_site=2,
                inserts_per_func=3, add_sibling_pairs=True, seed=20261215, max_workers=args.workers,
                forbidden_sigs=val_sigs,
            )
            print(f"Train tasks: {len(train_tasks)} ({train_stats}) [{time.time() - t1:.1f}s]", flush=True)

        t2 = time.time()
        dec = ProbeBitDecoder()
        d_map, b_map, t_map = {}, {}, {}
        val_items = [build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=True) for t in val_tasks]
        train_items = []
        while train_tasks:
            t = train_tasks.pop()
            it = build_k1_v3_feature(t, dec, d_map, b_map, t_map, keep_task=False)
            if it["representable"]:
                train_items.append(it)
        import gc
        gc.collect()
        rep_v = sum(1 for x in val_items if x["representable"])
        print(
            f"Featurized in {time.time() - t2:.1f}s: train_rep={len(train_items)} | "
            f"val_rep={rep_v}/{len(val_items)} ({100*rep_v/len(val_items):.1f}%)",
            flush=True,
        )

    model = CanonicalRelJv3(dropout=args.dropout, looped=args.looped).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"Model params: {n_params:,}", flush=True)

    opt = build_optimizer(model, lr=args.lr, weight_decay=args.wd)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.epochs, eta_min=args.lr * 0.1)

    rng = random.Random(20261215)
    best_score = -1.0
    best_ep = 0
    ckpt_path = out_dir / ("k1_v3_looped.pt" if args.looped else "k1_v3_untied.pt")
    history = []
    t_start = time.time()

    from eval.bitfish.train_eval_canon import build_family_batches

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

            # Discrete masked diffusion ONLY over active slots [0..len_target-1]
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
                span_loss = F.cross_entropy(flat_span.float(), span_tgt, label_smoothing=args.ls)

                len_logits, z_edit = model.predict_length(enc, batch["site_target"], batch["mode_target"])
                len_loss = F.cross_entropy(len_logits.float(), batch["len_target"], label_smoothing=args.ls)

                logits, _ = model.decode_masked(
                    enc, batch["site_target"], batch["mode_target"], out_in, batch["len_target"], z_edit=z_edit,
                )
                dec_loss = F.cross_entropy(logits[rand_m].float(), batch["out_target"][rand_m], label_smoothing=args.ls)

                cr_loss, _ = model.cross_rel.forward_loss(
                    z_edit.float(), enc["z_eff"].float(), enc["z_draft"].float(),
                    batch["draft_gids"], batch["bit_gids"], batch["tok_gids"],
                )
                loss = span_loss + 0.5 * len_loss + 1.2 * dec_loss + 0.20 * cr_loss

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
            # Composite K1-first model selection score
            sel = 0.45 * vm["val_span_k1"] + 0.25 * vm["val_single_k1"] + 0.20 * vm["val_insert_tok_acc"] + 0.10 * vm["val_ins_len_acc"]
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

    print(f"\n--- Grading BEST-VAL K1 v3 checkpoint (best_ep={best_ep}) with real KMC GCC ---", flush=True)
    model.load_state_dict(torch.load(ckpt_path, weights_only=True))
    gcc = grade_gcc_v3(model, val_items, device, max_k=16, enable_pass2=True, max_workers=args.workers)
    print(
        f"  => K1 v3 (ep {best_ep}) REAL GCC ZERO-SHOT: "
        f"ALL k1={100*gcc['all_k1']:.1f}% k4={100*gcc['all_k4']:.1f}% k16={100*gcc['all_k16']:.1f}% P1+P2={100*gcc['all_p1p2']:.1f}% | "
        f"SINGLE k1={100*gcc['single_k1']:.1f}% k4={100*gcc['single_k4']:.1f}% k16={100*gcc['single_k16']:.1f}% | "
        f"INSERT k1={100*gcc['insert_k1']:.1f}% k4={100*gcc['insert_k4']:.1f}% k16={100*gcc['insert_k16']:.1f}% P1+P2={100*gcc['insert_p1p2']:.1f}%",
        flush=True,
    )
    for k, m in gcc["by_kind"].items():
        print(f"     {k:8s} (n={m['n']:3d}): k1={100*m['k1']:5.1f}%  k4={100*m['k4']:5.1f}%  k16={100*m['k16']:5.1f}%  P1+P2={100*m['p1p2']:5.1f}%", flush=True)

    res_path = out_dir / ("k1_v3_looped_results.json" if args.looped else "k1_v3_untied_results.json")
    res_path.write_text(json.dumps({"best_ep": best_ep, "history": history, "gcc": gcc}, indent=2), encoding="utf8")
    print(f"Saved results to {res_path}", flush=True)


if __name__ == "__main__":
    main()
