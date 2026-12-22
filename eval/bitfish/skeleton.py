"""Real-C Statement Deletion Extractor and Automatic Skeleton + Slot-Binding Grammar.

Decomposes multi-token C statements into:
  1. An anonymous structural skeleton (punctuation, operators, keywords, typed slot markers
     `<V0>`, `<F1>`, `<FN2>`, `<C3>`, reusing a marker whenever the same token repeats!),
  2. Up to MAX_SLOTS=4 parallel slot bindings `(slot_role, concrete_token)`.

Skeleton vocabularies are mined strictly from `train` repositories (never from `val` repos).
"""
from __future__ import annotations

from collections import Counter
import re
from typing import Sequence

from eval.bitfish.model import parse_c_number

MAX_SLOTS = 4
SLOT_ROLES = ("V", "F", "FN", "C")
SLOT_ROLE2ID = {r: i for i, r in enumerate(SLOT_ROLES)}

_IDENT_RE = re.compile(r"^[A-Za-z_]\w*$")
_SLOT_RE = re.compile(r"^<(V|F|FN|C)(\d+)>$")

_DECL_STARTERS = {
    "void", "char", "short", "int", "long", "float", "double", "signed", "unsigned",
    "struct", "union", "enum", "const", "static", "extern", "register", "volatile",
    "typedef", "int8_t", "uint8_t", "int16_t", "uint16_t", "int32_t", "uint32_t",
    "int64_t", "uint64_t", "size_t", "ssize_t", "s8", "u8", "s16", "u16", "s32", "u32", "f32", "f64",
}
_FIXED_KEYWORDS = {
    "if", "else", "for", "while", "do", "switch", "case", "default", "break", "continue",
    "return", "goto", "sizeof", "NULL",
} | _DECL_STARTERS


def extract_deletable_statements(dtoks) -> list[tuple[int, int, list[str]]]:
    """Find clean, self-contained single C statements `(start_i, end_i, tok_strs)` inside a function body."""
    toks = [t.text for t in dtoks]
    body_start = next((i for i, t in enumerate(toks) if t == "{"), -1)
    if body_start < 0:
        return []

    out: list[tuple[int, int, list[str]]] = []
    # Walk statement boundaries right after `{`, `}`, or `;`
    i = body_start + 1
    n = len(toks)
    while i < n - 1:
        if toks[i] in ("{", "}", ";"):
            i += 1
            continue
        # Skip control headers / labels / declarations
        if toks[i] in ("for", "while", "switch", "do", "case", "default", "else"):
            i += 1
            continue
        if i + 1 < n and toks[i + 1] == ":":  # label:
            i += 2
            continue
        if toks[i] in _DECL_STARTERS:
            # Skip to end of declaration statement
            while i < n and toks[i] not in (";", "{", "}"):
                i += 1
            i += 1
            continue
        # Skip `Type var;` typedef declarations (two adjacent identifiers at statement start)
        if (
            i + 1 < n
            and _IDENT_RE.match(toks[i])
            and toks[i] not in _FIXED_KEYWORDS
            and (_IDENT_RE.match(toks[i + 1]) or toks[i + 1] == "*")
        ):
            while i < n and toks[i] not in (";", "{", "}"):
                i += 1
            i += 1
            continue

        # Scan until matching `;` at paren/bracket depth 0 (no `{` or `}`)
        j = i
        p_depth = 0
        b_depth = 0
        ok = True
        while j < n:
            tk = toks[j]
            if tk in ("{", "}"):
                ok = False
                break
            if tk == "(":
                p_depth += 1
            elif tk == ")":
                p_depth -= 1
                if p_depth < 0:
                    ok = False
                    break
            elif tk == "[":
                b_depth += 1
            elif tk == "]":
                b_depth -= 1
                if b_depth < 0:
                    ok = False
                    break
            elif tk == ";" and p_depth == 0 and b_depth == 0:
                j += 1
                break
            j += 1
        else:
            ok = False

        stmt = toks[i:j]
        # Skip `if (...)` if preceded by `else` or followed by `else` (deleting would break syntax)
        prev_tok = toks[i - 1] if i > 0 else ""
        next_tok = toks[j] if j < n else ""
        if (
            ok
            and 2 <= len(stmt) <= 14
            and stmt[-1] == ";"
            and prev_tok != "else"
            and next_tok != "else"
            and not any(t.startswith('"') or t.startswith("'") for t in stmt)
        ):
            # Ensure we aren't deleting the ONLY statement of an unbraced if/for/while!
            if prev_tok in ("{", "}", ";"):
                out.append((i, j, stmt))
        i = max(i + 1, j)
    return out


def anonymize_statement(stmt_toks: Sequence[str]) -> tuple[str, list[tuple[str, str]]] | None:
    """Convert a concrete C statement into `(skeleton_str, [(role, concrete_tok), ...])`.

    Reuses the same slot marker when an identical `(role, token)` appears multiple times
    (e.g., `p->x = p->x + 1;` -> `<V0> -> <F1> = <V0> -> <F1> + <C2> ;`, 3 slots).
    Returns None if the statement needs > MAX_SLOTS distinct slots.
    """
    skel_parts: list[str] = []
    slots: list[tuple[str, str]] = []
    seen: dict[tuple[str, str], str] = {}

    n = len(stmt_toks)
    for i, tok in enumerate(stmt_toks):
        prev = stmt_toks[i - 1] if i > 0 else ""
        nxt = stmt_toks[i + 1] if i + 1 < n else ""

        if tok in _FIXED_KEYWORDS:
            skel_parts.append(tok)
            continue

        num_bits, _ = parse_c_number(tok)
        if num_bits is not None:
            role = "C"
        elif _IDENT_RE.match(tok):
            if prev in ("->", "."):
                role = "F"
            elif nxt == "(":
                role = "FN"
            else:
                role = "V"
        else:
            skel_parts.append(tok)
            continue

        key = (role, tok)
        if key in seen:
            skel_parts.append(seen[key])
        else:
            if len(slots) >= MAX_SLOTS:
                return None
            marker = f"<{role}{len(slots)}>"
            seen[key] = marker
            slots.append(key)
            skel_parts.append(marker)

    if not slots:
        return None
    return " ".join(skel_parts), slots


def parse_skeleton_slots(skel_str: str) -> list[str]:
    """Return ordered slot roles `['V', 'F', 'C', ...]` for a skeleton string."""
    roles: dict[int, str] = {}
    for part in skel_str.split():
        m = _SLOT_RE.match(part)
        if m:
            roles[int(m.group(2))] = m.group(1)
    return [roles[k] for k in sorted(roles)]


def render_skeleton(skel_str: str, slot_values: Sequence[str]) -> list[str]:
    """Render a concrete C token sequence by filling each `<ROLEk>` marker with `slot_values[k]`."""
    out: list[str] = []
    for part in skel_str.split():
        m = _SLOT_RE.match(part)
        if m:
            idx = int(m.group(2))
            out.append(slot_values[idx] if idx < len(slot_values) else "0")
        else:
            out.append(part)
    return out


class SkeletonVocab:
    """Train-only mined vocabulary of structural C statement skeletons."""

    def __init__(self, skeletons: Sequence[str]):
        self.id_to_skel: list[str] = list(skeletons)
        self.skel_to_id: dict[str, int] = {s: i for i, s in enumerate(self.id_to_skel)}
        self.slot_roles: list[list[str]] = [parse_skeleton_slots(s) for s in self.id_to_skel]

    def __len__(self) -> int:
        return len(self.id_to_skel)

    @classmethod
    def mine_from_statements(cls, skel_strings: Sequence[str], max_vocab: int = 128, min_count: int = 2) -> "SkeletonVocab":
        counts = Counter(skel_strings)
        kept = [s for s, c in counts.most_common(max_vocab) if c >= min_count]
        return cls(kept)

    def encode(self, skel_str: str) -> int:
        return self.skel_to_id.get(skel_str, -1)
