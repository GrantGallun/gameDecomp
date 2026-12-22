"""General Compiler-Cascade Decomposition for MIPS / KMC GCC Effect-Graph Diffs.

Separates root-cause semantic diffs from compiler side-effect cascades without hardcoding
to any single edit category. Detects 4 general cascade classes:
  1. `frame_spill`: prologue/epilogue callee-save stack churn (`is_frame_spill`).
  2. `reg_rename`: aligned substitution with identical opcode, immediate, relocation, and
     alpha-normalized register structure (only physical temporary register IDs re-colored).
  3. `offset_shift`: branch-target offset shift (same branch op & regs, only target delta
     changed) or `$sp` stack-slot shift matching the function's prologue frame-size delta.
  4. `reschedule`: 1-to-1 windowed match between a `-` deleted word and a `+` inserted word
     having identical semantic signature `(form, op, width, signed, imm, reloc_syms)` within
     `+/-16` instructions (pure instruction-scheduler reordering).

Conforms gracefully to every task: if ALL diff nodes are tagged cascade (e.g. a pure 1-word
register swap with zero other diffs), primary attribution automatically falls back to all
non-spill nodes so the model never sees an empty signal.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Sequence

from eval.bitfish.effect_graph import EffectGraphDiff, EffectNode
from eval.bitfish.fovea import decode_word, reloc_symbols

MAX_EFF_NODES_V3 = 36

_BRANCH_OPS = frozenset({0x01, 0x04, 0x05, 0x06, 0x07})
_SP_MEM_OPS = frozenset({0x20, 0x21, 0x23, 0x24, 0x25, 0x28, 0x29, 0x2B, 0x31, 0x35, 0x39, 0x3D})


def _infer_frame_size(words: Sequence[tuple[int, int]]) -> int:
    """Infer stack frame size from prologue `addiu $sp, $sp, -N` (`op=9, rs=29, rt=29`)."""
    for _addr, w in words[:10]:
        op = (w >> 26) & 0x3F
        rs = (w >> 21) & 0x1F
        rt = (w >> 16) & 0x1F
        if op == 0x09 and rs == 29 and rt == 29:
            imm = w & 0xFFFF
            s = imm - 0x10000 if imm >= 0x8000 else imm
            if s < 0:
                return -s
    return 0


def _is_branch_offset_only(cur_word: int, tgt_word: int, cur_rel: tuple[str, ...], tgt_rel: tuple[str, ...]) -> bool:
    if cur_rel or tgt_rel or not cur_word or not tgt_word:
        return False
    # Same upper 16 bits (op + rs + rt) and branch opcode -> only 16-bit PC-relative target shifted!
    if (cur_word >> 16) != (tgt_word >> 16):
        return False
    op = (cur_word >> 26) & 0x3F
    if op in _BRANCH_OPS:
        return True
    # COP1 branch (bc1f / bc1t): op == 0x11, rs == 0x08
    if op == 0x11 and ((cur_word >> 21) & 0x1F) == 0x08:
        return True
    return False


def _is_sp_frame_shift(cur_word: int, tgt_word: int, frame_delta: int) -> bool:
    if frame_delta == 0 or not cur_word or not tgt_word:
        return False
    op_c = (cur_word >> 26) & 0x3F
    op_t = (tgt_word >> 26) & 0x3F
    if op_c != op_t or op_c not in _SP_MEM_OPS:
        return False
    rs_c, rs_t = (cur_word >> 21) & 0x1F, (tgt_word >> 21) & 0x1F
    if rs_c != 29 or rs_t != 29:
        return False
    ic = cur_word & 0xFFFF
    it = tgt_word & 0xFFFF
    sc = ic - 0x10000 if ic >= 0x8000 else ic
    st = it - 0x10000 if it >= 0x8000 else it
    return (st - sc) == frame_delta


def _node_sem_sig(node: EffectNode, side: str) -> tuple:
    """Semantic signature for matching rescheduled `+` and `-` instructions."""
    if side == "tgt":
        rels = tuple(sorted(reloc_symbols(node.rel_tgt)))
        return (node.form_tgt, node.op_tgt, node.width_tgt, node.signed_tgt, node.imm_tgt, rels)
    rels = tuple(sorted(reloc_symbols(node.rel_cur)))
    return (node.form_cur, node.op_cur, node.width_cur, node.signed_cur, node.imm_cur, rels)


@dataclass
class CascadeView:
    """Priority-ordered nodes + 4 orthogonal soft per-node cascade flags for one EffectGraphDiff."""
    nodes: list[EffectNode]
    is_cascade: list[bool]
    cascade_kind: list[str]
    cascade_flags: list[tuple[float, float, float, float]]  # (is_frame_spill, is_reg_only_sub, is_reschedule, is_offset_shift)
    primary_cur_idxs: set[int]
    cascade_cur_idxs: set[int]
    first_primary_cur_idx: int
    n_root: int
    n_cascade: int


def decompose_cascades(
    eg: EffectGraphDiff,
    cur_words: Sequence[tuple[int, int]] = (),
    tgt_words: Sequence[tuple[int, int]] = (),
    max_nodes: int = MAX_EFF_NODES_V3,
) -> CascadeView:
    """Classify every node in `eg.nodes` into root-cause vs general compiler cascade and priority-sort."""
    raw_nodes = list(eg.nodes)
    n = len(raw_nodes)
    if n == 0:
        return CascadeView([], [], [], [], set(), set(), eg.fovea.first_div_cur_idx, 0, 0)

    frame_delta = _infer_frame_size(tgt_words) - _infer_frame_size(cur_words) if (cur_words and tgt_words) else 0
    kinds = ["root"] * n
    flags = [[0.0, 0.0, 0.0, 0.0] for _ in range(n)]  # [spill, reg_only_sub, reschedule, offset_shift]

    # 1. Tag frame spills, reg-only substitutions (exact alpha rename OR same op+imm+reloc), and offset shifts
    for i, node in enumerate(raw_nodes):
        if node.is_frame_spill:
            kinds[i] = "frame_spill"
            flags[i][0] = 1.0
        elif node.diff_kind == 0:
            if node.is_pure_reg_rename:
                kinds[i] = "reg_rename"
                flags[i][1] = 1.0
            elif _is_branch_offset_only(node.cur_word, node.tgt_word, node.rel_cur, node.rel_tgt):
                kinds[i] = "offset_shift"
                flags[i][3] = 1.0
            elif _is_sp_frame_shift(node.cur_word, node.tgt_word, frame_delta):
                kinds[i] = "offset_shift"
                flags[i][3] = 1.0
            elif (
                node.op_cur and node.op_cur == node.op_tgt
                and node.imm_cur == node.imm_tgt
                and node.rel_cur == node.rel_tgt
                and not node.field_flags.get("opcode", False)
                and not node.field_flags.get("funct", False)
            ):
                # Same opcode, same immediate, same reloc (only register fields changed -> soft reg_only_sub!)
                kinds[i] = "reg_rename"
                flags[i][1] = 0.8

    # 2a. Exact 1-to-1 windowed reschedule matching between remaining `+` and `-`
    del_by_sig: dict[tuple, list[int]] = defaultdict(list)
    for i, node in enumerate(raw_nodes):
        if kinds[i] == "root" and node.diff_kind == 2:
            sig = _node_sem_sig(node, "cur")
            if sig[0] != "opaque" or sig[4] is not None or sig[5]:
                del_by_sig[sig].append(i)

    used_del: set[int] = set()
    for i, node in enumerate(raw_nodes):
        if kinds[i] == "root" and node.diff_kind == 1:
            sig = _node_sem_sig(node, "tgt")
            cands = del_by_sig.get(sig)
            if not cands:
                continue
            best_j = None
            best_dist = 17
            for j in cands:
                if j in used_del:
                    continue
                dist = abs(node.tgt_idx - raw_nodes[j].cur_idx)
                if dist < best_dist:
                    best_dist = dist
                    best_j = j
            if best_j is not None:
                used_del.add(best_j)
                kinds[i] = "reschedule"
                kinds[best_j] = "reschedule"
                flags[i][2] = 1.0
                flags[best_j][2] = 1.0

    # 2b. Soft fuzzy reschedule matching (same (form, op) within +/-12 words, e.g. moved + re-colored!)
    del_by_op: dict[tuple, list[int]] = defaultdict(list)
    for i, node in enumerate(raw_nodes):
        if kinds[i] == "root" and node.diff_kind == 2 and node.form_cur != "opaque" and node.op_cur:
            del_by_op[(node.form_cur, node.op_cur)].append(i)

    for i, node in enumerate(raw_nodes):
        if kinds[i] == "root" and node.diff_kind == 1 and node.form_tgt != "opaque" and node.op_tgt:
            cands = del_by_op.get((node.form_tgt, node.op_tgt))
            if not cands:
                continue
            best_j = None
            best_dist = 13
            for j in cands:
                if j in used_del:
                    continue
                dist = abs(node.tgt_idx - raw_nodes[j].cur_idx)
                if dist < best_dist:
                    best_dist = dist
                    best_j = j
            if best_j is not None:
                used_del.add(best_j)
                kinds[i] = "reschedule"
                kinds[best_j] = "reschedule"
                flags[i][2] = 0.7
                flags[best_j][2] = 0.7

    # 3. Priority-sort: root-cause nodes FIRST, then reg_rename/reschedule/offset_shift, then frame_spill!
    prio = {"root": 0, "reg_rename": 1, "reschedule": 2, "offset_shift": 3, "frame_spill": 4}
    indexed = list(range(n))
    indexed.sort(key=lambda idx: (prio[kinds[idx]], raw_nodes[idx].tgt_idx if raw_nodes[idx].tgt_idx >= 0 else 10**6, raw_nodes[idx].cur_idx))
    kept_idxs = indexed[:max_nodes]
    kept_idxs.sort(key=lambda idx: (raw_nodes[idx].tgt_idx if raw_nodes[idx].tgt_idx >= 0 else 10**6, raw_nodes[idx].cur_idx))

    kept_nodes = [raw_nodes[i] for i in kept_idxs]
    kept_kinds = [kinds[i] for i in kept_idxs]
    kept_flags = [tuple(flags[i]) for i in kept_idxs]
    kept_is_cas = [k != "root" for k in kept_kinds]

    # 4. NEVER hard-mute reg_rename or reschedule from primary_cur_idxs (fixes the 17 audit false positives!):
    #    Keep ALL non-frame-spill nodes in primary_cur_idxs, while still anchoring `first_primary` on root nodes!
    primary_cur: set[int] = set()
    cascade_cur: set[int] = set()
    first_root = -1
    first_nonspill = -1

    for node, is_c in zip(kept_nodes, kept_is_cas):
        if node.cur_idx < 0:
            continue
        if not node.is_frame_spill:
            primary_cur.add(node.cur_idx)
            if first_nonspill < 0 or node.cur_idx < first_nonspill:
                first_nonspill = node.cur_idx
            if not is_c and (first_root < 0 or node.cur_idx < first_root):
                first_root = node.cur_idx
        else:
            cascade_cur.add(node.cur_idx)

    first_primary = first_root if first_root >= 0 else (first_nonspill if first_nonspill >= 0 else eg.fovea.first_div_cur_idx)

    return CascadeView(
        nodes=kept_nodes,
        is_cascade=kept_is_cas,
        cascade_kind=kept_kinds,
        cascade_flags=kept_flags,
        primary_cur_idxs=primary_cur,
        cascade_cur_idxs=cascade_cur,
        first_primary_cur_idx=first_primary,
        n_root=sum(1 for c in kept_is_cas if not c),
        n_cascade=sum(1 for c in kept_is_cas if c),
    )
