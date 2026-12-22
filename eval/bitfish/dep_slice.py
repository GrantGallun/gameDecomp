"""Sparse Backward/Forward Program Dependency Slicer for MIPS Effect-Graphs.

Instead of dumping all 128 unchanged MIPS instructions (which dilutes attention), computes
the exact sparse dependency closure around the diff nodes:
  1. Backward slice (`dep_role = 1: live_in_def`): for every register read by a diff node
     whose definition isn't inside the diff, walks backward through unchanged MIPS words
     (up to 2 hops) to pull ONLY the exact unchanged producer instructions (e.g. `lw $s0, 0x80($a0)`
     that defined `$s0` before a deleted `sw $v0, 0x104($s0)`).
  2. Forward slice (`dep_role = 2: live_out_use`): for every register written by a diff node,
     walks forward through unchanged MIPS words to pull ONLY the exact unchanged consumer
     instructions (stopping at re-definition of that register).
  3. Closed-leaf detection (`is_closed_leaf`): cleanly distinguishes self-contained leaf diffs
     (zero external live-in/live-out dependencies) from open diffs whose meaning depends on
     surrounding producer/consumer code, plus direct `dep_edges` connecting producers -> diff -> consumers.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from eval.bitfish.effect_graph import (
    EffectGraphDiff,
    EffectNode,
    ProbeBitDecoder,
    _is_frame_spill_word,
)
from eval.bitfish.fovea import parse_reloc_map, word_defs_uses

_SKIP_REGS = frozenset({0, 28, 29, 31})  # $zero, $gp, $sp, $ra


@dataclass
class DepSliceResult:
    """Sparse unchanged producer (`live_in_def`) and consumer (`live_out_use`) nodes around a diff."""
    dep_nodes: list[EffectNode]      # unchanged context nodes (diff_kind=3 for live_in, 4 for live_out)
    dep_roles: list[int]             # 1 = live_in_def (producer), 2 = live_out_use (consumer)
    dep_edges: list[tuple[int, int]] # (consumer_idx_in_combined, producer_idx_in_combined)
    has_live_in: bool
    has_live_out: bool
    is_closed_leaf: bool
    n_live_in: int
    n_live_out: int


def extract_dependency_slice(
    diff_nodes: Sequence[EffectNode],
    cur_words: Sequence[tuple[int, int]],
    cur_relocs: Sequence[str],
    tgt_words: Sequence[tuple[int, int]],
    tgt_relocs: Sequence[str],
    decoder: ProbeBitDecoder,
    max_dep_nodes: int = 12,
    max_hops: int = 2,
) -> DepSliceResult:
    """Pull ONLY the unchanged producer/consumer instructions causally connected to `diff_nodes`."""
    if not diff_nodes or not tgt_words:
        return DepSliceResult([], [], [], False, False, True, 0, 0)

    tgt_rel_map = parse_reloc_map(tgt_relocs, tgt_words)
    n_tgt = len(tgt_words)
    n_cur = len(cur_words)

    # Map aligned cur_idx <-> tgt_idx from unchanged words so dep nodes carry `-g` cur_idx when aligned!
    # Quick exact-offset / anchor mapping via diff_nodes' (cur_idx, tgt_idx) pairs
    diff_tgt_set = {n.tgt_idx for n in diff_nodes if n.diff_kind != 2 and n.tgt_idx >= 0}
    # Build approximate tgt_idx -> cur_idx map using nearest diff anchor (exact when unchanged prefix/suffix)
    anchors = sorted((n.tgt_idx, n.cur_idx) for n in diff_nodes if n.tgt_idx >= 0 and n.cur_idx >= 0)

    def _est_cur_idx(ti: int) -> int:
        if n_cur == 0:
            return -1
        # Check exact match first (same word at same index or shifted by nearest anchor delta)
        tw = tgt_words[ti][1]
        if ti < n_cur and cur_words[ti][1] == tw:
            return ti
        # Try delta from nearest anchor
        best_delta = 0
        best_dist = 10**9
        for at, ac in anchors:
            d = abs(ti - at)
            if d < best_dist:
                best_dist = d
                best_delta = ac - at
        ci = ti + best_delta
        if 0 <= ci < n_cur and cur_words[ci][1] == tw:
            return ci
        # Search small +/-6 window for exact unchanged word match
        for off in range(-6, 7):
            c2 = ci + off
            if 0 <= c2 < n_cur and cur_words[c2][1] == tw:
                return c2
        return -1

    # Precompute defs/uses for target words
    t_defs: list[set[int]] = []
    t_uses: list[set[int]] = []
    for _addr, w in tgt_words:
        d, u = word_defs_uses(w)
        t_defs.append({r for r in d if r not in _SKIP_REGS})
        t_uses.append({r for r in u if r not in _SKIP_REGS})

    # 1. Seed backward frontier: registers READ by non-spill diff nodes before being defined inside diff
    diff_defined_before: set[int] = set()
    back_frontier: list[tuple[int, int, int]] = []  # (search_from_tgt_idx, reg, consumer_diff_idx)
    fwd_frontier: list[tuple[int, int, int]] = []   # (search_from_tgt_idx, reg, producer_diff_idx)

    for di, node in enumerate(diff_nodes):
        if node.is_frame_spill or node.diff_kind == 2 or node.tgt_idx < 0 or node.tgt_idx >= n_tgt:
            continue
        ti = node.tgt_idx
        for r in t_uses[ti]:
            if r not in diff_defined_before:
                back_frontier.append((ti - 1, r, di))
        for r in t_defs[ti]:
            diff_defined_before.add(r)
            fwd_frontier.append((ti + 1, r, di))

    # 2. Backward walk (up to `max_hops`) to find exact unchanged producer instructions (`live_in_def`)
    live_in_map: dict[int, list[int]] = {}  # tgt_idx -> list of consumer indices (in combined graph)
    visited_back: set[tuple[int, int]] = set()
    queue = [(start_ti, reg, cons_di, 0) for start_ti, reg, cons_di in back_frontier]

    while queue and len(live_in_map) < max_dep_nodes:
        start_ti, reg, cons_idx, hop = queue.pop(0)
        if (start_ti, reg) in visited_back or hop >= max_hops:
            continue
        visited_back.add((start_ti, reg))
        # Walk backward until we hit the nearest defining instruction for `reg`
        for ti in range(min(start_ti, n_tgt - 1), -1, -1):
            if reg in t_defs[ti]:
                if ti in diff_tgt_set:
                    break  # defined inside the diff itself!
                w = tgt_words[ti][1]
                trel = tuple(tgt_rel_map.get(ti, ()))
                if _is_frame_spill_word(w, trel):
                    break
                live_in_map.setdefault(ti, []).append(cons_idx)
                # Follow 1 more hop backward for non-ABI-param source regs (e.g. `lui` -> `addiu`, `lw` base)
                if hop + 1 < max_hops:
                    for src_r in t_uses[ti]:
                        if src_r not in (4, 5, 6, 7):  # stop tracing once we reach ABI params $a0..$a3!
                            queue.append((ti - 1, src_r, -1 - ti, hop + 1))
                break

    # 3. Forward walk (1 hop) to find exact unchanged consumer instructions (`live_out_use`)
    live_out_map: dict[int, list[int]] = {}  # tgt_idx -> list of producer diff indices
    rem_budget = max(0, max_dep_nodes - len(live_in_map))
    if rem_budget > 0:
        for start_ti, reg, prod_di in fwd_frontier:
            if len(live_out_map) >= rem_budget:
                break
            for ti in range(max(0, start_ti), min(n_tgt, start_ti + 24)):
                if reg in t_uses[ti]:
                    if ti not in diff_tgt_set and ti not in live_in_map:
                        w = tgt_words[ti][1]
                        trel = tuple(tgt_rel_map.get(ti, ()))
                        if not _is_frame_spill_word(w, trel):
                            live_out_map.setdefault(ti, []).append(prod_di)
                            break
                if reg in t_defs[ti]:
                    break  # overwritten before any use -> dead!

    # 4. Materialize EffectNodes for the sparse dependency slice
    dep_nodes: list[EffectNode] = []
    dep_roles: list[int] = []
    dep_edges: list[tuple[int, int]] = []  # (consumer_combined_idx, producer_combined_idx)
    base_off = len(diff_nodes)
    ti_to_comb: dict[int, int] = {}

    for ti in sorted(live_in_map):
        w = tgt_words[ti][1]
        trel = tuple(tgt_rel_map.get(ti, ()))
        dt = decoder.decode(w, trel)
        ci = _est_cur_idx(ti)
        comb_idx = base_off + len(dep_nodes)
        ti_to_comb[ti] = comb_idx
        dep_nodes.append(
            EffectNode(
                diff_kind=0,  # unchanged context node (distinguished by dep_role=1!)
                cur_idx=ci,
                tgt_idx=ti,
                cur_word=w,
                tgt_word=w,
                xor_mask=0,
                form_cur=dt["form"],
                form_tgt=dt["form"],
                op_cur=dt["op"],
                op_tgt=dt["op"],
                width_cur=dt["width"],
                width_tgt=dt["width"],
                signed_cur=dt["signed"],
                signed_tgt=dt["signed"],
                reads_tgt=dt["reads"],
                write_tgt=dt["write"],
                imm_cur=dt["imm"],
                imm_tgt=dt["imm"],
                const32_cur=None,
                const32_tgt=None,
                mul_k_tgt=0,
                rel_cur=trel,
                rel_tgt=trel,
                is_frame_spill=False,
                is_first_div=False,
                is_pure_reg_rename=False,
                matched_probe=bool(dt["matched_probe"]),
                field_flags={k: False for k in ("opcode", "rs", "rt", "rd", "shamt", "funct", "imm16", "reloc")},
            )
        )
        dep_roles.append(1)

    for ti, consumers in live_in_map.items():
        prod_c = ti_to_comb[ti]
        for cons in consumers:
            if cons >= 0:
                dep_edges.append((cons, prod_c))
            else:
                cons_ti = -1 - cons
                if cons_ti in ti_to_comb:
                    dep_edges.append((ti_to_comb[cons_ti], prod_c))

    for ti in sorted(live_out_map):
        w = tgt_words[ti][1]
        trel = tuple(tgt_rel_map.get(ti, ()))
        dt = decoder.decode(w, trel)
        ci = _est_cur_idx(ti)
        comb_idx = base_off + len(dep_nodes)
        dep_nodes.append(
            EffectNode(
                diff_kind=0,
                cur_idx=ci,
                tgt_idx=ti,
                cur_word=w,
                tgt_word=w,
                xor_mask=0,
                form_cur=dt["form"],
                form_tgt=dt["form"],
                op_cur=dt["op"],
                op_tgt=dt["op"],
                width_cur=dt["width"],
                width_tgt=dt["width"],
                signed_cur=dt["signed"],
                signed_tgt=dt["signed"],
                reads_tgt=dt["reads"],
                write_tgt=dt["write"],
                imm_cur=dt["imm"],
                imm_tgt=dt["imm"],
                const32_cur=None,
                const32_tgt=None,
                mul_k_tgt=0,
                rel_cur=trel,
                rel_tgt=trel,
                is_frame_spill=False,
                is_first_div=False,
                is_pure_reg_rename=False,
                matched_probe=bool(dt["matched_probe"]),
                field_flags={k: False for k in ("opcode", "rs", "rt", "rd", "shamt", "funct", "imm16", "reloc")},
            )
        )
        dep_roles.append(2)
        for prod_di in live_out_map[ti]:
            dep_edges.append((comb_idx, prod_di))

    n_in = sum(1 for r in dep_roles if r == 1)
    n_out = sum(1 for r in dep_roles if r == 2)
    return DepSliceResult(
        dep_nodes=dep_nodes,
        dep_roles=dep_roles,
        dep_edges=dep_edges,
        has_live_in=(n_in > 0),
        has_live_out=(n_out > 0),
        is_closed_leaf=(n_in == 0 and n_out == 0),
        n_live_in=n_in,
        n_live_out=n_out,
    )
