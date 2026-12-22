"""Universal Lexical Tokenizer, Alpha-Invariant Local IDs, Numeric Features, Span-Patcher, & Empirical (J, J^T J, J J^T).

100% compiler-agnostic and ISA-agnostic:
- No S0..S13 line-slot DSL, no @S# tags, no REGS: regexes, no REP/DEL/INS_AFTER string surgery.
- Lossless token-span patching: `(start_tok, end_tok, repl_tokens)` splices back into original source
  preserving exact whitespace and untouched tokens.
- Alpha-invariant local IDs (`<ID_0>..<ID_127>`) shared across Source, Scope, and ASM relocations so
  unseen real-game identifiers have ZERO OOV shift.
- Deterministic numeric-value features so decimal ASM immediates (`16`) and hex C literals (`0x10`)
  share the exact same value embedding.
"""
from __future__ import annotations

import difflib
import math
import random
import re
import struct
from dataclasses import dataclass

# ------------------------------------------------------------------ 1. Core Fixed Vocabulary (Universal C + ASM)

SPECIAL_TOKS = ("<PAD>", "<BOS>", "<EOS>", "<UNK>", "<SEP>", "<NUM>", "<STR>", "<GAP>")
MAX_LOCAL_IDS = 128
LOCAL_ID_TOKS = tuple(f"<ID_{i}>" for i in range(MAX_LOCAL_IDS))

C_KEYWORDS_AND_TYPES = (
    "if", "else", "for", "while", "do", "switch", "case", "default", "break", "continue",
    "return", "goto", "sizeof", "struct", "union", "enum", "typedef", "extern", "static",
    "const", "volatile", "unsigned", "signed", "void", "char", "short", "int", "long",
    "float", "double", "s8", "u8", "s16", "u16", "s32", "u32", "s64", "u64", "f32", "f64",
    "NULL", "true", "false",
)

C_OPS_AND_PUNCT = (
    "->", "++", "--", "<<=", ">>=", "<<", ">>", "<=", ">=", "==", "!=", "&&", "||",
    "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=",
    "(", ")", "[", "]", "{", "}", ";", ",", ".", ":", "?",
    "+", "-", "*", "/", "%", "&", "|", "^", "~", "!", "=", "<", ">",
)

COMMON_NUMS = (
    "0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "12", "15", "16", "20", "24", "32",
    "64", "128", "255", "256", "-1",
    "0x0", "0x1", "0x2", "0x3", "0x4", "0x8", "0x10", "0x20", "0x40", "0x80", "0xFF", "0x100",
    "0xFFFF", "0x8000", "0x10000",
)

COMMON_ASM_TOKS = (
    # MIPS / general RISC mnemonics & regs (purely for compact core vocab; any other ISA mnemonic maps to <ID_k> cleanly!)
    "lw", "sw", "lh", "lhu", "sh", "lb", "lbu", "sb", "ld", "sd", "lwc1", "swc1", "ldc1", "sdc1",
    "addiu", "addu", "subu", "addi", "add", "sub", "mult", "multu", "div", "divu", "mflo", "mfhi",
    "and", "andi", "or", "ori", "xor", "xori", "nor", "lui", "li", "move", "negu", "nop",
    "sll", "srl", "sra", "sllv", "srlv", "srav", "slt", "slti", "sltu", "sltiu",
    "beq", "bne", "beqz", "bnez", "beql", "bnel", "beqzl", "bnezl",
    "bgez", "bgtz", "blez", "bltz", "bgezl", "bgtzl", "blezl", "bltzl",
    "j", "jr", "jal", "jalr", "b", "bal",
    "zero", "at", "v0", "v1", "a0", "a1", "a2", "a3",
    "t0", "t1", "t2", "t3", "t4", "t5", "t6", "t7", "t8", "t9",
    "s0", "s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8", "gp", "sp", "fp", "ra",
    "f0", "f2", "f4", "f6", "f8", "f10", "f12", "f14", "f16", "f18", "f20",
)

EXEC_ARROW_TOK = "=>"
MASK_TOK = "<MASK>"
FLOAT_AND_MIPS3_ASM_TOKS = (
    # Appended AFTER MASK_TOK so all existing token IDs 0..old_V-1 remain 100% invariant for warm-start!
    "add.s", "sub.s", "mul.s", "div.s", "mov.s", "neg.s", "abs.s", "sqrt.s",
    "add.d", "sub.d", "mul.d", "div.d", "mov.d", "neg.d", "abs.d", "sqrt.d",
    "cvt.s.w", "cvt.w.s", "trunc.w.s", "cvt.d.w", "cvt.w.d", "trunc.w.d", "cvt.d.s", "cvt.s.d",
    "c.eq.s", "c.lt.s", "c.le.s", "c.eq.d", "c.lt.d", "c.le.d",
    "bc1t", "bc1f", "bc1tl", "bc1fl", "mfc1", "mtc1",
    "f22", "f24", "f26", "f28", "f30", "f1", "f3", "f5", "f7", "f9", "f11", "f13", "f15", "f17", "f19",
    "lwl", "lwr", "swl", "swr", "daddiu", "daddu", "dsubu", "dsll", "dsrl", "dsra", "dsll32", "dsrl32", "dsra32",
)
KEEP_SPAN_TOK = "<KEEP_SPAN>"
UNWRAP_TOK = "<UNWRAP>"
CORE_VOCAB: tuple[str, ...] = (
    SPECIAL_TOKS + LOCAL_ID_TOKS + C_KEYWORDS_AND_TYPES + C_OPS_AND_PUNCT + COMMON_NUMS + COMMON_ASM_TOKS
    + (EXEC_ARROW_TOK, MASK_TOK) + FLOAT_AND_MIPS3_ASM_TOKS + (KEEP_SPAN_TOK, UNWRAP_TOK)
)
# Deduplicate preserving order
_seen_v: set[str] = set()
_dedup_v: list[str] = []
for _t in CORE_VOCAB:
    if _t not in _seen_v:
        _seen_v.add(_t)
        _dedup_v.append(_t)
CORE_VOCAB = tuple(_dedup_v)
TOK2ID: dict[str, int] = {t: i for i, t in enumerate(CORE_VOCAB)}
ID2TOK: tuple[str, ...] = CORE_VOCAB
VOCAB_SIZE = len(CORE_VOCAB)

PAD_ID = TOK2ID["<PAD>"]
BOS_ID = TOK2ID["<BOS>"]
EOS_ID = TOK2ID["<EOS>"]
UNK_ID = TOK2ID["<UNK>"]
SEP_ID = TOK2ID["<SEP>"]
NUM_ID = TOK2ID["<NUM>"]
STR_ID = TOK2ID["<STR>"]
GAP_ID = TOK2ID["<GAP>"]
MASK_ID = TOK2ID[MASK_TOK]
KEEP_SPAN_ID = TOK2ID[KEEP_SPAN_TOK]
UNWRAP_ID = TOK2ID[UNWRAP_TOK]
LOCAL_ID_BASE = TOK2ID["<ID_0>"]

# ------------------------------------------------------------------ 2. Lossless C & ASM Lexers

_C_TOK_RE = re.compile(
    r"""
    (?P<str>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')
  | (?P<comment>//[^\n]*|/\*[\s\S]*?(?:\*/|$))
  | (?P<hex>0[xX][0-9a-fA-F]+[uUlL]*)
  | (?P<flt>(?:(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?|\d+[eE][+-]?\d+)[fFlL]?)
  | (?P<dec>\d+[uUlL]*)
  | (?P<id>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<op><<=|>>=|->|\+\+|--|<<|>>|<=|>=|==|!=|&&|\|\||\+=|-=|\*=|/=|%=|&=|\|=|\^=|[()\[\]{};,.:?+\-*/%&|^~!=<>])
    """,
    re.VERBOSE,
)

_ASM_TOK_RE = re.compile(
    r"""
    (?P<reloc>;\s*[A-Za-z_.][A-Za-z0-9_.]*)
  | (?P<sym><[A-Za-z_][A-Za-z0-9_]*>)
  | (?P<hex>-?0[xX][0-9a-fA-F]+)
  | (?P<sdec>[+-]\d+)
  | (?P<dec>\d+)
  | (?P<id>[A-Za-z_][A-Za-z0-9_.]*)
  | (?P<op>[(),:])
    """,
    re.VERBOSE,
)


@dataclass(frozen=True)
class LexTok:
    text: str
    start: int   # char offset in source
    end: int     # char offset in source
    line: int    # 0-based line index


def lex_c(src: str) -> list[LexTok]:
    """Lex C source into atomic tokens with exact char spans & 0-based line numbers."""
    # Precompute line starts
    line_starts = [0]
    for i, ch in enumerate(src):
        if ch == "\n":
            line_starts.append(i + 1)

    def _line_of(pos: int) -> int:
        lo, hi = 0, len(line_starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if line_starts[mid] <= pos:
                lo = mid
            else:
                hi = mid - 1
        return lo

    out: list[LexTok] = []
    for m in _C_TOK_RE.finditer(src):
        if m.lastgroup == "comment":
            continue
        out.append(LexTok(text=m.group(0), start=m.start(), end=m.end(), line=_line_of(m.start())))
    return out


def lex_asm_line(asm_line: str) -> list[str]:
    """Lex a single normalized ASM instruction line into atomic tokens (with C-lexed `;` annotations)."""
    if ";" in asm_line:
        asm_line = re.sub(r"\bjal\s+0\s+<[^>]+>", "jal 0", asm_line)
        lhs, rhs = asm_line.split(";", 1)
    else:
        lhs, rhs = asm_line, ""
    out: list[str] = []
    for m in _ASM_TOK_RE.finditer(lhs):
        kind = m.lastgroup
        txt = m.group(0)
        if kind == "sym":
            out.append(txt[1:-1])
        else:
            out.append(txt)
    if not rhs.strip() and len(out) == 4 and out[0] == "lui" and out[2] == ",":
        lv = parse_int_literal(out[3])
        if lv is not None and lv > 0:
            out[3] = f"0x{lv << 16:X}"
    if rhs.strip():
        out.append(";")
        rhs_s = rhs.strip()
        if rhs_s.startswith("."):
            out.append(rhs_s.split()[0])
        else:
            for ct in lex_c(rhs_s):
                out.append(ct.text)
    return out


# ------------------------------------------------------------------ 3. Numeric Value Feature (16-dim)

def parse_int_literal(tok: str) -> int | None:
    s = tok.rstrip("uUlL")
    if not s:
        return None
    try:
        if s.startswith(("0x", "0X", "-0x", "-0X")):
            return int(s, 16)
        if re.fullmatch(r"[+-]?\d+", s):
            return int(s, 10)
    except ValueError:
        return None
    return None


def copy_allowed(text: str, stream: int) -> bool:
    return text != "<GAP>" and not (
        stream >= 2 and (text in ASM_COPY_BAN or text.startswith("."))
    )


def copy_key(text: str, token_id: int, stream: int) -> int | tuple[str, int] | None:
    """Training identity of a legal source occurrence in the copy representation."""
    if not copy_allowed(text, stream):
        return None
    value = copy_integer(text, stream)
    return value if value is not None else (text, token_id)


def copy_integer(text: str, stream: int) -> int | None:
    """Value of the emitted spelling, independent of composed instruction features."""
    if text in ("NULL", "false") or (stream >= 2 and text == "zero"):
        return 0
    if text == "true":
        return 1
    return parse_int_literal(text)


_FLOAT_LIT_RE = re.compile(r"^[+-]?(?:\d+\.\d*|\.\d+|\d+[eE][+-]?\d+)(?:[eE][+-]?\d+)?[fFlL]?$")


def parse_float_literal(tok: str) -> float | None:
    if not tok or not _FLOAT_LIT_RE.match(tok):
        return None
    try:
        v = float(tok.rstrip("fFlL"))
        return v if math.isfinite(v) else None
    except ValueError:
        return None


NUM_FEAT_DIM = 40


def num_feature_vec(tok: str) -> list[float]:
    """40-dim universal bit+value encoding for ints AND IEEE-754 float32 (zero ISA rules!).
    Dims [0:16] preserve the legacy 16-dim layout for smooth warm-start;
    Dims [16:40] add [is_float, is_pow2, pow2_exp/16, popcount/32] + upper 20 bits (bits 12..31)
    so 32-bit hex constants (`0xC0800000`) and float literals (`-4.0f`) share identical 32-bit patterns!
    """
    v = parse_int_literal(tok)
    if v is not None:
        is_neg = 1.0 if v < 0 else 0.0
        av = abs(v)
        mag = min(2.0, math.log2(av + 1.0) / 16.0)
        is_hex = 1.0 if ("x" in tok or "X" in tok) else 0.0
        low12 = [float((av >> b) & 1) for b in range(12)]
        u32 = v & 0xFFFFFFFF
        is_pow2 = 1.0 if (av > 0 and (av & (av - 1)) == 0) else 0.0
        pow2_exp = (float(av.bit_length() - 1) / 16.0) if is_pow2 > 0.0 else 0.0
        popcnt = float(bin(u32).count("1")) / 32.0
        hi20 = [float((u32 >> b) & 1) for b in range(12, 32)]
        return [1.0, is_neg, mag, is_hex] + low12 + [0.0, is_pow2, pow2_exp, popcnt] + hi20
    fv = parse_float_literal(tok)
    if fv is not None:
        try:
            u32 = struct.unpack(">I", struct.pack(">f", fv))[0]
        except OverflowError:
            return [0.0] * NUM_FEAT_DIM
        is_neg = 1.0 if fv < 0.0 else 0.0
        mag = min(2.0, math.log2(abs(fv) + 1.0) / 16.0)
        low12 = [float((u32 >> b) & 1) for b in range(12)]
        popcnt = float(bin(u32).count("1")) / 32.0
        hi20 = [float((u32 >> b) & 1) for b in range(12, 32)]
        return [1.0, is_neg, mag, 0.0] + low12 + [1.0, 0.0, 0.0, popcnt] + hi20
    return [0.0] * NUM_FEAT_DIM


# Character-level alphabet for synthesizing derived numeric literals (`<NUM>` fallback: `-4.0f`, `3`, `10`, `0x3F800000`)!
NUM_CHAR_PAD = 0
NUM_CHAR_EOS = 1
NUM_CHAR_ALPHABET = "0123456789.-+xabcdef"
NUM_CHAR_VOCAB_SIZE = 2 + len(NUM_CHAR_ALPHABET)  # 22
MAX_NUM_CHAR_LEN = 14
_NUM_CHAR2ID = {c: 2 + i for i, c in enumerate(NUM_CHAR_ALPHABET)}
_NUM_ID2CHAR = {2 + i: c for i, c in enumerate(NUM_CHAR_ALPHABET)}


def encode_num_chars(tok: str) -> list[int] | None:
    if parse_int_literal(tok) is None and parse_float_literal(tok) is None:
        return None
    s = tok.strip().lower()
    if not s or len(s) >= MAX_NUM_CHAR_LEN:
        return None
    ids = [_NUM_CHAR2ID.get(ch, -1) for ch in s]
    if any(i < 0 for i in ids):
        return None
    ids.append(NUM_CHAR_EOS)
    return ids


def decode_num_chars(ids: list[int]) -> str:
    out: list[str] = []
    for i in ids:
        if i == NUM_CHAR_EOS or i == NUM_CHAR_PAD:
            break
        ch = _NUM_ID2CHAR.get(i)
        if ch is not None:
            out.append(ch)
    return "".join(out)


# ------------------------------------------------------------------ 4. Minimal Token-Span Edit Extraction & Application

def _is_bracket_balanced(toks: list[str]) -> bool:
    stack = []
    closing = {")": "(", "]": "[", "}": "{"}
    for tok in toks:
        if tok in ("(", "[", "{"):
            stack.append(tok)
        elif tok in closing and (not stack or stack.pop() != closing[tok]):
            return False
    return not stack



def _align_insert_to_stmt_bnd(d_strs: list[str], i1: int, i2: int, repl: list[str]) -> tuple[int, int, list[str]]:
    """Align pure token insertions cleanly to C statement boundaries (`;`, `{`, `}`) & balanced brackets via cyclic rotation!
    Closes Hole X (`holeX_cyclic_shift_gauge_ambiguity` & `holeX_rotation_breaks_bracket_balance`):
    prevents SequenceMatcher from splitting `arg0->unk61 = 0;` + `arg0->unk62 = 0;` mid-statement or with unbalanced brackets.
    """
    if i1 == i2 and repl and 0 < i1 <= len(d_strs) and (d_strs[i1 - 1] not in (";", "{", "}") or not _is_bracket_balanced(repl)):
        ri, r_repl, r_steps = i1, list(repl), 0
        while ri < len(d_strs) and d_strs[ri] == r_repl[0]:
            r_repl = r_repl[1:] + [r_repl[0]]
            ri += 1
            r_steps += 1
            if d_strs[ri - 1] in (";", "{", "}") and _is_bracket_balanced(r_repl):
                break
        r_ok = ri > 0 and d_strs[ri - 1] in (";", "{", "}")
        r_bal = _is_bracket_balanced(r_repl)
        li, l_repl, l_steps = i1, list(repl), 0
        while li > 0 and d_strs[li - 1] == l_repl[-1]:
            l_repl = [l_repl[-1]] + l_repl[:-1]
            li -= 1
            l_steps += 1
            if (li == 0 or d_strs[li - 1] in (";", "{", "}")) and _is_bracket_balanced(l_repl):
                break
        l_ok = li == 0 or d_strs[li - 1] in (";", "{", "}")
        l_bal = _is_bracket_balanced(l_repl)
        # Strictly prefer statement-boundary + bracket-balanced canonical rotation!
        if r_ok and r_bal and (not (l_ok and l_bal) or r_steps <= l_steps):
            return ri, ri, r_repl
        if l_ok and l_bal:
            return li, li, l_repl
        if r_ok and (not l_ok or r_steps <= l_steps):
            return ri, ri, r_repl
        if l_ok:
            return li, li, l_repl
    return i1, i2, repl


def extract_minimal_span_edit(draft_src: str, target_src: str) -> tuple[int, int, list[str]] | None:
    """Compute minimal token-span edit (start_tok, end_tok, repl_toks) turning draft_src -> target_src."""
    dtoks = lex_c(draft_src)
    ttoks = lex_c(target_src)
    d_strs = [t.text for t in dtoks]
    t_strs = [t.text for t in ttoks]
    sm = difflib.SequenceMatcher(None, d_strs, t_strs, autojunk=False)
    ops = [op for op in sm.get_opcodes() if op[0] != "equal"]
    if not ops:
        return None
    i1 = ops[0][1]
    i2 = ops[-1][2]
    j1 = ops[0][3]
    j2 = ops[-1][4]
    # Nonlinear AST-Tree / OLED Statement Parenting (closes Hole C in O(1) tokens for ANY body length L!):
    # 1) Pure Wrap or Coupled 2-Site Edit (`if (c) { <KEEP_SPAN> }`, `int tmp; <KEEP_SPAN> tmp = x;`):
    if len(ops) == 2 and ops[0][0] == "insert" and ops[1][0] == "insert" and (i2 - i1) >= 4:
        pre_t = t_strs[ops[0][3]:ops[0][4]]
        suf_t = t_strs[ops[1][3]:ops[1][4]]
        ai1, _, pre_t = _align_insert_to_stmt_bnd(d_strs, i1, i1, pre_t)
        ai2, _, suf_t = _align_insert_to_stmt_bnd(d_strs, i2, i2, suf_t)
        if ai2 > ai1 and len(pre_t) + 1 + len(suf_t) <= 28 and ((ai2 - ai1) > 12 or (j2 - j1) > 20):
            return ai1, ai2, pre_t + [KEEP_SPAN_TOK] + suf_t
    # 2) Pure Unwrap (`if/while/for (...) { <BODY> }` -> `<BODY>` in 1 token `<UNWRAP>`!):
    if len(ops) == 2 and ops[0][0] == "delete" and ops[1][0] == "delete" and (i2 - i1) >= 6:
        del_pre = d_strs[ops[0][1]:ops[0][2]]
        del_suf = d_strs[ops[1][1]:ops[1][2]]
        ai1, ai2 = i1, i2
        while ai1 > 0 and ai1 < len(d_strs) and d_strs[ai1 - 1] not in (";", "{", "}") and del_pre and d_strs[ai1 + len(del_pre) - 1] == d_strs[ai1 - 1]:
            ai1 -= 1
            del_pre = d_strs[ai1 : ai1 + len(del_pre)]
        while ai1 < len(d_strs) - len(del_pre) and d_strs[ai1 - 1] not in (";", "{", "}") and del_pre and d_strs[ai1] == d_strs[ai1 + len(del_pre)]:
            ai1 += 1
            del_pre = d_strs[ai1 : ai1 + len(del_pre)]
        if del_pre and del_pre[-1] == "{" and del_suf == ["}"] and ((ai2 - ai1) > 12 or (j2 - j1) > 20):
            return ai1, ai2, [UNWRAP_TOK]
    return _align_insert_to_stmt_bnd(d_strs, i1, i2, t_strs[j1:j2])


_EXEC_NO_SWAP_HEADS = frozenset(("if", "else", "for", "while", "do", "switch", "case", "default", "return", "goto"))


def to_exec_order(toks: list[str]) -> list[str]:
    """Losslessly rewrite top-level assignment `LHS = RHS ;` -> execution order `RHS => LHS ;` (matching ASM RHS-first order!)."""
    if len(toks) < 4 or toks[-1] != ";" or toks[0] in _EXEC_NO_SWAP_HEADS:
        return toks
    depth = 0
    eq_positions: list[int] = []
    for i, t in enumerate(toks[:-1]):
        if t in ("(", "[", "{"):
            depth += 1
        elif t in (")", "]", "}"):
            depth -= 1
            if depth < 0:
                return toks
        elif depth == 0:
            if t == ";":
                return toks  # multi-statement edit
            if t == "=":
                eq_positions.append(i)
    if depth != 0 or len(eq_positions) != 1:
        return toks
    eq_i = eq_positions[0]
    if eq_i == 0 or eq_i >= len(toks) - 2:
        return toks
    return toks[eq_i + 1 : -1] + [EXEC_ARROW_TOK] + toks[:eq_i] + [";"]


def from_exec_order(toks: list[str]) -> list[str]:
    """Exact deterministic inverse of `to_exec_order`: `RHS => LHS ;` -> `LHS = RHS ;`."""
    if EXEC_ARROW_TOK not in toks:
        return toks
    arr_i = toks.index(EXEC_ARROW_TOK)
    if toks[-1] == ";" and 0 < arr_i < len(toks) - 2:
        return toks[arr_i + 1 : -1] + ["="] + toks[:arr_i] + [";"]
    if toks[-1] != ";" and 0 < arr_i < len(toks) - 1:
        return toks[arr_i + 1 :] + ["="] + toks[:arr_i]
    return toks


def _needs_space(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a in ("(", "[", "->", ".", "!", "~") or b in (")", "]", ";", ",", "->", ".", "++", "--"):
        return False
    if b == "(" and a not in ("if", "while", "for", "switch", "return", "else"):
        return False
    return True


def join_c_tokens(toks: list[str]) -> str:
    if not toks:
        return ""
    out = [toks[0]]
    for t in toks[1:]:
        if _needs_space(out[-1], t):
            out.append(" ")
        out.append(t)
    return "".join(out)


def apply_span_edit(draft_src: str, dtoks: list[LexTok], start_i: int, end_i: int, repl_toks: list[str]) -> str:
    """Losslessly splice `repl_toks` in place of `dtoks[start_i:end_i]` inside `draft_src` (supports `<GAP>` tokens!)."""
    n = len(dtoks)
    start_i = max(0, min(n, start_i))
    end_i = max(start_i, min(n, end_i))
    repl_toks = [t for t in repl_toks if t != "<GAP>"]
    repl_str = join_c_tokens(repl_toks)

    if start_i == end_i:
        if start_i == 0:
            return repl_str + (" " if repl_str else "") + draft_src
        pos = dtoks[start_i - 1].end
        sep_l = "\n    " if dtoks[start_i - 1].text in (";", "{", "}", "<GAP>") else (" " if _needs_space(dtoks[start_i - 1].text, repl_toks[0] if repl_toks else "") else "")
        sep_r = " " if (start_i < n and repl_toks and _needs_space(repl_toks[-1], dtoks[start_i].text)) else ""
        return draft_src[:pos] + sep_l + repl_str + sep_r + draft_src[pos:]

    c_start = dtoks[start_i].start
    c_end = dtoks[end_i - 1].end
    if c_start == c_end:
        # Pure `<GAP>` replacement -> clean statement insertion at `c_start`!
        if not repl_str:
            return draft_src
        return draft_src[:c_start] + "\n    " + repl_str + draft_src[c_end:]
    # Nonlinear AST-Tree macro expansion: `<KEEP_SPAN>` splices untouched `draft_src[c_start:c_end]`!
    if KEEP_SPAN_TOK in repl_toks:
        k_idx = repl_toks.index(KEEP_SPAN_TOK)
        pre_s = join_c_tokens(repl_toks[:k_idx])
        suf_s = join_c_tokens(repl_toks[k_idx + 1:])
        mid_s = draft_src[c_start:c_end]
        out_mid = (pre_s + "\n    " if pre_s else "") + mid_s + ("\n    " + suf_s if suf_s else "")
        return draft_src[:c_start] + out_mid + draft_src[c_end:]
    # Nonlinear AST-Tree macro expansion: `<UNWRAP>` strips outer `ctrl (...) { ... }` preserving body verbatim!
    if repl_toks == [UNWRAP_TOK]:
        ob_i = next((k for k in range(start_i, end_i) if dtoks[k].text == "{"), -1)
        cb_i = next((k for k in range(end_i - 1, start_i - 1, -1) if dtoks[k].text == "}"), -1)
        if ob_i >= 0 and cb_i > ob_i:
            return draft_src[:c_start] + draft_src[dtoks[ob_i].end : dtoks[cb_i].start].strip("\n") + draft_src[c_end:]
        return draft_src
    if [tok.text for tok in dtoks[start_i:end_i]] == repl_toks:
        return draft_src
    # Preserve C token boundaries, including operator pairs and empty deletions.
    left, right = draft_src[:c_start], draft_src[c_end:]
    if left and not left[-1].isspace() and (repl_str or right):
        left += " "
    if repl_str and right and not right[0].isspace():
        right = " " + right
    return left + repl_str + right


# ------------------------------------------------------------------ 5. Empirical Relational Graph Builder (J, J^T J, J J^T, J^T r)

@dataclass
class RelJExample:
    # Input sequences
    tok_ids: list[int]          # [N] core vocab IDs (includes <ID_k> for alpha-invariant identifiers)
    tok_strs: list[str]         # [N] raw surface strings (for copy-pointer decoding!)
    stream_ids: list[int]       # [N] 0=SRC, 1=SCOPE, 2=ASM_KEEP, 3=ASM_DEL, 4=ASM_ADD
    num_feats: list[list[float]]  # [N, 16] numeric value features
    num_vals: list[int]         # [N] parsed integer value or -999999999 if non-numeric (for same_num!)
    group_ids: list[int]        # [N] statement/instruction group ID (for same_stmt!)
    src_score: list[float]      # [N] normalized (J^T r) score on SRC tokens, 0 elsewhere
    n_src: int                  # number of editable SRC tokens (0..n_src-1)
    n_scope: int                # number of SCOPE tokens (n_src..n_src+n_scope-1)
    # Sparse/dense relational matrices on [N, N]
    j_sa_edges: list[tuple[int, int, float]]
    # Local ID reverse map (for decoding <ID_k> back to exact surface identifier!)
    id_to_str: dict[int, str]
    # Window mapping back to full draft_src token list
    src_tok_offset: int
    full_dtoks: list[LexTok]
    # Optional ground-truth target (for training)
    gt_start: int = -1
    gt_end: int = -1
    gt_repl_vocab: list[int] | None = None    # vocab IDs (or -1 if copy-only)
    gt_repl_copy: list[int] | None = None     # input position in [0..N-1] (or -1 if not in input)
    cfg_edges: list[tuple[int, int]] | None = None  # direct branch/jump instruction -> target instruction token edges!
    cfg_reach_gids: list[tuple[int, int]] | None = None  # (insn_gid_u, insn_gid_v) on a common CFG execution path!
    cfg_ctrl_gids: list[tuple[int, int]] | None = None  # (branch_gid, body_gid) exact control dependence via post-dominance!
    cfg_defuse_gids: list[tuple[int, int]] | None = None  # (def_gid, use_gid) directional reaching definitions!
    asm_pos_ids: list[int] | None = None  # CFG branch-depth RoPE positions for ASM tokens (sibling branches share depth!)
    # Type & Width Graph (TFG) — 100% black-box from draft C headers + scope_text (zero target peeking!)
    tok_roles: list[int] | None = None      # [N] semantic role 0..11 (scalar/struct_ptr/array/field/func/type/lit/mem1/2/4/asm)
    tok_widths: list[int] | None = None     # [N] byte width 0,1,2,4,8 (links sb/lb<->u8/s8, sh/lh<->u16/s16, sw/lw<->s32/ptr)
    var_sids: list[int] | None = None       # [N] struct ID for STRUCT_PTR_VAR tokens (0 otherwise)
    fld_sids: list[int] | None = None       # [N] owner struct ID for STRUCT_FIELD/ARRAY_VAR tokens (0 otherwise)
    val_tids: list[int] | None = None       # [N] specific struct/ptr value type ID (for type_compat var/field <-> extern param!)
    val_tids2: list[int] | None = None      # [N] optional 2nd param type ID on FUNC_NAME tokens (0 otherwise)
    src_defuse_edges: list[tuple[int, int]] | None = None  # directed C (use_pos, def_pos) in SRC (0..n_src-1)!
    src_ctrl_edges: list[tuple[int, int]] | None = None    # directed C (body_pos, ctrl_kw_pos) in SRC (unified into Ch 9)!
    param_abi_edges: list[tuple[int, int]] | None = None   # bidirectional (param_pos, entry_abi_reg_pos) (Ch 17)!
    src_df_anom: list[tuple[int, int]] | None = None       # crisp (pos, kind) where kind 0=uninit_c_read, 1=dead_c_write!
    gt_vdiff_mask: list[int] | None = None                 # Training-only virtual-diff target (1=unexplained target_asm tok, 0=explained)
    alloc_tok_ids: list[int] | None = None                 # Register-allocation-aligned tok_ids for cross-stream Ch3/Ch6 (draft_reg -> target_reg!)
    cfg_role_edges: list[tuple[int, int, float]] | None = None  # Typed CFG roles: +1.0 backedge/continue, -1.0 epilogue/return, +0.5 loop-exit/break
    call_live_flags: list[int] | None = None               # [N] +1=call-crossing C var (prefers s0..s7), -1=short-lived C var (prefers t0..t9), 0=other
    tok_signed: list[int] | None = None                    # [N] +1=signed C type/var or signed ASM op, -1=unsigned C type/var or unsigned ASM op, 0=neutral
    cfg_defuse_rhs_gids: list[tuple[int, int]] | None = None  # (def_gid, use_gid) strictly on operand slot 1 (RHS) for non-commutative ops!
    gt_num_chars: list[list[int]] | None = None            # [T] char-ID seqs for numeric target tokens (trains <NUM> literal synthesizer!)
    func_arity: dict[str, int] | None = None
    var_reg_cooc_edges: list[tuple[int, int, float]] | None = None  # Hole Y: (src_var_pos, asm_reg_pos, jaccard) draft line-set alignment!
    # Optional training provenance, in the same order as stream-4 memory positions.
    added_target_origins: list[tuple[int, int]] | None = None


_ASM_STORE_OPS = frozenset(("sw", "sh", "sb", "sd", "swc1", "sdc1"))
_ASM_CALL_OPS = frozenset(("jal", "jalr", "bal"))
_ASM_TRACK_REGS = frozenset((
    "v0", "v1", "a0", "a1", "a2", "a3",
    "t0", "t1", "t2", "t3", "t4", "t5", "t6", "t7", "t8", "t9",
    "s0", "s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8",
    "f0", "f2", "f4", "f6", "f8", "f10", "f12", "f14", "f16", "f18", "f20",
))
_ASM_REG_TOK_RE = re.compile(r"\b[a-z][a-z0-9]{1,2}\b")

# Symbolic producer/consumer locations only. No bit value or entry state is inferred.
_SPECIAL_STATE = frozenset(("__hi__", "__lo__", "__fcc__", "__fp_round__"))
_FP_COMPARE = re.compile(r"c\.(?:f|un|eq|ueq|olt|ult|ole|ule|sf|ngle|seq|ngl|lt|nge|le|ngt)\.[sd]")
_FP_USES_ROUNDING = re.compile(r"(?:(?:add|sub|mul|div|sqrt)\.[sd]|cvt\.(?:[wl]\.[sd]|s\.[dwl]|d\.l))")
_STATE_GPRS = {reg for reg in _ASM_TRACK_REGS if not reg.startswith("f")} | {"at", "k0", "k1", "gp", "sp", "fp", "ra"}
_STATE_FPR = re.compile(r"f(?:[12]?[0-9]|3[01])")


def _implicit_state_operands(op, operands):
    """VR4300 HI/LO, COP1 condition, and current rounding-mode dependencies."""
    args = [s.strip().lower().lstrip("$") for s in operands.split(",")]
    def regs(operands):
        return {s for s in operands if s in _STATE_GPRS or _STATE_FPR.fullmatch(s)}

    first = regs(args[:1])
    if op in ("mult", "multu", "dmult", "dmultu", "div", "divu", "ddiv", "ddivu"):
        return {"__hi__", "__lo__"}, regs(args[-2:]), regs(args[-1:])
    if op in ("mflo", "mfhi"):
        return first, {"__" + op[2:] + "__"}, set()
    if op in ("mtlo", "mthi"):
        return {"__" + op[2:] + "__"}, first, set()
    if _FP_COMPARE.fullmatch(op):
        return {"__fcc__"}, regs(args), regs(args[-1:])
    if op in ("bc1f", "bc1t", "bc1fl", "bc1tl"):
        return set(), {"__fcc__"}, set()
    if op in ("ctc1", "cfc1"):
        fcsr = {"__fcc__", "__fp_round__"} if args[-1] in ("31", "f31", "c1_fcsr", "fcsr", "fcr31") else set()
        gpr = first & _STATE_GPRS
        return (fcsr, gpr, set()) if op == "ctc1" else (gpr, fcsr, set())
    if _FP_USES_ROUNDING.fullmatch(op):
        return first, regs(args[1:]) | {"__fp_round__"}, regs(args[2:3])
    return None

_TFG_PRIM_WIDTH = {
    "s8": 1, "u8": 1, "char": 1, "s16": 2, "u16": 2, "short": 2,
    "s32": 4, "u32": 4, "int": 4, "long": 4, "f32": 4, "float": 4,
    "s64": 8, "u64": 8, "f64": 8, "double": 8,
}
_TFG_ASM_MEM_W = {
    "lb": 1, "lbu": 1, "sb": 1,
    "lh": 2, "lhu": 2, "sh": 2,
    "lw": 4, "sw": 4, "lwc1": 4, "swc1": 4,
    "ld": 8, "sd": 8, "ldc1": 8, "sdc1": 8,
}
_TFG_C_KW = frozenset(C_KEYWORDS_AND_TYPES)
_TFG_SCOPE_FIELD_FULL_RE = re.compile(r"\+(\d+):([A-Za-z_][A-Za-z0-9_.]*)\(([^)]+)\)")
_TFG_PTR_DECL_RE = re.compile(r"\b(?:struct\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\*\s*([A-Za-z_][A-Za-z0-9_]*)")
_TFG_FNPTR_DECL_RE = re.compile(r"\(\s*\*\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*\(")
_TFG_SCALAR_DECL_RE = re.compile(r"\b(s8|u8|s16|u16|s32|u32|s64|u64|f32|f64|char|short|int|long|float|double)\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_TFG_ARR_DECL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\[")
_TFG_EXTERN_FN_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(([^;]*)\)")
_TFG_CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")


def _prototype_arities(scope: str) -> dict[str, int]:
    arities = {}
    section = ""
    for line in scope.splitlines():
        line = line.strip()
        if line.endswith(":"):
            section = line
            continue
        if section != "EXTERNS:":
            continue
        match = re.fullmatch(r"[^();=]+?\b([A-Za-z_]\w*)\s*\((.*)\)\s*;?", line)
        if not match:
            continue
        name, params = match.groups()
        params = params.strip()
        if not params or "..." in params:
            continue
        depth = commas = 0
        for ch in params:
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth -= 1
            elif ch == "," and depth == 0:
                commas += 1
        if depth == 0:
            arities[name] = 0 if params == "void" else 1 + commas
    return arities


def _extract_type_graph(
    draft_src: str, scope_text: str, tok_strs: list[str], stream_ids: list[int],
) -> tuple[list[int], list[int], list[int], list[int], list[int], list[int]]:
    """100% black-box Type & Width Graph (TFG) from draft_src + scope_text -> 6 compact int arrays for 1-op GPU rel mats!"""
    sid_map: dict[str, int] = {}
    tid_map: dict[str, int] = {}
    def _get_sid(tn: str) -> int:
        if tn not in sid_map:
            sid_map[tn] = len(sid_map) + 1
        return sid_map[tn]
    def _get_tid(tn: str) -> int:
        tn = re.sub(r"\b(?:struct|union|const|volatile|extern|static)\b", "", tn).replace(" ", "").strip()
        if not tn or tn in ("void", "int", "s32", "u32", "char", "s8", "u8", "s16", "u16"):
            return 0  # track struct / struct-pointer / void* types so type_compat links void* vars <-> void* callees!
        if tn not in tid_map:
            tid_map[tn] = len(tid_map) + 1
        return tid_map[tn]

    var_role: dict[str, int] = {}
    var_sid: dict[str, int] = {}
    var_width: dict[str, int] = {}
    var_tid: dict[str, int] = {}
    fld_role: dict[str, int] = {}
    field_owners: dict[str, set[int]] = {}
    child_sids: dict[tuple[int, str], int] = {}
    fld_width: dict[str, int] = {}
    fld_tid: dict[str, int] = {}
    member_types: dict[tuple[int, str], tuple[int, int, int]] = {}
    func_names: set[str] = set()
    func_tids: dict[str, list[int]] = {}
    type_names: set[str] = set(_TFG_PRIM_WIDTH.keys()) | {"void"}

    # 1. Parse STRUCTS: and EXTERNS: from scope_text
    if scope_text:
        for ln in scope_text.splitlines():
            ms = _SCOPE_LINE_RE.match(ln)
            if ms:
                header = ms.group(2).split()
                tname = header[0]
                sid = _get_sid(tname)
                type_names.add(tname)
                for decl in ms.group(1).split(","):
                    vn = decl.strip("&*[]")
                    # Older scope strings grouped all receivers as pointers.
                    role = 1 if decl.startswith("&") else 3 if decl.endswith("[]") else 2
                    var_role[vn] = role
                    var_sid[vn] = sid
                    var_width[vn] = (4 if role == 2 else int(header[1])
                                     if role == 1 and len(header) > 1 and header[1].isdigit() else 0)
                    var_tid[vn] = _get_tid(tname + {1:"", 2:"*", 3:"[]"}[role])
                for fm in _TFG_SCOPE_FIELD_FULL_RE.finditer(ms.group(3)):
                    fpath, ftype = fm.group(2), fm.group(3).strip()
                    is_arr = "[" in ftype
                    ft_base = re.sub(r"\b(?:struct|union|const|volatile)\b", "", ftype).split("[")[0].strip()
                    w = 4 if "*" in ft_base else _TFG_PRIM_WIDTH.get(ft_base, 0)
                    ftid = _get_tid(ft_base) if "*" in ft_base else 0
                    parts = fpath.split(".")
                    owner = sid
                    for index, name in enumerate(parts):
                        field_owners.setdefault(name, set()).add(owner)
                        fld_role.setdefault(name, 4)
                        if index < len(parts) - 1:
                            child = _get_sid(".".join([tname, *parts[:index + 1]]))
                            child_sids[owner, name] = child
                            owner = child
                    leaf = parts[-1]
                    fld_role[leaf] = 3 if is_arr else 4
                    member_types[owner, leaf] = (fld_role[leaf], w, ftid)
                    if w:
                        fld_width[leaf] = w
                    if ftid:
                        fld_tid[leaf] = ftid
                continue
            mf = _TFG_EXTERN_FN_RE.search(ln)
            if mf and "STRUCTS:" not in ln and "EXTERNS:" not in ln:
                fn = mf.group(1)
                if fn not in _TFG_C_KW:
                    func_names.add(fn)
                    ptids: list[int] = []
                    # Hole O fix: include callee return pointer type (e.g. `Ent *SpawnEntity(void)`) in `func_tids`!
                    ret_prefix = ln[:mf.start()].strip()
                    if "*" in ret_prefix:
                        rt = _get_tid(ret_prefix[:ret_prefix.rfind("*") + 1].strip())
                        if rt:
                            ptids.append(rt)
                    params_str = mf.group(2).strip()
                    if params_str and params_str != "void":
                        for p in params_str.split(","):
                            p = p.strip()
                            if "*" in p:
                                base_p = p[:p.rfind("*") + 1].strip()
                                pt = _get_tid(base_p)
                                if pt and pt not in ptids:
                                    ptids.append(pt)
                    if ptids:
                        func_tids[fn] = ptids[:2]

    # 2. Parse local/param declarations and calls in draft_src (include void*, s32*, u8*, AND fn-ptr locals!)
    _NON_TYPE_KWS = _TFG_C_KW - set(_TFG_PRIM_WIDTH.keys()) - {"void"}
    for m in _TFG_PTR_DECL_RE.finditer(draft_src):
        tn, vn = m.group(1), m.group(2)
        if tn not in _NON_TYPE_KWS and vn not in _TFG_C_KW:
            type_names.add(tn)
            var_role.setdefault(vn, 2)
            # Preserve exact pointee stride sizeof(*ptr) for primitive pointers (u8*->1, s16*->2, s32*->4, s64*->8)!
            var_width.setdefault(vn, _TFG_PRIM_WIDTH.get(tn, 4))
            pt = _get_tid(tn + "*")
            if pt:
                var_tid.setdefault(vn, pt)
    for m in _TFG_FNPTR_DECL_RE.finditer(draft_src):
        vn = m.group(1)
        if vn not in _TFG_C_KW:
            var_role.setdefault(vn, 2)
            var_width.setdefault(vn, 4)
    for m in _TFG_SCALAR_DECL_RE.finditer(draft_src):
        tn, vn = m.group(1), m.group(2)
        if vn not in _TFG_C_KW and vn not in var_role:
            var_role[vn] = 1  # SCALAR_VAR
            var_width[vn] = _TFG_PRIM_WIDTH.get(tn, 4)
    for m in _TFG_ARR_DECL_RE.finditer(draft_src):
        an = m.group(1)
        if an not in _TFG_C_KW and an not in var_sid:
            var_role.setdefault(an, 3)  # ARRAY_VAR
    for m in _TFG_CALL_RE.finditer(draft_src):
        fn = m.group(1)
        if fn not in _TFG_C_KW and fn not in var_role:
            func_names.add(fn)

    # 3. Assign per-token arrays [N]
    N = len(tok_strs)
    roles = [0] * N
    widths = [0] * N
    v_sids = [0] * N
    f_sids = [0] * N
    v_tids = [0] * N
    v_tids2 = [0] * N
    asm_set = frozenset(COMMON_ASM_TOKS)

    # Pair closing brackets with their own opening bracket in each input stream.
    bracket_stack = []
    subscript_base = {}
    for i, (s, st) in enumerate(zip(tok_strs, stream_ids)):
        if not i or stream_ids[i-1] != st:
            bracket_stack.clear()
        if s == "[":
            bracket_stack.append(i)
        elif s == "]" and bracket_stack:
            start = bracket_stack.pop()
            if start > 0 and stream_ids[start-1] == st:
                subscript_base[i] = subscript_base.get(start-1, start-1)

    for i, (s, st) in enumerate(zip(tok_strs, stream_ids)):
        if st >= 2:
            mw = _TFG_ASM_MEM_W.get(s, 0)
            if mw:
                roles[i] = 8 if mw == 1 else (9 if mw == 2 else 10)
                widths[i] = mw
            elif s in asm_set:
                roles[i] = 7 if s == "zero" else 11
            elif s in func_names:
                roles[i] = 5
                fts = func_tids.get(s)
                if fts:
                    v_tids[i] = fts[0]
                    if len(fts) > 1: v_tids2[i] = fts[1]
            elif s in var_role:
                roles[i] = var_role[s]
                v_sids[i] = var_sid.get(s, 0)
                widths[i] = var_width.get(s, 0)
                v_tids[i] = var_tid.get(s, 0)
            elif s in fld_role:
                roles[i] = fld_role[s]
                widths[i] = fld_width.get(s, 0)
                v_tids[i] = fld_tid.get(s, 0)
            elif parse_int_literal(s) is not None:
                roles[i] = 7
        else:
            prev_s = tok_strs[i - 1] if i > 0 else ""
            if (prev_s in ("->", ".") or (st == 1 and prev_s == ":")) and s not in _TFG_C_KW:
                roles[i] = fld_role.get(s, 4)
                widths[i] = fld_width.get(s, 0)
                v_tids[i] = fld_tid.get(s, 0)
            elif s in func_names:
                roles[i] = 5
                fts = func_tids.get(s)
                if fts:
                    v_tids[i] = fts[0]
                    if len(fts) > 1: v_tids2[i] = fts[1]
            elif s in type_names:
                roles[i] = 6
                widths[i] = _TFG_PRIM_WIDTH.get(s, 0)
                t_ptr = _get_tid(s + "*")
                if t_ptr:
                    v_tids[i] = t_ptr
            elif s in var_role:
                roles[i] = var_role[s]
                v_sids[i] = var_sid.get(s, 0)
                widths[i] = var_width.get(s, 0)
                v_tids[i] = var_tid.get(s, 0)
            elif s in fld_role:
                roles[i] = fld_role[s]
                widths[i] = fld_width.get(s, 0)
                v_tids[i] = fld_tid.get(s, 0)
            elif s in ("NULL", "true", "false") or parse_int_literal(s) is not None or s.startswith(('"', "'")):
                roles[i] = 7
        access = i >= 2 and tok_strs[i-1] in (".", "->") and stream_ids[i-2] == st
        if roles[i] in (3, 4) and s in field_owners and (access or s not in var_role):
            owners = field_owners[s]
            receiver = v_sids[subscript_base.get(i-2, i-2)] if access else 0
            owner = receiver if receiver in owners else (next(iter(owners)) if not receiver and len(owners) == 1 else 0)
            f_sids[i] = owner
            roles[i], widths[i], v_tids[i] = member_types.get((owner, s), (4, 0, 0))
            if owner:
                v_sids[i] = child_sids.get((owner, s), 0)
    return roles, widths, v_sids, f_sids, v_tids, v_tids2


_SCOPE_DECL = r"[&*]?[A-Za-z_]\w*(?:\[\])?"
_SCOPE_LINE_RE = re.compile(rf"^\s*({_SCOPE_DECL}(?:,{_SCOPE_DECL})*)\s*\(([^)]+)\)\s*:\s*(.+)$")
_SCOPE_FIELD_RE = re.compile(r"\+(\d+):([A-Za-z_][A-Za-z0-9_.]*)\(")
_ASM_LDST_RE = re.compile(r"\b(?:lw|sw|lh|lhu|sh|lb|lbu|sb|lwc1|swc1)\s+[a-z0-9]+,\s*(-?\d+)\(([a-z0-9]+)\)")
_ASM_MOVE_RE = re.compile(r"\bmove\s+([a-z0-9]+),\s*([a-z0-9]+)\b")
_ASM_CALL_SYM_RE = re.compile(r"\bjal\b[^;]*;\s*([A-Za-z_][A-Za-z0-9_]*)")
_C_CALL_ASSIGN_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_ASM_BRANCH_DELTA_RE = re.compile(
    r"\b(?:b|beq|bne|beqz|bnez|beql|bnel|beqzl|bnezl|bgez|bgtz|blez|bltz|bgezl|bgtzl|blezl|bltzl|bc1t|bc1f|bc1tl|bc1fl)\b.*?([+-]\d+)\b"
)
_ASM_UNCOND_JMP_RE = re.compile(r"\b(?:b|j|jr)\b")


def _annotate_asm_from_scope(scope_text: str, func_src: str, cur_asm: list[str], target_asm: list[str]) -> tuple[list[str], list[str]]:
    """100% black-box inline `(reg, offset) -> var->field` annotation directly from draft's `scope_text` + ABI."""
    if not scope_text or "STRUCTS:" not in scope_text:
        return cur_asm, target_asm
    # Parse `var1,var2 (TypeName): +off:field(type) ...`
    var_off_map: dict[str, dict[int, str]] = {}
    for ln in scope_text.splitlines():
        m = _SCOPE_LINE_RE.match(ln)
        if not m:
            continue
        vnames = [v.strip("&*[]") for v in m.group(1).split(",")]
        omap: dict[int, str] = {}
        for fm in _SCOPE_FIELD_RE.finditer(m.group(3)):
            off = int(fm.group(1))
            if off not in omap:
                omap[off] = fm.group(2)
        if omap:
            for vn in vnames:
                var_off_map[vn] = omap
    if not var_off_map:
        return cur_asm, target_asm

    # Both standalone scripts historically run with only their own directory on sys.path.
    from pathlib import Path
    import sys
    context_dir = str(Path(__file__).resolve().parents[1] / "gcc-realgame-20261204")
    if context_dir not in sys.path:
        sys.path.append(context_dir)
    from c_context import annotate_parameter_fields
    return (annotate_parameter_fields(func_src, cur_asm, var_off_map),
            annotate_parameter_fields(func_src, target_asm, var_off_map))


_RELOC_TEXT_JAL_RE = re.compile(r"\bjal\s+[0-9a-f]+\b")
_RELOC_TEXT_ADDIU_RE = re.compile(r"\baddiu\s+([a-z0-9]+),\s*([a-z0-9]+),\s*-?\d+\b")
_RELOC_TEXT_LDST_RE = re.compile(r"\b(lw|sw|lh|lhu|sh|lb|lbu|sb)\s+([a-z0-9]+),\s*-?\d+\(([a-z0-9]+)\)")


_REG_S_RE = re.compile(r"\bs[0-7]\b")
_REG_T_RE = re.compile(r"\bt[0-9]\b")
_REG_F_RE = re.compile(r"\bf(?:[0-9]|[12][0-9]|3[01])\b")
_REG_ALL_GPR_RE = re.compile(r"\b(?:s[0-8]|t[0-9]|a[0-3]|v[01]|fp)\b")
_REG_ALLOC_RE = re.compile(r"\b(?:s[0-8]|t[0-9]|a[0-3]|v[01]|f(?:[0-9]|[12][0-9]|3[01]))\b")
_SP_OFF_RE = re.compile(r"\b-?\d+\(sp\)")


def _infer_reg_alloc_map(cur_asm: list[str], target_asm: list[str]) -> dict[str, str]:
    """100% black-box `draft_reg -> target_reg` bijection inferred from aligned KEEP instructions."""
    if not cur_asm or not target_asm:
        return {}
    n_cur = [_norm_reloc_for_diff(x, canon_all_regs=True) for x in cur_asm]
    n_tgt = [_norm_reloc_for_diff(x, canon_all_regs=True) for x in target_asm]
    sm = difflib.SequenceMatcher(None, n_cur, n_tgt, autojunk=False)
    votes: dict[str, dict[str, int]] = {}
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "equal":
            continue
        for k in range(i2 - i1):
            rc = _REG_ALLOC_RE.findall(cur_asm[i1 + k].partition(";")[0])
            rt = _REG_ALLOC_RE.findall(target_asm[j1 + k].partition(";")[0])
            if len(rc) == len(rt):
                for a, b in zip(rc, rt):
                    d = votes.setdefault(a, {})
                    d[b] = d.get(b, 0) + 1
    # Strict majority 1-to-1 bijection (only remap when GCC genuinely reallocated a -> b != a!)
    cands: list[tuple[int, str, str]] = []
    for a, cnt in votes.items():
        tot = sum(cnt.values())
        b, c = max(cnt.items(), key=lambda kv: kv[1])
        if c >= 2 and c * 2 > tot and b != a:
            cands.append((c, a, b))
    cands.sort(reverse=True)
    rmap: dict[str, str] = {}
    used_t: set[str] = set()
    for _, a, b in cands:
        if a not in rmap and b not in used_t:
            rmap[a] = b
            used_t.add(b)
    return rmap


def _norm_reloc_for_diff(ln: str, canon_regs: bool = False, canon_all_regs: bool = False) -> str:
    """Normalize shifted ELF relocs (`.text`/`.rodata`/resolved syms), `sp` frame offsets, and optionally regs for alignment."""
    head, sep, tail = ln.partition(";")
    if sep:
        t_clean = tail.strip()
        if t_clean.startswith((".", '"')) or ("->" not in t_clean and "+" not in t_clean):
            head = _RELOC_TEXT_JAL_RE.sub("jal <REL>", head)
            head = _RELOC_TEXT_ADDIU_RE.sub(r"addiu \1, \2, <REL>", head)
            if t_clean.startswith("."):
                head = _RELOC_TEXT_LDST_RE.sub(r"\1 \2, <REL>(\3)", head)
    head = _SP_OFF_RE.sub("<SP>(sp)", head)
    if canon_all_regs:
        head = _REG_ALL_GPR_RE.sub("<R>", head)
        head = _REG_F_RE.sub("<F>", head)
    elif canon_regs:
        # Canonicalize saved/temp/float regs (preserve v0/v1 distinction & `; var->field` / `; callee` annotations!)
        head = _REG_S_RE.sub("<S>", head)
        head = _REG_T_RE.sub("<T>", head)
        head = _REG_F_RE.sub("<F>", head)
    return head + sep + tail


ASM_COPY_BAN = frozenset(COMMON_ASM_TOKS + FLOAT_AND_MIPS3_ASM_TOKS) - {"zero"}


def build_relj_example(
    draft_src: str,
    cur_asm: list[str],
    target_asm: list[str],
    line_to_asm: list[set[int]],
    scope_text: str = "",
    gt_edit: tuple[int, int, list[str]] | None = None,
    max_src_toks: int = 340,
    max_scope_toks: int = 288,
    max_asm_toks: int = 512,
    permute_rng: random.Random | None = None,
    exec_order: bool = True,
    zero_compiler: bool = False,
    implicit_cpu_state: bool = False,
    collect_added_origins: bool = False,
) -> RelJExample | None:
    """Build a universal, alpha-invariant Relational-J graph (supports zero_compiler=True: zero draft_asm/line_to_asm at inference!)."""
    raw_dtoks = lex_c(draft_src)
    if not raw_dtoks:
        return None
    # In zero_compiler mode, compute training-only virtual-diff labels from cur_asm (if supplied), then STRICTLY discard cur_asm & line_to_asm!
    vdiff_tgt_insns: set[int] | None = None
    if zero_compiler:
        if cur_asm:
            _sm_vd = difflib.SequenceMatcher(
                None,
                [_norm_reloc_for_diff(x, canon_regs=True) for x in cur_asm],
                [_norm_reloc_for_diff(x, canon_regs=True) for x in target_asm],
                autojunk=False,
            )
            _ops_vd = _sm_vd.get_opcodes()
            if all(tag == "equal" for tag, *_ in _ops_vd):
                _sm_vd = difflib.SequenceMatcher(
                    None,
                    [_norm_reloc_for_diff(x, canon_regs=False) for x in cur_asm],
                    [_norm_reloc_for_diff(x, canon_regs=False) for x in target_asm],
                    autojunk=False,
                )
                _ops_vd = _sm_vd.get_opcodes()
            vdiff_tgt_insns = set()
            for _tag, _i1, _i2, _j1, _j2 in _ops_vd:
                if _tag != "equal":
                    vdiff_tgt_insns.update(range(_j1, _j2))
        cur_asm = []
        line_to_asm = []
    # Infer black-box register-allocation bijection `draft_reg -> target_reg` from aligned KEEP instructions!
    reg_alloc_map = _infer_reg_alloc_map(cur_asm, target_asm) if (cur_asm and target_asm) else {}
    # Inline black-box `(reg, offset) -> var->field` annotations on ASM load/store instructions!
    cur_asm, target_asm = _annotate_asm_from_scope(scope_text, draft_src, cur_asm, target_asm)

    # Build reverse map cur_asm_idx -> set of source lines owning it
    asm_to_lines: dict[int, set[int]] = {}
    n_lines = max(len(line_to_asm), (raw_dtoks[-1].line + 1) if raw_dtoks else 1)
    for li in range(min(n_lines, len(line_to_asm))):
        for ai in line_to_asm[li]:
            asm_to_lines.setdefault(ai, set()).add(li)

    # 1. 3-tier register-alpha-invariant & `.text`-shift-invariant diffing:
    #    - Tier 1 (`s/t/f` canonicalized) for clean diffs;
    #    - Auto-escalates to Tier 0 (all GPRs `a/v/t/s` -> `<R>`) when register-allocator cascades explode the diff;
    #    - Falls back to raw reloc-norm diff if only register names changed!
    sm = difflib.SequenceMatcher(
        None,
        [_norm_reloc_for_diff(x, canon_regs=True) for x in cur_asm],
        [_norm_reloc_for_diff(x, canon_regs=True) for x in target_asm],
        autojunk=False,
    )
    opcodes = sm.get_opcodes()
    used_all_regs = False
    if cur_asm and target_asm:
        n_chg = sum((i2 - i1) + (j2 - j1) for tag, i1, i2, j1, j2 in opcodes if tag != "equal")
        if n_chg > max(10, int(0.25 * (len(cur_asm) + len(target_asm)))):
            sm0 = difflib.SequenceMatcher(
                None,
                [_norm_reloc_for_diff(x, canon_all_regs=True) for x in cur_asm],
                [_norm_reloc_for_diff(x, canon_all_regs=True) for x in target_asm],
                autojunk=False,
            )
            ops0 = sm0.get_opcodes()
            n_chg0 = sum((i2 - i1) + (j2 - j1) for tag, i1, i2, j1, j2 in ops0 if tag != "equal")
            if 0 < n_chg0 < int(0.75 * n_chg):
                opcodes = ops0
                used_all_regs = True
    if all(tag == "equal" for tag, *_ in opcodes):
        sm = difflib.SequenceMatcher(
            None,
            [_norm_reloc_for_diff(x, canon_regs=False) for x in cur_asm],
            [_norm_reloc_for_diff(x, canon_regs=False) for x in target_asm],
            autojunk=False,
        )
        opcodes = sm.get_opcodes()
    chg_cur: set[int] = set()
    # Each asm entry: (stream_id: 2=KEEP/3=DEL/4=ADD, cur_asm_idx_or_-1, line_str, add_attach_mode, attach_info)
    # add_attach_mode: 0=none, 1=replace_lines (tuple of lines), 2=gap_slots (tuple of gap_uids), 3=both (lines, guids)
    asm_entries: list[tuple[int, int, str, int, object]] = []
    asm_entry_tgt_ai: list[int] = []  # target_asm index for ADD entries (-1 for KEEP/DEL)
    tgt_to_cur: dict[int, int] = {}
    cur_to_tgt: dict[int, int] = {}
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            for d in range(i2 - i1):
                tgt_to_cur[j1 + d] = i1 + d
                cur_to_tgt[i1 + d] = j1 + d
    # Precompute target_asm incoming branch map so `<GAP>` placement respects CFG merge points vs inside-branch blocks!
    tgt_in_branches: dict[int, list[int]] = {}
    for tk, t_ln in enumerate(target_asm):
        mb = _ASM_BRANCH_DELTA_RE.search(t_ln)
        if mb:
            dst_tk = tk + int(mb.group(1)) // 4
            if 0 <= dst_tk < len(target_asm):
                tgt_in_branches.setdefault(dst_tk, []).append(tk)
    # Precompute closing-brace line set on `raw_dtoks` so merge-point hunks prefer `<GAP>` after `}`!
    close_brace_lines: set[int] = set()
    _bd_tmp = 0
    for _ri, _t in enumerate(raw_dtoks):
        if _t.text == "{":
            _bd_tmp += 1
        elif _t.text == "}":
            _bd_tmp = max(0, _bd_tmp - 1)
            if _bd_tmp >= 1:
                close_brace_lines.add(_t.line)
    # Map source line -> list of (gap_uid, truthful_gap_score)
    gaps_at_line: dict[int, list[tuple[int, float]]] = {}
    next_gap_uid = 0

    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue
        chg_cur.update(range(i1, i2))
        if i1 == i2:
            if i1 < len(cur_asm): chg_cur.add(i1)
            if i1 > 0: chg_cur.add(i1 - 1)

    def _insn_defs_uses(ln_str: str) -> tuple[set[str], set[str]]:
        head = ln_str.partition(";")[0].strip()
        op = head.split(None, 1)[0] if head else ""
        if implicit_cpu_state:
            special = _implicit_state_operands(op, head[len(op):])
            if special is not None:
                return special[:2]
        regs = [r for r in _ASM_REG_TOK_RE.findall(head[len(op):]) if r in _ASM_TRACK_REGS]
        if op in _ASM_STORE_OPS or bool(_ASM_BRANCH_DELTA_RE.search(head)):
            return set(), set(regs)
        if op in _ASM_CALL_OPS:
            return {"v0", "v1"}, {"a0", "a1", "a2", "a3"}
        if regs:
            return {regs[0]}, set(regs[1:])
        return set(), set()

    seen_cur_ctx: set[int] = set()
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue
        # Adaptive dependency-driven KEEP context: pull in nearest reaching-definition KEEP insns (up to 16 insns back)
        # for every register read inside this hunk, so orphan regs (e.g. `v0 = lightleft`) get direct `def_use -> J_SA` links!
        hunk_uses: set[str] = set()
        hunk_defs: set[str] = set()
        for k in range(i1, i2):
            _d, _u = _insn_defs_uses(cur_asm[k])
            hunk_uses.update(_u - hunk_defs); hunk_defs.update(_d)
        hunk_defs_t: set[str] = set()
        for k in range(j1, j2):
            _d, _u = _insn_defs_uses(target_asm[k])
            hunk_uses.update(_u - hunk_defs_t); hunk_defs_t.update(_d)
        needed_regs = set(hunk_uses)
        dep_keeps: list[int] = []
        for bk in range(i1 - 1, max(-1, i1 - 17), -1):
            if not needed_regs or len(dep_keeps) >= 3:
                break
            _bd, _ = _insn_defs_uses(cur_asm[bk])
            if implicit_cpu_state and bk > 0:
                prev_op = cur_asm[bk - 1].split(None, 1)
                if prev_op and prev_op[0] in _ASM_CALL_OPS:
                    needed_regs.difference_update(_SPECIAL_STATE)
            hit = _bd & needed_regs
            if hit:
                if bk not in seen_cur_ctx and bk not in chg_cur:
                    dep_keeps.append(bk)
                needed_regs -= hit
        pre_keeps = sorted(set(dep_keeps) | set(range(max(0, i1 - 1), i1)))
        for k in pre_keeps:
            if k not in seen_cur_ctx:
                seen_cur_ctx.add(k)
                asm_entries.append((2, k, cur_asm[k], 0, None))
                asm_entry_tgt_ai.append(-1)
        # Demote moved-but-identical (up to reg-alpha!) instructions inside a replace hunk from (DEL, ADD) -> KEEP!
        moved_cur: set[int] = set()
        moved_tgt: set[int] = set()
        if tag == "replace" and (i2 - i1) >= 2 and (j2 - j1) >= 2:
            tgt_by_ln: dict[str, list[int]] = {}
            for tj in range(j1, j2):
                k_t = _norm_reloc_for_diff(target_asm[tj], canon_regs=True, canon_all_regs=used_all_regs)
                tgt_by_ln.setdefault(k_t, []).append(tj)
            for ci in range(i1, i2):
                k_c = _norm_reloc_for_diff(cur_asm[ci], canon_regs=True, canon_all_regs=used_all_regs)
                cand_t = tgt_by_ln.get(k_c)
                if cand_t:
                    tj = cand_t.pop(0)
                    moved_cur.add(ci)
                    moved_tgt.add(tj)
                    tgt_to_cur[tj] = ci
                    cur_to_tgt[ci] = tj
                    asm_entries.append((2, ci, cur_asm[ci], 0, None))
                    asm_entry_tgt_ai.append(-1)
        for k in range(i1, i2):
            if k in moved_cur:
                continue
            asm_entries.append((3, k, cur_asm[k], 0, None))
            asm_entry_tgt_ai.append(-1)
        if j2 > j1:
            n_del = i2 - i1
            n_ins = j2 - j1
            n_net_add = n_ins - n_del
            rep_lines: set[int] = set()
            if tag == "replace":
                for k in range(i1, i2):
                    rep_lines.update(asm_to_lines.get(k, ()))
            attach_t = tuple(sorted(rep_lines))

            if n_net_add > 0:
                # CFG-aware bracketing candidate lines: check fallthrough + incoming branch predecessors!
                has_fallthrough = True
                if i1 >= 2 and _ASM_UNCOND_JMP_RE.search(cur_asm[i1 - 2]):
                    has_fallthrough = False
                lb: set[int] = set()
                if has_fallthrough:
                    lb = set(asm_to_lines.get(i1 - 1, ())) | set(asm_to_lines.get(i1 - 2, ()))
                # Check if any branch from BEFORE `j1` jumps into `[j1, j2)` -> true CFG merge point (after `}`)!
                in_br_srcs: list[int] = []
                for tk in range(j1, j2):
                    for b_src in tgt_in_branches.get(tk, ()):
                        if b_src < j1:
                            in_br_srcs.append(b_src)
                is_merge_hunk = bool(in_br_srcs) and has_fallthrough
                for b_src in in_br_srcs:
                    if b_src in tgt_to_cur:
                        lb.update(asm_to_lines.get(tgt_to_cur[b_src], ()))
                la = set(asm_to_lines.get(i2, ())) | set(asm_to_lines.get(i2 + 1, ()))
                all_br = lb | la | rep_lines
                if all_br:
                    lo_l, hi_l = min(all_br), max(all_br)
                    if hi_l - lo_l <= 5:
                        cand_lines = list(range(max(0, lo_l - 1), hi_l + 1))
                    else:
                        cand_lines = sorted(all_br)[:5]
                else:
                    cand_lines = [0]
                # Keep at most 4 candidate lines (centered around anchor, preserving any closing-brace merge line!)
                if len(cand_lines) > 4:
                    if is_merge_hunk:
                        mb_ls = [cl for cl in cand_lines if cl in close_brace_lines]
                        rest_ls = [cl for cl in cand_lines if cl not in close_brace_lines]
                        cand_lines = sorted((mb_ls + rest_ls)[:4])
                    else:
                        cand_lines = cand_lines[:4]
                n_gaps_per_bnd = min(4, n_net_add)
                # Truthful score: pure insert (n_del==0) gets high score; 1-to-2 cmp replace gets low score!
                g_score = (n_net_add / (n_net_add + n_del + 1.0)) * (0.75 if tag == "replace" else 1.0)
                # Create `n_gaps_per_bnd` gap slots per candidate line, mapped 1-to-1 with `+` insns
                per_insn_guids: list[list[int]] = [[] for _ in range(n_ins)]
                has_merge_bnd = is_merge_hunk and any(cl in close_brace_lines for cl in cand_lines)
                for cl in cand_lines:
                    cl_score = g_score if (not has_merge_bnd or cl in close_brace_lines) else (0.4 * g_score)
                    if cl in gaps_at_line:
                        # Reuse existing gap slots on this line if already created by another hunk
                        existing_guids = [g for g, _ in gaps_at_line[cl]]
                        for idx_in_h in range(n_ins):
                            per_insn_guids[idx_in_h].append(existing_guids[min(idx_in_h, len(existing_guids) - 1)])
                        continue
                    cl_guids = []
                    for _ in range(n_gaps_per_bnd):
                        cl_guids.append(next_gap_uid)
                        gaps_at_line.setdefault(cl, []).append((next_gap_uid, cl_score))
                        next_gap_uid += 1
                    for idx_in_h in range(n_ins):
                        per_insn_guids[idx_in_h].append(cl_guids[min(idx_in_h, n_gaps_per_bnd - 1)])
                for idx_in_h, k in enumerate(range(j1, j2)):
                    if k in moved_tgt:
                        continue
                    g_tup = tuple(per_insn_guids[idx_in_h])
                    if tag == "replace":
                        asm_entries.append((4, -1, target_asm[k], 3, (attach_t, g_tup)))
                    else:
                        asm_entries.append((4, -1, target_asm[k], 2, g_tup))
                    asm_entry_tgt_ai.append(k)
            else:
                for k in range(j1, j2):
                    if k in moved_tgt:
                        continue
                    asm_entries.append((4, -1, target_asm[k], 1, attach_t))
                    asm_entry_tgt_ai.append(k)
        for k in range(i2, min(len(cur_asm), i2 + 1)):
            if k not in seen_cur_ctx:
                seen_cur_ctx.add(k)
                asm_entries.append((2, k, cur_asm[k], 0, None))
                asm_entry_tgt_ai.append(-1)

    # 1b. Zero-<GAP> boundary attachment: attach `+`-hunk J_SA & CFG scores directly to existing `;`, `{`, `}` boundary tokens!
    last_bnd_on_line: dict[int, int] = {}
    bdepth = 0
    for ri, t in enumerate(raw_dtoks):
        if t.text == "{":
            bdepth += 1
        elif t.text == "}":
            bdepth = max(0, bdepth - 1)
        if t.text in (";", "{", "}") and ri < len(raw_dtoks) - 1 and bdepth >= 1:
            last_bnd_on_line[t.line] = ri
    bnd_gaps: dict[int, list[tuple[int, float]]] = {}
    all_bnds = sorted(last_bnd_on_line.values())
    for al, g_items in gaps_at_line.items():
        if al in last_bnd_on_line:
            ri = last_bnd_on_line[al]
        else:
            cand = [b for b in all_bnds if raw_dtoks[b].line <= al]
            ri = cand[-1] if cand else (all_bnds[0] if all_bnds else -1)
        if ri >= 0:
            bnd_gaps.setdefault(ri, []).extend(g_items)
        # Universal DCE-gap J_SA propagation: if immediately following lines were dead-code-eliminated
        # by GCC -O2 (line_to_asm == empty, e.g. an entire dead `if` block), propagate J_SA across the uncovered gap!
        al2 = al + 1
        while al2 < n_lines and (al2 >= len(line_to_asm) or not line_to_asm[al2]):
            if al2 in last_bnd_on_line:
                ri2 = last_bnd_on_line[al2]
                if ri2 != ri:
                    bnd_gaps.setdefault(ri2, []).extend((g, gsc * 0.85) for g, gsc in g_items)
            al2 += 1

    # Zero fake <GAP> tokens -> zero SRC RoPE position shift, shorter O(N^2) sequences, 100% uniform len=0 insert path!
    full_dtoks: list[LexTok] = raw_dtoks
    if zero_compiler:
        full_gap_uids = [() for _ in range(len(raw_dtoks))]
        full_gap_scores = [0.0 for _ in range(len(raw_dtoks))]
    else:
        full_gap_uids = [
            tuple(g for g, _ in bnd_gaps[ri]) if ri in bnd_gaps else () for ri in range(len(raw_dtoks))
        ]
        full_gap_scores = [
            max((gsc for _, gsc in bnd_gaps[ri]), default=0.0) if ri in bnd_gaps else 0.0 for ri in range(len(raw_dtoks))
        ]

    # 2. Compute line-level (J^T r) score to focus source window if > max_src_toks
    line_scores = [0.0] * n_lines
    for li in range(min(n_lines, len(line_to_asm))):
        js = line_to_asm[li]
        if js:
            ov = len(js & chg_cur)
            if ov > 0:
                line_scores[li] = (2.0 * ov) / (len(js) + max(1, len(chg_cur)))

    if len(full_dtoks) <= max_src_toks:
        src_off = 0
        src_toks = full_dtoks
        src_guids = full_gap_uids
        src_gscores = full_gap_scores
    else:
        best_tok = max(
            range(len(full_dtoks)),
            key=lambda idx: max(full_gap_scores[idx], line_scores[full_dtoks[idx].line] if full_dtoks[idx].line < n_lines else 0.0),
        )
        src_off = max(0, min(len(full_dtoks) - max_src_toks, best_tok - max_src_toks // 2))
        src_toks = full_dtoks[src_off:src_off + max_src_toks]
        src_guids = full_gap_uids[src_off:src_off + max_src_toks]
        src_gscores = full_gap_scores[src_off:src_off + max_src_toks]

    # 3. Lex scope tokens (compact, capped)
    scope_body, _, name_bank = scope_text.partition("DECL_NAMES: ")
    scope_lex = lex_c(scope_body)[:max_scope_toks] if scope_body else []
    if name_bank and max_scope_toks:
        budget = min(32, max(1, max_scope_toks // 3))
        candidates = list(dict.fromkeys(name_bank.splitlines()[0].split()))[:64]
        reserved = []
        for name in candidates:
            if len(reserved) == budget:
                break
            keep = max_scope_toks - len(reserved) - 1
            if name.isidentifier() and all(t.text != name for t in scope_lex[:keep]):
                reserved.append(LexTok(name, 0, len(name), 0))
        scope_lex = scope_lex[:max_scope_toks - len(reserved)] + reserved

    # 3b. Reorder `asm_entries` strictly by CFG computation depth instead of grouping by diff type (DEL block then ADD block)!
    if len(asm_entries) > 1:
        _c2i: dict[int, int] = {}
        _t2i: dict[int, int] = {}
        for _idx, (_st, _cai, _, _, _) in enumerate(asm_entries):
            if _cai >= 0:
                _c2i[_cai] = _idx
            elif asm_entry_tgt_ai[_idx] >= 0:
                _t2i[asm_entry_tgt_ai[_idx]] = _idx
        _adj: list[list[int]] = [[] for _ in range(len(asm_entries))]
        _ind = [0] * len(asm_entries)
        for _idx, (_st, _cai, _ln, _, _) in enumerate(asm_entries):
            _unc = bool(_ASM_UNCOND_JMP_RE.search(_ln)) and not bool(_ASM_BRANCH_DELTA_RE.search(_ln))
            _nxts: list[int] = []
            if _cai >= 0:
                if not _unc:
                    _n1 = _c2i.get(_cai + 1)
                    if _n1 is not None: _nxts.append(_n1)
                    if _st == 2 and _cai in cur_to_tgt:
                        _n2 = _t2i.get(cur_to_tgt[_cai] + 1)
                        if _n2 is not None and _n2 not in _nxts: _nxts.append(_n2)
            else:
                _tai = asm_entry_tgt_ai[_idx]
                if _tai >= 0 and not _unc:
                    _n1 = _t2i.get(_tai + 1)
                    if _n1 is None and (_tai + 1) in tgt_to_cur:
                        _n1 = _c2i.get(tgt_to_cur[_tai + 1])
                    if _n1 is not None: _nxts.append(_n1)
            _mb = _ASM_BRANCH_DELTA_RE.search(_ln)
            if _mb:
                _di = int(_mb.group(1)) // 4
                if _cai >= 0:
                    _d1 = _c2i.get(_cai + _di)
                    if _d1 is not None and _d1 not in _nxts: _nxts.append(_d1)
                    if _st == 2 and _cai in cur_to_tgt:
                        _d2 = _t2i.get(cur_to_tgt[_cai] + _di)
                        if _d2 is not None and _d2 not in _nxts: _nxts.append(_d2)
                else:
                    _tai = asm_entry_tgt_ai[_idx]
                    if _tai >= 0:
                        _dt = _tai + _di
                        _d1 = _t2i.get(_dt)
                        if _d1 is None and _dt in tgt_to_cur:
                            _d1 = _c2i.get(tgt_to_cur[_dt])
                        if _d1 is not None and _d1 not in _nxts: _nxts.append(_d1)
            for _v in _nxts:
                if _v != _idx:
                    _adj[_idx].append(_v)
                    _ind[_v] += 1
        _roots = [i for i in range(len(asm_entries)) if _ind[i] == 0] or [0]
        _dep = [-1] * len(asm_entries)
        _q = list(_roots)
        for _r in _roots: _dep[_r] = 0
        _qi = 0
        while _qi < len(_q):
            _u = _q[_qi]; _qi += 1
            for _v in _adj[_u]:
                if _dep[_v] < 0:
                    _dep[_v] = _dep[_u] + 1
                    _q.append(_v)
        # Keep chronological hunk order as outer key across disconnected hunks, and computation depth within each hunk!
        _comp_id = [-1] * len(asm_entries)
        _cid = 0
        for _i in range(len(asm_entries)):
            if _comp_id[_i] >= 0:
                continue
            # Undirected BFS to tag connected hunk component
            _stk = [_i]; _comp_id[_i] = _cid
            while _stk:
                _u = _stk.pop()
                for _v in _adj[_u]:
                    if _comp_id[_v] < 0:
                        _comp_id[_v] = _cid; _stk.append(_v)
            _cid += 1
        _comp_min = {}
        for _i, _c in enumerate(_comp_id):
            if _c not in _comp_min: _comp_min[_c] = _i
        _order = sorted(
            range(len(asm_entries)),
            key=lambda i: (_comp_min[_comp_id[i]], _dep[i] if _dep[i] >= 0 else i, asm_entries[i][0], i),
        )
        asm_entries = [asm_entries[i] for i in _order]
        asm_entry_tgt_ai = [asm_entry_tgt_ai[i] for i in _order]

    # 4. OLED ASM budgeting: ALWAYS keep all ADD/DEL entries ON first; fill remaining budget with KEEP entries!
    lexed_entries = [lex_asm_line(ln) for (_, _, ln, _, _) in asm_entries]
    total_asm_t = sum(len(x) for x in lexed_entries)
    keep_entry_mask = [True] * len(asm_entries)
    if total_asm_t > max_asm_toks:
        # Hole U fix: Prioritize KEEP entries closest to ADD/DEL diff hunks (never drop adjacent context!)
        diff_idxs = [i for i, e in enumerate(asm_entries) if e[0] != 2]
        diff_t = sum(len(lexed_entries[i]) for i in diff_idxs)
        rem_keep = max(0, max_asm_toks - diff_t)
        keep_idxs = [i for i, e in enumerate(asm_entries) if e[0] == 2]
        if diff_idxs:
            keep_idxs.sort(key=lambda i: (min(abs(i - d) for d in diff_idxs), i))
        used_k = 0
        for i in keep_idxs:
            lt = len(lexed_entries[i])
            if used_k + lt <= rem_keep:
                used_k += lt
            else:
                keep_entry_mask[i] = False
    asm_toks: list[tuple[str, int, int, int, int, object]] = []
    for insn_gid, (st_id, cur_ai, ln, amode, ainfo) in enumerate(asm_entries):
        if not keep_entry_mask[insn_gid]:
            continue
        for t in lexed_entries[insn_gid]:
            if len(asm_toks) >= max_asm_toks and st_id == 2:
                break
            asm_toks.append((t, st_id, cur_ai, insn_gid, amode, ainfo))

    # 5. Assign C-namespace-qualified alpha-invariant local IDs (`(is_member, name)` -> `<ID_0>..<ID_127>`)!
    # Closes Hole L: `ent->flags |= flags;` gives ordinary var `flags` and member `->flags` distinct `<ID_k>`!
    n_src = len(src_toks)
    n_scope = len(scope_lex)
    n_asm = len(asm_toks)
    tok_strs = [t.text for t in src_toks] + [t.text for t in scope_lex] + [t[0] for t in asm_toks]
    stream_ids = [0] * n_src + [1] * n_scope + [t[1] for t in asm_toks]
    tok_is_mem: list[bool] = [False] * len(tok_strs)
    for _ti, (_ts, _st) in enumerate(zip(tok_strs, stream_ids)):
        if _ti > 0:
            _prev = tok_strs[_ti - 1]
            if _prev in (".", "->"):
                tok_is_mem[_ti] = True
            elif _st == 1 and _prev == ":" and _ti >= 2 and parse_int_literal(tok_strs[_ti - 2]) is not None:
                tok_is_mem[_ti] = True

    unique_oov_keys: list[tuple[bool, str]] = []
    seen_oov: set[tuple[bool, str]] = set()
    for s, im in zip(tok_strs, tok_is_mem):
        if s not in TOK2ID and parse_int_literal(s) is None and parse_float_literal(s) is None and not (s.startswith(('"', "'"))):
            k_oov = (im, s)
            if k_oov not in seen_oov:
                seen_oov.add(k_oov)
                unique_oov_keys.append(k_oov)

    slots = list(range(MAX_LOCAL_IDS))
    if permute_rng is not None:
        permute_rng.shuffle(slots)
    str_to_local: dict[tuple[bool, str], int] = {}
    id_to_str: dict[int, str] = {}
    for k, (im, s) in enumerate(unique_oov_keys[:MAX_LOCAL_IDS]):
        vid = LOCAL_ID_BASE + slots[k]
        str_to_local[(im, s)] = vid
        id_to_str[vid] = s

    def _encode_tok(s: str, is_mem: bool = False) -> int:
        if s in TOK2ID:
            return TOK2ID[s]
        if (is_mem, s) in str_to_local:
            return str_to_local[(is_mem, s)]
        if (not is_mem, s) in str_to_local:
            return str_to_local[(not is_mem, s)]
        if parse_int_literal(s) is not None or parse_float_literal(s) is not None:
            return NUM_ID
        if s.startswith(('"', "'")):
            return STR_ID
        return UNK_ID

    tok_ids = [_encode_tok(s, im) for s, im in zip(tok_strs, tok_is_mem)]
    def _norm_num_str(s: str, st: int) -> str:
        if (st >= 2 and s == "zero") or s in ("NULL", "false"):
            return "0"
        if s == "true":
            return "1"
        return s
    num_feats = [num_feature_vec(_norm_num_str(s, st)) for s, st in zip(tok_strs, stream_ids)]
    _NO_NUM = -999999999
    def _safe_nv(s: str, st: int) -> int:
        if (st >= 2 and s == "zero") or s in ("NULL", "false"):
            return 0
        if s == "true":
            return 1
        v = parse_int_literal(s)
        if v is None:
            return _NO_NUM
        if v < -(1 << 60) or v > (1 << 60):
            return (v & 0x3FFFFFFFFFFFFFFF)
        return v
    num_vals = [_safe_nv(s, st) for s, st in zip(tok_strs, stream_ids)]
    # Hole A fix: Compose split-immediate `lui reg, HI` + `ori/addiu dst, reg, LO` into exact 32-bit value along ASM stream!
    def composed_immediates(sequence: list[str]) -> dict[int, int]:
        high = {}
        values = {}
        for idx, line in enumerate(sequence):
            code, _, annotation = line.partition(";")
            words = code.replace(",", " ").split()
            if not words:
                continue
            op = words[0]
            if op in _ASM_CALL_OPS or op.startswith(("b", "j")):
                high.clear()
            elif op == "lui" and len(words) == 3 and not annotation:
                imm = parse_int_literal(words[2])
                if imm is not None:
                    high[words[1]] = (imm & 0xffff) << 16
            elif op in ("ori", "addiu") and len(words) == 4:
                imm = parse_int_literal(words[3])
                if not annotation and imm is not None and words[2] in high:
                    low = imm & 0xffff
                    if op == "addiu" and low >= 0x8000:
                        low -= 0x10000
                    values[idx] = (high[words[2]] + low) & 0xffffffff
                high.pop(words[1], None)
            elif len(words) >= 2 and op not in _ASM_STORE_OPS:
                high.pop(words[1], None)
        return values

    # The graph may reorder instructions. Resolve definitions in each original program first.
    cur_values = composed_immediates(cur_asm)
    tgt_values = composed_immediates(target_asm)
    for pos, (literal, stream, cur_index, gid, _, _) in enumerate(asm_toks, start=n_src+n_scope):
        value = tgt_values.get(asm_entry_tgt_ai[gid]) if stream == 4 else cur_values.get(cur_index)
        if value is not None and parse_int_literal(literal) is not None:
            num_feats[pos] = num_feature_vec(hex(value))
            num_vals[pos] = value
    group_ids = (
        [t.line for t in src_toks]
        + [10000 + t.line for t in scope_lex]
        + [20000 + t[3] for t in asm_toks]
    )
    raw_scores = [
        max(gsc, line_scores[t.line] if t.line < n_lines else 0.0)
        for t, gsc in zip(src_toks, src_gscores)
    ]
    mx = max(raw_scores) if raw_scores else 0.0
    if mx > 0:
        raw_scores = [x / mx for x in raw_scores]
    src_score = raw_scores + [0.0] * (n_scope + n_asm)

    # 6. Build exact 1-to-1 empirical J_SA edges (including -O2 replace+add hunks & bracketing `<GAP>`s!)
    asm_by_cur_idx: dict[int, list[int]] = {}
    add_rep_by_line: dict[int, list[int]] = {}
    add_by_guid: dict[int, list[int]] = {}
    asm_base = n_src + n_scope
    for k, (_, _, cur_ai, _, amode, ainfo) in enumerate(asm_toks):
        aj = asm_base + k
        if cur_ai >= 0:
            asm_by_cur_idx.setdefault(cur_ai, []).append(aj)
        elif amode == 1 and ainfo:
            for li in ainfo:
                add_rep_by_line.setdefault(li, []).append(aj)
        elif amode == 2 and ainfo:
            for guid in ainfo:
                add_by_guid.setdefault(int(guid), []).append(aj)
        elif amode == 3 and ainfo:
            rep_ls, g_tup = ainfo
            for li in rep_ls:
                add_rep_by_line.setdefault(li, []).append(aj)
            for guid in g_tup:
                add_by_guid.setdefault(int(guid), []).append(aj)

    j_sa_edges: list[tuple[int, int, float]] = []
    for si, (t, guids) in enumerate(zip(src_toks, src_guids)):
        if t.line < len(line_to_asm):
            for ai in line_to_asm[t.line]:
                for aj in asm_by_cur_idx.get(ai, ()):
                    j_sa_edges.append((si, aj, 1.0))
        for aj in add_rep_by_line.get(t.line, ()):
            j_sa_edges.append((si, aj, 1.0))
        if guids:
            seen_aj: set[int] = set()
            for guid in guids:
                for aj in add_by_guid.get(guid, ()):
                    if aj not in seen_aj:
                        seen_aj.add(aj)
                        j_sa_edges.append((si, aj, 1.0))

    # 6b. Build exact CFG branch/jump-target edges between ASM instructions in the diff window!
    gid_to_tok_pos: dict[int, list[int]] = {}
    cur_ai_to_gid: dict[int, int] = {}
    tgt_ai_to_gid: dict[int, int] = {}
    for k, (_, _, cur_ai, insn_gid, _, _) in enumerate(asm_toks):
        gid_to_tok_pos.setdefault(insn_gid, []).append(asm_base + k)
        if cur_ai >= 0:
            cur_ai_to_gid[cur_ai] = insn_gid
        else:
            tai = asm_entry_tgt_ai[insn_gid]
            if tai >= 0:
                tgt_ai_to_gid[tai] = insn_gid
    cfg_edges: list[tuple[int, int]] = []
    cfg_role_edges: list[tuple[int, int, float]] = []
    # Precompute target_asm backward-branch spans so forward jumps exiting a loop are tagged as `break` (+0.5)!
    tgt_back_spans: list[tuple[int, int]] = []
    for _tk, _tln in enumerate(target_asm):
        _mb_b = _ASM_BRANCH_DELTA_RE.search(_tln)
        if _mb_b:
            _di_b = int(_mb_b.group(1)) // 4
            if _di_b < 0:
                tgt_back_spans.append((_tk + _di_b, _tk))
    # Build directed ASM CFG over active `insn_gid`s for:
    # 1) `cfg_edges` (direct branch -> target), 2) `cfg_reach_gids` (same_exec_path), 3) branch-depth `asm_pos_ids` (RoPE)!
    active_gids = sorted(gid_to_tok_pos.keys())
    cfg_adj: dict[int, list[int]] = {g: [] for g in active_gids}
    branch_taken_succ: dict[int, set[int]] = {}
    for idx_g, insn_gid in enumerate(active_gids):
        st_id, cur_ai, ln, _, _ = asm_entries[insn_gid]
        # Fallthrough edge(s): KEEP bridges BOTH the old (DEL) and new (ADD) timelines as a parallel diamond!
        # That gives DEL[k] and ADD[k] identical RoPE depth from KEEP[i1-1] while keeping DEL & ADD mutually exclusive!
        is_uncond = bool(_ASM_UNCOND_JMP_RE.search(ln)) and not bool(_ASM_BRANCH_DELTA_RE.search(ln))
        if cur_ai >= 0:
            if not is_uncond:
                nxt = cur_ai_to_gid.get(cur_ai + 1)
                if nxt is not None:
                    cfg_adj[insn_gid].append(nxt)
                if st_id == 2 and cur_ai in cur_to_tgt:
                    nxt_add = tgt_ai_to_gid.get(cur_to_tgt[cur_ai] + 1)
                    if nxt_add is not None and nxt_add not in cfg_adj[insn_gid]:
                        cfg_adj[insn_gid].append(nxt_add)
        else:
            tai = asm_entry_tgt_ai[insn_gid]
            if tai >= 0 and not is_uncond:
                nxt = tgt_ai_to_gid.get(tai + 1)
                if nxt is None and (tai + 1) in tgt_to_cur:
                    nxt = cur_ai_to_gid.get(tgt_to_cur[tai + 1])
                if nxt is not None:
                    cfg_adj[insn_gid].append(nxt)
        # Branch/jump target edge(s) (KEEP branches also resolve targets landing in ADD!)
        mb = _ASM_BRANCH_DELTA_RE.search(ln)
        if mb:
            delta_insns = int(mb.group(1)) // 4
            dst_gids: list[int] = []
            if cur_ai >= 0:
                d1 = cur_ai_to_gid.get(cur_ai + delta_insns)
                if d1 is not None:
                    dst_gids.append(d1)
                if st_id == 2 and cur_ai in cur_to_tgt:
                    d2 = tgt_ai_to_gid.get(cur_to_tgt[cur_ai] + delta_insns)
                    if d2 is not None and d2 not in dst_gids:
                        dst_gids.append(d2)
            else:
                tai = asm_entry_tgt_ai[insn_gid]
                if tai >= 0:
                    dst_t = tai + delta_insns
                    d1 = tgt_ai_to_gid.get(dst_t)
                    if d1 is None and dst_t in tgt_to_cur:
                        d1 = cur_ai_to_gid.get(tgt_to_cur[dst_t])
                    if d1 is not None:
                        dst_gids.append(d1)
            for dst_gid in dst_gids:
                if dst_gid != insn_gid and dst_gid in gid_to_tok_pos:
                    if dst_gid not in cfg_adj[insn_gid]:
                        cfg_adj[insn_gid].append(dst_gid)
                    branch_taken_succ.setdefault(insn_gid, set()).add(dst_gid)
                    # Classify static CFG branch role: +1.0 backward loop/continue, -1.0 epilogue/return, +0.5 loop-exit/break!
                    role_w = 0.0
                    if delta_insns < 0:
                        role_w = 1.0
                    else:
                        src_i = cur_ai if cur_ai >= 0 else asm_entry_tgt_ai[insn_gid]
                        tot_l = len(cur_asm) if cur_ai >= 0 else len(target_asm)
                        dst_i = src_i + delta_insns
                        if tot_l > 0 and dst_i >= tot_l - 5:
                            role_w = -1.0
                        elif any(lo <= src_i <= hi and dst_i > hi for lo, hi in tgt_back_spans):
                            role_w = 0.5
                    for sp in gid_to_tok_pos[insn_gid]:
                        for dp in gid_to_tok_pos[dst_gid]:
                            cfg_edges.append((sp, dp))
                            if role_w != 0.0:
                                cfg_role_edges.append((sp, dp, role_w))

    # Compute CFG reachability (`same_exec_path`: u reaches v) + shortest-path CFG depth for branch-depth RoPE!
    in_deg = {g: 0 for g in active_gids}
    for u, vs in cfg_adj.items():
        for v in vs:
            if v in in_deg:
                in_deg[v] += 1
    roots = [g for g in active_gids if in_deg[g] == 0] or (active_gids[:1] if active_gids else [])
    cfg_depth: dict[int, int] = {}
    q_bfs = list(roots)
    for r in roots:
        cfg_depth[r] = 0
    qi = 0
    while qi < len(q_bfs):
        u = q_bfs[qi]; qi += 1
        du = cfg_depth[u]
        for v in cfg_adj.get(u, ()):
            if v not in cfg_depth:
                cfg_depth[v] = du + 1
                q_bfs.append(v)
    for g in active_gids:
        if g not in cfg_depth:
            cfg_depth[g] = g

    cfg_reach_gids: list[tuple[int, int]] = []
    self_reach_gids: set[int] = set()
    for u in active_gids:
        vis: set[int] = set()
        stk = list(cfg_adj.get(u, ()))
        while stk:
            w = stk.pop()
            if w == u:
                self_reach_gids.add(u)
            if w not in vis:
                vis.add(w)
                if w != u:
                    cfg_reach_gids.append((u, w))
                stk.extend(cfg_adj.get(w, ()))

    # 6c. Signed Control Dependence via Post-Dominance (+1.0 fall-through arm, -1.0 taken arm; cap raised 96 -> 160!)
    cfg_ctrl_gids: list[tuple[int, int, float]] = []
    n_ag = len(active_gids)
    if 2 <= n_ag <= 160:
        g2bi = {g: i for i, g in enumerate(active_gids)}
        succ_bi = [[g2bi[v] for v in cfg_adj.get(g, ()) if v in g2bi] for g in active_gids]
        all_mask = (1 << n_ag) - 1
        pdom = [(1 << i) if not succ_bi[i] else all_mask for i in range(n_ag)]
        for _ in range(n_ag):
            changed = False
            for i in range(n_ag):
                if not succ_bi[i]:
                    continue
                inter = all_mask
                for sb in succ_bi[i]:
                    inter &= pdom[sb]
                npd = (1 << i) | inter
                if npd != pdom[i]:
                    pdom[i] = npd
                    changed = True
            if not changed:
                break
        for i in range(n_ag):
            if len(succ_bi[i]) < 2:
                continue
            gu = active_gids[i]
            taken_set = branch_taken_succ.get(gu, set())
            ft_pd = 0
            tk_pd = 0
            for sb in succ_bi[i]:
                if active_gids[sb] in taken_set:
                    tk_pd |= pdom[sb]
                else:
                    ft_pd |= pdom[sb]
            ft_mask = ft_pd & (~pdom[i])
            tk_mask = tk_pd & (~pdom[i]) & (~ft_mask)
            while ft_mask:
                lsb = ft_mask & -ft_mask
                w_bi = lsb.bit_length() - 1
                cfg_ctrl_gids.append((gu, active_gids[w_bi], 1.0))
                ft_mask ^= lsb
            while tk_mask:
                lsb = tk_mask & -tk_mask
                w_bi = lsb.bit_length() - 1
                cfg_ctrl_gids.append((gu, active_gids[w_bi], -1.0))
                tk_mask ^= lsb

    # 6d. Directional Reaching Definitions (`def -> use`) + Sub-Word Interval `mem:base:off:w` + Escape-Aware Call Kill + Slot-1 + Loop Self-Edges!
    cfg_defuse_gids: list[tuple[int, int]] = []
    cfg_defuse_rhs_gids: list[tuple[int, int]] = []
    r_in: dict[int, dict[str, set[int]]] = {}
    if 2 <= n_ag <= 160:
        g_defs: dict[int, set[str]] = {}
        g_uses: dict[int, set[str]] = {}
        g_uses_rhs: dict[int, set[str]] = {}
        g_is_call: dict[int, bool] = {}
        addr_taken_sp_offs: set[int] = set()
        _IMPLICIT_CC_WR = frozenset(("c.eq.s", "c.lt.s", "c.le.s", "c.eq.d", "c.lt.d", "c.le.d"))
        _IMPLICIT_CC_RD = frozenset(("bc1t", "bc1f", "bc1tl", "bc1fl"))
        _IMPLICIT_HILO_WR = frozenset(("mult", "multu", "div", "divu", "dmult", "dmultu", "ddiv", "ddivu"))
        _IMPLICIT_HILO_RD = frozenset(("mflo", "mfhi"))
        for g in active_gids:
            head = asm_entries[g][2].partition(";")[0].strip()
            op = head.split(None, 1)[0] if head else ""
            regs = [r for r in _ASM_REG_TOK_RE.findall(head[len(op):]) if r in _ASM_TRACK_REGS]
            m_mem = re.search(r"(-?\d+)\(([a-z0-9]+)\)", head)
            m_sp_add = re.search(r",\s*sp,\s*(-?\d+)", head) if op == "addiu" else None
            mw = _TFG_ASM_MEM_W.get(op, 4)
            g_is_call[g] = op in _ASM_CALL_OPS
            special = _implicit_state_operands(op, head[len(op):]) if implicit_cpu_state else None
            if special is not None:
                g_defs[g], g_uses[g], g_uses_rhs[g] = special
            elif op in _IMPLICIT_CC_WR:
                # Hole P fix: float compare reads BOTH regs and defines implicit `__cc__` (no false kill on regs[0]!)
                g_defs[g] = {"__cc__"}
                g_uses[g] = set(regs)
                g_uses_rhs[g] = {regs[1]} if len(regs) >= 2 else set()
            elif op in _IMPLICIT_HILO_WR:
                # Hole P fix: mult/div reads BOTH regs and defines implicit `__hilo__` (no false kill on regs[0]!)
                g_defs[g] = {"__hilo__"}
                g_uses[g] = set(regs)
                g_uses_rhs[g] = {regs[1]} if len(regs) >= 2 else set()
            elif op in _ASM_STORE_OPS or bool(_ASM_BRANCH_DELTA_RE.search(head)):
                g_defs[g] = {f"mem:{m_mem.group(2)}:{m_mem.group(1)}:{mw}"} if (op in _ASM_STORE_OPS and m_mem) else set()
                g_uses[g] = set(regs) | ({"__cc__"} if op in _IMPLICIT_CC_RD else set())
                g_uses_rhs[g] = {regs[1]} if len(regs) >= 2 else set()
            elif op in _ASM_CALL_OPS:
                g_defs[g] = {"v0", "v1"}
                g_uses[g] = {"a0", "a1", "a2", "a3"} | (set(regs) if op == "jalr" else set())
                g_uses_rhs[g] = set()
            elif regs:
                g_defs[g] = {regs[0]}
                g_uses[g] = set(regs[1:]) | ({"__hilo__"} if op in _IMPLICIT_HILO_RD else set())
                g_uses_rhs[g] = {regs[2]} if len(regs) >= 3 else set()
                if m_mem:
                    g_uses[g].add(f"mem:{m_mem.group(2)}:{m_mem.group(1)}:{mw}")
                elif m_sp_add:
                    sp_o = int(m_sp_add.group(1))
                    if regs[0] != "sp":
                        addr_taken_sp_offs.add(sp_o)
                    g_uses[g].add(f"mem:sp:{sp_o}:4")
                    g_defs[g].add(f"mem:sp:{sp_o}:4")
            else:
                g_defs[g] = set()
                g_uses[g] = set()
                g_uses_rhs[g] = set()
        preds_g: dict[int, list[int]] = {g: [] for g in active_gids}
        for u in active_gids:
            for v in cfg_adj.get(u, ()):
                if v in preds_g:
                    preds_g[v].append(u)
        # The call's delay slot runs before the unknown callee. It can consume
        # incoming state, but even a state write in that slot cannot establish
        # the state seen after the callee returns.
        call_slots = {v for g in active_gids if g_is_call[g] for v in cfg_adj[g]} if implicit_cpu_state else set()
        r_in: dict[int, dict[str, set[int]]] = {g: {} for g in active_gids}
        r_out: dict[int, dict[str, set[int]]] = {g: {} for g in active_gids}
        for _ in range(min(6, n_ag)):
            changed = False
            for g in active_gids:
                nin: dict[str, set[int]] = {}
                for p in preds_g[g]:
                    for rk, rset in r_out[p].items():
                        nin.setdefault(rk, set()).update(rset)
                killed_prefixes = tuple(f"mem:{d}:" for d in g_defs[g] if not d.startswith("mem:"))
                nout: dict[str, set[int]] = {}
                for rk, rset in nin.items():
                    if rk in g_defs[g]:
                        continue
                    if g in call_slots and rk in _SPECIAL_STATE:
                        continue
                    if killed_prefixes and rk.startswith(killed_prefixes):
                        continue
                    if g_is_call[g] and rk.startswith("mem:"):
                        if not rk.startswith("mem:sp:"):
                            continue
                        if addr_taken_sp_offs:
                            _, _, _so, _sw = rk.split(":")
                            _o1, _w1 = int(_so), int(_sw)
                            if any(_o1 < _ao + 4 and _ao < _o1 + _w1 for _ao in addr_taken_sp_offs):
                                continue
                    nout[rk] = set(rset)
                for d in g_defs[g]:
                    if g in call_slots and d in _SPECIAL_STATE:
                        continue
                    nout[d] = {g}
                if nout != r_out[g] or nin != r_in[g]:
                    r_in[g] = nin
                    r_out[g] = nout
                    changed = True
            if not changed:
                break
        # Hole Q2 fix: Pre-identify delay-slot defs for calls so delay-slot overwrites kill stale pre-call ghost edges!
        call_delay_defs: dict[int, tuple[int, set[str]]] = {}
        for g in active_gids:
            if not g_is_call[g]:
                continue
            _st_c, _cai_c, _, _, _ = asm_entries[g]
            _g_del = cur_ai_to_gid.get(_cai_c + 1) if _cai_c >= 0 else tgt_ai_to_gid.get(asm_entry_tgt_ai[g] + 1)
            if _g_del is not None and _g_del in g_defs:
                _ov = g_defs[_g_del] & g_uses[g]
                if _ov:
                    call_delay_defs[g] = (_g_del, _ov)
                    cfg_defuse_gids.append((_g_del, g))
        for g in active_gids:
            _killed_by_delay = call_delay_defs[g][1] if g in call_delay_defs else ()
            for ureg in g_uses[g]:
                if ureg in _killed_by_delay:
                    continue
                if ureg.startswith("mem:"):
                    # Hole M fix: interval-overlap match [o1, o1+w1) ∩ [o2, o2+w2) != ∅!
                    _, _ub, _uo, _uw = ureg.split(":")
                    _o2, _w2 = int(_uo), int(_uw)
                    _pfx = f"mem:{_ub}:"
                    for rk, dset in r_in[g].items():
                        if rk.startswith(_pfx):
                            _, _, _so, _sw = rk.split(":")
                            _o1, _w1 = int(_so), int(_sw)
                            if _o1 < _o2 + _w2 and _o2 < _o1 + _w1:
                                for dg in dset:
                                    if dg != g or g in self_reach_gids:
                                        cfg_defuse_gids.append((dg, g))
                else:
                    for dg in r_in[g].get(ureg, ()):
                        if dg != g or g in self_reach_gids:
                            cfg_defuse_gids.append((dg, g))
                            if ureg in g_uses_rhs[g]:
                                cfg_defuse_rhs_gids.append((dg, g))

    # Branch-depth RoPE positions for ASM tokens: sibling branches share identical depth from their branch condition!
    tok_off_in_gid: dict[int, int] = {}
    asm_pos_ids: list[int] = []
    for _, _, _, insn_gid, _, _ in asm_toks:
        off_i = tok_off_in_gid.get(insn_gid, 0)
        tok_off_in_gid[insn_gid] = off_i + 1
        asm_pos_ids.append(cfg_depth.get(insn_gid, insn_gid) * 8 + off_i)

    # 6e. Black-box Type & Width Graph (TFG) from draft_src + scope_text (zero target peeking!)
    tok_roles, tok_widths, var_sids, fld_sids, val_tids, val_tids2 = _extract_type_graph(
        draft_src, scope_text, tok_strs, stream_ids
    )

    # 6f. Branch-Aware Directed C Dataflow (Hole R fix: preserves BOTH then/else reaching defs at merge points!)
    _C_WRITE_OPS = frozenset(("=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", "++", "--"))
    _C_COMPOUND_OPS = frozenset(("+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", "++", "--"))
    src_defuse_edges: list[tuple[int, int]] = []
    src_df_anom: list[tuple[int, int]] = []  # (pos, 0=uninit_c_read | 1=dead_c_write)
    last_c_def: dict[str, set[int]] = {}
    def_was_read: dict[int, bool] = {}
    body_start = next((idx for idx in range(n_src) if tok_strs[idx] == "{"), n_src)
    # Function parameters in signature before first `{` are initialized defs! Also collect ABI param positions!
    sig_params: list[tuple[int, bool]] = []  # (tok_pos, is_float)
    for idx in range(body_start):
        s = tok_strs[idx]
        if tok_roles[idx] in (1, 2, 3) and s not in _TFG_C_KW:
            nxt = tok_strs[idx + 1] if idx + 1 < body_start else ""
            if nxt in (",", ")", "["):
                last_c_def[s] = {idx}
                def_was_read[idx] = False
                prv_t = tok_strs[idx - 1] if idx > 0 else ""
                sig_params.append((idx, prv_t in ("f32", "f64", "float", "double")))
    # Walk function body with brace-level branch join: reads link to ALL reaching writes/params!
    _c_brace_stk: list[tuple[dict[str, set[int]], dict[str, set[int]] | None]] = []
    _pending_else_then: dict[str, set[int]] | None = None
    for idx in range(body_start + 1, n_src):
        s = tok_strs[idx]
        if s == "{":
            _c_brace_stk.append(({k: set(v) for k, v in last_c_def.items()}, _pending_else_then))
            _pending_else_then = None
            continue
        if s == "}":
            if _c_brace_stk:
                _pre_d, _then_d = _c_brace_stk.pop()
                _nxt_b = tok_strs[idx + 1] if idx + 1 < n_src else ""
                if _nxt_b == "else":
                    # Hole R2 fix: union `_then_d` into `_pending_else_then` so 3-way `if / else if / else` chains preserve ALL arms!
                    _acc = {k: set(v) for k, v in last_c_def.items()}
                    if _then_d is not None:
                        for _tk, _tv in _then_d.items():
                            _acc.setdefault(_tk, set()).update(_tv)
                    _pending_else_then = _acc
                    last_c_def = _pre_d
                else:
                    _join_src = _then_d if _then_d is not None else _pre_d
                    for _jk, _jv in _join_src.items():
                        last_c_def.setdefault(_jk, set()).update(_jv)
            continue
        if tok_roles[idx] not in (1, 2, 3) or s in _TFG_C_KW:
            continue
        prv = tok_strs[idx - 1] if idx > 0 else ""
        nxt = tok_strs[idx + 1] if idx + 1 < n_src else ""
        if prv in ("->", "."):
            continue
        # Bare uninitialized declaration `Type var;` or `Type *var;` is allocation, NOT a value def!
        if nxt == ";" and (prv == "*" or (idx > 0 and tok_roles[idx - 1] == 6)):
            continue
        # Handle function-pointer initializer `void (*func_ptr)(s32) = ...;`
        is_fnptr_init = False
        if prv == "*" and nxt == ")":
            for la in range(idx + 2, min(n_src, idx + 10)):
                if tok_strs[la] == "=":
                    is_fnptr_init = True; break
                if tok_strs[la] == ";":
                    break
        is_addr = (prv == "&")
        is_w = is_fnptr_init or (nxt in _C_WRITE_OPS) or (prv in ("++", "--"))
        is_r = (not is_w) or (nxt in _C_COMPOUND_OPS) or (prv in ("++", "--"))
        if is_r:
            if s in last_c_def and last_c_def[s]:
                for d_pos in last_c_def[s]:
                    src_defuse_edges.append((idx, d_pos))
                    def_was_read[d_pos] = True
            elif not is_addr:
                src_df_anom.append((idx, 0))  # crisp uninitialized C read!
        if is_w or is_addr:
            last_c_def[s] = {idx}
            if is_w:
                def_was_read[idx] = False
                # Intra-statement LHS <- RHS C value-flow edges (e.g. func_ptr <- scheduleGoldCoinsTask, nextHandler <- awaitFadeLoadStoryMap)!
                eq_pos = -1
                for la in range(idx + 1, min(n_src, idx + 12)):
                    if tok_strs[la] in ("=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>="):
                        eq_pos = la; break
                    if tok_strs[la] in (";", "{", "}"):
                        break
                if eq_pos >= 0:
                    for rp in range(eq_pos + 1, min(n_src, eq_pos + 24)):
                        rs = tok_strs[rp]
                        if rs in (";", "{", "}"):
                            break
                        if tok_roles[rp] in (1, 2, 3, 4, 5) and rs not in _TFG_C_KW and rp != idx:
                            src_defuse_edges.append((idx, rp))
            else:
                def_was_read[idx] = True  # `&var` passed by address counts as used
    for d_pos, was_r in def_was_read.items():
        if not was_r:
            src_df_anom.append((d_pos, 1))  # crisp dead store / unused param!

    # 6g. Unified C Control-Block Nesting + Brace-Match Links (every token AND closing `}` knows exact block & nesting!)
    _C_CTRL_KWS = frozenset(("if", "else", "for", "while", "switch"))
    src_ctrl_edges: list[tuple[int, int]] = []
    brace_ctrl_stack: list[tuple[int, int]] = [(body_start, -1)] if body_start < n_src else []
    pending_ctrl_kw = -1
    paren_d = 0
    for idx in range(body_start + 1, n_src):
        s = tok_strs[idx]
        if s == "(":
            paren_d += 1
        elif s == ")":
            paren_d = max(0, paren_d - 1)
        elif s in _C_CTRL_KWS and paren_d == 0:
            pending_ctrl_kw = idx
        elif s == "{":
            if pending_ctrl_kw >= 0:
                src_ctrl_edges.append((idx, pending_ctrl_kw))
            brace_ctrl_stack.append((idx, pending_ctrl_kw))
            pending_ctrl_kw = -1
            continue
        elif s == "}":
            if brace_ctrl_stack:
                ob_pos, kw_pos = brace_ctrl_stack.pop()
                if ob_pos >= 0:
                    src_ctrl_edges.append((idx, ob_pos))
                if kw_pos >= 0:
                    src_ctrl_edges.append((idx, kw_pos))
            # Also link closing `}` to any still-enclosing outer control headers!
            for _, outer_kw in brace_ctrl_stack:
                if outer_kw >= 0:
                    src_ctrl_edges.append((idx, outer_kw))
            pending_ctrl_kw = -1
            continue
        elif s == ";" and paren_d == 0:
            pending_ctrl_kw = -1
        # Link every token inside nested control blocks to ALL enclosing control keywords (preserves nesting depth!)
        for _, k_pos in brace_ctrl_stack:
            if k_pos >= 0 and idx != k_pos:
                src_ctrl_edges.append((idx, k_pos))

    # 6h. Entry Parameter <-> ABI Argument Register Edges (links C param k to entry-live a0..a3 / f12,f14 in ASM!)
    param_abi_edges: list[tuple[int, int]] = []
    if sig_params:
        abi_reg_to_ppos: dict[str, int] = {}
        int_k = 0
        flt_k = 0
        for ppos, is_flt in sig_params[:4]:
            if is_flt and flt_k < 2 and int_k == 0:
                abi_reg_to_ppos[f"f{12 + 2 * flt_k}"] = ppos
                flt_k += 1
            elif int_k < 4:
                abi_reg_to_ppos[f"a{int_k}"] = ppos
                int_k += 1
        if abi_reg_to_ppos:
            # Find ASM tokens referencing entry-live argument registers (no preceding def in r_in!)
            asm_start_pos = n_src + n_scope
            for ai, (_, _, _, insn_gid, _, _) in enumerate(asm_toks):
                apos = asm_start_pos + ai
                reg_s = tok_strs[apos]
                ppos = abi_reg_to_ppos.get(reg_s)
                if ppos is not None:
                    # Entry-live if no reaching def for reg_s at insn_gid
                    if not (active_gids and insn_gid in r_in and r_in[insn_gid].get(reg_s)):
                        param_abi_edges.append((ppos, apos))

    # 7. Map optional ground-truth span edit (in raw_dtoks coords) directly into window coordinates (zero <GAP> remapping!)
    gt_start, gt_end = -1, -1
    gt_repl_vocab, gt_repl_copy, gt_num_chars = None, None, None
    if gt_edit is not None:
        g_s, g_e, g_repl = _align_insert_to_stmt_bnd([t.text for t in raw_dtoks], gt_edit[0], gt_edit[1], list(gt_edit[2]))
        if exec_order:
            g_repl = to_exec_order(g_repl)
        ws, we = g_s - src_off, g_e - src_off
        _is_tree_op = (KEEP_SPAN_TOK in g_repl) or (UNWRAP_TOK in g_repl)
        if not (0 <= ws <= n_src and ws <= we <= n_src and ((we - ws) <= 24 or _is_tree_op) and len(g_repl) <= 28):
            return None
        gt_start, gt_end = ws, we
        str_to_pos: dict[tuple[str, int], int] = {}
        num_to_pos: dict[int, int] = {}
        for pos, s in enumerate(tok_strs):
            if not copy_allowed(s, stream_ids[pos]):
                continue
            emitted = "0" if s == "zero" and stream_ids[pos] >= 2 else s
            str_to_pos.setdefault((emitted, tok_ids[pos]), pos)
            nv = copy_integer(s, stream_ids[pos])
            if nv is not None and nv not in num_to_pos:
                num_to_pos[nv] = pos
        gt_repl_vocab = []
        gt_repl_copy = []
        gt_num_chars = []
        for _ri, rt in enumerate(g_repl):
            _is_m = (_ri > 0 and g_repl[_ri - 1] in (".", "->"))
            vid = _encode_tok(rt, _is_m)
            cpos = str_to_pos.get((rt, vid), -1)
            if cpos < 0:
                nv = 0 if rt in ("NULL", "false") else (1 if rt == "true" else parse_int_literal(rt))
                if nv is not None:
                    cpos = num_to_pos.get(nv, -1)
            nc = encode_num_chars(rt)
            if vid == UNK_ID and nc is not None:
                vid = NUM_ID
            gt_repl_vocab.append(vid)
            gt_repl_copy.append(cpos)
            gt_num_chars.append(nc if nc is not None else [])
        gt_repl_vocab.append(EOS_ID)
        gt_repl_copy.append(-1)
        gt_num_chars.append([])

    gt_vdiff_mask: list[int] | None = None
    if vdiff_tgt_insns is not None:
        gt_vdiff_mask = [0] * (n_src + n_scope)
        for (_, _, _, insn_gid, _, _) in asm_toks:
            tai = asm_entry_tgt_ai[insn_gid] if insn_gid < len(asm_entry_tgt_ai) else -1
            gt_vdiff_mask.append(1 if tai in vdiff_tgt_insns else 0)

    # 6i. Call-Crossing C Variable Liveness (`call_live_flags`) & Static Signedness (`tok_signed`)!
    call_positions: list[int] = [
        idx for idx in range(body_start + 1, n_src - 1)
        if tok_strs[idx + 1] == "(" and tok_strs[idx] not in _TFG_C_KW and tok_strs[idx][0].isalpha()
    ]
    var_first_def: dict[str, int] = {}
    var_last_use: dict[str, int] = {}
    for idx in range(n_src):
        if tok_roles[idx] in (1, 2, 3) and tok_strs[idx] not in _TFG_C_KW:
            vn = tok_strs[idx]
            if vn not in var_first_def:
                var_first_def[vn] = idx
            var_last_use[vn] = idx
    call_live_vars: set[str] = set()
    for vn, fpos in var_first_def.items():
        lpos = var_last_use.get(vn, fpos)
        if any(fpos < cpos < lpos for cpos in call_positions):
            call_live_vars.add(vn)
    call_live_flags: list[int] = [0] * len(tok_strs)
    for idx in range(n_src):
        if tok_roles[idx] in (1, 2, 3) and tok_strs[idx] not in _TFG_C_KW:
            call_live_flags[idx] = 1 if tok_strs[idx] in call_live_vars else -1

    _SIGNED_C_T = frozenset(("s8", "s16", "s32", "s64", "char", "short", "int", "long", "signed"))
    _UNSIGNED_C_T = frozenset(("u8", "u16", "u32", "u64", "unsigned", "byte", "size_t"))
    _SIGNED_ASM_OP = frozenset(("lb", "lh", "slt", "slti", "sra", "srav", "div", "mult", "bltz", "bgez", "bgtz", "blez", "bltzl", "bgezl", "bgtzl", "blezl"))
    _UNSIGNED_ASM_OP = frozenset(("lbu", "lhu", "sltu", "sltiu", "srl", "srlv", "divu", "multu", "andi"))
    var_sign: dict[str, int] = {}
    for m_sd in re.finditer(r"\b(s8|s16|s32|s64|u8|u16|u32|u64|unsigned\s+\w+|char|short|int|long|byte|size_t)\s+(?:\*\s*)?([A-Za-z_]\w*)\b", draft_src):
        tw = m_sd.group(1).split()[0]
        vn = m_sd.group(2)
        if tw in _UNSIGNED_C_T:
            var_sign[vn] = -1
        elif tw in _SIGNED_C_T:
            var_sign[vn] = 1
    if scope_text:
        for m_sf in re.finditer(r"\+\d+:([A-Za-z0-9_.]+)\(([^)]+)\)", scope_text):
            fp = m_sf.group(1).split(".")[-1]
            ft = m_sf.group(2).split("[")[0].rstrip("*").strip().split()[0]
            if ft in _UNSIGNED_C_T:
                var_sign[fp] = -1
            elif ft in _SIGNED_C_T:
                var_sign[fp] = 1
    tok_signed: list[int] = [0] * len(tok_strs)
    for idx, (s_tok, st_id) in enumerate(zip(tok_strs, stream_ids)):
        if st_id < 2:
            if s_tok in _UNSIGNED_C_T:
                tok_signed[idx] = -1
            elif s_tok in _SIGNED_C_T:
                tok_signed[idx] = 1
            elif s_tok in var_sign:
                tok_signed[idx] = var_sign[s_tok]
        else:
            if s_tok in _UNSIGNED_ASM_OP:
                tok_signed[idx] = -1
            elif s_tok in _SIGNED_ASM_OP:
                tok_signed[idx] = 1

    alloc_tok_ids: list[int] | None = None
    if reg_alloc_map:
        alloc_tok_ids = list(tok_ids)
        for pos, (s_tok, st_id) in enumerate(zip(tok_strs, stream_ids)):
            if st_id in (2, 3) and s_tok in reg_alloc_map:
                mapped_r = reg_alloc_map[s_tok]
                if mapped_r in TOK2ID:
                    alloc_tok_ids[pos] = TOK2ID[mapped_r]

    # 6j. Hole Y (`fixY_line_set_signature_separates_locals`): Deterministic Variable <-> Register Line-Set Alignment!
    # 100% black-box & ISA-agnostic: computed strictly from draft_src variable line-sets and cur_asm register line-sets!
    var_reg_cooc_edges: list[tuple[int, int, float]] = []
    if line_to_asm and cur_asm:
        var_src_pos: dict[str, list[int]] = {}
        for si in range(n_src):
            if tok_roles[si] in (1, 2, 3) and tok_strs[si] not in _TFG_C_KW:
                if si > 0 and tok_strs[si - 1] in (".", "->"):
                    continue
                var_src_pos.setdefault(tok_strs[si], []).append(si)
        if var_src_pos:
            var_lines: dict[str, set[int]] = {}
            for _fi, _ft in enumerate(raw_dtoks):
                if _ft.text in var_src_pos:
                    if _fi > 0 and raw_dtoks[_fi - 1].text in (".", "->"):
                        continue
                    var_lines.setdefault(_ft.text, set()).add(_ft.line)
            reg_lines: dict[str, set[int]] = {}
            for _li, _ais in enumerate(line_to_asm):
                for _ai in _ais:
                    if 0 <= _ai < len(cur_asm):
                        _head = cur_asm[_ai].partition(";")[0]
                        for _rk in _ASM_REG_TOK_RE.findall(_head):
                            if _rk in _ASM_TRACK_REGS:
                                reg_lines.setdefault(_rk, set()).add(_li)
            if reg_lines:
                asm_reg_pos_cur: dict[str, list[int]] = {}
                asm_reg_pos_tgt: dict[str, list[int]] = {}
                asm_start_p = n_src + n_scope
                for _k in range(len(asm_toks)):
                    _ap = asm_start_p + _k
                    _rs = tok_strs[_ap]
                    if _rs in _ASM_TRACK_REGS:
                        if stream_ids[_ap] == 4:
                            asm_reg_pos_tgt.setdefault(_rs, []).append(_ap)
                        else:
                            asm_reg_pos_cur.setdefault(_rs, []).append(_ap)
                for _vn, _vls in var_lines.items():
                    if not _vls:
                        continue
                    _s_poss = var_src_pos[_vn]
                    for _rn, _rls in reg_lines.items():
                        _inter = len(_vls & _rls)
                        if _inter == 0:
                            continue
                        _jacc = _inter / float(len(_vls | _rls))
                        if _jacc >= 0.40:
                            _w = round(_jacc, 3)
                            _tgt_rn = reg_alloc_map.get(_rn, _rn) if reg_alloc_map else _rn
                            _a_poss = asm_reg_pos_cur.get(_rn, ())
                            _t_poss = asm_reg_pos_tgt.get(_tgt_rn, ())
                            for _sp in _s_poss:
                                for _ap in _a_poss:
                                    var_reg_cooc_edges.append((_sp, _ap, _w))
                                for _ap in _t_poss:
                                    var_reg_cooc_edges.append((_sp, _ap, _w))

    added_origins = None
    if collect_added_origins:
        added_origins = [(asm_entry_tgt_ai[g], j) for g, entry in enumerate(asm_entries)
                         if entry[0] == 4 and keep_entry_mask[g] for j in range(len(lexed_entries[g]))]
    return RelJExample(
        tok_ids=tok_ids, tok_strs=tok_strs, stream_ids=stream_ids, num_feats=num_feats,
        num_vals=num_vals, group_ids=group_ids,
        src_score=src_score, n_src=n_src, n_scope=n_scope, j_sa_edges=j_sa_edges,
        id_to_str=id_to_str, src_tok_offset=src_off, full_dtoks=full_dtoks,
        gt_start=gt_start, gt_end=gt_end, gt_repl_vocab=gt_repl_vocab, gt_repl_copy=gt_repl_copy,
        cfg_edges=cfg_edges, cfg_reach_gids=cfg_reach_gids, cfg_ctrl_gids=cfg_ctrl_gids,
        cfg_defuse_gids=cfg_defuse_gids, asm_pos_ids=asm_pos_ids,
        func_arity=_prototype_arities(scope_text), tok_roles=tok_roles, tok_widths=tok_widths, var_sids=var_sids, fld_sids=fld_sids,
        val_tids=val_tids, val_tids2=val_tids2, src_defuse_edges=src_defuse_edges,
        src_ctrl_edges=src_ctrl_edges, param_abi_edges=param_abi_edges, src_df_anom=src_df_anom,
        gt_vdiff_mask=gt_vdiff_mask, alloc_tok_ids=alloc_tok_ids,
        cfg_role_edges=cfg_role_edges, call_live_flags=call_live_flags, tok_signed=tok_signed,
        cfg_defuse_rhs_gids=cfg_defuse_rhs_gids, gt_num_chars=gt_num_chars,
        var_reg_cooc_edges=var_reg_cooc_edges,
        added_target_origins=added_origins,
    )
