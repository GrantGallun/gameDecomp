"""Unified Multi-Repo Dataset Harvester (Single-Token Repairs + Multi-Token Statement Insertions).

Produces `UnifiedTask` examples from `kmc_o2_v1.jsonl` strictly honoring the repo-level
train vs. unseen-val split (`Quake`, `cJSON`, `zlib`, `openlibm`, `tiny-AES-c`, `microui`),
with single-pass `-g` draft line maps, `CTypeDB` struct field offsets, `.rodata` bytes,
and multi-sibling counterfactual pairs.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
from pathlib import Path
import random
import sys
import tempfile
from typing import Sequence

import numpy as np
import torch

REPO_ROOT = Path(__file__).resolve().parents[2]
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
for _p in (REPO_ROOT, _RELJ_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import relj_tok as RT  # type: ignore  # noqa: E402
from tools.raw_binary_units import VAL_PROJECTS  # noqa: E402
from eval.bitfish.canonical import (  # noqa: E402
    CanonicalTable,
    EOS_ID,
    PAD_ID,
    canonicalize_instance,
)
from eval.bitfish.canon_model import MAX_OUT_LEN  # noqa: E402
from eval.bitfish.effect_graph import (  # noqa: E402
    EffectGraphDiff,
    ProbeBitDecoder,
    build_effect_graph_diff,
    normalize_corpus_relocs,
    normalize_corpus_words,
)
from eval.bitfish.effect_model import MAX_C_TOKS, MAX_EFF_NODES, featurize_effect_graph  # noqa: E402
from eval.bitfish.realc_permuter import (  # noqa: E402
    CORPUS_PATH,
    compile_unit_with_linemap,
    extract_struct_field_map,
    propose_realc_mutations,
)
from eval.bitfish.skeleton import extract_deletable_statements  # noqa: E402


@dataclass
class UnifiedTask:
    task_id: str
    project: str
    function: str
    split: str
    kind: str                       # "const" | "op" | "var" | "field" | "type" | "insert"
    edit_mode: int                  # 0=INSERT multi-token statement, 1=REPLACE single token
    recipe: str
    context_c: str
    draft_src: str
    target_src: str
    site_idx: int
    target_tokens: list[str]        # len 1 for REPLACE, len 2..15 for INSERT
    draft_words: list[tuple[int, int]]
    draft_relocs: list[str]
    target_words: list[tuple[int, int]]
    target_relocs: list[str]
    draft_sig: str
    target_sig: str
    group_draft_key: str
    group_bit_key: str
    family_key: str
    draft_line_to_asm: list[set[int]] = field(default_factory=list)
    field_offsets: dict[str, set[int]] = field(default_factory=dict)
    field_sizes: dict[str, set[int]] = field(default_factory=dict)
    draft_rodata: list[dict] = field(default_factory=list)
    target_rodata: list[dict] = field(default_factory=list)
    eg: EffectGraphDiff | None = None


def harvest_unified_realc(
    split: str,
    max_functions: int = 1200,
    single_sites_per_func: int = 4,
    single_alts_per_site: int = 2,
    inserts_per_func: int = 3,
    add_sibling_pairs: bool = True,
    seed: int = 20261215,
    max_workers: int = 10,
    forbidden_sigs: set[str] | None = None,
) -> tuple[list[UnifiedTask], dict[str, int]]:
    """Harvest both single-token mutations AND real multi-token deleted-statement insertions."""
    rng = random.Random(seed)
    forbidden = set(forbidden_sigs or ())
    dec = ProbeBitDecoder()

    pool_rows = []
    for line in CORPUS_PATH.read_text(encoding="utf8").splitlines():
        r = json.loads(line)
        is_val = (r["project"] in VAL_PROJECTS) or (r.get("split") == "val")
        if split == "val" and not is_val:
            continue
        if split == "train" and is_val:
            continue
        if not (6 <= len(r["words"]) <= 110):
            continue
        if len(r["fn_c"]) > 3200:
            continue
        pool_rows.append(r)

    rng.shuffle(pool_rows)
    selected = pool_rows[:max_functions]

    ctx_cache: dict[str, tuple[dict[str, set[int]], dict[str, set[int]]]] = {}
    row_field_maps: list[tuple[dict[str, set[int]], dict[str, set[int]]]] = []
    for r in selected:
        c = r["context_c"]
        if c not in ctx_cache:
            ctx_cache[c] = extract_struct_field_map(c)
        row_field_maps.append(ctx_cache[c])

    # Jobs: (r_idx, edit_mode, kind, site_idx, target_toks, mut_tok_label, draft_src)
    jobs: list[tuple[int, int, str, int, list[str], str, str]] = []
    for r_idx, r in enumerate(selected):
        dtoks = RT.lex_c(r["fn_c"])
        if len(dtoks) > MAX_C_TOKS - 4:
            continue
        f_offs, _ = row_field_maps[r_idx]

        # 1. Single-token mutations (mode=1: REPLACE)
        muts = propose_realc_mutations(
            r["fn_c"], r["context_c"], f_offs, rng,
            max_sites=single_sites_per_func, alts_per_site=single_alts_per_site,
        )
        for kind, site_idx, orig_tok, mut_tok in muts:
            mut_src = RT.apply_span_edit(r["fn_c"], dtoks, site_idx, site_idx + 1, [mut_tok])
            if mut_src != r["fn_c"]:
                jobs.append((r_idx, 1, kind, site_idx, [orig_tok], mut_tok, mut_src))

        # 2. Multi-token statement deletions -> real INSERT tasks (mode=0: INSERT)
        stmts = extract_deletable_statements(dtoks)
        if stmts:
            rng.shuffle(stmts)
            for start_i, end_i, stmt_toks in stmts[:inserts_per_func]:
                if len(stmt_toks) > MAX_OUT_LEN - 1:
                    continue
                reduced_src = RT.apply_span_edit(r["fn_c"], dtoks, start_i, end_i, [])
                if reduced_src != r["fn_c"]:
                    # After deleting [start_i..end_i), the insertion point in reduced_src is `start_i`!
                    jobs.append((r_idx, 0, "insert", start_i, list(stmt_toks), f"del_{start_i}_{end_i}", reduced_src))

    stats = Counter()
    stats["selected_funcs"] = len(selected)
    stats["compile_jobs"] = len(jobs)

    base_elfs: dict[int, dict] = {}
    compiled_by_func: dict[int, list[tuple[int, str, int, list[str], str, str, dict, list[set[int]]]]] = defaultdict(list)

    with tempfile.TemporaryDirectory(prefix=f"canon_{split}_") as work, ThreadPoolExecutor(max_workers=max_workers) as pool:
        work_p = Path(work)

        def run_base(item):
            r_idx, r = item
            elf, _ = compile_unit_with_linemap(r["recipe"], r["context_c"], r["fn_c"], r["function"], work_p, f"b{r_idx}", with_lines=False)
            return r_idx, elf

        for r_idx, elf in pool.map(run_base, enumerate(selected)):
            if elf and elf["words"] == selected[r_idx]["words"]:
                base_elfs[r_idx] = elf

        def run_job(item):
            ji, (r_idx, mode, kind, site_idx, tgt_toks, lbl, draft_src) = item
            if r_idx not in base_elfs:
                return ji, r_idx, mode, kind, site_idx, tgt_toks, lbl, draft_src, None, []
            r = selected[r_idx]
            elf, lmap = compile_unit_with_linemap(
                r["recipe"], r["context_c"], draft_src, r["function"], work_p, f"m{ji}", with_lines=True,
            )
            return ji, r_idx, mode, kind, site_idx, tgt_toks, lbl, draft_src, elf, lmap

        for ji, r_idx, mode, kind, site_idx, tgt_toks, lbl, draft_src, elf, lmap in pool.map(run_job, enumerate(jobs)):
            if not elf:
                stats["compile_fail"] += 1
                continue
            b_elf = base_elfs[r_idx]
            if elf["byte_sig"] == b_elf["byte_sig"]:
                stats["noop_asm"] += 1
                continue
            if elf["byte_sig"] in forbidden or b_elf["byte_sig"] in forbidden:
                stats["forbidden_skip"] += 1
                continue
            stats["compile_distinct"] += 1
            compiled_by_func[r_idx].append((mode, kind, site_idx, tgt_toks, lbl, draft_src, elf, lmap))

    tasks: list[UnifiedTask] = []

    def make_task(
        r: dict,
        mode: int,
        kind: str,
        site_idx: int,
        draft_src: str,
        target_src: str,
        tgt_toks: list[str],
        d_elf: dict,
        d_lmap: list[set[int]],
        t_elf: dict,
        f_offs: dict[str, set[int]],
        f_sizes: dict[str, set[int]],
        tag: str,
    ) -> UnifiedTask | None:
        d_toks = RT.lex_c(draft_src)
        if site_idx >= len(d_toks) or len(d_toks) >= MAX_C_TOKS:
            return None
        d_words = normalize_corpus_words(d_elf["words"])
        d_rels = normalize_corpus_relocs(d_elf["relocs"])
        t_words = normalize_corpus_words(t_elf["words"])
        t_rels = normalize_corpus_relocs(t_elf["relocs"])
        eg = build_effect_graph_diff(
            d_words, d_rels, t_words, t_rels, decoder=dec,
            cur_rodata=d_elf.get("rodata"), tgt_rodata=t_elf.get("rodata"),
        )
        if eg.fovea.is_exact_match() or not eg.nodes:
            return None
        return UnifiedTask(
            task_id=f"{r['id']}_m{mode}_s{site_idx}_{tag}",
            project=r["project"],
            function=r["function"],
            split=split,
            kind=kind,
            edit_mode=mode,
            recipe=r["recipe"],
            context_c=r["context_c"],
            draft_src=draft_src,
            target_src=target_src,
            site_idx=site_idx,
            target_tokens=tgt_toks,
            draft_words=d_words,
            draft_relocs=d_rels,
            target_words=t_words,
            target_relocs=t_rels,
            draft_sig=d_elf["byte_sig"],
            target_sig=t_elf["byte_sig"],
            group_draft_key=f"{r['id']}:s{site_idx}:d={d_elf['byte_sig']}",
            group_bit_key=f"{r['id']}:s{site_idx}:t={t_elf['byte_sig']}",
            family_key=f"{r['id']}:s{site_idx}",
            draft_line_to_asm=d_lmap,
            field_offsets=f_offs,
            field_sizes=f_sizes,
            draft_rodata=d_elf.get("rodata") or [],
            target_rodata=t_elf.get("rodata") or [],
            eg=eg,
        )

    for r_idx, entries in compiled_by_func.items():
        r = selected[r_idx]
        b_elf = base_elfs[r_idx]
        f_offs, f_sizes = row_field_maps[r_idx]

        single_by_site: dict[int, list[tuple[str, list[str], str, str, dict, list[set[int]]]]] = defaultdict(list)
        for mode, kind, site_idx, tgt_toks, lbl, draft_src, elf, lmap in entries:
            tsk = make_task(
                r, mode, kind, site_idx, draft_src, r["fn_c"], tgt_toks,
                elf, lmap, b_elf, f_offs, f_sizes, lbl,
            )
            if tsk is not None:
                tasks.append(tsk)
                stats[f"kind:{kind}"] += 1
                if mode == 1:
                    single_by_site[site_idx].append((kind, tgt_toks, lbl, draft_src, elf, lmap))

        if add_sibling_pairs:
            for site_idx, s_entries in single_by_site.items():
                if len(s_entries) < 2:
                    continue
                k0, _orig, tok0, src0, elf0, lmap0 = s_entries[0]
                for _k1, _orig1, tok1, src1, elf1, _lmap1 in s_entries[1:3]:
                    if elf0["byte_sig"] == elf1["byte_sig"] or tok0 == tok1:
                        continue
                    tsk_sib = make_task(
                        r, 1, k0, site_idx, src0, src1, [tok1],
                        elf0, lmap0, elf1, f_offs, f_sizes, f"sib_{tok0}_{tok1}",
                    )
                    if tsk_sib is not None:
                        tasks.append(tsk_sib)
                        stats["sibling_pairs_added"] += 1
                        stats[f"kind:{k0}"] += 1

    stats["total_tasks"] = len(tasks)
    return tasks, dict(stats)


def build_canon_feature(
    task: UnifiedTask,
    decoder: ProbeBitDecoder,
    d_map: dict[str, int],
    b_map: dict[str, int],
    t_map: dict[str, int],
    permute_rng: random.Random | None = None,
) -> tuple[dict | None, CanonicalTable]:
    """Featurize a `UnifiedTask` into canonical tensors (supports per-epoch random ID permutation!)."""
    dtoks = RT.lex_c(task.draft_src)
    eg = task.eg or build_effect_graph_diff(
        task.draft_words, task.draft_relocs, task.target_words, task.target_relocs,
        decoder=decoder, cur_rodata=task.draft_rodata, tgt_rodata=task.target_rodata,
    )
    table = canonicalize_instance(
        task.draft_src,
        dtoks,
        eg,
        draft_words=task.draft_words,
        draft_line_to_asm=task.draft_line_to_asm,
        field_offsets=task.field_offsets,
        field_sizes=task.field_sizes,
        permute_rng=permute_rng,
        context_c=task.context_c,
    )

    tgt_canon = table.encode_tokens(task.target_tokens)
    representable = (tgt_canon is not None and len(tgt_canon) < MAX_OUT_LEN)
    if representable:
        out_target = list(tgt_canon) + [EOS_ID] * (MAX_OUT_LEN - len(tgt_canon))
    else:
        out_target = [PAD_ID] * MAX_OUT_LEN

    ef = featurize_effect_graph(eg, use_effect_graph=True)

    # Draft auxiliary positional + `-g` J_SA features [MAX_C_TOKS, 8] & j_ce [MAX_C_TOKS, MAX_EFF_NODES]
    n_tok = min(len(table.draft_canon_ids), MAX_C_TOKS)
    draft_ids = list(table.draft_canon_ids[:n_tok]) + [PAD_ID] * (MAX_C_TOKS - n_tok)
    draft_mask = [True] * n_tok + [False] * (MAX_C_TOKS - n_tok)

    sem_cur_idxs: set[int] = set()
    adj_cur_idxs: set[int] = set()
    first_div_cur = eg.fovea.first_div_cur_idx
    for node in eg.nodes[:MAX_EFF_NODES]:
        if not node.is_frame_spill and node.cur_idx >= 0:
            sem_cur_idxs.add(node.cur_idx)
            adj_cur_idxs.update((node.cur_idx - 1, node.cur_idx, node.cur_idx + 1))

    draft_aux: list[list[float]] = []
    j_ce = [[0.0] * MAX_EFF_NODES for _ in range(MAX_C_TOKS)]
    body_started = False
    for i in range(n_tok):
        txt = dtoks[i].text
        prev = dtoks[i - 1].text if i > 0 else ""
        if txt == "{":
            body_started = True
        ln = table.tok_lines[i] if i < len(table.tok_lines) else -1
        line_insns = task.draft_line_to_asm[ln] if (0 <= ln < len(task.draft_line_to_asm)) else set()
        hits_exact = bool(line_insns & sem_cur_idxs)
        hits_first = (first_div_cur >= 0 and first_div_cur in line_insns)
        hits_adj = bool(line_insns & adj_cur_idxs)
        if hits_exact or hits_adj:
            for k_idx, node in enumerate(eg.nodes[:MAX_EFF_NODES]):
                if node.cur_idx in line_insns:
                    j_ce[i][k_idx] = 1.0
                elif (node.cur_idx - 1) in line_insns or (node.cur_idx + 1) in line_insns:
                    j_ce[i][k_idx] = 0.5
        draft_aux.append([
            1.0 if body_started else 0.0,
            float(i) / max(1.0, float(n_tok)),
            1.0 if hits_exact else 0.0,
            1.0 if hits_first else 0.0,
            1.0 if hits_adj else 0.0,
            float(len(line_insns & sem_cur_idxs)) / max(1.0, float(len(sem_cur_idxs))),
            1.0 if prev in ("{", "}", ";") else 0.0,
            1.0 if txt in ("int", "char", "short", "unsigned", "signed", "float", "double", "void") else 0.0,
        ])
    while len(draft_aux) < MAX_C_TOKS:
        draft_aux.append([0.0] * 8)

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
        "out_target": np.asarray(out_target, dtype=np.int16),
        "representable": representable,
        "draft_gid": d_map.setdefault(task.group_draft_key, len(d_map)),
        "bit_gid": b_map.setdefault(task.group_bit_key, len(b_map)),
        "tok_gid": t_map.setdefault(" ".join(task.target_tokens), len(t_map)),
        "task": task,
        "table": table,
    }
    return item, table
