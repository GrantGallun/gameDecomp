"""Unified Probe-Discovered Bit-Field & Value-Flow Effect-Graph Lifter.

Combines the best of:
  1. `state_learn.py` (`wired.json`): compiler-probe-discovered bitmasks, register ports,
     immediate bit columns, widths, and signs (zero hand-coded ISA regexes).
  2. `fovea.py`: lossless 32-bit raw words + exact bitwise XOR fishing + 32-bit `lui`
     constant reconstruction + relocation diffing + graceful `opaque(raw_32_bits)` fallback
     (never aborts on unseen instructions like pure discrete templates).
  3. Structural compiler-physics enrichments motivated by the last 9 SBK2 residuals:
     - Explicit `is_frame_spill` tagging for callee-saved prologue/epilogue churn (`sp`, `s0..s8`, `ra`)
     - Shift-add strength-reduced multiply detection (e.g., `sll/subu/addu` -> `x * 244`)
     - Def->use value-flow DAG edges across the lifted effect stream
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import struct
from typing import Any, Sequence

from eval.bitfish.fovea import (
    BitFovea,
    decode_word,
    extract_const32_map,
    fish_bits,
    parse_reloc_map,
    reloc_symbols,
    word_defs_uses,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_WIRED_JSON = REPO_ROOT / "eval" / "results" / "byte-state-20261214" / "wired.json"

EFFECT_FORMS = (
    "opaque", "move", "load", "store", "binary", "immediate",
    "literal", "select", "branch", "call", "frame_spill",
    "fp_load", "fp_store", "fp_binary", "fp_cmp", "fp_cvt", "fp_branch",
)
FORM2ID = {name: i for i, name in enumerate(EFFECT_FORMS)}

EFFECT_OPS = (
    "", "+", "-", "&", "|", "^", "<<", ">>", "*", "/",
    "<", "<=", ">", ">=", "==", "!=", "eq", "ne", "lt", "le", "gt", "ge", "cvt",
)
OP2ID = {op: i for i, op in enumerate(EFFECT_OPS)}

_CALLEE_SAVED_GPRS = {16, 17, 18, 19, 20, 21, 22, 23, 30, 31}  # s0..s7, fp, ra
_SP_REG = 29


class ProbeBitDecoder:
    """Decodes raw 32-bit instruction words using compiler-probe-discovered rules from `wired.json`."""

    def __init__(self, wired_path: Path = DEFAULT_WIRED_JSON):
        data = json.loads(wired_path.read_text(encoding="utf8"))
        self.width: int = int(data["width"])
        self.reg_mask: int = (1 << self.width) - 1
        self.book: tuple[int, ...] = tuple(int(x) for x in data["book"])
        self.cols: tuple[int, ...] = tuple(int(x) for x in data["cols"])
        self.rules: list[dict[str, Any]] = list(data["rules"])
        self.call_word: int | None = int(data["call"]) if isinstance(data.get("call"), int) else None
        self.call_reloc: str = str(data.get("call_reloc", "R_MIPS_26"))
        self.zero_reg: int = int(data.get("zero", 0))
        self.delay: int = int(data.get("delay", 1))

    def _extract_imm(self, word: int, sign: int) -> int:
        raw = 0
        for j, bit_pos in enumerate(self.cols):
            if (word >> bit_pos) & 1:
                raw |= (1 << j)
        n = len(self.cols)
        if sign < 0:
            raw = (-raw) & ((1 << n) - 1)
        if n > 0 and (raw & (1 << (n - 1))):
            return raw - (1 << n)
        return raw

    def decode(self, word: int, rels: Sequence[str] = ()) -> dict[str, Any]:
        """Match a raw 32-bit word against probe-discovered rules; fall back cleanly to `opaque`."""
        w = word & 0xFFFFFFFF
        # Check call instruction via probe-discovered call word / relocation
        if self.call_word is not None and (w == self.call_word or ((w & 0xFC000000) == (self.call_word & 0xFC000000) and any(self.call_reloc in r for r in rels))):
            return {
                "form": "call",
                "op": "",
                "width": 0,
                "signed": 0,
                "reads": (),
                "write": 31,
                "imm": None,
                "matched_probe": True,
            }
        for rule in self.rules:
            if (w & int(rule["mask"])) == int(rule["pattern"]):
                reads = tuple((w >> int(pos)) & self.reg_mask for pos in rule["reads"])
                write = ((w >> int(rule["write"])) & self.reg_mask) if rule.get("write") is not None else None
                sign = int(rule.get("sign", 0))
                imm = self._extract_imm(w, sign) if sign != 0 else None
                t_str = str(rule.get("t", ""))
                signed_flag = -1 if t_str.startswith("u") else (1 if t_str.startswith("s") else 0)
                return {
                    "form": str(rule["form"]),
                    "op": str(rule.get("op", "")),
                    "width": int(rule.get("width", 0)),
                    "signed": signed_flag,
                    "reads": tuple(r for r in reads if r != self.zero_reg),
                    "write": (write if write != self.zero_reg else None),
                    "imm": imm,
                    "matched_probe": True,
                }
        # Extended lossless decoding for COP1 FP, mult/div, shifts, and I-type ops outside the 26 integer probe rules
        d = decode_word(w)
        op, rs, rt, rd, sh, fn = d["op"], d["rs"], d["rt"], d["rd"], d["shamt"], d["funct"]

        # Floating-point loads & stores (FP regs live in 32..63 namespace in value-flow DAG!)
        if op in (0x31, 0x35):  # lwc1 (4B), ldc1 (8B)
            return {
                "form": "fp_load", "op": "", "width": 4 if op == 0x31 else 8, "signed": 0,
                "reads": (rs,) if rs else (), "write": 32 + rt, "imm": d["simm16"], "matched_probe": True,
            }
        if op in (0x39, 0x3D):  # swc1 (4B), sdc1 (8B)
            return {
                "form": "fp_store", "op": "", "width": 4 if op == 0x39 else 8, "signed": 0,
                "reads": tuple(r for r in (rs, 32 + rt) if r != 0), "write": None, "imm": d["simm16"], "matched_probe": True,
            }
        # COP1 floating-point ALU / compare / convert / branch
        if op == 0x11:
            if rs == 0x08:  # bc1f / bc1t
                return {
                    "form": "fp_branch", "op": "ne" if (rt & 1) else "eq", "width": 0, "signed": 0,
                    "reads": (), "write": None, "imm": d["simm16"], "matched_probe": True,
                }
            if rs in (0x00, 0x02):  # mfc1 / cfc1 -> FP to GPR
                return {
                    "form": "move", "op": "", "width": 4, "signed": 0,
                    "reads": (32 + rd,), "write": rt if rt else None, "imm": None, "matched_probe": True,
                }
            if rs in (0x04, 0x06):  # mtc1 / ctc1 -> GPR to FP
                return {
                    "form": "move", "op": "", "width": 4, "signed": 0,
                    "reads": (rt,) if rt else (), "write": 32 + rd, "imm": None, "matched_probe": True,
                }
            if rs in (0x10, 0x11, 0x14):  # fmt: S=0x10 (4B), D=0x11 (8B), W=0x14
                fw = 4 if rs in (0x10, 0x14) else 8
                fp_alu = {0x00: "+", 0x01: "-", 0x02: "*", 0x03: "/"}
                if fn in fp_alu:
                    return {
                        "form": "fp_binary", "op": fp_alu[fn], "width": fw, "signed": 0,
                        "reads": (32 + rd, 32 + rt), "write": 32 + sh, "imm": None, "matched_probe": True,
                    }
                if fn in (0x05, 0x06, 0x07):  # abs / mov / neg
                    return {
                        "form": "fp_binary", "op": "-" if fn == 0x07 else "", "width": fw, "signed": 0,
                        "reads": (32 + rd,), "write": 32 + sh, "imm": None, "matched_probe": True,
                    }
                if fn in (0x20, 0x21, 0x24, 0x0C, 0x0D, 0x0E, 0x0F):  # cvt / trunc / round
                    return {
                        "form": "fp_cvt", "op": "cvt", "width": fw, "signed": 0,
                        "reads": (32 + rd,), "write": 32 + sh, "imm": None, "matched_probe": True,
                    }
                if fn >= 0x30:  # c.eq / c.lt / c.le
                    cmp_op = "==" if (fn & 0x0F) == 0x02 else ("<" if (fn & 0x0F) == 0x0C else "<=")
                    return {
                        "form": "fp_cmp", "op": cmp_op, "width": fw, "signed": 0,
                        "reads": (32 + rd, 32 + rt), "write": None, "imm": None, "matched_probe": True,
                    }
        # Integer shifts, mult/div, and remaining ALU instructions
        if op == 0x00:
            if fn == 0x00 and w != 0:  # sll
                return {"form": "immediate", "op": "<<", "width": 4, "signed": 0, "reads": (rt,) if rt else (), "write": rd if rd else None, "imm": sh, "matched_probe": True}
            if fn in (0x02, 0x03):  # srl (unsigned) / sra (signed)
                return {"form": "immediate", "op": ">>", "width": 4, "signed": -1 if fn == 0x02 else 1, "reads": (rt,) if rt else (), "write": rd if rd else None, "imm": sh, "matched_probe": True}
            if fn in (0x04, 0x06, 0x07):  # sllv / srlv / srav
                return {"form": "binary", "op": "<<" if fn == 0x04 else ">>", "width": 4, "signed": -1 if fn == 0x06 else (1 if fn == 0x07 else 0), "reads": tuple(r for r in (rt, rs) if r), "write": rd if rd else None, "imm": None, "matched_probe": True}
            if fn in (0x18, 0x19):  # mult / multu
                return {"form": "binary", "op": "*", "width": 4, "signed": 1 if fn == 0x18 else -1, "reads": tuple(r for r in (rs, rt) if r), "write": None, "imm": None, "matched_probe": True}
            if fn in (0x1A, 0x1B):  # div / divu
                return {"form": "binary", "op": "/", "width": 4, "signed": 1 if fn == 0x1A else -1, "reads": tuple(r for r in (rs, rt) if r), "write": None, "imm": None, "matched_probe": True}
            if fn in (0x10, 0x12):  # mfhi / mflo
                return {"form": "move", "op": "", "width": 4, "signed": 0, "reads": (), "write": rd if rd else None, "imm": None, "matched_probe": True}
        elif op in (0x04, 0x05, 0x06, 0x07, 0x01, 0x14, 0x15, 0x16, 0x17):  # branches
            b_op = {0x04: "==", 0x14: "==", 0x05: "!=", 0x15: "!=", 0x06: "<=", 0x16: "<=", 0x07: ">", 0x17: ">"}.get(op, "<" if rt == 0 else ">=")
            return {"form": "branch", "op": b_op, "width": 4, "signed": 1, "reads": tuple(r for r in (rs, rt) if r), "write": None, "imm": d["simm16"], "matched_probe": True}
        elif op in (0x0A, 0x0B):  # slti / sltiu
            return {"form": "immediate", "op": "<", "width": 4, "signed": 1 if op == 0x0A else -1, "reads": (rs,) if rs else (), "write": rt if rt else None, "imm": d["simm16"], "matched_probe": True}
        elif op == 0x0F:  # lui
            return {"form": "literal", "op": "", "width": 4, "signed": 0, "reads": (), "write": rt if rt else None, "imm": d["imm16"] << 16, "matched_probe": True}

        # Graceful fallback: preserve exact defs/uses & decoded immediate as `opaque` (never crash!)
        defs, uses = word_defs_uses(w)
        return {
            "form": "opaque",
            "op": "",
            "width": 0,
            "signed": 0,
            "reads": uses,
            "write": defs[0] if defs else None,
            "imm": d["simm16"] if d["op"] != 0 else None,
            "matched_probe": False,
        }


def _is_frame_spill_word(word: int, rels: Sequence[str]) -> bool:
    """Detect pure prologue/epilogue stack-frame & callee-save spill churn (`sp` adjust, `sw/lw sX/ra, k(sp)`)."""
    if rels:
        return False
    d = decode_word(word)
    op, rs, rt = d["op"], d["rs"], d["rt"]
    # addiu sp, sp, +/-K
    if op == 0x09 and rs == _SP_REG and rt == _SP_REG:
        return True
    # sw/lw s0..s7/fp/ra, off(sp)
    if op in (0x2B, 0x23) and rs == _SP_REG and rt in _CALLEE_SAVED_GPRS:
        return True
    return False


def detect_strength_reduced_muls(words: Sequence[tuple[int, int]]) -> dict[int, int]:
    """Detect GCC shift-add constant-multiply chains (`sll/addu/subu` on a base register).

    Example: `sll v0,a0,4; subu v0,v0,a0; sll v0,v0,2; addu v0,v0,a0; sll v0,v0,2` -> `244`!
    Returns dict mapping instruction index -> exact reconstructed multiplier (> 1).
    """
    # Track linear factor: reg -> (base_reg, multiplier)
    lin: dict[int, tuple[int, int]] = {}
    out: dict[int, int] = {}
    for idx, (_, w) in enumerate(words):
        d = decode_word(w)
        op, rs, rt, rd, sh, fn = d["op"], d["rs"], d["rt"], d["rd"], d["shamt"], d["funct"]
        if op == 0x00 and fn == 0x00 and rd != 0 and sh > 0:  # sll rd, rt, sh
            base, mult = lin.get(rt, (rt, 1))
            new_m = mult * (1 << sh)
            if 2 <= new_m <= 65536:
                lin[rd] = (base, new_m)
                out[idx] = new_m
            else:
                lin.pop(rd, None)
        elif op == 0x00 and fn in (0x20, 0x21) and rd != 0:  # add/addu rd, rs, rt
            b1, m1 = lin.get(rs, (rs, 1))
            b2, m2 = lin.get(rt, (rt, 1))
            if b1 == b2 and 2 <= (m1 + m2) <= 65536:
                lin[rd] = (b1, m1 + m2)
                out[idx] = m1 + m2
            else:
                lin.pop(rd, None)
        elif op == 0x00 and fn in (0x22, 0x23) and rd != 0:  # sub/subu rd, rs, rt
            b1, m1 = lin.get(rs, (rs, 1))
            b2, m2 = lin.get(rt, (rt, 1))
            if b1 == b2 and 2 <= (m1 - m2) <= 65536:
                lin[rd] = (b1, m1 - m2)
                out[idx] = m1 - m2
            else:
                lin.pop(rd, None)
        else:
            defs, _ = word_defs_uses(w)
            for r in defs:
                lin.pop(r, None)
    return out


@dataclass
class EffectNode:
    """One lifted node in the Effect-Graph Diff (either an aligned mismatch or a `+`/`-` effect)."""
    diff_kind: int              # 0=aligned_mismatch, 1=inserted(+), 2=deleted(-)
    cur_idx: int                # index in draft binary (-1 if pure +)
    tgt_idx: int                # index in target binary (-1 if pure -)
    cur_word: int
    tgt_word: int
    xor_mask: int
    form_cur: str
    form_tgt: str
    op_cur: str
    op_tgt: str
    width_cur: int
    width_tgt: int
    signed_cur: int
    signed_tgt: int
    reads_tgt: tuple[int, ...]
    write_tgt: int | None
    imm_cur: int | None
    imm_tgt: int | None
    const32_cur: int | None
    const32_tgt: int | None
    mul_k_tgt: int              # >1 if part of shift-add constant multiply chain
    rel_cur: tuple[str, ...]
    rel_tgt: tuple[str, ...]
    is_frame_spill: bool
    is_first_div: bool
    is_pure_reg_rename: bool
    matched_probe: bool
    field_flags: dict[str, bool]


@dataclass
class EffectGraphDiff:
    """Complete lifted Effect-Graph Diff between draft binary and target binary."""
    fovea: BitFovea
    nodes: list[EffectNode] = field(default_factory=list)
    dag_edges: list[tuple[int, int]] = field(default_factory=list)  # (use_node_i, def_node_j) in `nodes`
    n_semantic_nodes: int = 0
    n_frame_spill_nodes: int = 0
    n_probe_matched: int = 0
    n_opaque: int = 0
    fished_muls: list[int] = field(default_factory=list)
    fished_relocs: list[str] = field(default_factory=list)
    fished_rodata_floats: list[str] = field(default_factory=list)
    fished_folded_ints: list[int] = field(default_factory=list)


def _extract_rodata_bytes(rodata: Sequence[dict] | None) -> bytes:
    if not rodata:
        return b""
    chunks = []
    for sec in rodata:
        hx = sec.get("hex", "") if isinstance(sec, dict) else ""
        if hx:
            try:
                chunks.append(bytes.fromhex(hx))
            except ValueError:
                pass
    return b"".join(chunks)


def fish_rodata_floats(
    cur_rodata: Sequence[dict] | None,
    tgt_rodata: Sequence[dict] | None,
    max_floats: int = 12,
) -> list[str]:
    """Fish exact IEEE-754 f32 & f64 float literals from differing/new `.rodata` slices."""
    t_bytes = _extract_rodata_bytes(tgt_rodata)
    if len(t_bytes) < 4:
        return []
    c_bytes = _extract_rodata_bytes(cur_rodata)

    out: list[str] = []
    seen: set[str] = set()

    def add_float(val: float, is_f32: bool) -> None:
        if not (val == val) or abs(val) > 1e12 or (val != 0.0 and abs(val) < 1e-12):
            return
        s = f"{val:.7g}" if is_f32 else f"{val:.12g}"
        if "." not in s and "e" not in s and "E" not in s:
            s += ".0"
        candidates = (s + "f", s) if is_f32 else (s, s + "f")
        for c in candidates:
            if c not in seen and len(out) < max_floats:
                seen.add(c)
                out.append(c)

    # Scan 8-byte aligned f64 and 4-byte aligned f32 entries that differ from cur_rodata
    for off in range(0, len(t_bytes) - 7, 8):
        chunk = t_bytes[off:off + 8]
        if off + 8 <= len(c_bytes) and c_bytes[off:off + 8] == chunk:
            continue
        fv = struct.unpack(">d", chunk)[0]
        add_float(fv, is_f32=False)
    for off in range(0, len(t_bytes) - 3, 4):
        chunk = t_bytes[off:off + 4]
        if off + 4 <= len(c_bytes) and c_bytes[off:off + 4] == chunk:
            continue
        fv = struct.unpack(">f", chunk)[0]
        add_float(fv, is_f32=True)
    return out


def expand_folded_constants(base_ints: Sequence[int], max_out: int = 20) -> list[int]:
    """Recover clean C pre-images of compiler-folded immediates (v+/-1, -v, log2(v), v/stride)."""
    out: list[int] = []
    seen: set[int] = set(base_ints)

    def add(v: int) -> None:
        if v not in seen and len(out) < max_out:
            seen.add(v)
            out.append(v)

    for v in base_ints[:8]:
        s32 = v - 0x100000000 if v >= 0x80000000 else v
        if -65536 <= s32 <= 65536:
            add(s32 + 1)
            add(s32 - 1)
            if s32 != 0:
                add(-s32)
        if v > 1 and (v & (v - 1)) == 0:
            add(v.bit_length() - 1)  # 1 << k -> k
        if v > 0 and ((v + 1) & v) == 0:
            add(v.bit_length())       # (1 << k) - 1 -> k
        for stride in (2, 4, 8):
            if s32 != 0 and s32 % stride == 0 and abs(s32 // stride) <= 65536:
                add(s32 // stride)
    return out


def normalize_corpus_relocs(relocs: Sequence[Any]) -> list[str]:
    """Convert either objdump string relocs or `kmc_o2_v1.jsonl` dict relocs to canonical `R:hex:TYPE sym`."""
    out: list[str] = []
    for r in relocs:
        if isinstance(r, str):
            out.append(r)
        elif isinstance(r, dict):
            off = int(r.get("off", 0))
            rname = str(r.get("rname", "R_MIPS_NONE"))
            sym = str(r.get("sym", r.get("sec", "")))
            addend = int(r.get("addend", 0))
            if addend:
                sym = f"{sym}+{addend:#x}" if addend > 0 else f"{sym}-{abs(addend):#x}"
            out.append(f"R:{off:x}:{rname} {sym}".strip())
    return out


def normalize_corpus_words(words: Sequence[Any]) -> list[tuple[int, int]]:
    """Convert either `[(addr, u32), ...]` or flat `[u32, ...]` (from `kmc_o2_v1.jsonl`) to `[(addr, u32)]`."""
    if not words:
        return []
    if isinstance(words[0], (list, tuple)):
        return [(int(a), int(w) & 0xFFFFFFFF) for a, w in words]
    return [(i * 4, int(w) & 0xFFFFFFFF) for i, w in enumerate(words)]


def build_effect_graph_diff(
    cur_words_raw: Sequence[Any],
    cur_relocs_raw: Sequence[Any],
    tgt_words_raw: Sequence[Any],
    tgt_relocs_raw: Sequence[Any],
    decoder: ProbeBitDecoder | None = None,
    max_nodes: int = 24,
    cur_rodata: Sequence[dict] | None = None,
    tgt_rodata: Sequence[dict] | None = None,
) -> EffectGraphDiff:
    """Lift a draft/target binary pair into a lossless Effect-Graph Diff with value-flow DAG edges."""
    dec = decoder or ProbeBitDecoder()
    cur_words = normalize_corpus_words(cur_words_raw)
    tgt_words = normalize_corpus_words(tgt_words_raw)
    cur_rels = normalize_corpus_relocs(cur_relocs_raw)
    tgt_rels = normalize_corpus_relocs(tgt_relocs_raw)

    fovea = fish_bits(cur_words, cur_rels, tgt_words, tgt_rels)
    cur_rel_map = parse_reloc_map(cur_rels, cur_words)
    tgt_rel_map = parse_reloc_map(tgt_rels, tgt_words)
    cur_c32 = extract_const32_map(cur_words, cur_rel_map)
    tgt_c32 = extract_const32_map(tgt_words, tgt_rel_map)
    tgt_muls = detect_strength_reduced_muls(tgt_words)

    nodes: list[EffectNode] = []
    # 1. Aligned mismatches (highest SNR: exact cur vs tgt XOR bits!)
    for d in fovea.aligned_diffs:
        dc = dec.decode(d.cur_word, d.cur_rel)
        dt = dec.decode(d.tgt_word, d.tgt_rel)
        spill = _is_frame_spill_word(d.cur_word, d.cur_rel) and _is_frame_spill_word(d.tgt_word, d.tgt_rel)
        nodes.append(
            EffectNode(
                diff_kind=0,
                cur_idx=d.cur_idx,
                tgt_idx=d.tgt_idx,
                cur_word=d.cur_word,
                tgt_word=d.tgt_word,
                xor_mask=d.xor_mask,
                form_cur="frame_spill" if spill else dc["form"],
                form_tgt="frame_spill" if spill else dt["form"],
                op_cur=dc["op"],
                op_tgt=dt["op"],
                width_cur=dc["width"],
                width_tgt=dt["width"],
                signed_cur=dc["signed"],
                signed_tgt=dt["signed"],
                reads_tgt=dt["reads"],
                write_tgt=dt["write"],
                imm_cur=dc["imm"],
                imm_tgt=dt["imm"],
                const32_cur=cur_c32[d.cur_idx][2] if d.cur_idx in cur_c32 else None,
                const32_tgt=tgt_c32[d.tgt_idx][2] if d.tgt_idx in tgt_c32 else None,
                mul_k_tgt=tgt_muls.get(d.tgt_idx, 0),
                rel_cur=d.cur_rel,
                rel_tgt=d.tgt_rel,
                is_frame_spill=spill,
                is_first_div=d.is_first_divergence,
                is_pure_reg_rename=d.is_pure_reg_rename,
                matched_probe=bool(dc["matched_probe"] or dt["matched_probe"]),
                field_flags=d.field_flags,
            )
        )

    # 2. Pure `+` inserted target words
    for blk in fovea.insert_blocks:
        for off, w in enumerate(blk.words):
            ti = blk.tgt_start + off
            trel = tuple(tgt_rel_map.get(ti, ()))
            dt = dec.decode(w, trel)
            spill = _is_frame_spill_word(w, trel)
            nodes.append(
                EffectNode(
                    diff_kind=1,
                    cur_idx=blk.cur_anchor,
                    tgt_idx=ti,
                    cur_word=0,
                    tgt_word=w,
                    xor_mask=w,
                    form_cur="opaque",
                    form_tgt="frame_spill" if spill else dt["form"],
                    op_cur="",
                    op_tgt=dt["op"],
                    width_cur=0,
                    width_tgt=dt["width"],
                    signed_cur=0,
                    signed_tgt=dt["signed"],
                    reads_tgt=dt["reads"],
                    write_tgt=dt["write"],
                    imm_cur=None,
                    imm_tgt=dt["imm"],
                    const32_cur=None,
                    const32_tgt=tgt_c32[ti][2] if ti in tgt_c32 else None,
                    mul_k_tgt=tgt_muls.get(ti, 0),
                    rel_cur=(),
                    rel_tgt=trel,
                    is_frame_spill=spill,
                    is_first_div=(off == 0),
                    is_pure_reg_rename=False,
                    matched_probe=bool(dt["matched_probe"]),
                    field_flags={k: True for k in ("opcode", "rs", "rt", "rd", "shamt", "funct", "imm16", "reloc")},
                )
            )

    # 3. Pure `-` deleted draft words
    for s, e, tgt_anchor in fovea.delete_spans:
        for ci in range(s, e):
            w = cur_words[ci][1]
            crel = tuple(cur_rel_map.get(ci, ()))
            dc = dec.decode(w, crel)
            spill = _is_frame_spill_word(w, crel)
            nodes.append(
                EffectNode(
                    diff_kind=2,
                    cur_idx=ci,
                    tgt_idx=tgt_anchor,
                    cur_word=w,
                    tgt_word=0,
                    xor_mask=w,
                    form_cur="frame_spill" if spill else dc["form"],
                    form_tgt="opaque",
                    op_cur=dc["op"],
                    op_tgt="",
                    width_cur=dc["width"],
                    width_tgt=0,
                    signed_cur=dc["signed"],
                    signed_tgt=0,
                    reads_tgt=(),
                    write_tgt=None,
                    imm_cur=dc["imm"],
                    imm_tgt=None,
                    const32_cur=cur_c32[ci][2] if ci in cur_c32 else None,
                    const32_tgt=None,
                    mul_k_tgt=0,
                    rel_cur=crel,
                    rel_tgt=(),
                    is_frame_spill=spill,
                    is_first_div=False,
                    is_pure_reg_rename=False,
                    matched_probe=bool(dc["matched_probe"]),
                    field_flags={k: True for k in ("opcode", "rs", "rt", "rd", "shamt", "funct", "imm16", "reloc")},
                )
            )

    # Prioritize semantic (non-frame-spill) nodes first when capping to `max_nodes`!
    semantic = [n for n in nodes if not n.is_frame_spill]
    spills = [n for n in nodes if n.is_frame_spill]
    kept = (semantic + spills)[:max_nodes]
    kept.sort(key=lambda n: (n.tgt_idx if n.tgt_idx >= 0 else 10**6, n.cur_idx))

    # Build def->use value-flow DAG edges among kept nodes (in target execution order)
    last_def: dict[int, int] = {}
    dag_edges: list[tuple[int, int]] = []
    for ni, node in enumerate(kept):
        if node.diff_kind != 2:
            for r in node.reads_tgt:
                if r in last_def:
                    dag_edges.append((ni, last_def[r]))
            if node.write_tgt is not None:
                last_def[node.write_tgt] = ni

    fished_muls = sorted({n.mul_k_tgt for n in kept if n.mul_k_tgt > 1})
    fished_rels: list[str] = []
    for n in kept:
        for sym in reloc_symbols(n.rel_tgt):
            if sym not in fished_rels:
                fished_rels.append(sym)

    fished_rodata_floats = fish_rodata_floats(cur_rodata, tgt_rodata)
    base_ints = [int(fc.value) for fc in fovea.fished_constants if isinstance(fc.value, int)]
    fished_folded = expand_folded_constants(base_ints)

    return EffectGraphDiff(
        fovea=fovea,
        nodes=kept,
        dag_edges=dag_edges,
        n_semantic_nodes=sum(1 for n in kept if not n.is_frame_spill),
        n_frame_spill_nodes=sum(1 for n in kept if n.is_frame_spill),
        n_probe_matched=sum(1 for n in kept if n.matched_probe),
        n_opaque=sum(1 for n in kept if not n.matched_probe),
        fished_muls=fished_muls,
        fished_relocs=fished_rels,
        fished_rodata_floats=fished_rodata_floats,
        fished_folded_ints=fished_folded,
    )
