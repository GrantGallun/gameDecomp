"""From-Scratch Prefix Construction Harvester + Iterative Lock-and-Key Function Builder.

Extends `canon_data.py` with:
  1. `extract_top_level_body_statements(dtoks)`: extracts ordered top-level statements
     `[S_1, ..., S_k]` after local declarations inside a function body `{ ... }`.
  2. `harvest_construction_trajectories(split, ...)`: generates real KMC GCC compiled
     prefix construction steps:
       `{ decls; }` -> insert `S_1` (against FULL target binary!)
       `{ decls; S_1; }` -> insert `S_2` (against FULL target binary!)
       ...
     so the model learns to peel off statements one lock-and-key step at a time from an
     empty body, strictly honoring repo-level `train` vs. `val` isolation.
  3. `construct_from_scratch_eval(...)`: starts from an EMPTY function body `{ decls; }`
     on unseen-repo functions, runs iterative compile -> fish residual -> propose top-K edit
     -> accept strict binary-distance improvement (or exact match!) up to `max_steps` rounds,
     and classifies every failure mode to expose the exact remaining blind spots.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
from pathlib import Path
import random
import sys
import tempfile
from typing import Sequence

import torch

REPO_ROOT = Path(__file__).resolve().parents[2]
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
for _p in (REPO_ROOT, _RELJ_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import relj_tok as RT  # type: ignore  # noqa: E402
from tools.raw_binary_units import VAL_PROJECTS  # noqa: E402
from eval.bitfish.canon_data import UnifiedTask  # noqa: E402
from eval.bitfish.canon_model import MAX_OUT_LEN  # noqa: E402
from eval.bitfish.canon_model_v3 import CanonicalRelJv3, collate_canon_batch_v3  # noqa: E402
from eval.bitfish.canonical_v3 import CanonicalTableV3  # noqa: E402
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
)
from eval.bitfish.skeleton import _DECL_STARTERS, _FIXED_KEYWORDS, _IDENT_RE  # noqa: E402


def extract_top_level_body_statements(dtoks) -> tuple[int, int, list[tuple[int, int, list[str]]]]:
    """Return `(stmt_region_start, body_close_idx, [(s_start, s_end, stmt_toks), ...])`.

    Splits a function body `{ decls... ; S_1 ; S_2 ; ... ; S_k ; }` into its declaration
    prefix (kept intact) and its ordered list of top-level executable statements.
    Returns `(-1, -1, [])` if the body has nested `{...}` blocks or statements longer than
    `MAX_OUT_LEN - 1` tokens (keeps clean straight-line / single-line-if functions for
    exact step-by-step from-scratch construction).
    """
    toks = [t.text for t in dtoks]
    n = len(toks)
    body_open = next((i for i, t in enumerate(toks) if t == "{"), -1)
    if body_open < 0:
        return -1, -1, []
    # Find matching closing `}` of function body
    depth = 0
    body_close = -1
    for i in range(body_open, n):
        if toks[i] == "{":
            depth += 1
        elif toks[i] == "}":
            depth -= 1
            if depth == 0:
                body_close = i
                break
    if body_close <= body_open + 1:
        return -1, -1, []

    # Parse top-level statements inside (body_open + 1 .. body_close)
    i = body_open + 1
    in_decls = True
    stmt_region_start = -1
    stmts: list[tuple[int, int, list[str]]] = []

    while i < body_close:
        if toks[i] == ";":
            i += 1
            continue
        # Reject functions with nested braces `{` inside executable body for pure straight-line construction
        is_decl = False
        if in_decls:
            if toks[i] in _DECL_STARTERS:
                is_decl = True
            elif (
                i + 1 < body_close
                and _IDENT_RE.match(toks[i])
                and toks[i] not in _FIXED_KEYWORDS
                and (_IDENT_RE.match(toks[i + 1]) or toks[i + 1] == "*")
            ):
                is_decl = True

        # Scan to terminating `;` at paren/bracket depth 0
        j = i
        p_depth = b_depth = 0
        has_brace = False
        while j < body_close:
            tk = toks[j]
            if tk in ("{", "}"):
                has_brace = True
                break
            if tk == "(":
                p_depth += 1
            elif tk == ")":
                p_depth -= 1
            elif tk == "[":
                b_depth += 1
            elif tk == "]":
                b_depth -= 1
            elif tk == ";" and p_depth == 0 and b_depth == 0:
                j += 1
                break
            j += 1
        if has_brace or j > body_close or toks[j - 1] != ";":
            return -1, -1, []

        if is_decl:
            i = j
            continue

        in_decls = False
        if stmt_region_start < 0:
            stmt_region_start = i
        stmt_toks = toks[i:j]
        if (
            not (2 <= len(stmt_toks) <= MAX_OUT_LEN - 1)
            or any(t.startswith('"') or t.startswith("'") for t in stmt_toks)
        ):
            return -1, -1, []
        stmts.append((i, j, stmt_toks))
        i = j

    if stmt_region_start < 0 or not (1 <= len(stmts) <= 6):
        return -1, -1, []
    return stmt_region_start, body_close, stmts


@dataclass
class ScratchEvalCase:
    task_id: str
    project: str
    function: str
    recipe: str
    context_c: str
    empty_src: str
    target_src: str
    n_stmts: int
    stmts: list[list[str]]
    target_words: list[tuple[int, int]]
    target_relocs: list[str]
    target_sig: str
    target_rodata: list[dict]
    field_offsets: dict[str, set[int]]
    field_sizes: dict[str, set[int]]


def harvest_construction_trajectories(
    split: str,
    max_functions: int = 8500,
    seed: int = 20261215,
    max_workers: int = 10,
    forbidden_sigs: set[str] | None = None,
) -> tuple[list[UnifiedTask], list[ScratchEvalCase], dict[str, int]]:
    """Harvest prefix-by-prefix from-scratch construction tasks (`{}` -> `S_1` -> ... -> `S_k`)."""
    rng = random.Random(seed + 7)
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
        if not (4 <= len(r["words"]) <= 120):
            continue
        if len(r["fn_c"]) > 3200:
            continue
        pool_rows.append(r)

    rng.shuffle(pool_rows)
    selected = pool_rows[:max_functions]

    ctx_cache: dict[str, tuple[dict[str, set[int]], dict[str, set[int]]]] = {}
    cand_funcs = []
    for r_idx, r in enumerate(selected):
        dtoks = RT.lex_c(r["fn_c"])
        if len(dtoks) >= MAX_C_TOKS - 4:
            continue
        region_start, body_close, stmts = extract_top_level_body_statements(dtoks)
        if not stmts:
            continue
        c = r["context_c"]
        if c not in ctx_cache:
            ctx_cache[c] = extract_struct_field_map(c)
        cand_funcs.append((r_idx, r, dtoks, region_start, body_close, stmts, ctx_cache[c]))

    # Build prefix compile jobs: for each prefix m in [0..len(stmts)-1], delete stmts[m:] -> target is stmts[m]!
    jobs = []
    for cf_idx, (r_idx, r, dtoks, region_start, body_close, stmts, _fmap) in enumerate(cand_funcs):
        for m in range(len(stmts)):
            del_start = stmts[m][0]
            del_end = stmts[-1][1]
            prefix_src = RT.apply_span_edit(r["fn_c"], dtoks, del_start, del_end, [])
            if prefix_src != r["fn_c"]:
                jobs.append((cf_idx, m, del_start, stmts[m][2], prefix_src))

    stats = Counter()
    stats["eligible_funcs"] = len(cand_funcs)
    stats["prefix_jobs"] = len(jobs)

    base_elfs: dict[int, dict] = {}
    prefix_compiled: dict[tuple[int, int], tuple[str, list[str], int, dict, list[set[int]]]] = {}

    with tempfile.TemporaryDirectory(prefix=f"construct_{split}_") as work, ThreadPoolExecutor(max_workers=max_workers) as pool:
        work_p = Path(work)

        def run_base(item):
            cf_idx, (_r_idx, r, *_rest) = item
            elf, _ = compile_unit_with_linemap(r["recipe"], r["context_c"], r["fn_c"], r["function"], work_p, f"cb{cf_idx}", with_lines=False)
            return cf_idx, elf

        for cf_idx, elf in pool.map(run_base, enumerate(cand_funcs)):
            if elf and elf["words"] == cand_funcs[cf_idx][1]["words"]:
                base_elfs[cf_idx] = elf

        def run_prefix(item):
            ji, (cf_idx, m, site_idx, next_toks, prefix_src) = item
            if cf_idx not in base_elfs:
                return cf_idx, m, site_idx, next_toks, prefix_src, None, []
            r = cand_funcs[cf_idx][1]
            elf, lmap = compile_unit_with_linemap(
                r["recipe"], r["context_c"], prefix_src, r["function"], work_p, f"cp{ji}", with_lines=True,
            )
            return cf_idx, m, site_idx, next_toks, prefix_src, elf, lmap

        for cf_idx, m, site_idx, next_toks, prefix_src, elf, lmap in pool.map(run_prefix, enumerate(jobs)):
            if not elf:
                stats["compile_fail"] += 1
                continue
            b_elf = base_elfs[cf_idx]
            if elf["byte_sig"] == b_elf["byte_sig"]:
                stats["noop_asm"] += 1
                continue
            if b_elf["byte_sig"] in forbidden:
                stats["forbidden_skip"] += 1
                continue
            prefix_compiled[(cf_idx, m)] = (prefix_src, next_toks, site_idx, elf, lmap)
            stats["prefix_ok"] += 1

    tasks: list[UnifiedTask] = []
    eval_cases: list[ScratchEvalCase] = []

    for cf_idx, (_r_idx, r, _dtoks, _rs, _bc, stmts, (f_offs, f_sizes)) in enumerate(cand_funcs):
        if cf_idx not in base_elfs:
            continue
        b_elf = base_elfs[cf_idx]
        t_words = normalize_corpus_words(b_elf["words"])
        t_rels = normalize_corpus_relocs(b_elf["relocs"])

        if (cf_idx, 0) in prefix_compiled:
            empty_src = prefix_compiled[(cf_idx, 0)][0]
            eval_cases.append(ScratchEvalCase(
                task_id=r["id"],
                project=r["project"],
                function=r["function"],
                recipe=r["recipe"],
                context_c=r["context_c"],
                empty_src=empty_src,
                target_src=r["fn_c"],
                n_stmts=len(stmts),
                stmts=[s[2] for s in stmts],
                target_words=t_words,
                target_relocs=t_rels,
                target_sig=b_elf["byte_sig"],
                target_rodata=b_elf.get("rodata") or [],
                field_offsets=f_offs,
                field_sizes=f_sizes,
            ))

        for m in range(len(stmts)):
            entry = prefix_compiled.get((cf_idx, m))
            if entry is None:
                continue
            prefix_src, next_toks, site_idx, p_elf, p_lmap = entry
            d_toks = RT.lex_c(prefix_src)
            if site_idx >= len(d_toks) or len(d_toks) >= MAX_C_TOKS:
                continue
            d_words = normalize_corpus_words(p_elf["words"])
            d_rels = normalize_corpus_relocs(p_elf["relocs"])
            eg = build_effect_graph_diff(
                d_words, d_rels, t_words, t_rels, decoder=dec,
                cur_rodata=p_elf.get("rodata"), tgt_rodata=b_elf.get("rodata"),
            )
            if eg.fovea.is_exact_match() or not eg.nodes:
                continue
            tasks.append(UnifiedTask(
                task_id=f"{r['id']}_construct_m{m}",
                project=r["project"],
                function=r["function"],
                split=split,
                kind="construct",
                edit_mode=0,
                recipe=r["recipe"],
                context_c=r["context_c"],
                draft_src=prefix_src,
                target_src=r["fn_c"],
                site_idx=site_idx,
                target_tokens=list(next_toks),
                draft_words=d_words,
                draft_relocs=d_rels,
                target_words=t_words,
                target_relocs=t_rels,
                draft_sig=p_elf["byte_sig"],
                target_sig=b_elf["byte_sig"],
                group_draft_key=f"{r['id']}:c{m}:d={p_elf['byte_sig']}",
                group_bit_key=f"{r['id']}:c{m}:t={b_elf['byte_sig']}",
                family_key=f"{r['id']}:c{m}",
                draft_line_to_asm=p_lmap,
                field_offsets=f_offs,
                field_sizes=f_sizes,
                draft_rodata=p_elf.get("rodata") or [],
                target_rodata=b_elf.get("rodata") or [],
                eg=eg,
            ))

    stats["total_construct_tasks"] = len(tasks)
    stats["eval_cases"] = len(eval_cases)
    return tasks, eval_cases, dict(stats)


def evaluate_from_scratch(
    model: CanonicalRelJv3,
    cases: Sequence[ScratchEvalCase],
    device: torch.device,
    max_steps: int = 8,
    beam_k: int = 8,
    beam_width: int = 3,
    max_workers: int = 10,
) -> dict:
    """Iteratively construct unseen-repo functions from EMPTY `{ decls; }` using real KMC GCC.

    Uses a dead-code-aware multi-state beam (`beam_width=3`): prioritizes strictly distance-reducing
    edits, and preserves up to 1 dead-code-neutral (`d_c == cur_dist`, compiling `INSERT`) branch
    so temporary assignments eliminated by KMC GCC `-O2` on step 1 can be consumed on step 2.
    """
    from eval.bitfish.train_eval_k1 import apply_canonical_edit, build_k1_v3_feature

    model.eval()
    dec = ProbeBitDecoder()
    solved_k1_only = 0
    solved_beam = 0
    by_nstmts = Counter()
    solved_by_nstmts = Counter()
    fail_reasons = Counter()
    sample_traces = []

    with tempfile.TemporaryDirectory(prefix="scratch_eval_") as work, ThreadPoolExecutor(max_workers=max_workers) as pool:
        work_p = Path(work)

        for ci, case in enumerate(cases):
            by_nstmts[case.n_stmts] += 1
            cur_src = case.empty_src
            elf0, lmap0 = compile_unit_with_linemap(
                case.recipe, case.context_c, cur_src, case.function, work_p, f"s{ci}_init", with_lines=True,
            )
            if not elf0:
                fail_reasons["init_compile_fail"] += 1
                continue
            eg0 = build_effect_graph_diff(
                normalize_corpus_words(elf0["words"]),
                normalize_corpus_relocs(elf0["relocs"]),
                case.target_words, case.target_relocs, decoder=dec, max_nodes=64,
                cur_rodata=elf0.get("rodata"), tgt_rodata=case.target_rodata,
            )
            init_dist = eg0.fovea.distance_tuple()
            # Active beam states: (dist, all_rank1, src, elf, lmap, trace)
            active_states = [(init_dist, True, cur_src, elf0, lmap0, [])]
            visited_srcs = {cur_src}
            matched = False
            matched_rank1 = False
            steps_taken = 0
            best_trace = []
            best_dist = init_dist
            had_any_compile = False

            for step in range(max_steps):
                # Expand up to `beam_width` active states in parallel!
                next_improved = []
                next_neutral = []
                any_cands_step = False
                any_comp_step = False

                per_state_k = beam_k if len(active_states) == 1 else max(4, beam_k // len(active_states) + 1)
                for st_i, (st_dist, st_r1, st_src, st_elf, st_lmap, st_trace) in enumerate(active_states):
                    t_obj = UnifiedTask(
                        task_id=f"{case.task_id}_step{step}_st{st_i}",
                        project=case.project, function=case.function, split="val",
                        kind="construct", edit_mode=0, recipe=case.recipe,
                        context_c=case.context_c, draft_src=st_src, target_src=case.target_src,
                        site_idx=0, target_tokens=case.stmts[0],
                        draft_words=normalize_corpus_words(st_elf["words"]),
                        draft_relocs=normalize_corpus_relocs(st_elf["relocs"]),
                        target_words=case.target_words, target_relocs=case.target_relocs,
                        draft_sig=st_elf["byte_sig"], target_sig=case.target_sig,
                        group_draft_key="", group_bit_key="", family_key="",
                        draft_line_to_asm=st_lmap,
                        field_offsets=case.field_offsets, field_sizes=case.field_sizes,
                        draft_rodata=st_elf.get("rodata") or [], target_rodata=case.target_rodata,
                    )
                    item = build_k1_v3_feature(t_obj, dec, {}, {}, {}, keep_task=True)
                    batch = collate_canon_batch_v3([item], device)
                    with torch.no_grad(), torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=(device.type == "cuda")):
                        enc = model.encode(batch)
                        raw = model.propose_edits(enc, 0, top_spans=8, cands_per_replace=4, len_branches=3, branches_per_len=3, n_rounds=4)
                    tbl: CanonicalTableV3 = item["table"]
                    cands = []
                    seen_local = set(visited_srcs)
                    for _sc, si, mi, cids in raw:
                        real_toks = tbl.decode_ids(cids)
                        ns = apply_canonical_edit(st_src, si, mi, real_toks)
                        if ns and ns not in seen_local:
                            seen_local.add(ns)
                            cands.append((mi, " ".join(real_toks), ns))
                            if len(cands) >= per_state_k:
                                break
                    if not cands:
                        continue
                    any_cands_step = True

                    def _compile_cand(args):
                        ri, (mi, txt, ns) = args
                        elf, _ = compile_unit_with_linemap(
                            case.recipe, case.context_c, ns, case.function,
                            work_p, f"s{ci}_t{step}_b{st_i}_r{ri}", with_lines=False,
                        )
                        return ri, mi, txt, ns, elf

                    compiled = list(pool.map(_compile_cand, enumerate(cands)))
                    for ri, mi, txt, ns, elf in compiled:
                        if not elf:
                            continue
                        any_comp_step = True
                        had_any_compile = True
                        if elf["byte_sig"] == case.target_sig:
                            matched = True
                            matched_rank1 = st_r1 and (ri == 0)
                            steps_taken = step + 1
                            best_trace = st_trace + [f"step{step}(r{ri+1},m{mi}): {txt} -> EXACT MATCH!"]
                            best_dist = (0, 0, 0, 0)
                            break
                        eg_c = build_effect_graph_diff(
                            normalize_corpus_words(elf["words"]),
                            normalize_corpus_relocs(elf["relocs"]),
                            case.target_words, case.target_relocs, decoder=dec, max_nodes=64,
                            cur_rodata=elf.get("rodata"), tgt_rodata=case.target_rodata,
                        )
                        d_c = eg_c.fovea.distance_tuple()
                        entry = (d_c, st_r1 and (ri == 0), ri, mi, txt, ns, elf, st_trace)
                        if d_c < st_dist:
                            next_improved.append(entry)
                        elif d_c == st_dist and mi == 0:
                            # Dead-code-neutral compiling INSERT (e.g. `t = a + b;` before `t` is used!)
                            next_neutral.append(entry)
                    if matched:
                        break

                if matched:
                    break

                next_improved.sort(key=lambda e: (e[0], e[2]))
                next_neutral.sort(key=lambda e: (e[0], e[2]))
                # Keep up to (beam_width - 1) strictly improving states + up to 1 dead-code-neutral lookahead!
                chosen_entries = []
                for e in next_improved:
                    if e[5] not in visited_srcs:
                        visited_srcs.add(e[5])
                        chosen_entries.append(e)
                        if len(chosen_entries) >= max(1, beam_width - 1):
                            break
                if next_neutral and len(chosen_entries) < beam_width:
                    for e in next_neutral:
                        if e[5] not in visited_srcs:
                            visited_srcs.add(e[5])
                            chosen_entries.append(e)
                            break
                # If no neutral needed and we have room, take one more improved state
                if len(chosen_entries) < beam_width:
                    for e in next_improved:
                        if e[5] not in visited_srcs:
                            visited_srcs.add(e[5])
                            chosen_entries.append(e)
                            if len(chosen_entries) >= beam_width:
                                break

                if not chosen_entries:
                    if not any_cands_step:
                        fail_reasons["no_valid_cands"] += 1
                    elif not any_comp_step:
                        fail_reasons["stalled_no_compile"] += 1
                    else:
                        fail_reasons["stalled_no_dist_drop"] += 1
                    break

                new_states = []
                for idx_c, (d_new, r1_new, ri, mi, txt, ns, elf_new, st_tr) in enumerate(chosen_entries):
                    _, lmap_new = compile_unit_with_linemap(
                        case.recipe, case.context_c, ns, case.function,
                        work_p, f"s{ci}_t{step}_lm{idx_c}", with_lines=True,
                    )
                    tr_new = st_tr + [f"step{step}(r{ri+1},m{mi}): {txt} -> dist={d_new}"]
                    new_states.append((d_new, r1_new, ns, elf_new, lmap_new, tr_new))
                    if d_new < best_dist:
                        best_dist = d_new
                        best_trace = tr_new
                active_states = new_states
                steps_taken = step + 1

            if matched:
                solved_beam += 1
                solved_by_nstmts[case.n_stmts] += 1
                if matched_rank1:
                    solved_k1_only += 1
            elif steps_taken == max_steps:
                fail_reasons["max_steps_reached"] += 1

            if len(sample_traces) < 12:
                sample_traces.append({
                    "project": case.project,
                    "function": case.function,
                    "n_stmts": case.n_stmts,
                    "matched": matched,
                    "all_rank1": matched_rank1 if matched else False,
                    "steps": steps_taken,
                    "final_dist": best_dist,
                    "trace": best_trace,
                })

    n_tot = len(cases)
    return {
        "n_cases": n_tot,
        "solved_beam": solved_beam,
        "solved_beam_rate": solved_beam / max(1, n_tot),
        "solved_k1_only": solved_k1_only,
        "solved_k1_only_rate": solved_k1_only / max(1, n_tot),
        "by_nstmts": {
            str(k): {"n": by_nstmts[k], "solved": solved_by_nstmts[k], "rate": solved_by_nstmts[k] / max(1, by_nstmts[k])}
            for k in sorted(by_nstmts)
        },
        "fail_reasons": dict(fail_reasons),
        "sample_traces": sample_traces,
    }
