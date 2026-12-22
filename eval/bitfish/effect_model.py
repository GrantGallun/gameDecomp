"""Unified Effect-Graph + Bit-Fovea Lock-and-Key Neural Model (v2: -g J_SA, Var<->Reg Jaccard, CTypeDB Offsets).

Replaces both RelJ's flat AR next-token decoder AND `state_grounded.py`'s brittle
hand-written templates with a small (~3.1M param) neural graph-to-action model:
  1. `EffectGraphEncoder`: encodes lifted EffectNodes (exact 32-bit cur/tgt/xor bits +
     probe-discovered op/form/width/sign/mul_k + explicit `is_frame_spill` separation)
     with learned per-head attention bias over the value-flow `def->use` DAG.
  2. `RealCDraftEncoder`: encodes the full real-C function (up to 224 tokens) with
     slot-invariant variable/field/param IDs, blind `-g` `J_SA` line-to-effect grounding,
     draft variable<->register Jaccard co-occurrence, and `CTypeDB` field byte offsets.
  3. Dual Parallel Lock-and-Key Heads (zero next-token AR decoding):
     - Blind Site Localization Head with direct bipartite `J_SA` cross-attention bias!
     - Parallel Candidate Scorer with target-side offset, width, op, constant, and
       variable<->register affinity!
  4. Training-only `CrossRelationalHead`: detached from inference; enforces bit sensitivity
     and draft invariance across real-C multi-sibling counterfactual pairs.
"""
from __future__ import annotations

from collections import defaultdict
import math
import re
import struct
from typing import Sequence

import torch
import torch.nn as nn
import torch.nn.functional as F

from eval.bitfish.effect_graph import (
    EFFECT_FORMS,
    EFFECT_OPS,
    FORM2ID,
    OP2ID,
    EffectGraphDiff,
)
from eval.bitfish.fovea import decode_word, reloc_symbols, word_defs_uses
from eval.bitfish.model import (
    CORE2ID,
    CORE_VOCAB,
    CrossRelationalHead,
    parse_c_number,
    parse_local_var_slots,
    parse_param_slots,
)

MAX_EFF_NODES = 24
MAX_C_TOKS = 224

RAW_EFF_DIM = 136
LIFTED_EFF_DIM = 25
EFF_FEAT_DIM = RAW_EFF_DIM + LIFTED_EFF_DIM  # 161

# Draft C token feature dims:
#   param_slot8 + local_slot16 + field_slot16 + struct_flags8 + draft_affinity10 + grounding8 = 66
DRAFT_C_FEAT_DIM = 66

# Candidate feature dims:
#   val_bits32 + bit_match32 + param_slot8 + local_slot16 + field_slot16 + cand_flags20 + grounding6 = 130
CAND_REALC_DIM = 130

_IDENT_RE = re.compile(r"^[A-Za-z_]\w*$")
_TYPE_WIDTH_SIGN: dict[str, tuple[int, int]] = {
    "char": (1, 1), "signed": (0, 1), "unsigned": (0, -1),
    "short": (2, 1), "int": (4, 1), "long": (4, 1),
    "int8_t": (1, 1), "uint8_t": (1, -1), "s8": (1, 1), "u8": (1, -1),
    "int16_t": (2, 1), "uint16_t": (2, -1), "s16": (2, 1), "u16": (2, -1),
    "int32_t": (4, 1), "uint32_t": (4, -1), "s32": (4, 1), "u32": (4, -1),
}


def _bits32_f(v: int) -> list[float]:
    return [float((v >> k) & 1) for k in range(32)]


def _onehot(idx: int, size: int) -> list[float]:
    out = [0.0] * size
    if 0 <= idx < size:
        out[idx] = 1.0
    return out


def _width_oh(w: int) -> list[float]:
    return [float(w == 1), float(w == 2), float(w == 4), float(w == 8)]


def _sign_oh(s: int) -> list[float]:
    return [float(s < 0), float(s == 0), float(s > 0)]


def _token_line_numbers(draft_src: str, draft_lex_toks) -> list[int]:
    """Map each lexed C token -> 0-based line number in `draft_src`."""
    line_starts = [0]
    for m in re.finditer(r"\n", draft_src):
        line_starts.append(m.end())
    out = []
    li = 0
    for t in draft_lex_toks:
        while li + 1 < len(line_starts) and line_starts[li + 1] <= t.start:
            li += 1
        out.append(li)
    return out


def _compute_var_reg_jaccard(
    draft_tokens: Sequence[str],
    tok_lines: Sequence[int],
    draft_words: Sequence[tuple[int, int]],
    draft_line_to_asm: Sequence[set[int]],
) -> dict[tuple[str, int], float]:
    """Deterministic draft line-set Jaccard co-occurrence between C identifiers and draft GPRs (100% blind!)."""
    if not draft_line_to_asm or not draft_words:
        return {}
    var_lines: dict[str, set[int]] = defaultdict(set)
    for i, tok in enumerate(draft_tokens):
        if i >= len(tok_lines):
            break
        prev = draft_tokens[i - 1] if i > 0 else ""
        if _IDENT_RE.match(tok) and tok not in CORE2ID and prev not in ("->", "."):
            var_lines[tok].add(tok_lines[i])

    # Map each GPR (1..31, skipping sp=29/ra=31/gp=28) -> set of draft lines whose instructions touch it
    reg_lines: dict[int, set[int]] = defaultdict(set)
    skip_regs = {0, 28, 29, 31}
    for ln, insn_set in enumerate(draft_line_to_asm):
        for idx in insn_set:
            if 0 <= idx < len(draft_words):
                defs, uses = word_defs_uses(draft_words[idx][1])
                for r in (*defs, *uses):
                    if r not in skip_regs:
                        reg_lines[r].add(ln)

    scores: dict[tuple[str, int], float] = {}
    for v, vls in var_lines.items():
        if not vls:
            continue
        for r, rls in reg_lines.items():
            inter = len(vls & rls)
            if inter > 0:
                scores[(v, r)] = float(inter) / float(len(vls | rls))
    return scores


def parse_field_slots(draft_tokens: Sequence[str], candidates: Sequence[str] = ()) -> dict[str, int]:
    slots: dict[str, int] = {}
    for i in range(1, len(draft_tokens)):
        if draft_tokens[i - 1] in ("->", ".") and _IDENT_RE.match(draft_tokens[i]):
            if draft_tokens[i] not in slots:
                slots[draft_tokens[i]] = len(slots)
    for c in candidates:
        if _IDENT_RE.match(c) and c not in slots and c not in CORE2ID:
            slots[c] = len(slots)
    return slots


def featurize_effect_graph(
    eg: EffectGraphDiff,
    use_effect_graph: bool = True,
    max_nodes: int = MAX_EFF_NODES,
) -> dict:
    feats: list[list[float]] = []
    form_cur_ids: list[int] = []
    form_tgt_ids: list[int] = []
    op_cur_ids: list[int] = []
    op_tgt_ids: list[int] = []
    mask: list[bool] = []
    spill_flags: list[bool] = []

    n_tgt = max(1, eg.fovea.n_tgt)
    for node in eg.nodes[:max_nodes]:
        raw: list[float] = []
        raw.extend(_bits32_f(node.xor_mask))
        raw.extend(_bits32_f(node.cur_word))
        raw.extend(_bits32_f(node.tgt_word))
        raw.extend(
            float(node.field_flags.get(name, False))
            for name in ("opcode", "rs", "rt", "rd", "shamt", "funct", "imm16", "reloc")
        )
        if node.const32_cur is not None and node.const32_tgt is not None:
            raw.extend(_bits32_f(node.const32_cur ^ node.const32_tgt))
        elif node.const32_tgt is not None:
            raw.extend(_bits32_f(node.const32_tgt))
        else:
            raw.extend([0.0] * 32)

        if use_effect_graph:
            lifted: list[float] = []
            lifted.extend(_onehot(node.diff_kind, 3))
            lifted.extend(_width_oh(node.width_cur))
            lifted.extend(_width_oh(node.width_tgt))
            lifted.extend(_sign_oh(node.signed_cur))
            lifted.extend(_sign_oh(node.signed_tgt))
            lifted.extend([
                1.0 if node.is_frame_spill else 0.0,
                1.0 if node.is_first_div else 0.0,
                1.0 if node.is_pure_reg_rename else 0.0,
                1.0 if node.matched_probe else 0.0,
                1.0 if bool(node.rel_cur or node.rel_tgt) else 0.0,
                1.0 if node.mul_k_tgt > 1 else 0.0,
            ])
            lifted.append(math.log2(node.mul_k_tgt) / 16.0 if node.mul_k_tgt > 1 else 0.0)
            lifted.append(float(max(0, node.tgt_idx)) / float(n_tgt))
            fc_id = FORM2ID.get(node.form_cur, 0)
            ft_id = FORM2ID.get(node.form_tgt, 0)
            oc_id = OP2ID.get(node.op_cur, 0)
            ot_id = OP2ID.get(node.op_tgt, 0)
        else:
            lifted = [0.0] * LIFTED_EFF_DIM
            fc_id = ft_id = oc_id = ot_id = 0

        feats.append(raw + lifted)
        form_cur_ids.append(fc_id)
        form_tgt_ids.append(ft_id)
        op_cur_ids.append(oc_id)
        op_tgt_ids.append(ot_id)
        mask.append(True)
        spill_flags.append(node.is_frame_spill)

    n_valid = len(feats)
    while len(feats) < max_nodes:
        feats.append([0.0] * EFF_FEAT_DIM)
        form_cur_ids.append(0)
        form_tgt_ids.append(0)
        op_cur_ids.append(0)
        op_tgt_ids.append(0)
        mask.append(False)
        spill_flags.append(False)

    adj = [[[0.0] * max_nodes for _ in range(max_nodes)] for _ in range(3)]
    if use_effect_graph:
        for u, d in eg.dag_edges:
            if u < max_nodes and d < max_nodes:
                adj[0][u][d] = 1.0
                adj[1][d][u] = 1.0
        for i in range(n_valid):
            if not spill_flags[i]:
                for j in range(n_valid):
                    if not spill_flags[j]:
                        adj[2][i][j] = 1.0

    return {
        "eff_feats": feats,
        "form_cur": form_cur_ids,
        "form_tgt": form_tgt_ids,
        "op_cur": op_cur_ids,
        "op_tgt": op_tgt_ids,
        "eff_mask": mask,
        "eff_adj": adj,
    }


def featurize_realc_draft_and_cands(
    draft_src: str,
    draft_lex_toks,
    eg: EffectGraphDiff,
    candidates: Sequence[str],
    draft_words: Sequence[tuple[int, int]] = (),
    draft_line_to_asm: Sequence[set[int]] = (),
    field_offsets: dict[str, set[int]] | None = None,
    field_sizes: dict[str, set[int]] | None = None,
    use_effect_graph: bool = True,
    use_grounding: bool = True,
    max_toks: int = MAX_C_TOKS,
    max_nodes: int = MAX_EFF_NODES,
) -> dict:
    """Encode full real-C function tokens + blind candidate pool with `-g` J_SA, var<->reg, and field offsets."""
    draft_tokens = [t.text for t in draft_lex_toks]
    tok_lines = _token_line_numbers(draft_src, draft_lex_toks)
    param_slots = parse_param_slots(draft_src)
    local_slots = parse_local_var_slots(draft_src, param_slots)
    field_slots = parse_field_slots(draft_tokens, candidates)
    f_offs = field_offsets or {}
    f_sizes = field_sizes or {}

    var_reg_jacc = (
        _compute_var_reg_jaccard(draft_tokens, tok_lines, draft_words, draft_line_to_asm)
        if use_grounding else {}
    )

    cur_imms: set[int] = set()
    tgt_imms: set[int] = set()
    imm_deltas: set[int] = set()
    cur_ops: set[str] = set()
    tgt_ops: set[str] = set()
    cur_widths: set[int] = set()
    tgt_widths: set[int] = set()
    cur_signs: set[int] = set()
    tgt_signs: set[int] = set()
    cur_abi_regs: set[int] = set()
    tgt_abi_regs: set[int] = set()
    cur_changed_gprs: set[int] = set()
    tgt_changed_gprs: set[int] = set()
    cur_rel_syms: set[str] = set()
    tgt_rel_syms: set[str] = set(eg.fished_relocs)

    sem_cur_idxs: set[int] = set()
    adj_cur_idxs: set[int] = set()
    first_div_cur = eg.fovea.first_div_cur_idx

    for node in eg.nodes[:max_nodes]:
        if node.is_frame_spill and use_effect_graph:
            continue
        if node.cur_idx >= 0:
            sem_cur_idxs.add(node.cur_idx)
            adj_cur_idxs.update((node.cur_idx - 1, node.cur_idx, node.cur_idx + 1))
        if node.imm_cur is not None:
            cur_imms.add(node.imm_cur & 0xFFFFFFFF)
        if node.const32_cur is not None:
            cur_imms.add(node.const32_cur & 0xFFFFFFFF)
        if node.imm_tgt is not None:
            tgt_imms.add(node.imm_tgt & 0xFFFFFFFF)
        if node.const32_tgt is not None:
            tgt_imms.add(node.const32_tgt & 0xFFFFFFFF)
        if node.imm_cur is not None and node.imm_tgt is not None and node.imm_cur != node.imm_tgt:
            imm_deltas.add(node.imm_tgt - node.imm_cur)
        if use_effect_graph:
            if node.op_cur:
                cur_ops.add(node.op_cur)
            if node.op_tgt:
                tgt_ops.add(node.op_tgt)
            if node.width_cur:
                cur_widths.add(node.width_cur)
            if node.width_tgt:
                tgt_widths.add(node.width_tgt)
            if node.signed_cur:
                cur_signs.add(node.signed_cur)
            if node.signed_tgt:
                tgt_signs.add(node.signed_tgt)
        for sym in reloc_symbols(node.rel_cur):
            cur_rel_syms.add(sym)
        if node.diff_kind == 0:
            cd, td = decode_word(node.cur_word), decode_word(node.tgt_word)
            for fn in ("rs", "rt", "rd"):
                if node.field_flags.get(fn, False):
                    cr, tr = cd[fn], td[fn]
                    if cr > 0:
                        cur_changed_gprs.add(cr)
                    if tr > 0:
                        tgt_changed_gprs.add(tr)
                    if 4 <= cr <= 7:
                        cur_abi_regs.add(cr - 4)
                    if 4 <= tr <= 7:
                        tgt_abi_regs.add(tr - 4)
        elif node.diff_kind == 1:
            defs, uses = word_defs_uses(node.tgt_word)
            tgt_changed_gprs.update((*defs, *uses))
        elif node.diff_kind == 2:
            defs, uses = word_defs_uses(node.cur_word)
            cur_changed_gprs.update((*defs, *uses))

    # Fished target numeric values by kind
    fished_by_kind: dict[str, set[int]] = {}
    fished_all_u32: list[int] = []
    for fc in eg.fovea.fished_constants:
        if isinstance(fc.value, int):
            u = fc.value & 0xFFFFFFFF
            fished_by_kind.setdefault(fc.kind, set()).add(u)
            fished_all_u32.append(u)
        elif fc.kind == "f32" and isinstance(fc.value, float):
            fb = struct.unpack(">I", struct.pack(">f", fc.value))[0]
            fished_by_kind.setdefault("f32", set()).add(fb)
            fished_all_u32.append(fb)
    fished_mul_set = {m & 0xFFFFFFFF for m in eg.fished_muls}

    def max_jacc(var_name: str, regs: set[int]) -> float:
        if not regs or not var_reg_jacc:
            return 0.0
        return max((var_reg_jacc.get((var_name, r), 0.0) for r in regs), default=0.0)

    # --- 1. Draft C token sequence + bipartite J_SA matrix [L, K] ---
    n_tok = min(len(draft_tokens), max_toks)
    draft_ids: list[int] = []
    draft_feats: list[list[float]] = []
    draft_mask: list[bool] = []
    j_ce = [[0.0] * max_nodes for _ in range(max_toks)]
    body_started = False

    # Track cur-side struct offsets appearing on `-g`-attributed lines for delta matching!
    diff_line_field_offs: set[int] = set()

    for i in range(n_tok):
        tok = draft_tokens[i]
        prev = draft_tokens[i - 1] if i > 0 else ""
        nxt = draft_tokens[i + 1] if i + 1 < n_tok else ""
        if tok == "{":
            body_started = True
        num_bits, fv = parse_c_number(tok)
        is_field = (prev in ("->", ".") and bool(_IDENT_RE.match(tok)))
        is_ident = (bool(_IDENT_RE.match(tok)) and tok not in CORE2ID and not is_field)
        if tok in CORE2ID:
            tid = CORE2ID[tok]
        elif num_bits is not None:
            tid = CORE2ID["<CONST>"]
        elif tok in cur_rel_syms or tok in tgt_rel_syms:
            tid = CORE2ID["<RELOC>"]
        elif is_ident or is_field:
            tid = CORE2ID["<IDENT>"]
        else:
            tid = CORE2ID["<UNK>"]

        p_slot = param_slots.get(tok, -1)
        l_slot = local_slots.get(tok, -1) if not is_field else -1
        f_slot = field_slots.get(tok, -1) if is_field else -1
        tw, ts = _TYPE_WIDTH_SIGN.get(tok, (0, 0))

        struct_flags = [
            1.0 if body_started else 0.0,
            float(i) / max(1.0, float(n_tok)),
            1.0 if is_ident else 0.0,
            1.0 if is_field else 0.0,
            1.0 if num_bits is not None else 0.0,
            1.0 if nxt == "(" else 0.0,
            1.0 if tw > 0 or ts != 0 else 0.0,
            1.0 if tok in ("+", "-", "*", "&", "|", "^", "<<", ">>", "<", "<=", ">", ">=", "==", "!=", "+=", "-=", "|=", "&=", "^=") else 0.0,
        ]
        cur_num_match = (num_bits is not None) and (
            num_bits in cur_imms
            or ((num_bits * 2) & 0xFFFFFFFF) in cur_imms
            or ((num_bits * 4) & 0xFFFFFFFF) in cur_imms
        )
        draft_aff = [
            1.0 if cur_num_match else 0.0,
            1.0 if (use_effect_graph and tok in cur_ops) else 0.0,
            1.0 if (use_effect_graph and tok in cur_ops and tok not in tgt_ops) else 0.0,
            1.0 if (use_effect_graph and tw > 0 and tw in cur_widths) else 0.0,
            1.0 if (use_effect_graph and ts != 0 and ts in cur_signs) else 0.0,
            1.0 if (p_slot >= 0 and p_slot in cur_abi_regs) else 0.0,
            1.0 if (p_slot >= 0 and p_slot in tgt_abi_regs) else 0.0,
            1.0 if tok in cur_rel_syms else 0.0,
            1.0 if (is_field and bool(eg.fovea.aligned_diffs)) else 0.0,
            1.0 if (fv is not None) else 0.0,
        ]

        # New Grounding features (8 dims): -g J_SA + var<->reg Jaccard + CTypeDB field offset/width!
        if use_grounding:
            ln = tok_lines[i] if i < len(tok_lines) else -1
            line_insns = draft_line_to_asm[ln] if (0 <= ln < len(draft_line_to_asm)) else set()
            hits_exact = bool(line_insns & sem_cur_idxs)
            hits_first = (first_div_cur >= 0 and first_div_cur in line_insns)
            hits_adj = bool(line_insns & adj_cur_idxs)
            if hits_exact or hits_adj:
                for k_idx, node in enumerate(eg.nodes[:max_nodes]):
                    if node.cur_idx in line_insns:
                        j_ce[i][k_idx] = 1.0
                    elif (node.cur_idx - 1) in line_insns or (node.cur_idx + 1) in line_insns:
                        j_ce[i][k_idx] = 0.5
            vj_cur = max_jacc(tok, cur_changed_gprs) if is_ident else 0.0
            vj_tgt = max_jacc(tok, tgt_changed_gprs) if is_ident else 0.0
            fo = f_offs.get(tok, set()) if is_field else set()
            fs = f_sizes.get(tok, set()) if is_field else set()
            if (hits_exact or hits_adj) and fo:
                diff_line_field_offs.update(fo)
            field_cur_off = 1.0 if (fo and ({o & 0xFFFFFFFF for o in fo} & cur_imms)) else 0.0
            field_cur_w = 1.0 if (fs and (fs & cur_widths)) else 0.0
            grounding = [
                1.0 if hits_exact else 0.0,
                1.0 if hits_first else 0.0,
                1.0 if hits_adj else 0.0,
                float(len(line_insns & sem_cur_idxs)) / max(1.0, float(len(sem_cur_idxs))),
                vj_cur,
                vj_tgt,
                field_cur_off,
                field_cur_w,
            ]
        else:
            grounding = [0.0] * 8

        draft_ids.append(tid)
        draft_feats.append(
            _onehot(p_slot, 8) + _onehot(l_slot, 16) + _onehot(f_slot, 16) + struct_flags + draft_aff + grounding
        )
        draft_mask.append(True)

    while len(draft_ids) < max_toks:
        draft_ids.append(0)
        draft_feats.append([0.0] * DRAFT_C_FEAT_DIM)
        draft_mask.append(False)

    # --- 2. Blind candidate pool with target-side grounding ---
    c_ids: list[int] = []
    c_feats: list[list[float]] = []
    visible_draft_set = set(draft_tokens)
    delta_expected_offs = {o + d for o in diff_line_field_offs for d in imm_deltas}

    for cand in candidates:
        num_bits, fv = parse_c_number(cand)
        is_reloc = cand in tgt_rel_syms
        if cand in CORE2ID:
            tid = CORE2ID[cand]
        elif is_reloc:
            tid = CORE2ID["<RELOC>"]
        elif num_bits is not None:
            tid = CORE2ID["<CONST>"]
        elif _IDENT_RE.match(cand):
            tid = CORE2ID["<IDENT>"]
        else:
            tid = CORE2ID["<UNK>"]

        p_slot = param_slots.get(cand, -1)
        l_slot = local_slots.get(cand, -1)
        f_slot = field_slots.get(cand, -1)
        tw, ts = _TYPE_WIDTH_SIGN.get(cand, (0, 0))

        val_bits = _bits32_f(num_bits) if num_bits is not None else [0.0] * 32
        if num_bits is not None and fished_all_u32:
            best_u = min(fished_all_u32, key=lambda u: ((u ^ num_bits) & 0xFFFFFFFF).bit_count())
            match_bits = [1.0 - float(((best_u ^ num_bits) >> k) & 1) for k in range(32)]
            ex_u32 = float(num_bits in fished_by_kind.get("u32", ()))
            ex_s16 = float(num_bits in fished_by_kind.get("s16", ()) or num_bits in fished_by_kind.get("u16", ()))
            ex_i2 = float(num_bits in fished_by_kind.get("idx_div2", ()))
            ex_i4 = float(num_bits in fished_by_kind.get("idx_div4", ()))
            ex_i8 = float(num_bits in fished_by_kind.get("idx_div8", ()))
            ex_f32 = float(num_bits in fished_by_kind.get("f32", ()))
            ex_sh = float(num_bits in fished_by_kind.get("shamt", ()))
            ex_mul = float(use_effect_graph and (num_bits in fished_mul_set))
        else:
            match_bits = [0.0] * 32
            ex_u32 = ex_s16 = ex_i2 = ex_i4 = ex_i8 = ex_f32 = ex_sh = ex_mul = 0.0

        flags = [
            1.0 if cand in visible_draft_set else 0.0,
            1.0 if p_slot >= 0 else 0.0,
            1.0 if l_slot >= 0 else 0.0,
            1.0 if f_slot >= 0 else 0.0,
            1.0 if (p_slot >= 0 and p_slot in tgt_abi_regs) else 0.0,
            1.0 if (p_slot >= 0 and p_slot in cur_abi_regs) else 0.0,
            1.0 if is_reloc else 0.0,
            1.0 if num_bits is not None else 0.0,
            1.0 if fv is not None else 0.0,
            ex_u32,
            ex_s16,
            ex_i2,
            ex_i4,
            ex_i8,
            ex_f32,
            ex_sh,
            ex_mul,
            1.0 if (use_effect_graph and cand in tgt_ops) else 0.0,
            1.0 if (use_effect_graph and tw > 0 and tw in tgt_widths) else 0.0,
            1.0 if (use_effect_graph and ts != 0 and ts in tgt_signs) else 0.0,
        ]

        # Target-side grounding features (6 dims): var<->reg Jaccard + CTypeDB struct-field byte offset & width!
        if use_grounding:
            fo = f_offs.get(cand, set())
            fs = f_sizes.get(cand, set())
            cand_ground = [
                max_jacc(cand, tgt_changed_gprs),
                max_jacc(cand, cur_changed_gprs),
                1.0 if (fo and ({o & 0xFFFFFFFF for o in fo} & tgt_imms)) else 0.0,
                1.0 if (fo and bool(fo & delta_expected_offs)) else 0.0,
                1.0 if (fs and bool(fs & tgt_widths)) else 0.0,
                1.0 if (fo and ({o & 0xFFFFFFFF for o in fo} & cur_imms)) else 0.0,
            ]
        else:
            cand_ground = [0.0] * 6

        c_ids.append(tid)
        c_feats.append(
            val_bits + match_bits + _onehot(p_slot, 8) + _onehot(l_slot, 16) + _onehot(f_slot, 16) + flags + cand_ground
        )

    return {
        "draft_ids": draft_ids,
        "draft_feats": draft_feats,
        "draft_mask": draft_mask,
        "j_ce": j_ce,
        "cand_ids": c_ids,
        "cand_feats": c_feats,
    }


class EffectGraphLayer(nn.Module):
    """Transformer layer with learned per-head attention bias over the lifted value-flow DAG."""

    def __init__(self, d_model: int, n_heads: int, dropout: float = 0.05, n_adj_channels: int = 3):
        super().__init__()
        self.n_heads = n_heads
        self.d_head = d_model // n_heads
        self.n_adj_channels = n_adj_channels
        self.ln1 = nn.LayerNorm(d_model)
        self.qkv = nn.Linear(d_model, 3 * d_model, bias=False)
        self.proj = nn.Linear(d_model, d_model, bias=False)
        self.dag_w = nn.Parameter(torch.zeros(n_heads, n_adj_channels))
        nn.init.normal_(self.dag_w, mean=0.2, std=0.1)
        if n_adj_channels > 3:
            with torch.no_grad():
                self.dag_w[:, 3:].zero_()
        self.ln2 = nn.LayerNorm(d_model)
        self.ff = nn.Sequential(
            nn.Linear(d_model, d_model * 3),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_model * 3, d_model),
            nn.Dropout(dropout),
        )
        self.drop = nn.Dropout(dropout)

    def forward(self, x: torch.Tensor, eff_adj: torch.Tensor, pad_mask: torch.Tensor) -> torch.Tensor:
        B, K, D = x.shape
        H = self.n_heads
        h = self.ln1(x)
        qkv = self.qkv(h).view(B, K, 3, H, self.d_head).permute(2, 0, 3, 1, 4)
        q, k, v = qkv[0], qkv[1], qkv[2]
        scores = torch.matmul(q, k.transpose(-2, -1)) * (1.0 / math.sqrt(self.d_head))
        dag_bias = torch.einsum("hc,bcij->bhij", self.dag_w, eff_adj)
        key_bias = torch.where(pad_mask[:, None, None, :], -1e4, 0.0)
        attn = F.softmax((scores + dag_bias + key_bias).float(), dim=-1).to(x.dtype)
        attn = self.drop(attn) if self.training else attn
        out = torch.matmul(attn, v).transpose(1, 2).contiguous().view(B, K, D)
        x = x + self.drop(self.proj(out))
        x = x + self.ff(self.ln2(x))
        return x


class BiasedCrossAttention(nn.Module):
    """Cross-attention with learned per-head bipartite `J_SA` (or multi-channel relational) bias."""

    def __init__(self, d_model: int, n_heads: int, dropout: float = 0.05, n_rel_channels: int = 1):
        super().__init__()
        self.n_heads = n_heads
        self.d_head = d_model // n_heads
        self.n_rel_channels = n_rel_channels
        self.q_proj = nn.Linear(d_model, d_model, bias=False)
        self.kv_proj = nn.Linear(d_model, 2 * d_model, bias=False)
        self.out_proj = nn.Linear(d_model, d_model, bias=False)
        if n_rel_channels == 1:
            self.j_w = nn.Parameter(torch.full((n_heads,), 1.5))
        else:
            # Multi-head relational bias [H, C]: each head specializes on a distinct compiler relation
            # (ch0: -g line, ch1: reg liveness/role, ch2: imm/field offset, ch3: op/type/reloc, ch4: $sp/root)
            self.j_w = nn.Parameter(torch.full((n_heads, n_rel_channels), 0.5))
        self.drop = nn.Dropout(dropout)

    def forward(
        self,
        q_in: torch.Tensor,      # [B, L, D]
        kv_in: torch.Tensor,     # [B, K, D]
        j_bias: torch.Tensor,    # [B, L, K] or [B, C, L, K]
        kv_pad: torch.Tensor,    # [B, K] (True=pad)
    ) -> torch.Tensor:
        B, L, D = q_in.shape
        K = kv_in.size(1)
        H = self.n_heads
        q = self.q_proj(q_in).view(B, L, H, self.d_head).transpose(1, 2)
        kv = self.kv_proj(kv_in).view(B, K, 2, H, self.d_head).permute(2, 0, 3, 1, 4)
        k, v = kv[0], kv[1]
        scores = torch.matmul(q, k.transpose(-2, -1)) * (1.0 / math.sqrt(self.d_head))
        if self.n_rel_channels == 1:
            scores = scores + self.j_w.view(1, H, 1, 1) * j_bias.unsqueeze(1)
        else:
            scores = scores + torch.einsum("hc,bclk->bhlk", self.j_w, j_bias)
        scores = scores.masked_fill(kv_pad[:, None, None, :], -1e4)
        attn = F.softmax(scores.float(), dim=-1).to(q_in.dtype)
        attn = self.drop(attn) if self.training else attn
        out = torch.matmul(attn, v).transpose(1, 2).contiguous().view(B, L, D)
        return self.out_proj(out)


class EffectGraphLockKeyModel(nn.Module):
    """Unified small (~3.1M param) Effect-Graph + Bit-Fovea + J_SA Lock-and-Key model."""

    def __init__(self, d_model: int = 192, n_heads: int = 6, dropout: float = 0.05):
        super().__init__()
        self.d_model = d_model
        self.tok_emb = nn.Embedding(len(CORE_VOCAB), d_model, padding_idx=0)
        self.form_cur_emb = nn.Embedding(len(EFFECT_FORMS), d_model)
        self.form_tgt_emb = nn.Embedding(len(EFFECT_FORMS), d_model)
        self.op_cur_emb = nn.Embedding(len(EFFECT_OPS), d_model)
        self.op_tgt_emb = nn.Embedding(len(EFFECT_OPS), d_model)

        self.eff_in = nn.Sequential(
            nn.Linear(EFF_FEAT_DIM, d_model),
            nn.LayerNorm(d_model),
            nn.GELU(),
            nn.Linear(d_model, d_model),
        )
        self.eff_layers = nn.ModuleList([EffectGraphLayer(d_model, n_heads, dropout) for _ in range(3)])
        self.eff_ln = nn.LayerNorm(d_model)

        self.draft_in = nn.Linear(DRAFT_C_FEAT_DIM, d_model, bias=False)
        d_layer = nn.TransformerEncoderLayer(
            d_model=d_model, nhead=n_heads, dim_feedforward=d_model * 3,
            dropout=dropout, activation="gelu", batch_first=True, norm_first=True,
        )
        self.draft_enc = nn.TransformerEncoder(d_layer, num_layers=3, enable_nested_tensor=False)

        # J_SA-biased cross-attention: C tokens read directly from their attributed Effect Nodes!
        self.draft_eff_attn = BiasedCrossAttention(d_model, n_heads, dropout)
        self.draft_eff_ln = nn.LayerNorm(d_model)
        self.site_head = nn.Sequential(
            nn.LayerNorm(d_model * 2),
            nn.Linear(d_model * 2, d_model),
            nn.GELU(),
            nn.Linear(d_model, 1),
        )

        # Parallel lock-and-key candidate scoring conditioned on selected site + lifted Effect Graph!
        self.cand_in = nn.Sequential(
            nn.Linear(CAND_REALC_DIM, d_model),
            nn.LayerNorm(d_model),
            nn.GELU(),
            nn.Linear(d_model, d_model),
        )
        self.cand_eff_attn = nn.MultiheadAttention(d_model, n_heads, dropout=dropout, batch_first=True)
        self.cand_draft_attn = nn.MultiheadAttention(d_model, n_heads, dropout=dropout, batch_first=True)
        self.cand_ln1 = nn.LayerNorm(d_model)
        self.cand_ln2 = nn.LayerNorm(d_model)
        self.cand_head = nn.Sequential(
            nn.LayerNorm(d_model * 3),
            nn.Linear(d_model * 3, d_model),
            nn.GELU(),
            nn.Linear(d_model, 1),
        )

        # Training-only cross-relational similarity head (detached from inference)
        self.cross_rel = CrossRelationalHead(d_model=d_model, d_proj=128)

    def encode(self, batch: dict[str, torch.Tensor]) -> dict[str, torch.Tensor]:
        eff_mask = batch["eff_mask"]
        safe_eff_pad = (~eff_mask).clone()
        safe_eff_pad[safe_eff_pad.all(dim=1), 0] = False

        h_eff = (
            self.eff_in(batch["eff_feats"])
            + self.form_cur_emb(batch["form_cur"])
            + self.form_tgt_emb(batch["form_tgt"])
            + self.op_cur_emb(batch["op_cur"])
            + self.op_tgt_emb(batch["op_tgt"])
        )
        for layer in self.eff_layers:
            h_eff = layer(h_eff, batch["eff_adj"], safe_eff_pad)
        h_eff = self.eff_ln(h_eff)

        draft_mask = batch["draft_mask"]
        safe_draft_pad = (~draft_mask).clone()
        safe_draft_pad[safe_draft_pad.all(dim=1), 0] = False

        h_draft = self.draft_enc(
            self.tok_emb(batch["draft_ids"]) + self.draft_in(batch["draft_feats"]),
            src_key_padding_mask=safe_draft_pad,
        )
        d_read = self.draft_eff_attn(h_draft, h_eff, batch["j_ce"], safe_eff_pad)
        h_joint = self.draft_eff_ln(h_draft + d_read)
        site_logits = self.site_head(torch.cat([h_draft, h_joint], dim=-1)).squeeze(-1)
        site_logits = site_logits.masked_fill(~draft_mask, -1e4)

        em = eff_mask.float().unsqueeze(-1)
        z_eff = (h_eff * em).sum(dim=1) / em.sum(dim=1).clamp(min=1.0)
        dm = draft_mask.float().unsqueeze(-1)
        z_draft = (h_draft * dm).sum(dim=1) / dm.sum(dim=1).clamp(min=1.0)

        return {
            "h_eff": h_eff,
            "h_draft": h_draft,
            "h_joint": h_joint,
            "safe_eff_pad": safe_eff_pad,
            "safe_draft_pad": safe_draft_pad,
            "site_logits": site_logits,
            "z_eff": z_eff,
            "z_draft": z_draft,
        }

    def score_candidates(
        self,
        enc: dict[str, torch.Tensor],
        batch: dict[str, torch.Tensor],
        site_idx: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        B, M = batch["cand_ids"].shape
        h_eff = enc["h_eff"]
        h_draft = enc["h_draft"]
        h_joint = enc["h_joint"]
        z_edit = h_joint[torch.arange(B, device=h_joint.device), site_idx]

        h_cand = self.tok_emb(batch["cand_ids"]) + self.cand_in(batch["cand_feats"])
        ce, _ = self.cand_eff_attn(h_cand, h_eff, h_eff, key_padding_mask=enc["safe_eff_pad"], need_weights=False)
        h_cand = self.cand_ln1(h_cand + ce)
        cd, _ = self.cand_draft_attn(h_cand, h_draft, h_draft, key_padding_mask=enc["safe_draft_pad"], need_weights=False)
        h_cand = self.cand_ln2(h_cand + cd)

        ze = z_edit.unsqueeze(1).expand(-1, M, -1)
        logits = self.cand_head(torch.cat([h_cand, ze, h_cand * ze], dim=-1)).squeeze(-1)
        logits = logits.masked_fill(~batch["cand_mask"], -1e4)
        return logits, z_edit


def collate_realc_batch(items: Sequence[dict], device: torch.device) -> dict[str, torch.Tensor]:
    B = len(items)
    max_m = max(len(x["cand_ids"]) for x in items)
    cand_ids = torch.zeros((B, max_m), dtype=torch.long, device=device)
    cand_feats = torch.zeros((B, max_m, CAND_REALC_DIM), dtype=torch.float32, device=device)
    cand_mask = torch.zeros((B, max_m), dtype=torch.bool, device=device)
    for i, x in enumerate(items):
        m = len(x["cand_ids"])
        cand_ids[i, :m] = torch.tensor(x["cand_ids"], dtype=torch.long, device=device)
        cand_feats[i, :m] = torch.tensor(x["cand_feats"], dtype=torch.float32, device=device)
        cand_mask[i, :m] = True

    out = {
        "eff_feats": torch.tensor([x["eff_feats"] for x in items], dtype=torch.float32, device=device),
        "form_cur": torch.tensor([x["form_cur"] for x in items], dtype=torch.long, device=device),
        "form_tgt": torch.tensor([x["form_tgt"] for x in items], dtype=torch.long, device=device),
        "op_cur": torch.tensor([x["op_cur"] for x in items], dtype=torch.long, device=device),
        "op_tgt": torch.tensor([x["op_tgt"] for x in items], dtype=torch.long, device=device),
        "eff_mask": torch.tensor([x["eff_mask"] for x in items], dtype=torch.bool, device=device),
        "eff_adj": torch.tensor([x["eff_adj"] for x in items], dtype=torch.float32, device=device),
        "draft_ids": torch.tensor([x["draft_ids"] for x in items], dtype=torch.long, device=device),
        "draft_feats": torch.tensor([x["draft_feats"] for x in items], dtype=torch.float32, device=device),
        "draft_mask": torch.tensor([x["draft_mask"] for x in items], dtype=torch.bool, device=device),
        "j_ce": torch.tensor([x["j_ce"] for x in items], dtype=torch.float32, device=device),
        "cand_ids": cand_ids,
        "cand_feats": cand_feats,
        "cand_mask": cand_mask,
        "site_target": torch.tensor([x["site_target"] for x in items], dtype=torch.long, device=device),
        "cand_target": torch.tensor([x["cand_target"] for x in items], dtype=torch.long, device=device),
    }
    if "draft_gid" in items[0]:
        out["draft_gids"] = torch.tensor([x["draft_gid"] for x in items], dtype=torch.long, device=device)
        out["bit_gids"] = torch.tensor([x["bit_gid"] for x in items], dtype=torch.long, device=device)
        out["tok_gids"] = torch.tensor([x["tok_gid"] for x in items], dtype=torch.long, device=device)
    return out
