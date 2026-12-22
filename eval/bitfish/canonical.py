"""Reversible Name-Free C Canonicalizer + Per-Symbol Binary Grounding Metadata.

Maps every real C function + CTypeDB layout + fished binary constants into a universal,
name-free ~270-token canonical vocabulary:
  - Fixed C89/N64 operators, keywords, types, punctuation (~75 tokens)
  - Variables / parameters: `v0..v63` (64 slots)
  - Struct fields:          `f0..f63` (64 slots, carrying CTypeDB byte offset & width)
  - Call / reloc symbols:   `fn0..fn31` (32 slots, bound to target reloc symbols & draft calls)
  - Fished / draft consts:  `c0..c31` (32 slots, bound to exact fished binary values/floats)

Every slot in `CANON_VOCAB` receives a dynamic, instance-specific metadata vector
`sym_meta [VOCAB_SIZE, SYM_META_DIM]` (exact 32-bit value/bit-match, CTypeDB offset/width
match, ABI register & draft var<->reg Jaccard, reloc match) so both the encoder and the
parallel masked-edit decoder operate purely on compiler mechanics with zero name memorization.
During training, `permute_rng` randomly permutes `v_k / f_k / fn_k` slot indices every epoch
so ID-position shortcuts are mathematically impossible.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import random
import re
import struct
from typing import Sequence

from eval.bitfish.effect_graph import EffectGraphDiff
from eval.bitfish.fovea import decode_word, reloc_symbols, word_defs_uses
from eval.bitfish.model import parse_c_number, parse_param_slots

N_VARS = 64
N_FIELDS = 64
N_FUNCS = 32
N_CONSTS = 32

FIXED_TOKENS = (
    "<PAD>", "<MASK>", "<EOS>", "<UNK>",
    "+", "-", "*", "/", "%", "&", "|", "^", "<<", ">>",
    "<", "<=", ">", ">=", "==", "!=", "&&", "||", "!", "~",
    "=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", "++", "--",
    "(", ")", "[", "]", "{", "}", ",", ";", ".", "->", "?", ":",
    "if", "else", "for", "while", "do", "switch", "case", "default",
    "break", "continue", "return", "goto", "sizeof", "NULL",
    "void", "char", "short", "int", "long", "float", "double",
    "signed", "unsigned", "const", "volatile", "struct", "union", "enum",
    "int8_t", "uint8_t", "int16_t", "uint16_t", "int32_t", "uint32_t",
    "s8", "u8", "s16", "u16", "s32", "u32", "f32", "f64",
)

VAR_TOKENS = tuple(f"<V{i}>" for i in range(N_VARS))
FIELD_TOKENS = tuple(f"<F{i}>" for i in range(N_FIELDS))
FUNC_TOKENS = tuple(f"<FN{i}>" for i in range(N_FUNCS))
CONST_TOKENS = tuple(f"<C{i}>" for i in range(N_CONSTS))

FIXED_SET = frozenset(FIXED_TOKENS)
CANON_VOCAB = FIXED_TOKENS + VAR_TOKENS + FIELD_TOKENS + FUNC_TOKENS + CONST_TOKENS
CANON2ID = {tok: i for i, tok in enumerate(CANON_VOCAB)}
VOCAB_SIZE = len(CANON_VOCAB)

PAD_ID = CANON2ID["<PAD>"]
MASK_ID = CANON2ID["<MASK>"]
EOS_ID = CANON2ID["<EOS>"]
UNK_ID = CANON2ID["<UNK>"]

# Per-symbol dynamic grounding metadata [VOCAB_SIZE, SYM_META_DIM]:
#   val_bits32 + match_bits32 + param_slot8 + flags24 = 96
SYM_META_DIM = 32 + 32 + 8 + 24

_IDENT_RE = re.compile(r"^[A-Za-z_]\w*$")
_TYPE_WIDTH_SIGN: dict[str, tuple[int, int]] = {
    "char": (1, 1), "signed": (0, 1), "unsigned": (0, -1),
    "short": (2, 1), "int": (4, 1), "long": (4, 1),
    "int8_t": (1, 1), "uint8_t": (1, -1), "s8": (1, 1), "u8": (1, -1),
    "int16_t": (2, 1), "uint16_t": (2, -1), "s16": (2, 1), "u16": (2, -1),
    "int32_t": (4, 1), "uint32_t": (4, -1), "s32": (4, 1), "u32": (4, -1),
    "float": (4, 0), "double": (8, 0), "f32": (4, 0), "f64": (8, 0),
}


def _bits32_f(v: int) -> list[float]:
    return [float((v >> k) & 1) for k in range(32)]


def _onehot(idx: int, size: int) -> list[float]:
    out = [0.0] * size
    if 0 <= idx < size:
        out[idx] = 1.0
    return out


def _tok_line_numbers(src: str, lex_toks) -> list[int]:
    starts = [0]
    for m in re.finditer(r"\n", src):
        starts.append(m.end())
    out = []
    li = 0
    for t in lex_toks:
        while li + 1 < len(starts) and starts[li + 1] <= t.start:
            li += 1
        out.append(li)
    return out


def _var_reg_jaccard(
    draft_toks: Sequence[str],
    tok_lines: Sequence[int],
    draft_words: Sequence[tuple[int, int]],
    draft_line_to_asm: Sequence[set[int]],
) -> dict[tuple[str, int], float]:
    if not draft_line_to_asm or not draft_words:
        return {}
    var_lines: dict[str, set[int]] = defaultdict(set)
    for i, tok in enumerate(draft_toks):
        if i >= len(tok_lines):
            break
        prev = draft_toks[i - 1] if i > 0 else ""
        if _IDENT_RE.match(tok) and tok not in FIXED_SET and prev not in ("->", "."):
            var_lines[tok].add(tok_lines[i])
    reg_lines: dict[int, set[int]] = defaultdict(set)
    skip = {0, 28, 29, 31}
    for ln, insns in enumerate(draft_line_to_asm):
        for idx in insns:
            if 0 <= idx < len(draft_words):
                defs, uses = word_defs_uses(draft_words[idx][1])
                for r in (*defs, *uses):
                    if r not in skip:
                        reg_lines[r].add(ln)
    out: dict[tuple[str, int], float] = {}
    for v, vls in var_lines.items():
        for r, rls in reg_lines.items():
            inter = len(vls & rls)
            if inter > 0:
                out[(v, r)] = float(inter) / float(len(vls | rls))
    return out


@dataclass
class CanonicalTable:
    """Reversible mapping between real C tokens and canonical IDs for one function instance."""
    real_to_canon: dict[tuple[str, str], int]  # (role, real_text) -> canon_id
    canon_to_real: dict[int, str]              # canon_id -> real_text
    draft_canon_ids: list[int]                 # canonicalized token IDs for draft_src
    sym_meta: list[list[float]]                # [VOCAB_SIZE, SYM_META_DIM]
    tok_lines: list[int]

    def encode_tokens(self, tok_strs: Sequence[str]) -> list[int] | None:
        """Encode a concrete C token sequence (e.g., target edit or statement) into canonical IDs.

        Returns None if any token cannot be represented in this instance's canonical table.
        """
        out: list[int] = []
        n = len(tok_strs)
        for i, tok in enumerate(tok_strs):
            prev = tok_strs[i - 1] if i > 0 else ""
            nxt = tok_strs[i + 1] if i + 1 < n else ""
            if tok in FIXED_SET:
                out.append(CANON2ID[tok])
                continue
            num_bits, _ = parse_c_number(tok)
            if num_bits is not None:
                cid = self.real_to_canon.get(("C", tok))
                if cid is None:
                    # Match by exact numeric value (e.g., 0x10 vs 16)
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
                # Prefer role-matched binding, then fallback across identifier roles
                pref_roles = (
                    ("F", "V", "FN") if prev in ("->", ".")
                    else ("FN", "V", "F") if nxt == "("
                    else ("V", "FN", "F")
                )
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
        """Deterministically de-canonicalize canonical token IDs back into real compilable C tokens."""
        out: list[str] = []
        for cid in canon_ids:
            if cid == EOS_ID or cid == PAD_ID:
                break
            if cid in self.canon_to_real:
                out.append(self.canon_to_real[cid])
            elif 0 <= cid < VOCAB_SIZE and CANON_VOCAB[cid] not in ("<MASK>", "<UNK>", "<PAD>", "<EOS>"):
                out.append(CANON_VOCAB[cid])
        return out


def _extract_context_globals_and_enums(context_c: str, tgt_imms: set[int]) -> tuple[list[str], list[str]]:
    """Extract declared file-scope globals and value-matched enum names from `context_c` (blind)."""
    if not context_c:
        return [], []
    globals_out: list[str] = []
    seen_g: set[str] = set()
    # Match simple top-level extern/static/global variable declarations (outside braces)
    depth = 0
    for line in context_c.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if depth == 0 and s.endswith(";") and "(" not in s and not s.startswith(("typedef ", "struct ", "union ", "enum ")):
            # Extract declared identifier(s) right before `,` / `;` / `[` / `=`
            for m in re.finditer(r"\b([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*(?:=[^,;]+)?[,;]", s):
                name = m.group(1)
                if name not in FIXED_SET and name not in seen_g:
                    seen_g.add(name)
                    globals_out.append(name)
        depth += s.count("{") - s.count("}")

    enums_out: list[str] = []
    if tgt_imms and "enum" in context_c:
        for em in re.finditer(r"\benum\b[^{]*\{([^}]{1,2000})\}", context_c):
            val = 0
            for entry in em.group(1).split(","):
                e = entry.strip()
                if not e:
                    continue
                if "=" in e:
                    k, v = e.split("=", 1)
                    k = k.strip()
                    nb, _ = parse_c_number(v.strip())
                    if nb is not None:
                        val = nb
                else:
                    k = e
                if _IDENT_RE.match(k) and (val & 0xFFFFFFFF) in tgt_imms and k not in FIXED_SET:
                    enums_out.append(k)
                val += 1
    return globals_out[:24], enums_out[:12]


def canonicalize_instance(
    draft_src: str,
    draft_lex_toks,
    eg: EffectGraphDiff,
    draft_words: Sequence[tuple[int, int]] = (),
    draft_line_to_asm: Sequence[set[int]] = (),
    field_offsets: dict[str, set[int]] | None = None,
    field_sizes: dict[str, set[int]] | None = None,
    permute_rng: random.Random | None = None,
    context_c: str = "",
) -> CanonicalTable:
    """Build a 100% blind, reversible CanonicalTable + per-symbol binary grounding metadata."""
    draft_toks = [t.text for t in draft_lex_toks]
    tok_lines = _tok_line_numbers(draft_src, draft_lex_toks)
    param_slots = parse_param_slots(draft_src)
    f_offs = field_offsets or {}
    f_sizes = field_sizes or {}
    vj = _var_reg_jaccard(draft_toks, tok_lines, draft_words, draft_line_to_asm)

    # --- 1. Harvest binary signatures from EffectGraphDiff (100% blind!) ---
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
    cur_rels: set[str] = set()
    tgt_rels: set[str] = set(eg.fished_relocs)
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
        for sym in reloc_symbols(node.rel_cur):
            cur_rels.add(sym)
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

    # Also collect live-in / live-out boundary hooks from `+` insertion blocks!
    hook_gprs: set[int] = set()
    for blk in eg.fovea.insert_blocks:
        hook_gprs.update(blk.live_in_regs)
        hook_gprs.update(blk.live_out_regs)
        for r in (*blk.live_in_regs, *blk.live_out_regs):
            if 4 <= r <= 7:
                tgt_abi_regs.add(r - 4)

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

    # --- 2. Collect ordered visible/fished symbols per role (V, F, FN, C) ---
    vars_list: list[str] = []
    fields_list: list[str] = []
    funcs_list: list[str] = []
    consts_list: list[str] = []
    visible_draft = set(draft_toks)
    diff_line_field_offs: set[int] = set()

    def _add_unique(lst: list[str], item: str, cap: int) -> None:
        if item and item not in lst and len(lst) < cap:
            lst.append(item)

    # Parameters first, then data-reloc globals, then body variables, then context_c globals/enums!
    for p in param_slots:
        if p not in FIXED_SET:
            _add_unique(vars_list, p, N_VARS)

    # Separate call relocs (`R_MIPS_26`) -> FN vs data relocs (`HI16`/`LO16`/`GPREL`) -> V!
    for node in eg.nodes:
        for r_item in node.rel_tgt:
            syms = reloc_symbols((r_item,))
            if not syms:
                continue
            sym = syms[0]
            if sym in FIXED_SET:
                continue
            if "R_MIPS_26" in r_item:
                _add_unique(funcs_list, sym, N_FUNCS)
            else:
                _add_unique(vars_list, sym, N_VARS)
    for sym in eg.fished_relocs:
        if sym not in FIXED_SET:
            _add_unique(funcs_list, sym, N_FUNCS)
            _add_unique(vars_list, sym, N_VARS)

    ctx_globals, ctx_enums = _extract_context_globals_and_enums(context_c, tgt_imms)
    for en in ctx_enums:
        _add_unique(vars_list, en, N_VARS)

    # Offset-matched struct fields first in F (prioritize fields whose byte offset matches target!)
    for fname, offs in f_offs.items():
        if fname not in FIXED_SET and ({o & 0xFFFFFFFF for o in offs} & tgt_imms):
            _add_unique(fields_list, fname, N_FIELDS)

    # Scan draft tokens in order
    for i, tok in enumerate(draft_toks):
        if tok in FIXED_SET:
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
            else:
                _add_unique(vars_list, tok, N_VARS)

    # Fill remaining struct fields from CTypeDB and remaining declared globals from context_c
    for fname in f_offs:
        if fname not in FIXED_SET:
            _add_unique(fields_list, fname, N_FIELDS)
    for gname in ctx_globals:
        _add_unique(vars_list, gname, N_VARS)

    # Prioritize exact fished constants, `.rodata` floats, folded pre-images, multipliers, and tiny constants!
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

    # --- 3. Assign canonical slot indices (with optional random permutation during training!) ---
    def _assign_slots(items: Sequence[str], token_pool: Sequence[str], role: str) -> list[tuple[int, str]]:
        slot_idxs = list(range(len(token_pool)))
        if permute_rng is not None:
            permute_rng.shuffle(slot_idxs)
        pairs = []
        for k, real_txt in enumerate(items[:len(token_pool)]):
            cid = CANON2ID[token_pool[slot_idxs[k]]]
            pairs.append((cid, real_txt))
        return pairs

    real_to_canon: dict[tuple[str, str], int] = {}
    canon_to_real: dict[int, str] = {}
    for role, items, pool in (
        ("V", vars_list, VAR_TOKENS),
        ("F", fields_list, FIELD_TOKENS),
        ("FN", funcs_list, FUNC_TOKENS),
        ("C", consts_list, CONST_TOKENS),
    ):
        for cid, real_txt in _assign_slots(items, pool, role):
            real_to_canon[(role, real_txt)] = cid
            canon_to_real[cid] = real_txt

    # --- 4. Encode draft_src into canonical IDs ---
    draft_canon_ids: list[int] = []
    for i, tok in enumerate(draft_toks):
        if tok in FIXED_SET:
            draft_canon_ids.append(CANON2ID[tok])
            continue
        prev = draft_toks[i - 1] if i > 0 else ""
        nxt = draft_toks[i + 1] if i + 1 < len(draft_toks) else ""
        num_bits, _ = parse_c_number(tok)
        if num_bits is not None:
            cid = real_to_canon.get(("C", tok), UNK_ID)
        elif _IDENT_RE.match(tok):
            role = "F" if prev in ("->", ".") else ("FN" if nxt == "(" else "V")
            cid = real_to_canon.get((role, tok), real_to_canon.get(("V", tok), UNK_ID))
        else:
            cid = UNK_ID
        draft_canon_ids.append(cid)

    # --- 5. Build dynamic per-symbol binary grounding metadata [VOCAB_SIZE, SYM_META_DIM] ---
    sym_meta = [[0.0] * SYM_META_DIM for _ in range(VOCAB_SIZE)]
    delta_expected_offs = {o + d for o in diff_line_field_offs for d in imm_deltas}

    def max_jacc(vname: str, regs: set[int]) -> float:
        if not regs or not vj:
            return 0.0
        return max((vj.get((vname, r), 0.0) for r in regs), default=0.0)

    # Fixed C ops & types get target/cur op, width, and signedness flags!
    for tok, cid in CANON2ID.items():
        if cid >= len(FIXED_TOKENS):
            break
        tw, ts = _TYPE_WIDTH_SIGN.get(tok, (0, 0))
        flags = [0.0] * 24
        flags[0] = 1.0 if tok in visible_draft else 0.0
        flags[15] = 1.0 if tok in tgt_ops else 0.0
        flags[16] = 1.0 if tok in cur_ops else 0.0
        flags[17] = 1.0 if (tw > 0 and tw in tgt_widths) else 0.0
        flags[18] = 1.0 if (tw > 0 and tw in cur_widths) else 0.0
        flags[19] = 1.0 if (ts != 0 and ts in tgt_signs) else 0.0
        flags[20] = 1.0 if (ts != 0 and ts in cur_signs) else 0.0
        sym_meta[cid] = [0.0] * 64 + [0.0] * 8 + flags

    # Dynamic bound slots (V, F, FN, C)
    for (role, real_txt), cid in real_to_canon.items():
        val_bits = [0.0] * 32
        match_bits = [0.0] * 32
        p_slot = param_slots.get(real_txt, -1) if role == "V" else -1
        flags = [0.0] * 24
        flags[0] = 1.0 if real_txt in visible_draft else 0.0
        flags[1] = 1.0  # slot is actively bound in this instance!

        if role == "V":
            flags[2] = 1.0 if p_slot >= 0 else 0.0
            flags[3] = 1.0 if (p_slot >= 0 and p_slot in tgt_abi_regs) else 0.0
            flags[4] = 1.0 if (p_slot >= 0 and p_slot in cur_abi_regs) else 0.0
            flags[5] = max_jacc(real_txt, tgt_gprs)
            flags[6] = max_jacc(real_txt, cur_gprs)
            flags[7] = max_jacc(real_txt, hook_gprs)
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
        sym_meta[cid] = val_bits + match_bits + _onehot(p_slot, 8) + flags

    return CanonicalTable(
        real_to_canon=real_to_canon,
        canon_to_real=canon_to_real,
        draft_canon_ids=draft_canon_ids,
        sym_meta=sym_meta,
        tok_lines=tok_lines,
    )
