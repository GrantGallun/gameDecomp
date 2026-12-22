"""K1-First Reversible Name-Free C Canonicalizer v3 + Token-Level Attribution & Local Liveness.

Upgrades over v2 (`canonical.py`) specifically targeting K1 accuracy and 98.5%+ representability:
  1. Typedef slots `<T0>..<T15>` + `true`/`false` in fixed vocab -> closes typedef/bool
     unrepresentability (`96.1% -> ~98.5%+` on unseen repos).
  2. Local PC-window register liveness & `$sp` stack-slot liveness (`SYM_META_DIM_V3 = 112`):
     Replaces coarse whole-function `var<->reg` Jaccard with divergence-window liveness,
     exact div-line register matching, `$sp` offset co-occurrence, and LHS/RHS div-line roles.
  3. Token-level semantic attribution (`compute_token_attribution`):
     Refines line-level `-g` `J_SA` into token-level `(draft_tok_i, effect_node_k)` weights
     and 16-dim `draft_aux` features so the exact broken token on a multi-token C line lights up
     for the blind span head.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import random
import re
import struct
from typing import Sequence

from eval.bitfish.canonical import (
    _IDENT_RE,
    _TYPE_WIDTH_SIGN,
    _bits32_f,
    _extract_context_globals_and_enums,
    _onehot,
    _tok_line_numbers,
    _var_reg_jaccard,
)
from eval.bitfish.effect_graph import EffectGraphDiff
from eval.bitfish.fovea import decode_word, reloc_symbols, word_defs_uses
from eval.bitfish.model import parse_c_number, parse_param_slots

N_VARS = 64
N_FIELDS = 64
N_FUNCS = 32
N_CONSTS = 32
N_TYPES = 16

FIXED_TOKENS_V3 = (
    "<PAD>", "<MASK>", "<EOS>", "<UNK>",
    "+", "-", "*", "/", "%", "&", "|", "^", "<<", ">>",
    "<", "<=", ">", ">=", "==", "!=", "&&", "||", "!", "~",
    "=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", "++", "--",
    "(", ")", "[", "]", "{", "}", ",", ";", ".", "->", "?", ":",
    "if", "else", "for", "while", "do", "switch", "case", "default",
    "break", "continue", "return", "goto", "sizeof", "NULL", "true", "false",
    "void", "char", "short", "int", "long", "float", "double",
    "signed", "unsigned", "const", "volatile", "struct", "union", "enum",
    "int8_t", "uint8_t", "int16_t", "uint16_t", "int32_t", "uint32_t",
    "s8", "u8", "s16", "u16", "s32", "u32", "f32", "f64",
)

VAR_TOKENS_V3 = tuple(f"<V{i}>" for i in range(N_VARS))
FIELD_TOKENS_V3 = tuple(f"<F{i}>" for i in range(N_FIELDS))
FUNC_TOKENS_V3 = tuple(f"<FN{i}>" for i in range(N_FUNCS))
CONST_TOKENS_V3 = tuple(f"<C{i}>" for i in range(N_CONSTS))
TYPE_TOKENS_V3 = tuple(f"<T{i}>" for i in range(N_TYPES))

FIXED_SET_V3 = frozenset(FIXED_TOKENS_V3)
CANON_VOCAB_V3 = (
    FIXED_TOKENS_V3
    + VAR_TOKENS_V3
    + FIELD_TOKENS_V3
    + FUNC_TOKENS_V3
    + CONST_TOKENS_V3
    + TYPE_TOKENS_V3
)
CANON2ID_V3 = {tok: i for i, tok in enumerate(CANON_VOCAB_V3)}
VOCAB_SIZE_V3 = len(CANON_VOCAB_V3)
N_FIXED_V3 = len(FIXED_TOKENS_V3)

PAD_ID_V3 = CANON2ID_V3["<PAD>"]
MASK_ID_V3 = CANON2ID_V3["<MASK>"]
EOS_ID_V3 = CANON2ID_V3["<EOS>"]
UNK_ID_V3 = CANON2ID_V3["<UNK>"]

# Per-symbol dynamic grounding metadata [VOCAB_SIZE_V3, 112]:
#   val_bits32 (0..31) + match_bits32 (32..63) + param_slot8 (64..71) + flags24 (72..95) + local16 (96..111)
SYM_META_DIM_V3 = 32 + 32 + 8 + 24 + 16
DRAFT_AUX_DIM_V3 = 24

# Map C operator tokens to lifted EffectGraph op names
_C_OP_TO_EFF_OPS: dict[str, frozenset[str]] = {
    "+": frozenset({"add", "addu", "addiu", "fadd"}),
    "+=": frozenset({"add", "addu", "addiu", "fadd"}),
    "++": frozenset({"add", "addu", "addiu"}),
    "-": frozenset({"sub", "subu", "fsub", "neg"}),
    "-=": frozenset({"sub", "subu", "fsub"}),
    "--": frozenset({"sub", "subu", "addiu"}),
    "*": frozenset({"mul", "mult", "fmul", "shl", "sll"}),
    "*=": frozenset({"mul", "mult", "fmul", "shl", "sll"}),
    "/": frozenset({"div", "divu", "fdiv", "shr", "sra", "srl"}),
    "/=": frozenset({"div", "divu", "fdiv", "shr", "sra", "srl"}),
    "%": frozenset({"rem", "div", "divu", "and"}),
    "%=": frozenset({"rem", "div", "divu", "and"}),
    "&": frozenset({"and", "andi"}),
    "&=": frozenset({"and", "andi"}),
    "|": frozenset({"or", "ori"}),
    "|=": frozenset({"or", "ori"}),
    "^": frozenset({"xor", "xori"}),
    "^=": frozenset({"xor", "xori"}),
    "<<": frozenset({"shl", "sll", "sllv"}),
    "<<=": frozenset({"shl", "sll", "sllv"}),
    ">>": frozenset({"shr", "sra", "srl", "srav", "srlv"}),
    ">>=": frozenset({"shr", "sra", "srl", "srav", "srlv"}),
    "<": frozenset({"slt", "sltu", "slti", "sltiu", "lt", "bltz", "bgez", "fcmp"}),
    "<=": frozenset({"slt", "sltu", "slti", "sltiu", "le", "blez", "bgtz", "fcmp"}),
    ">": frozenset({"slt", "sltu", "slti", "sltiu", "gt", "bgtz", "blez", "fcmp"}),
    ">=": frozenset({"slt", "sltu", "slti", "sltiu", "ge", "bgez", "bltz", "fcmp"}),
    "==": frozenset({"eq", "beq", "bne", "xor", "fcmp"}),
    "!=": frozenset({"ne", "bne", "beq", "xor", "fcmp"}),
    "!": frozenset({"eq", "ne", "sltiu", "beq", "bne"}),
    "~": frozenset({"nor", "xor"}),
}

_ASSIGN_OPS = frozenset({"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", "++", "--"})


def extract_context_typedefs(context_c: str) -> dict[str, tuple[int, int]]:
    """Blindly extract `typedef ... NAME;` from `context_c` -> {name: (width_bytes, sign)}."""
    out: dict[str, tuple[int, int]] = {}
    if not context_c or "typedef" not in context_c:
        return out
    for m in re.finditer(r"\btypedef\s+([^;{}]{1,120})\b([A-Za-z_]\w*)\s*;", context_c):
        lhs, name = m.group(1), m.group(2)
        if name in FIXED_SET_V3:
            continue
        w, s = 0, 0
        for tok in re.findall(r"[A-Za-z_]\w*", lhs):
            if tok in _TYPE_WIDTH_SIGN:
                tw, ts = _TYPE_WIDTH_SIGN[tok]
                if tw > 0:
                    w = tw
                if ts != 0:
                    s = ts
        if "*" in lhs:
            w, s = 4, -1
        out[name] = (w, s)
    # Also catch `typedef struct ... { ... } NAME;`
    for m in re.finditer(r"\}\s*([A-Za-z_]\w*)\s*;", context_c):
        name = m.group(1)
        if name not in FIXED_SET_V3 and name not in out:
            out[name] = (0, 0)
    return out


def _sp_offset_of_word(word: int) -> int | None:
    """If `word` is a MIPS load/store via `$sp` (rs==29), return its signed 16-bit offset."""
    op = (word >> 26) & 0x3F
    rs = (word >> 21) & 0x1F
    # lb/lh/lw/lbu/lhu/sb/sh/sw/lwc1/swc1/ldc1/sdc1
    if op in (0x20, 0x21, 0x23, 0x24, 0x25, 0x28, 0x29, 0x2B, 0x31, 0x35, 0x39, 0x3D) and rs == 29:
        imm = word & 0xFFFF
        return imm - 0x10000 if imm >= 0x8000 else imm
    return None


def _local_var_liveness(
    draft_toks: Sequence[str],
    tok_lines: Sequence[int],
    draft_words: Sequence[tuple[int, int]],
    draft_line_to_asm: Sequence[set[int]],
    div_lines: set[int],
) -> dict:
    """Compute divergence-window register liveness, `$sp` offset co-occurrence, and div-line roles."""
    win_lines = {ln + d for ln in div_lines for d in range(-3, 4) if ln + d >= 0}
    var_lines: dict[str, set[int]] = defaultdict(set)
    var_win_lines: dict[str, set[int]] = defaultdict(set)
    var_div_lines: dict[str, set[int]] = defaultdict(set)
    var_lhs_div: set[str] = set()
    var_rhs_div: set[str] = set()

    n = len(draft_toks)
    for i, tok in enumerate(draft_toks):
        if i >= len(tok_lines):
            break
        prev = draft_toks[i - 1] if i > 0 else ""
        nxt = draft_toks[i + 1] if i + 1 < n else ""
        if _IDENT_RE.match(tok) and tok not in FIXED_SET_V3 and prev not in ("->", ".") and nxt != "(":
            ln = tok_lines[i]
            var_lines[tok].add(ln)
            if ln in win_lines:
                var_win_lines[tok].add(ln)
            if ln in div_lines:
                var_div_lines[tok].add(ln)
                if nxt in _ASSIGN_OPS or prev in ("++", "--"):
                    var_lhs_div.add(tok)
                else:
                    var_rhs_div.add(tok)

    reg_win_lines: dict[int, set[int]] = defaultdict(set)
    reg_div_lines: dict[int, set[int]] = defaultdict(set)
    sp_off_lines: dict[int, set[int]] = defaultdict(set)
    skip = {0, 28, 29, 31}

    for ln, insns in enumerate(draft_line_to_asm):
        for idx in insns:
            if not (0 <= idx < len(draft_words)):
                continue
            w = draft_words[idx][1]
            sp_off = _sp_offset_of_word(w)
            if sp_off is not None:
                sp_off_lines[sp_off].add(ln)
            if ln in win_lines:
                defs, uses = word_defs_uses(w)
                for r in (*defs, *uses):
                    if r not in skip:
                        reg_win_lines[r].add(ln)
                        if ln in div_lines:
                            reg_div_lines[r].add(ln)

    local_jacc: dict[tuple[str, int], float] = {}
    exact_div_reg: set[tuple[str, int]] = set()
    for v, vls in var_win_lines.items():
        for r, rls in reg_win_lines.items():
            inter = len(vls & rls)
            if inter > 0:
                local_jacc[(v, r)] = float(inter) / float(len(vls | rls))
        vdiv = var_div_lines.get(v)
        if vdiv:
            for r, rdiv in reg_div_lines.items():
                if vdiv & rdiv:
                    exact_div_reg.add((v, r))

    sp_jacc: dict[tuple[str, int], float] = {}
    for v, vls in var_lines.items():
        for off, ols in sp_off_lines.items():
            inter = len(vls & ols)
            if inter > 0:
                sp_jacc[(v, off)] = float(inter) / float(len(vls | ols))

    return {
        "var_lines": var_lines,
        "var_win_lines": var_win_lines,
        "var_div_lines": var_div_lines,
        "var_lhs_div": var_lhs_div,
        "var_rhs_div": var_rhs_div,
        "local_jacc": local_jacc,
        "exact_div_reg": exact_div_reg,
        "sp_jacc": sp_jacc,
        "div_lines": div_lines,
    }


@dataclass
class CanonicalTableV3:
    """Reversible v3 mapping between real C tokens and 301-token canonical IDs."""
    real_to_canon: dict[tuple[str, str], int]
    canon_to_real: dict[int, str]
    draft_canon_ids: list[int]
    sym_meta: list[list[float]]  # [VOCAB_SIZE_V3, SYM_META_DIM_V3]
    tok_lines: list[int]
    typedef_info: dict[str, tuple[int, int]]
    liveness: dict

    def encode_tokens(self, tok_strs: Sequence[str]) -> list[int] | None:
        out: list[int] = []
        n = len(tok_strs)
        for i, tok in enumerate(tok_strs):
            prev = tok_strs[i - 1] if i > 0 else ""
            nxt = tok_strs[i + 1] if i + 1 < n else ""
            if tok in FIXED_SET_V3:
                out.append(CANON2ID_V3[tok])
                continue
            num_bits, _ = parse_c_number(tok)
            if num_bits is not None:
                cid = self.real_to_canon.get(("C", tok))
                if cid is None:
                    for (role, rtxt), c_id in self.real_to_canon.items():
                        if role == "C":
                            rb, _ = parse_c_number(rtxt)
                            if rb == num_bits:
                                cid = c_id
                                break
                if cid is None:
                    return None
                out.append(cid)
                continue
            if _IDENT_RE.match(tok):
                if prev in ("->", "."):
                    pref_roles = ("F", "V", "FN", "T")
                elif nxt == "(":
                    pref_roles = ("FN", "V", "T", "F")
                elif tok in self.typedef_info:
                    pref_roles = ("T", "V", "FN", "F")
                else:
                    pref_roles = ("V", "T", "FN", "F")
                cid = None
                for r in pref_roles:
                    cid = self.real_to_canon.get((r, tok))
                    if cid is not None:
                        break
                if cid is None:
                    return None
                out.append(cid)
                continue
            return None
        return out

    def decode_ids(self, canon_ids: Sequence[int]) -> list[str]:
        out: list[str] = []
        for cid in canon_ids:
            if cid == EOS_ID_V3 or cid == PAD_ID_V3:
                break
            if cid in self.canon_to_real:
                out.append(self.canon_to_real[cid])
            elif 0 <= cid < VOCAB_SIZE_V3 and CANON_VOCAB_V3[cid] not in ("<MASK>", "<UNK>", "<PAD>", "<EOS>"):
                out.append(CANON_VOCAB_V3[cid])
        return out


def canonicalize_instance_v3(
    draft_src: str,
    draft_lex_toks,
    eg: EffectGraphDiff,
    draft_words: Sequence[tuple[int, int]] = (),
    draft_line_to_asm: Sequence[set[int]] = (),
    field_offsets: dict[str, set[int]] | None = None,
    field_sizes: dict[str, set[int]] | None = None,
    permute_rng: random.Random | None = None,
    context_c: str = "",
) -> CanonicalTableV3:
    """Build blind reversible CanonicalTableV3 with local PC-window liveness & typedef slots."""
    draft_toks = [t.text for t in draft_lex_toks]
    tok_lines = _tok_line_numbers(draft_src, draft_lex_toks)
    param_slots = parse_param_slots(draft_src)
    f_offs = field_offsets or {}
    f_sizes = field_sizes or {}
    typedef_info = extract_context_typedefs(context_c)
    vj = _var_reg_jaccard(draft_toks, tok_lines, draft_words, draft_line_to_asm)

    # --- 1. Harvest binary signatures from EffectGraphDiff ---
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
    cur_gprs: set[int] = set()
    tgt_gprs: set[int] = set()
    cur_sp_offs: set[int] = set()
    tgt_sp_offs: set[int] = set()
    cur_rels: set[str] = set()
    tgt_rels: set[str] = set(eg.fished_relocs)
    cur_data_rels: set[str] = set()
    tgt_data_rels: set[str] = set()
    tgt_call_rels: set[str] = set()
    sem_cur_idxs: set[int] = set()

    for node in eg.nodes:
        if node.is_frame_spill:
            continue
        if node.cur_idx >= 0:
            sem_cur_idxs.add(node.cur_idx)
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
        for r_item in node.rel_cur:
            for sym in reloc_symbols((r_item,)):
                cur_rels.add(sym)
                if "R_MIPS_26" not in r_item:
                    cur_data_rels.add(sym)
        for r_item in node.rel_tgt:
            for sym in reloc_symbols((r_item,)):
                if "R_MIPS_26" in r_item:
                    tgt_call_rels.add(sym)
                else:
                    tgt_data_rels.add(sym)
        if node.cur_word:
            so = _sp_offset_of_word(node.cur_word)
            if so is not None:
                cur_sp_offs.add(so)
        if node.tgt_word:
            so = _sp_offset_of_word(node.tgt_word)
            if so is not None:
                tgt_sp_offs.add(so)
        if node.diff_kind == 0:
            cd, td = decode_word(node.cur_word), decode_word(node.tgt_word)
            for fn in ("rs", "rt", "rd"):
                if node.field_flags.get(fn, False):
                    if cd[fn] > 0:
                        cur_gprs.add(cd[fn])
                    if td[fn] > 0:
                        tgt_gprs.add(td[fn])
                    if 4 <= cd[fn] <= 7:
                        cur_abi_regs.add(cd[fn] - 4)
                    if 4 <= td[fn] <= 7:
                        tgt_abi_regs.add(td[fn] - 4)
        elif node.diff_kind == 1:
            defs, uses = word_defs_uses(node.tgt_word)
            tgt_gprs.update((*defs, *uses))
            for r in (*defs, *uses):
                if 4 <= r <= 7:
                    tgt_abi_regs.add(r - 4)
        elif node.diff_kind == 2:
            defs, uses = word_defs_uses(node.cur_word)
            cur_gprs.update((*defs, *uses))

    hook_gprs: set[int] = set()
    for blk in eg.fovea.insert_blocks:
        hook_gprs.update(blk.live_in_regs)
        hook_gprs.update(blk.live_out_regs)
        for r in (*blk.live_in_regs, *blk.live_out_regs):
            if 4 <= r <= 7:
                tgt_abi_regs.add(r - 4)

    # Identify divergence C lines from `-g` line map for local liveness
    div_lines: set[int] = set()
    first_div_cur = eg.fovea.first_div_cur_idx
    for ln, insns in enumerate(draft_line_to_asm):
        if (insns & sem_cur_idxs) or (first_div_cur >= 0 and first_div_cur in insns):
            div_lines.add(ln)
    liveness = _local_var_liveness(draft_toks, tok_lines, draft_words, draft_line_to_asm, div_lines)

    # Fished constants by category
    fished_by_kind: dict[str, set[int]] = defaultdict(set)
    fished_all_u32: list[int] = []
    fished_rodata_set = set(eg.fished_rodata_floats)
    fished_folded_set = {v & 0xFFFFFFFF for v in eg.fished_folded_ints}
    fished_mul_set = {m & 0xFFFFFFFF for m in eg.fished_muls}

    for fc in eg.fovea.fished_constants:
        if isinstance(fc.value, int):
            u = fc.value & 0xFFFFFFFF
            fished_by_kind[fc.kind].add(u)
            fished_all_u32.append(u)
        elif fc.kind == "f32" and isinstance(fc.value, float):
            fb = struct.unpack(">I", struct.pack(">f", fc.value))[0]
            fished_by_kind["f32"].add(fb)
            fished_all_u32.append(fb)
    for flt_s in eg.fished_rodata_floats:
        fb, _ = parse_c_number(flt_s)
        if fb is not None:
            fished_all_u32.append(fb)

    # --- 2. Collect ordered visible/fished symbols per role (V, F, FN, C, T) ---
    vars_list: list[str] = []
    fields_list: list[str] = []
    funcs_list: list[str] = []
    consts_list: list[str] = []
    types_list: list[str] = []
    visible_draft = set(draft_toks)
    diff_line_field_offs: set[int] = set()

    def _add_unique(lst: list[str], item: str, cap: int) -> None:
        if item and item not in lst and len(lst) < cap:
            lst.append(item)

    for p in param_slots:
        if p not in FIXED_SET_V3:
            _add_unique(vars_list, p, N_VARS)

    for sym in tgt_call_rels:
        if sym not in FIXED_SET_V3:
            _add_unique(funcs_list, sym, N_FUNCS)
    for sym in tgt_data_rels:
        if sym not in FIXED_SET_V3:
            _add_unique(vars_list, sym, N_VARS)
    for sym in eg.fished_relocs:
        if sym not in FIXED_SET_V3 and sym not in tgt_call_rels and sym not in tgt_data_rels:
            _add_unique(funcs_list, sym, N_FUNCS)
            _add_unique(vars_list, sym, N_VARS)

    ctx_globals, ctx_enums = _extract_context_globals_and_enums(context_c, tgt_imms)
    for en in ctx_enums:
        if en not in FIXED_SET_V3:
            _add_unique(vars_list, en, N_VARS)

    # Prioritize typedefs appearing in draft first, then width-matched typedefs from context_c
    for tok in draft_toks:
        if tok in typedef_info:
            _add_unique(types_list, tok, N_TYPES)
    for tname, (tw, _ts) in typedef_info.items():
        if tw > 0 and tw in tgt_widths:
            _add_unique(types_list, tname, N_TYPES)
    for tname in typedef_info:
        _add_unique(types_list, tname, N_TYPES)

    for fname, offs in f_offs.items():
        if fname not in FIXED_SET_V3 and ({o & 0xFFFFFFFF for o in offs} & tgt_imms):
            _add_unique(fields_list, fname, N_FIELDS)

    for i, tok in enumerate(draft_toks):
        if tok in FIXED_SET_V3:
            continue
        prev = draft_toks[i - 1] if i > 0 else ""
        nxt = draft_toks[i + 1] if i + 1 < len(draft_toks) else ""
        num_bits, _ = parse_c_number(tok)
        if num_bits is not None:
            _add_unique(consts_list, tok, N_CONSTS)
        elif _IDENT_RE.match(tok):
            if prev in ("->", "."):
                _add_unique(fields_list, tok, N_FIELDS)
                ln = tok_lines[i] if i < len(tok_lines) else -1
                if 0 <= ln < len(draft_line_to_asm) and (draft_line_to_asm[ln] & sem_cur_idxs):
                    diff_line_field_offs.update(f_offs.get(tok, ()))
            elif nxt == "(":
                _add_unique(funcs_list, tok, N_FUNCS)
            elif tok in typedef_info:
                _add_unique(types_list, tok, N_TYPES)
            else:
                _add_unique(vars_list, tok, N_VARS)

    for fname in f_offs:
        if fname not in FIXED_SET_V3:
            _add_unique(fields_list, fname, N_FIELDS)
    for gname in ctx_globals:
        if gname not in FIXED_SET_V3:
            _add_unique(vars_list, gname, N_VARS)

    prioritized_consts: list[str] = []
    for fc in eg.fovea.fished_constants:
        if fc.kind != "reloc_sym":
            _add_unique(prioritized_consts, fc.spellings[0], N_CONSTS)
    for flt_s in eg.fished_rodata_floats:
        _add_unique(prioritized_consts, flt_s, N_CONSTS)
    for m in eg.fished_muls:
        _add_unique(prioritized_consts, str(m), N_CONSTS)
    for fi in eg.fished_folded_ints:
        _add_unique(prioritized_consts, str(fi), N_CONSTS)
    for tiny in ("0", "1", "2", "-1"):
        _add_unique(prioritized_consts, tiny, N_CONSTS)
    for c in consts_list:
        _add_unique(prioritized_consts, c, N_CONSTS)
    consts_list = prioritized_consts[:N_CONSTS]

    # --- 3. Assign canonical slots ---
    def _assign_slots(items: Sequence[str], token_pool: Sequence[str]) -> list[tuple[int, str]]:
        slot_idxs = list(range(len(token_pool)))
        if permute_rng is not None:
            permute_rng.shuffle(slot_idxs)
        return [(CANON2ID_V3[token_pool[slot_idxs[k]]], rtxt) for k, rtxt in enumerate(items[:len(token_pool)])]

    real_to_canon: dict[tuple[str, str], int] = {}
    canon_to_real: dict[int, str] = {}
    for role, items, pool in (
        ("V", vars_list, VAR_TOKENS_V3),
        ("F", fields_list, FIELD_TOKENS_V3),
        ("FN", funcs_list, FUNC_TOKENS_V3),
        ("C", consts_list, CONST_TOKENS_V3),
        ("T", types_list, TYPE_TOKENS_V3),
    ):
        for cid, real_txt in _assign_slots(items, pool):
            real_to_canon[(role, real_txt)] = cid
            canon_to_real[cid] = real_txt

    # --- 4. Encode draft_src ---
    draft_canon_ids: list[int] = []
    for i, tok in enumerate(draft_toks):
        if tok in FIXED_SET_V3:
            draft_canon_ids.append(CANON2ID_V3[tok])
            continue
        prev = draft_toks[i - 1] if i > 0 else ""
        nxt = draft_toks[i + 1] if i + 1 < len(draft_toks) else ""
        num_bits, _ = parse_c_number(tok)
        if num_bits is not None:
            cid = real_to_canon.get(("C", tok), UNK_ID_V3)
        elif _IDENT_RE.match(tok):
            if prev in ("->", "."):
                cid = real_to_canon.get(("F", tok), real_to_canon.get(("V", tok), UNK_ID_V3))
            elif nxt == "(":
                cid = real_to_canon.get(("FN", tok), real_to_canon.get(("V", tok), UNK_ID_V3))
            elif tok in typedef_info:
                cid = real_to_canon.get(("T", tok), real_to_canon.get(("V", tok), UNK_ID_V3))
            else:
                cid = real_to_canon.get(("V", tok), real_to_canon.get(("T", tok), UNK_ID_V3))
        else:
            cid = UNK_ID_V3
        draft_canon_ids.append(cid)

    # --- 5. Build dynamic per-symbol grounding metadata [VOCAB_SIZE_V3, 112] ---
    sym_meta = [[0.0] * SYM_META_DIM_V3 for _ in range(VOCAB_SIZE_V3)]
    delta_expected_offs = {o + d for o in diff_line_field_offs for d in imm_deltas}

    def max_jacc(tbl: dict[tuple[str, int], float], vname: str, keys: set[int]) -> float:
        if not keys or not tbl:
            return 0.0
        return max((tbl.get((vname, k), 0.0) for k in keys), default=0.0)

    local_jacc_tbl = liveness["local_jacc"]
    exact_div_reg = liveness["exact_div_reg"]
    sp_jacc_tbl = liveness["sp_jacc"]
    var_lines = liveness["var_lines"]
    var_win_lines = liveness["var_win_lines"]
    var_div_lines = liveness["var_div_lines"]
    var_lhs_div = liveness["var_lhs_div"]
    var_rhs_div = liveness["var_rhs_div"]

    for tok, cid in CANON2ID_V3.items():
        if cid >= N_FIXED_V3:
            break
        tw, ts = _TYPE_WIDTH_SIGN.get(tok, (0, 0))
        eff_ops = _C_OP_TO_EFF_OPS.get(tok, frozenset())
        flags = [0.0] * 24
        extra = [0.0] * 16
        flags[0] = 1.0 if tok in visible_draft else 0.0
        flags[15] = 1.0 if (tok in tgt_ops or bool(eff_ops & tgt_ops)) else 0.0
        flags[16] = 1.0 if (tok in cur_ops or bool(eff_ops & cur_ops)) else 0.0
        flags[17] = 1.0 if (tw > 0 and tw in tgt_widths) else 0.0
        flags[18] = 1.0 if (tw > 0 and tw in cur_widths) else 0.0
        flags[19] = 1.0 if (ts != 0 and ts in tgt_signs) else 0.0
        flags[20] = 1.0 if (ts != 0 and ts in cur_signs) else 0.0
        sym_meta[cid] = [0.0] * 64 + [0.0] * 8 + flags + extra

    for (role, real_txt), cid in real_to_canon.items():
        val_bits = [0.0] * 32
        match_bits = [0.0] * 32
        p_slot = param_slots.get(real_txt, -1) if role == "V" else -1
        flags = [0.0] * 24
        extra = [0.0] * 16
        flags[0] = 1.0 if real_txt in visible_draft else 0.0
        flags[1] = 1.0  # index 73 == 1.0 iff bound!

        if role == "V":
            flags[2] = 1.0 if p_slot >= 0 else 0.0
            flags[3] = 1.0 if (p_slot >= 0 and p_slot in tgt_abi_regs) else 0.0
            flags[4] = 1.0 if (p_slot >= 0 and p_slot in cur_abi_regs) else 0.0
            flags[5] = max_jacc(vj, real_txt, tgt_gprs)
            flags[6] = max_jacc(vj, real_txt, cur_gprs)
            flags[7] = max_jacc(vj, real_txt, hook_gprs)
            flags[13] = 1.0 if real_txt in tgt_data_rels else 0.0
            flags[14] = 1.0 if real_txt in cur_data_rels else 0.0
            # K1 local PC-window liveness & stack-slot grounding!
            extra[0] = max_jacc(local_jacc_tbl, real_txt, tgt_gprs)
            extra[1] = max_jacc(local_jacc_tbl, real_txt, cur_gprs)
            extra[2] = max_jacc(local_jacc_tbl, real_txt, hook_gprs)
            extra[3] = 1.0 if any((real_txt, r) in exact_div_reg for r in tgt_gprs) else 0.0
            extra[4] = 1.0 if any((real_txt, r) in exact_div_reg for r in cur_gprs) else 0.0
            extra[5] = max_jacc(sp_jacc_tbl, real_txt, tgt_sp_offs)
            extra[6] = max_jacc(sp_jacc_tbl, real_txt, cur_sp_offs)
            if real_txt in var_div_lines:
                extra[7] = 1.0
            elif real_txt in var_win_lines:
                extra[7] = 0.5
            vls = var_lines.get(real_txt)
            if vls and div_lines:
                mdist = min(abs(vl - dl) for vl in vls for dl in div_lines)
                extra[8] = 1.0 / (1.0 + float(mdist))
            extra[9] = 1.0 if real_txt in var_lhs_div else 0.0
            extra[10] = 1.0 if real_txt in var_rhs_div else 0.0
        elif role == "F":
            fo = f_offs.get(real_txt, set())
            fs = f_sizes.get(real_txt, set())
            flags[8] = 1.0 if (fo and ({o & 0xFFFFFFFF for o in fo} & tgt_imms)) else 0.0
            flags[9] = 1.0 if (fo and ({o & 0xFFFFFFFF for o in fo} & cur_imms)) else 0.0
            flags[10] = 1.0 if (fo and bool(fo & delta_expected_offs)) else 0.0
            flags[11] = 1.0 if (fs and bool(fs & tgt_widths)) else 0.0
            flags[12] = 1.0 if (fs and bool(fs & cur_widths)) else 0.0
        elif role == "FN":
            flags[13] = 1.0 if real_txt in tgt_rels else 0.0
            flags[14] = 1.0 if real_txt in cur_rels else 0.0
        elif role == "C":
            num_bits, fv = parse_c_number(real_txt)
            if num_bits is not None:
                val_bits = _bits32_f(num_bits)
                if fished_all_u32:
                    best_u = min(fished_all_u32, key=lambda u: ((u ^ num_bits) & 0xFFFFFFFF).bit_count())
                    match_bits = [1.0 - float(((best_u ^ num_bits) >> k) & 1) for k in range(32)]
                flags[21] = float(num_bits in fished_by_kind.get("u32", ()))
                flags[22] = float(num_bits in fished_by_kind.get("s16", ()) or num_bits in fished_by_kind.get("u16", ()))
                flags[23] = float(
                    num_bits in fished_by_kind.get("idx_div2", ())
                    or num_bits in fished_by_kind.get("idx_div4", ())
                    or num_bits in fished_by_kind.get("idx_div8", ())
                    or num_bits in fished_folded_set
                    or num_bits in fished_mul_set
                    or real_txt in fished_rodata_set
                    or (fv is not None and num_bits in fished_by_kind.get("f32", ()))
                )
                extra[15] = 1.0 if (num_bits in cur_imms) else 0.0
        elif role == "T":
            tw, ts = typedef_info.get(real_txt, (0, 0))
            extra[11] = 1.0 if (tw > 0 and tw in tgt_widths) else 0.0
            extra[12] = 1.0 if (tw > 0 and tw in cur_widths) else 0.0
            extra[13] = 1.0 if (ts != 0 and ts in tgt_signs) else 0.0
            extra[14] = 1.0 if (ts != 0 and ts in cur_signs) else 0.0

        sym_meta[cid] = val_bits + match_bits + _onehot(p_slot, 8) + flags + extra

    return CanonicalTableV3(
        real_to_canon=real_to_canon,
        canon_to_real=canon_to_real,
        draft_canon_ids=draft_canon_ids,
        sym_meta=sym_meta,
        tok_lines=tok_lines,
        typedef_info=typedef_info,
        liveness=liveness,
    )


def compute_token_attribution(
    draft_src: str,
    draft_lex_toks,
    table: CanonicalTableV3,
    eg: EffectGraphDiff,
    draft_line_to_asm: Sequence[set[int]],
    field_offsets: dict[str, set[int]] | None,
    max_c_toks: int,
    max_eff_nodes: int,
    cascade_view=None,
    dep_slice=None,
    return_rel_channels: bool = False,
):
    """Build fine-grained token-level `j_ce [max_c_toks, max_eff_nodes]` and 24-dim `draft_aux`.

    When `return_rel_channels=True`, also returns compact sparse COO entries
    `(ch, tok_i, eff_k, val)` for 5 explicit compiler-relation channels:
      0: -g line & dependency proximity
      1: register liveness & syntactic role (ABI $a0..$a3, LHS def, ptr base, call arg)
      2: exact numeric immediate / struct field-offset equality
      3: exact op / type-width / reloc-symbol match
      4: $sp stack-slot Jaccard + exact-line root-diff anchor
    """
    f_offs = field_offsets or {}
    param_slots = parse_param_slots(draft_src)
    local_jacc_tbl = table.liveness["local_jacc"]
    exact_div_reg = table.liveness["exact_div_reg"]
    sp_jacc_tbl = table.liveness.get("sp_jacc", {})
    n_tok = min(len(table.draft_canon_ids), max_c_toks)
    diff_nodes = (cascade_view.nodes if cascade_view is not None else eg.nodes)
    diff_cas = (cascade_view.is_cascade if cascade_view is not None else [n.is_frame_spill for n in diff_nodes])
    if dep_slice is not None and dep_slice.dep_nodes:
        eff_nodes = (list(diff_nodes) + list(dep_slice.dep_nodes))[:max_eff_nodes]
        is_cas_list = (list(diff_cas) + [False] * len(dep_slice.dep_nodes))[:max_eff_nodes]
        dep_roles = ([0] * len(diff_nodes) + list(dep_slice.dep_roles))[:max_eff_nodes]
    else:
        eff_nodes = list(diff_nodes)[:max_eff_nodes]
        is_cas_list = list(diff_cas)[:max_eff_nodes]
        dep_roles = [0] * len(eff_nodes)

    live_in_cur_idxs = {n.cur_idx for n, r in zip(eff_nodes, dep_roles) if r == 1 and n.cur_idx >= 0}
    live_out_cur_idxs = {n.cur_idx for n, r in zip(eff_nodes, dep_roles) if r == 2 and n.cur_idx >= 0}

    sem_cur_idxs: set[int] = set()
    adj_cur_idxs: set[int] = set()
    if cascade_view is not None:
        sem_cur_idxs = set(cascade_view.primary_cur_idxs)
        first_div_cur = cascade_view.first_primary_cur_idx
        for ci in sem_cur_idxs:
            adj_cur_idxs.update((ci - 1, ci, ci + 1))
    else:
        first_div_cur = eg.fovea.first_div_cur_idx
        for node in eff_nodes:
            if not node.is_frame_spill and node.cur_idx >= 0:
                sem_cur_idxs.add(node.cur_idx)
                adj_cur_idxs.update((node.cur_idx - 1, node.cur_idx, node.cur_idx + 1))

    # Precompute C syntactic roles per token (breaks same-line `var` ties mechanically!)
    # and PC-gap proximity to `eg.fovea.insert_blocks` (breaks `insert` boundary ties!)
    tok_texts = [t.text for t in draft_lex_toks[:n_tok]]
    in_brackets = [False] * n_tok
    in_cond = [False] * n_tok
    call_arg_slot = [-1] * n_tok
    b_d = 0
    # Track paren stack: ("cond", depth) or ("call", arg_idx) or ("other", 0)
    p_stack: list[list] = []
    for i, tk in enumerate(tok_texts):
        prev = tok_texts[i - 1] if i > 0 else ""
        if tk == "[":
            b_d += 1
        elif tk == "]":
            b_d = max(0, b_d - 1)
        elif tk == "(":
            if prev in ("if", "while"):
                p_stack.append(["cond", 0])
            elif _IDENT_RE.match(prev) and prev not in FIXED_SET_V3:
                p_stack.append(["call", 0])
            else:
                p_stack.append(["other", 0])
        elif tk == ")":
            if p_stack:
                p_stack.pop()
        elif tk == "," and p_stack and p_stack[-1][0] == "call":
            p_stack[-1][1] += 1
        in_brackets[i] = (b_d > 0 and tk not in ("[", "]"))
        if p_stack:
            if p_stack[-1][0] == "cond":
                in_cond[i] = True
            elif p_stack[-1][0] == "call" and tk not in ("(", ")", ","):
                call_arg_slot[i] = p_stack[-1][1]

    # Precompute PC range per C line and exact `insert_blocks` anchor PCs!
    ins_anchors = [blk.cur_anchor for blk in eg.fovea.insert_blocks if blk.cur_anchor >= 0]
    line_min_pc: dict[int, int] = {}
    line_max_pc: dict[int, int] = {}
    for ln_i, insns in enumerate(draft_line_to_asm):
        if insns:
            line_min_pc[ln_i] = min(insns)
            line_max_pc[ln_i] = max(insns)

    # Pre-extract per-node current binary signatures (including separate def vs use & base rs regs!)
    node_meta = []
    for node, is_cas, d_role in zip(eff_nodes, is_cas_list, dep_roles):
        imms: set[int] = set()
        if node.imm_cur is not None:
            imms.add(node.imm_cur & 0xFFFFFFFF)
        if node.const32_cur is not None:
            imms.add(node.const32_cur & 0xFFFFFFFF)
        rels = set(reloc_symbols(node.rel_cur))
        cur_regs: set[int] = set()
        cur_defs: set[int] = set()
        cur_uses: set[int] = set()
        cur_base_rs = -1
        if node.cur_word:
            d_c = decode_word(node.cur_word)
            defs_w, uses_w = word_defs_uses(node.cur_word)
            if d_role > 0:
                cur_defs = {r for r in defs_w if r not in (0, 28, 29, 31)}
                cur_uses = {r for r in uses_w if r not in (0, 28, 29, 31)}
                cur_regs = cur_defs | cur_uses
            elif node.diff_kind == 0:
                for fn in ("rs", "rt", "rd"):
                    if node.field_flags.get(fn, False) and d_c[fn] > 0:
                        cur_regs.add(d_c[fn])
                cur_defs = {r for r in defs_w if r in cur_regs}
                cur_uses = {r for r in uses_w if r in cur_regs}
                if node.field_flags.get("rs", False) and node.form_cur in ("load", "store"):
                    cur_base_rs = d_c["rs"]
            elif node.diff_kind == 2:
                cur_defs = {r for r in defs_w if r not in (0, 28, 29, 31)}
                cur_uses = {r for r in uses_w if r not in (0, 28, 29, 31)}
                cur_regs = cur_defs | cur_uses
                if node.form_cur in ("load", "store"):
                    cur_base_rs = d_c["rs"]
        cur_sp_off = _sp_offset_of_word(node.cur_word) if node.cur_word else None
        tgt_sp_off = _sp_offset_of_word(node.tgt_word) if node.tgt_word else None
        node_sp_offs = {o for o in (cur_sp_off, tgt_sp_off) if o is not None}
        node_meta.append((node, is_cas, d_role, imms, rels, cur_regs, cur_defs, cur_uses, cur_base_rs, node_sp_offs))

    draft_aux: list[list[float]] = []
    j_ce = [[0.0] * max_eff_nodes for _ in range(max_c_toks)]
    j_rel_coo: list[tuple[int, int, int, float]] = []  # (ch, tok_i, eff_k, val)
    body_started = False
    prev_line_hit = False

    for i in range(n_tok):
        txt = draft_lex_toks[i].text
        prev = draft_lex_toks[i - 1].text if i > 0 else ""
        nxt = draft_lex_toks[i + 1].text if i + 1 < len(draft_lex_toks) else ""
        if txt == "{":
            body_started = True
        ln = table.tok_lines[i] if i < len(table.tok_lines) else -1
        line_insns = draft_line_to_asm[ln] if (0 <= ln < len(draft_line_to_asm)) else set()
        hits_exact = bool(line_insns & sem_cur_idxs)
        hits_first = (first_div_cur >= 0 and first_div_cur in line_insns)
        hits_adj = bool(line_insns & adj_cur_idxs)

        # Precompute token properties once per token
        num_bits, _ = parse_c_number(txt)
        is_field = (prev in ("->", ".")) and _IDENT_RE.match(txt) is not None
        tok_field_offs = {o & 0xFFFFFFFF for o in f_offs.get(txt, ())} if is_field else set()
        tok_eff_ops = _C_OP_TO_EFF_OPS.get(txt, frozenset())
        tw, ts = _TYPE_WIDTH_SIGN.get(txt, table.typedef_info.get(txt, (0, 0)))
        is_call = (nxt == "(") and _IDENT_RE.match(txt) is not None and txt not in FIXED_SET_V3
        is_var = (
            not is_field and not is_call and num_bits is None
            and _IDENT_RE.match(txt) is not None and txt not in FIXED_SET_V3
            and txt not in table.typedef_info
        )
        p_slot = param_slots.get(txt, -1) if is_var else -1

        is_lhs = is_var and (nxt in _ASSIGN_OPS or prev in ("++", "--"))
        is_ptr_base = is_var and (nxt == "->")
        is_arr_base = is_var and (nxt == "[")
        is_arr_idx = is_var and in_brackets[i]
        is_cond_var = is_var and in_cond[i]
        arg_slot = call_arg_slot[i] if is_var else -1

        m_imm = 0.0
        m_field = 0.0
        m_op = 0.0
        m_type = 0.0
        m_reloc = 0.0
        m_reg = 0.0
        m_call_arg_reg = 0.0
        max_w = 0.0

        hits_live_in = bool(line_insns & live_in_cur_idxs)
        hits_live_out = bool(line_insns & live_out_cur_idxs)
        if hits_exact or hits_adj or hits_live_in or hits_live_out or (cascade_view is not None and bool(line_insns & cascade_view.cascade_cur_idxs)):
            for k_idx, (node, is_cas, d_role, n_imms, n_rels, n_cur_regs, n_cur_defs, n_cur_uses, n_base_rs, n_sp_offs) in enumerate(node_meta):
                if d_role > 0:
                    # Unchanged dependency producer/consumer node -> connect cleanly via j_ce without polluting diff bonuses!
                    if node.cur_idx in line_insns:
                        j_ce[i][k_idx] = 0.85
                        if return_rel_channels:
                            j_rel_coo.append((0, i, k_idx, 0.85))
                    continue
                if node.cur_idx in line_insns:
                    base_w = 0.25 if node.is_frame_spill else (0.70 if is_cas else 1.0)
                    is_exact_node_line = True
                elif (node.cur_idx - 1) in line_insns or (node.cur_idx + 1) in line_insns:
                    base_w = 0.12 if node.is_frame_spill else (0.30 if is_cas else 0.45)
                    is_exact_node_line = False
                else:
                    continue

                bonus = 0.0
                c_reg = 0.0
                c_imm = 0.0
                c_sym = 0.0
                c_sp = 0.0
                scale = 0.25 if node.is_frame_spill else (0.75 if is_cas else 1.0)
                if num_bits is not None and n_imms:
                    if num_bits in n_imms or ((num_bits * 2) & 0xFFFFFFFF) in n_imms or ((num_bits * 4) & 0xFFFFFFFF) in n_imms:
                        b_v = 2.5 * scale
                        bonus = max(bonus, b_v)
                        c_imm = max(c_imm, b_v)
                        if not node.is_frame_spill:
                            m_imm = 1.0
                if is_field and tok_field_offs and (tok_field_offs & n_imms):
                    b_v = 2.5 * scale
                    bonus = max(bonus, b_v)
                    c_imm = max(c_imm, b_v)
                    if not node.is_frame_spill:
                        m_field = 1.0
                if tok_eff_ops and node.op_cur in tok_eff_ops:
                    b_v = 2.0 * scale
                    bonus = max(bonus, b_v)
                    c_sym = max(c_sym, b_v)
                    if not node.is_frame_spill:
                        m_op = 1.0
                if (tw > 0 and tw == node.width_cur) or (ts != 0 and ts == node.signed_cur):
                    b_v = 1.5 * scale
                    bonus = max(bonus, b_v)
                    c_sym = max(c_sym, b_v)
                    if not node.is_frame_spill:
                        m_type = 1.0
                if is_call and txt in n_rels:
                    b_v = 2.5 * scale
                    bonus = max(bonus, b_v)
                    c_sym = max(c_sym, b_v)
                    if not node.is_frame_spill:
                        m_reloc = 1.0
                if is_var and n_cur_regs:
                    r_score = 0.0
                    if p_slot >= 0 and (p_slot + 4) in n_cur_regs:
                        r_score = 1.0
                    elif any((txt, r) in exact_div_reg for r in n_cur_regs):
                        r_score = 0.85
                    else:
                        r_score = max((local_jacc_tbl.get((txt, r), 0.0) for r in n_cur_regs), default=0.0)
                    # Role-specific tie-breaker: LHS->def, ptr_base->base_rs, call_arg_k->$a{k}!
                    role_boost = 0.0
                    if is_lhs and n_cur_defs and (p_slot >= 0 and (p_slot + 4) in n_cur_defs or any((txt, r) in exact_div_reg for r in n_cur_defs)):
                        role_boost = 0.8
                    elif is_ptr_base and n_base_rs > 0 and (p_slot + 4 == n_base_rs or (txt, n_base_rs) in exact_div_reg):
                        role_boost = 1.0
                    elif 0 <= arg_slot <= 3 and (4 + arg_slot) in n_cur_regs:
                        role_boost = 1.0
                        m_call_arg_reg = 1.0
                    if r_score > 0.0 or role_boost > 0.0:
                        b_v = (1.5 * r_score + role_boost) * scale
                        bonus = max(bonus, b_v)
                        c_reg = max(c_reg, b_v)
                        if not node.is_frame_spill:
                            m_reg = max(m_reg, min(1.0, r_score + 0.5 * role_boost))

                if return_rel_channels:
                    if is_var and n_sp_offs:
                        sp_s = max((sp_jacc_tbl.get((txt, o), 0.0) for o in n_sp_offs), default=0.0)
                        if sp_s > 0.0:
                            c_sp = max(c_sp, 2.0 * sp_s)
                    if is_exact_node_line and not is_cas and not node.is_frame_spill:
                        c_sp = max(c_sp, 1.0)
                    if base_w > 0.0:
                        j_rel_coo.append((0, i, k_idx, base_w))
                    if c_reg > 0.0:
                        j_rel_coo.append((1, i, k_idx, c_reg))
                    if c_imm > 0.0:
                        j_rel_coo.append((2, i, k_idx, c_imm))
                    if c_sym > 0.0:
                        j_rel_coo.append((3, i, k_idx, c_sym))
                    if c_sp > 0.0:
                        j_rel_coo.append((4, i, k_idx, c_sp))

                w = base_w + bonus
                j_ce[i][k_idx] = w
                if w > max_w:
                    max_w = w

        is_stmt_b = prev in ("{", "}", ";")
        is_ins_near = 1.0 if (is_stmt_b and (hits_exact or hits_adj or prev_line_hit)) else 0.0

        # Exact PC-gap anchor for `insert` boundaries!
        is_exact_ins_anchor = 0.0
        ins_anchor_prox = 0.0
        if is_stmt_b and ins_anchors and body_started:
            # Find previous line's max PC and current/next line's min PC
            prev_ln = table.tok_lines[i - 1] if i > 0 and (i - 1) < len(table.tok_lines) else -1
            prev_max_pc = -1
            for pl in range(prev_ln, -1, -1):
                if pl in line_max_pc:
                    prev_max_pc = line_max_pc[pl]
                    break
            cur_min_pc = -1
            for cl in range(max(0, ln), len(draft_line_to_asm)):
                if cl in line_min_pc:
                    cur_min_pc = line_min_pc[cl]
                    break
            best_d = 999
            for anc in ins_anchors:
                if prev_max_pc >= 0 and cur_min_pc >= 0:
                    if prev_max_pc <= anc <= cur_min_pc:
                        is_exact_ins_anchor = 1.0
                    d_anc = min(abs(anc - prev_max_pc), abs(anc - cur_min_pc))
                elif cur_min_pc >= 0:
                    if anc <= cur_min_pc:
                        is_exact_ins_anchor = 1.0
                    d_anc = abs(anc - cur_min_pc)
                elif prev_max_pc >= 0:
                    if anc >= prev_max_pc:
                        is_exact_ins_anchor = 1.0
                    d_anc = abs(anc - prev_max_pc)
                else:
                    d_anc = 999
                if d_anc < best_d:
                    best_d = d_anc
            if best_d < 999:
                ins_anchor_prox = 1.0 / (1.0 + float(best_d))

        draft_aux.append([
            1.0 if body_started else 0.0,
            float(i) / max(1.0, float(n_tok)),
            1.0 if hits_exact else 0.0,
            1.0 if hits_first else 0.0,
            1.0 if hits_adj else 0.0,
            float(len(line_insns & sem_cur_idxs)) / max(1.0, float(len(sem_cur_idxs))),
            1.0 if is_stmt_b else 0.0,
            1.0 if (tw > 0 or ts != 0 or txt in ("void", "struct", "union", "enum")) else 0.0,
            m_imm,
            m_field,
            m_op,
            m_type,
            m_reloc,
            m_reg,
            min(1.0, max_w / 3.5),
            is_ins_near,
            1.0 if is_lhs else 0.0,
            1.0 if is_ptr_base else 0.0,
            1.0 if is_arr_base else 0.0,
            1.0 if is_arr_idx else 0.0,
            m_call_arg_reg,
            1.0 if is_cond_var else 0.0,
            is_exact_ins_anchor,
            ins_anchor_prox,
        ])
        prev_line_hit = hits_exact or hits_adj

    while len(draft_aux) < max_c_toks:
        draft_aux.append([0.0] * DRAFT_AUX_DIM_V3)

    if return_rel_channels:
        return j_ce, draft_aux, j_rel_coo
    return j_ce, draft_aux
