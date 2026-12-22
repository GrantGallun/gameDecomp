"""Sparse Bit-Fishing Fovea Engine: zoom into ONLY the discriminating binary bits.

Pure bitwise MIPS-32 decoding + lossless word/reloc alignment + sparse XOR fishing:
- Aligned mismatches (`cur_word != tgt_word` or reloc differs): fish exact 32-bit XOR mask,
  field-level bit slices (opcode/rs/rt/rd/shamt/funct/imm16), 32-bit `lui+ori/addiu`
  reconstructed constants, exact relocation deltas, and alpha-renamed first-divergence anchor.
- Pure `+` insertions: fish live-in / live-out register boundary hooks linked to surrounding
  KEEP instructions plus exact raw immediates and relocations.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import difflib
import hashlib
import re
import struct
from typing import Iterable, Sequence

# Standard MIPS32 register names (0..31)
MIPS_REGS = (
    "zero", "at", "v0", "v1", "a0", "a1", "a2", "a3",
    "t0", "t1", "t2", "t3", "t4", "t5", "t6", "t7",
    "s0", "s1", "s2", "s3", "s4", "s5", "s6", "s7",
    "t8", "t9", "k0", "k1", "gp", "sp", "fp", "ra",
)

# Opcodes that write to `rt` (I-type ALU / loads / lui)
_RT_WRITE_OPS = {
    0x08, 0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x0E, 0x0F,  # addi..lui
    0x20, 0x21, 0x22, 0x23, 0x24, 0x25, 0x26,        # lb..lwr
    0x18, 0x19, 0x1A, 0x1B, 0x37,                    # daddi..ld
}
# Opcodes that are loads/stores (base = rs, value = rt)
_STORE_OPS = {0x28, 0x29, 0x2A, 0x2B, 0x2E, 0x38, 0x39, 0x3A, 0x3D, 0x3E, 0x3F}
_LOAD_OPS = {0x20, 0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x30, 0x31, 0x32, 0x35, 0x37}
# Branch opcodes (compare rs/rt, imm16 is PC-relative branch offset)
_BRANCH_OPS = {0x01, 0x04, 0x05, 0x06, 0x07, 0x14, 0x15, 0x16, 0x17}
_JUMP_OPS = {0x02, 0x03}
# R-type functs that use shamt (not rs)
_SHIFT_IMM_FUNCTS = {0x00, 0x02, 0x03, 0x38, 0x3A, 0x3B, 0x3C, 0x3E, 0x3F}
# R-type functs that do not write rd (jr, mult, div, mthi, mtlo, syscall, break)
_R_NO_RD_WRITE = {0x08, 0x0C, 0x0D, 0x11, 0x13, 0x18, 0x19, 0x1A, 0x1B, 0x1C, 0x1D, 0x1E, 0x1F}

_RELOC_PARSE_RE = re.compile(r"^R:([0-9a-fA-F]+):(\S+)\s*(.*)$")


def parse_reloc_map(relocs: Sequence[str], words: Sequence[tuple[int, int]]) -> dict[int, list[str]]:
    """Map instruction index -> sorted list of exact relocation records at that address."""
    addr_to_idx = {addr: idx for idx, (addr, _) in enumerate(words)}
    by_idx: dict[int, list[str]] = {}
    for raw in relocs:
        m = _RELOC_PARSE_RE.match(raw.strip())
        if not m:
            continue
        addr = int(m.group(1), 16)
        payload = f"{m.group(2)} {m.group(3)}".strip()
        idx = addr_to_idx.get(addr)
        if idx is None and words:
            # Relocation may point to low/inner byte of a 4-byte instruction
            idx = addr_to_idx.get(addr & ~3)
        if idx is not None:
            by_idx.setdefault(idx, []).append(payload)
    return by_idx


def reloc_symbols(rel_list: Sequence[str]) -> list[str]:
    out = []
    for item in rel_list:
        parts = item.split(None, 1)
        if len(parts) == 2:
            sym = parts[1].split("+", 1)[0].split("-", 1)[0].strip()
            if sym and not sym.startswith("."):
                out.append(sym)
    return out


def decode_word(w: int) -> dict[str, int]:
    """Exact lossless bitwise field extraction for a 32-bit MIPS word."""
    w &= 0xFFFFFFFF
    op = (w >> 26) & 0x3F
    rs = (w >> 21) & 0x1F
    rt = (w >> 16) & 0x1F
    rd = (w >> 11) & 0x1F
    shamt = (w >> 6) & 0x1F
    funct = w & 0x3F
    imm16 = w & 0xFFFF
    simm16 = imm16 - 0x10000 if imm16 >= 0x8000 else imm16
    return {
        "word": w,
        "op": op,
        "rs": rs,
        "rt": rt,
        "rd": rd,
        "shamt": shamt,
        "funct": funct,
        "imm16": imm16,
        "simm16": simm16,
    }


def word_defs_uses(w: int) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Return (defs, uses) GPR register indices (1..31; skips $zero=0) purely from bits."""
    w &= 0xFFFFFFFF
    if w == 0:  # nop
        return (), ()
    op = (w >> 26) & 0x3F
    rs = (w >> 21) & 0x1F
    rt = (w >> 16) & 0x1F
    rd = (w >> 11) & 0x1F
    funct = w & 0x3F

    defs: list[int] = []
    uses: list[int] = []
    if op == 0x00:  # SPECIAL R-type
        if funct == 0x08:  # jr
            uses.append(rs)
        elif funct == 0x09:  # jalr
            uses.append(rs)
            defs.append(rd)
        elif funct in _SHIFT_IMM_FUNCTS:
            uses.append(rt)
            defs.append(rd)
        elif funct in (0x10, 0x12):  # mfhi, mflo
            defs.append(rd)
        elif funct in (0x11, 0x13):  # mthi, mtlo
            uses.append(rs)
        elif funct in _R_NO_RD_WRITE:
            uses.extend((rs, rt))
        else:
            uses.extend((rs, rt))
            defs.append(rd)
    elif op == 0x03:  # jal
        defs.append(31)
    elif op == 0x02:  # j
        pass
    elif op == 0x0F:  # lui
        defs.append(rt)
    elif op in _BRANCH_OPS:
        uses.append(rs)
        if op in (0x04, 0x05, 0x14, 0x15):  # beq/bne/beql/bnel
            uses.append(rt)
    elif op in _STORE_OPS:
        uses.append(rs)
        if op not in (0x39, 0x3D):  # swc1/sdc1 use FP reg, base is GPR rs
            uses.append(rt)
    elif op in _RT_WRITE_OPS:
        uses.append(rs)
        defs.append(rt)
    elif op in (0x31, 0x35):  # lwc1, ldc1
        uses.append(rs)
    elif op == 0x11:  # COP1 (mfc1/mtc1/cfc1/ctc1)
        if rs in (0x00, 0x02):  # mfc1/cfc1 -> writes GPR rt
            defs.append(rt)
        elif rs in (0x04, 0x06):  # mtc1/ctc1 -> reads GPR rt
            uses.append(rt)
    return (
        tuple(r for r in defs if r != 0),
        tuple(r for r in uses if r != 0),
    )


def extract_const32_map(words: Sequence[tuple[int, int]], rel_map: dict[int, list[str]]) -> dict[int, tuple[int, int, int]]:
    """Detect `lui r, hi` paired with `ori`/`addiu` to reconstruct exact 32-bit constants.

    Returns dict mapping instruction index (both the lui idx and the low idx) -> (lui_idx, lo_idx, u32_val).
    Skips reloc-backed `lui` (those are symbol addresses, not literal constants).
    """
    result: dict[int, tuple[int, int, int]] = {}
    pending_lui: dict[int, tuple[int, int]] = {}  # reg -> (idx, hi16)
    for idx, (_, w) in enumerate(words):
        d = decode_word(w)
        op, rs, rt, imm16, simm16 = d["op"], d["rs"], d["rt"], d["imm16"], d["simm16"]
        has_rel = idx in rel_map
        if op == 0x0F and not has_rel:  # lui rt, hi16
            pending_lui[rt] = (idx, imm16)
            continue
        if op == 0x0D and rs in pending_lui and not has_rel:  # ori rt, rs, lo16
            lui_idx, hi16 = pending_lui[rs]
            if idx - lui_idx <= 8:
                val = ((hi16 << 16) | imm16) & 0xFFFFFFFF
                result[lui_idx] = (lui_idx, idx, val)
                result[idx] = (lui_idx, idx, val)
        elif op in (0x08, 0x09) and rs in pending_lui and not has_rel:  # addi/addiu rt, rs, simm16
            lui_idx, hi16 = pending_lui[rs]
            if idx - lui_idx <= 8:
                val = ((hi16 << 16) + simm16) & 0xFFFFFFFF
                result[lui_idx] = (lui_idx, idx, val)
                result[idx] = (lui_idx, idx, val)
        elif op == 0x00 and d["funct"] in (0x20, 0x21) and not has_rel:  # add/addu rd, rs, rt (base + hi16)
            src_reg = rs if rs in pending_lui else (rt if rt in pending_lui else None)
            if src_reg is not None:
                lui_idx, hi16 = pending_lui[src_reg]
                if idx - lui_idx <= 8:
                    pending_lui[d["rd"]] = (lui_idx, hi16)
                    continue
        elif (op in _LOAD_OPS or op in _STORE_OPS) and rs in pending_lui and not has_rel:
            lui_idx, hi16 = pending_lui[rs]
            if idx - lui_idx <= 8:
                val = ((hi16 << 16) + simm16) & 0xFFFFFFFF
                result[lui_idx] = (lui_idx, idx, val)
                result[idx] = (lui_idx, idx, val)
        # Invalidate overwritten GPRs
        defs, _ = word_defs_uses(w)
        for r in defs:
            if op != 0x0F:
                pending_lui.pop(r, None)
    return result


def word_skeleton_key(w: int, rels: Sequence[str]) -> tuple:
    """Coarse structural key for alignment: groups opcode/funct/reloc-kind so 1-bit reg/imm flips align 1-to-1."""
    w &= 0xFFFFFFFF
    op = (w >> 26) & 0x3F
    funct = (w & 0x3F) if op in (0x00, 0x11) else -1
    fmt = ((w >> 21) & 0x1F) if op == 0x11 else -1
    rel_kinds = tuple(r.split(None, 1)[0] for r in rels) if rels else ()
    return (op, funct, fmt, rel_kinds)


def _bits32(v: int) -> list[int]:
    return [(v >> k) & 1 for k in range(32)]


def _popcount(v: int) -> int:
    return (v & 0xFFFFFFFF).bit_count()


@dataclass
class AlignedBitDiff:
    """Fished bit-slice for a single aligned instruction mismatch (`cur_idx` <-> `tgt_idx`)."""
    cur_idx: int
    tgt_idx: int
    cur_word: int
    tgt_word: int
    xor_mask: int
    cur_rel: tuple[str, ...]
    tgt_rel: tuple[str, ...]
    field_flags: dict[str, bool]
    imm_delta_s16: int | None
    const32_pair: tuple[int, int] | None  # (cur_u32, tgt_u32) if part of lui+ori/addiu pair
    is_first_divergence: bool = False
    is_pure_reg_rename: bool = False

    def xor_bits(self) -> list[int]:
        return _bits32(self.xor_mask)

    def cur_bits(self) -> list[int]:
        return _bits32(self.cur_word)

    def tgt_bits(self) -> list[int]:
        return _bits32(self.tgt_word)

    def primary_kind(self) -> str:
        """Compact canonical category of which bit-field(s) actually changed."""
        if self.cur_rel != self.tgt_rel:
            return "reloc"
        f = self.field_flags
        if f["opcode"] or f["funct"]:
            return "op_or_sign"
        if f["imm16"] and not (f["rs"] or f["rt"]):
            return "imm_only"
        if (f["rs"] or f["rt"] or f["rd"]) and not f["imm16"]:
            return "reg_only"
        if f["shamt"] and not (f["rs"] or f["rt"] or f["rd"]):
            return "shamt_only"
        return "mixed"


@dataclass
class InsertBlockHook:
    """Fished boundary hooks + exact raw constants/relocs for an unaligned `+` insertion block."""
    tgt_start: int
    tgt_end: int
    cur_anchor: int  # insertion point index in `cur_words`
    words: list[int]
    live_in_regs: list[int]   # GPRs read before written inside the `+` block
    live_out_regs: list[int]  # GPRs written inside the `+` block and read in subsequent KEEP
    raw_imms: list[int]       # exact 16-bit signed & 32-bit reconstructed constants in block
    relocs: list[str]


@dataclass
class FishedConstant:
    """A concrete numeric or symbol candidate fished directly from target binary bits."""
    kind: str       # "u32" | "s16" | "u16" | "idx_div2" | "idx_div4" | "idx_div8" | "f32" | "reloc_sym"
    value: int | float | str
    spellings: tuple[str, ...]
    source_tgt_idx: int


@dataclass
class BitFovea:
    """Complete sparse bit-fished diff between a draft binary and target binary."""
    n_cur: int
    n_tgt: int
    n_equal_words: int
    aligned_diffs: list[AlignedBitDiff] = field(default_factory=list)
    insert_blocks: list[InsertBlockHook] = field(default_factory=list)
    delete_spans: list[tuple[int, int, int]] = field(default_factory=list)  # (cur_start, cur_end, tgt_anchor)
    fished_constants: list[FishedConstant] = field(default_factory=list)
    first_div_cur_idx: int = -1
    first_div_tgt_idx: int = -1
    total_xor_bits: int = 0
    total_unaligned_words: int = 0

    def is_exact_match(self) -> bool:
        return not self.aligned_diffs and not self.insert_blocks and not self.delete_spans

    def distance_tuple(self) -> tuple[int, int, int, int]:
        """Lower is strictly closer to exact byte match (blind binary closeness score)."""
        return (
            self.total_unaligned_words,
            len(self.aligned_diffs),
            self.total_xor_bits,
            abs(self.n_cur - self.n_tgt),
        )

    def fovea_signature(self) -> str:
        """Canonical hash of ONLY the fished discriminating bit-slices & hooks (for attribution/routing)."""
        parts: list[str] = []
        for d in self.aligned_diffs:
            c32 = f"C32:{d.const32_pair[0]:08x}->{d.const32_pair[1]:08x}" if d.const32_pair else ""
            parts.append(
                f"A:{d.primary_kind()}:xor={d.xor_mask:08x}:cur={d.cur_word:08x}:tgt={d.tgt_word:08x}"
                f":r={d.cur_rel}->{d.tgt_rel}:{c32}"
            )
        for blk in self.insert_blocks:
            ws = ",".join(f"{w:08x}" for w in blk.words[:16])
            parts.append(f"I:{len(blk.words)}:in={blk.live_in_regs}:out={blk.live_out_regs}:w={ws}:r={blk.relocs}")
        for s, e, _ in self.delete_spans:
            parts.append(f"D:{e - s}")
        return hashlib.sha256("|".join(parts).encode("utf8")).hexdigest()[:24]

    def compact_bit_vector(self, max_diffs: int = 8) -> list[float]:
        """Fixed-size lossless feature summary of the top fished bit-slices for fast routing/clustering."""
        vec: list[float] = [
            float(len(self.aligned_diffs)),
            float(len(self.insert_blocks)),
            float(len(self.delete_spans)),
            float(self.total_xor_bits),
            float(self.total_unaligned_words),
        ]
        for k in range(max_diffs):
            if k < len(self.aligned_diffs):
                d = self.aligned_diffs[k]
                # 32 xor bits + 32 tgt bits + 8 field flags + first_div + pure_rename = 74 floats
                vec.extend(float(b) for b in d.xor_bits())
                vec.extend(float(b) for b in d.tgt_bits())
                vec.extend(
                    float(d.field_flags[name])
                    for name in ("opcode", "rs", "rt", "rd", "shamt", "funct", "imm16", "reloc")
                )
                vec.append(1.0 if d.is_first_divergence else 0.0)
                vec.append(1.0 if d.is_pure_reg_rename else 0.0)
            else:
                vec.extend([0.0] * 74)
        return vec


def _alpha_rename_first_divergence(
    cur_words: Sequence[tuple[int, int]],
    tgt_words: Sequence[tuple[int, int]],
    aligned_pairs: Sequence[tuple[int, int]],
) -> tuple[int, int, set[tuple[int, int]]]:
    """Walk aligned pairs tracking a 1-to-1 register bijection to separate root divergence from regalloc ripples.

    Returns (first_div_cur_idx, first_div_tgt_idx, pure_rename_pairs).
    """
    cur_to_tgt: dict[int, int] = {}
    tgt_to_cur: dict[int, int] = {}
    first_cur, first_tgt = -1, -1
    pure_renames: set[tuple[int, int]] = set()

    for ci, ti in aligned_pairs:
        cw = cur_words[ci][1] & 0xFFFFFFFF
        tw = tgt_words[ti][1] & 0xFFFFFFFF
        xor = cw ^ tw
        if xor == 0:
            # Exact word match -> reinforce identity mapping on regs used/defined here
            c_defs, c_uses = word_defs_uses(cw)
            for r in (*c_defs, *c_uses):
                cur_to_tgt.setdefault(r, r)
                tgt_to_cur.setdefault(r, r)
            continue

        cd, td = decode_word(cw), decode_word(tw)
        op_diff = cd["op"] != td["op"]
        funct_diff = (cd["op"] == 0 and cd["funct"] != td["funct"])
        imm_diff = (cd["op"] != 0 and cd["imm16"] != td["imm16"])
        if op_diff or funct_diff or imm_diff:
            if first_cur < 0:
                first_cur, first_tgt = ci, ti
            continue

        # Pure register-bit difference: check if it matches an ALREADY established rename bijection
        c_defs, c_uses = word_defs_uses(cw)
        t_defs, t_uses = word_defs_uses(tw)
        reg_pairs = list(zip(c_uses, t_uses)) + list(zip(c_defs, t_defs))
        if reg_pairs and all(cur_to_tgt.get(cr) == tr for cr, tr in reg_pairs):
            pure_renames.add((ci, ti))
        else:
            if first_cur < 0:
                first_cur, first_tgt = ci, ti
            for cr, tr in reg_pairs:
                if cr != tr:
                    cur_to_tgt[cr] = tr
                    tgt_to_cur[tr] = cr

    return first_cur, first_tgt, pure_renames


def _format_int_spellings(val: int, signed: bool = True) -> tuple[str, ...]:
    """Generate clean C literal spellings for a fished exact integer value."""
    u32 = val & 0xFFFFFFFF
    s32 = u32 - 0x100000000 if u32 >= 0x80000000 else u32
    out: list[str] = []
    if signed and -65536 <= s32 <= 65536:
        out.append(str(s32))
    out.append(str(u32))
    if u32 >= 10:
        out.append(f"0x{u32:x}")
        out.append(f"0x{u32:X}")
    if u32 >= 0x80000000:
        out.append(f"0x{u32:x}U")
        out.append(f"{u32}U")
    return tuple(dict.fromkeys(out))


def fish_bits(
    cur_words: Sequence[tuple[int, int]],
    cur_relocs: Sequence[str],
    tgt_words: Sequence[tuple[int, int]],
    tgt_relocs: Sequence[str],
) -> BitFovea:
    """Extract the sparse BitFovea between draft binary and target binary (100% lossless)."""
    cur_rel_map = parse_reloc_map(cur_relocs, cur_words)
    tgt_rel_map = parse_reloc_map(tgt_relocs, tgt_words)
    cur_c32 = extract_const32_map(cur_words, cur_rel_map)
    tgt_c32 = extract_const32_map(tgt_words, tgt_rel_map)

    # Align by exact (word, relocs) first; on replace blocks, sub-align by opcode skeleton
    cur_exact = [(w, tuple(cur_rel_map.get(i, ()))) for i, (_, w) in enumerate(cur_words)]
    tgt_exact = [(w, tuple(tgt_rel_map.get(i, ()))) for i, (_, w) in enumerate(tgt_words)]
    sm = difflib.SequenceMatcher(None, cur_exact, tgt_exact, autojunk=False)

    fovea = BitFovea(n_cur=len(cur_words), n_tgt=len(tgt_words), n_equal_words=0)
    aligned_pairs: list[tuple[int, int]] = []
    raw_aligned_mismatches: list[tuple[int, int]] = []

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            fovea.n_equal_words += (i2 - i1)
            for k in range(i2 - i1):
                aligned_pairs.append((i1 + k, j1 + k))
        elif tag == "replace":
            # Sub-align inside replace block using coarse opcode skeleton so 1-bit reg/imm flips pair 1-to-1!
            c_keys = [word_skeleton_key(cur_words[i][1], cur_rel_map.get(i, ())) for i in range(i1, i2)]
            t_keys = [word_skeleton_key(tgt_words[j][1], tgt_rel_map.get(j, ())) for j in range(j1, j2)]
            sub = difflib.SequenceMatcher(None, c_keys, t_keys, autojunk=False)
            for stag, si1, si2, sj1, sj2 in sub.get_opcodes():
                if stag == "equal":
                    for k in range(si2 - si1):
                        ci, ti = i1 + si1 + k, j1 + sj1 + k
                        aligned_pairs.append((ci, ti))
                        raw_aligned_mismatches.append((ci, ti))
                elif stag == "replace":
                    # Pair min(len_c, len_t) 1-to-1 so opcode/signedness flips (e.g. lh vs lhu) still XOR directly!
                    n_pair = min(si2 - si1, sj2 - sj1)
                    for k in range(n_pair):
                        ci, ti = i1 + si1 + k, j1 + sj1 + k
                        aligned_pairs.append((ci, ti))
                        raw_aligned_mismatches.append((ci, ti))
                    if si2 - si1 > n_pair:
                        fovea.delete_spans.append((i1 + si1 + n_pair, i1 + si2, j1 + sj2))
                        fovea.total_unaligned_words += (si2 - si1 - n_pair)
                    if sj2 - sj1 > n_pair:
                        _append_insert_block(
                            fovea, j1 + sj1 + n_pair, j1 + sj2, i1 + si2, tgt_words, tgt_rel_map, tgt_c32
                        )
                        fovea.total_unaligned_words += (sj2 - sj1 - n_pair)
                elif stag == "delete":
                    fovea.delete_spans.append((i1 + si1, i1 + si2, j1 + sj1))
                    fovea.total_unaligned_words += (si2 - si1)
                elif stag == "insert":
                    _append_insert_block(
                        fovea, j1 + sj1, j1 + sj2, i1 + si1, tgt_words, tgt_rel_map, tgt_c32
                    )
                    fovea.total_unaligned_words += (sj2 - sj1)
        elif tag == "delete":
            fovea.delete_spans.append((i1, i2, j1))
            fovea.total_unaligned_words += (i2 - i1)
        elif tag == "insert":
            _append_insert_block(fovea, j1, j2, i1, tgt_words, tgt_rel_map, tgt_c32)
            fovea.total_unaligned_words += (j2 - j1)

    first_ci, first_ti, pure_renames = _alpha_rename_first_divergence(cur_words, tgt_words, aligned_pairs)
    fovea.first_div_cur_idx = first_ci
    fovea.first_div_tgt_idx = first_ti

    seen_const_keys: set[tuple] = set()
    for ci, ti in raw_aligned_mismatches:
        cw = cur_words[ci][1] & 0xFFFFFFFF
        tw = tgt_words[ti][1] & 0xFFFFFFFF
        crel = tuple(cur_rel_map.get(ci, ()))
        trel = tuple(tgt_rel_map.get(ti, ()))
        if cw == tw and crel == trel:
            continue
        xor = cw ^ tw
        cd, td = decode_word(cw), decode_word(tw)
        is_r = (cd["op"] == 0 and td["op"] == 0)
        flags = {
            "opcode": bool(xor & 0xFC000000),
            "rs": bool(xor & 0x03E00000),
            "rt": bool(xor & 0x001F0000),
            "rd": bool(is_r and (xor & 0x0000F800)),
            "shamt": bool(is_r and (xor & 0x000007C0)),
            "funct": bool(is_r and (xor & 0x0000003F)),
            "imm16": bool((not is_r) and (xor & 0x0000FFFF)),
            "reloc": crel != trel,
        }
        imm_delta = (td["simm16"] - cd["simm16"]) if (not is_r and cd["op"] not in _JUMP_OPS) else None
        c32_pair = None
        if ci in cur_c32 and ti in tgt_c32:
            c32_pair = (cur_c32[ci][2], tgt_c32[ti][2])
        diff = AlignedBitDiff(
            cur_idx=ci,
            tgt_idx=ti,
            cur_word=cw,
            tgt_word=tw,
            xor_mask=xor,
            cur_rel=crel,
            tgt_rel=trel,
            field_flags=flags,
            imm_delta_s16=imm_delta,
            const32_pair=c32_pair,
            is_first_divergence=(ci == first_ci and ti == first_ti),
            is_pure_reg_rename=((ci, ti) in pure_renames),
        )
        fovea.aligned_diffs.append(diff)
        fovea.total_xor_bits += _popcount(xor) + (8 if crel != trel else 0)

        # Fish concrete numeric & relocation candidates directly from target bits!
        _collect_fished_constants(fovea, seen_const_keys, ti, td, trel, tgt_c32.get(ti))

    # Also collect fished constants/symbols from any pure `+` insertion blocks
    for blk in fovea.insert_blocks:
        for offset, w in enumerate(blk.words):
            ti = blk.tgt_start + offset
            td = decode_word(w)
            trel = tuple(tgt_rel_map.get(ti, ()))
            _collect_fished_constants(fovea, seen_const_keys, ti, td, trel, tgt_c32.get(ti))

    return fovea


def _append_insert_block(
    fovea: BitFovea,
    j1: int,
    j2: int,
    cur_anchor: int,
    tgt_words: Sequence[tuple[int, int]],
    tgt_rel_map: dict[int, list[str]],
    tgt_c32: dict[int, tuple[int, int, int]],
) -> None:
    """Compute live-in / live-out GPR boundary hooks + exact raw immediates for a `+` block."""
    written_so_far: set[int] = set()
    live_in: list[int] = []
    written_in_block: set[int] = set()
    raw_imms: list[int] = []
    rels: list[str] = []
    block_words: list[int] = []

    for j in range(j1, j2):
        w = tgt_words[j][1] & 0xFFFFFFFF
        block_words.append(w)
        defs, uses = word_defs_uses(w)
        for r in uses:
            if r not in written_so_far and r not in live_in:
                live_in.append(r)
        for r in defs:
            written_so_far.add(r)
            written_in_block.add(r)
        d = decode_word(w)
        if j in tgt_c32:
            raw_imms.append(tgt_c32[j][2])
        elif d["op"] not in (0x00, *_BRANCH_OPS, *_JUMP_OPS) and j not in tgt_rel_map:
            raw_imms.append(d["simm16"])
        if j in tgt_rel_map:
            rels.extend(tgt_rel_map[j])

    # Live-out: registers written in `+` block and read before being overwritten in subsequent target instructions
    redefined: set[int] = set()
    live_out: list[int] = []
    for j in range(j2, min(len(tgt_words), j2 + 24)):
        w = tgt_words[j][1] & 0xFFFFFFFF
        defs, uses = word_defs_uses(w)
        for r in uses:
            if r in written_in_block and r not in redefined and r not in live_out:
                live_out.append(r)
        redefined.update(defs)

    fovea.insert_blocks.append(
        InsertBlockHook(
            tgt_start=j1,
            tgt_end=j2,
            cur_anchor=cur_anchor,
            words=block_words,
            live_in_regs=live_in,
            live_out_regs=live_out,
            raw_imms=list(dict.fromkeys(raw_imms)),
            relocs=rels,
        )
    )


def _collect_fished_constants(
    fovea: BitFovea,
    seen: set[tuple],
    ti: int,
    td: dict[str, int],
    trel: tuple[str, ...],
    c32_entry: tuple[int, int, int] | None,
) -> None:
    """Harvest exact literal & symbol candidates from a mismatched/added target instruction."""
    if trel:
        for sym in reloc_symbols(trel):
            key = ("reloc_sym", sym)
            if key not in seen:
                seen.add(key)
                fovea.fished_constants.append(FishedConstant("reloc_sym", sym, (sym,), ti))
        return

    if c32_entry is not None:
        val = c32_entry[2]
        key = ("u32", val)
        if key not in seen:
            seen.add(key)
            fovea.fished_constants.append(FishedConstant("u32", val, _format_int_spellings(val), ti))
            if td["op"] in _LOAD_OPS or td["op"] in _STORE_OPS:
                s32_val = val - 0x100000000 if val >= 0x80000000 else val
                for stride, name in ((2, "idx_div2"), (4, "idx_div4"), (8, "idx_div8")):
                    if s32_val % stride == 0:
                        idx_v = s32_val // stride
                        ikey = (name, idx_v)
                        if ikey not in seen:
                            seen.add(ikey)
                            fovea.fished_constants.append(FishedConstant(name, idx_v, _format_int_spellings(idx_v), ti))
            # Also check if u32 is a clean IEEE-754 float (e.g., 0x3fa00000 == 1.25f)
            fval = struct.unpack(">f", struct.pack(">I", val))[0]
            if fval == fval and abs(fval) < 1e7 and (val & 0x7F800000) not in (0, 0x7F800000):
                s = f"{fval:g}f"
                if "." not in s and "e" not in s:
                    s = f"{fval:.1f}f"
                fkey = ("f32", s)
                if fkey not in seen:
                    seen.add(fkey)
                    fovea.fished_constants.append(FishedConstant("f32", fval, (s, s[:-1]), ti))

    op = td["op"]
    if op == 0x00:
        if td["funct"] in _SHIFT_IMM_FUNCTS and td["shamt"] > 0:
            sh = td["shamt"]
            key = ("shamt", sh)
            if key not in seen:
                seen.add(key)
                fovea.fished_constants.append(FishedConstant("shamt", sh, (str(sh),), ti))
        return
    if op in _BRANCH_OPS or op in _JUMP_OPS:
        return

    if op in (0x0C, 0x0D, 0x0E):  # andi, ori, xori -> unsigned 16-bit
        u16 = td["imm16"]
        key = ("u16", u16)
        if key not in seen:
            seen.add(key)
            fovea.fished_constants.append(FishedConstant("u16", u16, _format_int_spellings(u16, signed=False), ti))
    elif op == 0x0F:  # lui alone (upper 16 bits, e.g. float 0x3fa0 -> 0x3fa00000 = 1.25f)
        val = (td["imm16"] << 16) & 0xFFFFFFFF
        key = ("u32", val)
        if key not in seen:
            seen.add(key)
            fovea.fished_constants.append(FishedConstant("u32", val, _format_int_spellings(val), ti))
    else:
        s16 = td["simm16"]
        key = ("s16", s16)
        if key not in seen:
            seen.add(key)
            fovea.fished_constants.append(FishedConstant("s16", s16, _format_int_spellings(s16, signed=True), ti))
        # Scaled array index fishing for loads/stores (e.g., lw offset 0x10 -> p[4], lh 0x06 -> p[3])
        if op in _LOAD_OPS or op in _STORE_OPS:
            for stride, name in ((2, "idx_div2"), (4, "idx_div4"), (8, "idx_div8")):
                if s16 % stride == 0 and abs(s16 // stride) <= 65536:
                    idx_v = s16 // stride
                    ikey = (name, idx_v)
                    if ikey not in seen:
                        seen.add(ikey)
                        fovea.fished_constants.append(FishedConstant(name, idx_v, _format_int_spellings(idx_v), ti))
