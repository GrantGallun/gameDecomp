"""Compile-time Bit-Attribution Hashmap and Adversarial Counterfactual Permuter.

Strictly operates on non-evaluation C functions (synthetic + optional non-eval C corpora)
with an explicit `forbidden_sigs` exclusion set so reserved probes and held-out game
functions can never enter training.

For every compiled C function:
1. Attaches a bidirectional attribution hashmap (`site <-> exact XOR bit-slices`).
2. Given model failures and router diagnoses (`shortcut_collision` vs `coverage_hole`),
   targets the exact failing bit regions with minimal counterfactual pairs:
   - Target-flip pairs: identical draft, contrasting target bit-flips at the attributed site.
   - Draft-swap pairs: identical target bit-flips under permuted draft tokens/declarations.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
from typing import Any, Sequence

from eval.bitfish.fovea import BitFovea, fish_bits

# Reuse existing real N64 GCC 2.7.2 KMC wrapper from the repo when available
_RELJ_DIR = Path(__file__).resolve().parents[1] / "results" / "relj-scratch-20261204"
_GCC_REAL_DIR = Path(__file__).resolve().parents[1] / "results" / "gcc-realgame-20261204"
_FIDELITY_DIR = Path(__file__).resolve().parents[1] / "results" / "relj-fidelity-20261212"

for _p in (_RELJ_DIR, _GCC_REAL_DIR, _FIDELITY_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import relj_tok as RT  # type: ignore  # noqa: E402
import realgame_gcc_stress as RG  # type: ignore  # noqa: E402

_INSN_RE = RG._INSN_RE
_RELOC_RE = RG._RELOC_RE


def _sha256_24(text: str) -> str:
    return hashlib.sha256(text.encode("utf8")).hexdigest()[:24]


def parse_objdump_words(text: str, func_name: str) -> tuple[list[tuple[int, int]], list[str], list[str], str]:
    """Parse exact raw big-endian MIPS words, relocations, asm lines, and byte signature."""
    inside = False
    raw: list[str] = []
    words: list[tuple[int, int]] = []
    rel: list[str] = []
    asm: list[str] = []
    for line in text.splitlines():
        if line.endswith(">:"):
            if inside:
                break
            inside = f"<{func_name}>:" in line
        if not inside:
            continue
        m = _INSN_RE.match(line)
        if m:
            raw.append(f"{m[1]}:{m[2]}")
            words.append((int(m[1], 16), int(m[2], 16)))
            asm.append(m[3].strip())
        mr = _RELOC_RE.match(line)
        if mr:
            item = "R:" + mr[1] + ":" + re.sub(r"\s+", " ", mr[2].strip())
            rel.append(item)
            raw.append(item)
    return words, rel, asm, _sha256_24("\n".join(raw))


@dataclass
class CompiledBinary:
    src: str
    words: list[tuple[int, int]]
    rel: list[str]
    asm: list[str]
    sig: str


def compile_standalone_c(src: str, func_name: str = "probe", prefix: str = "") -> CompiledBinary | None:
    """Compile a standalone C function with the exact N64 KMC GCC 2.7.2 compiler in /tmp."""
    full_src = (prefix + "\n" + src) if prefix else src
    with tempfile.TemporaryDirectory(prefix="bitfish_gcc_") as td:
        c_path = Path(td) / "f.c"
        o_path = Path(td) / "f.o"
        c_path.write_text(full_src, encoding="utf8")
        cmd = [
            str(RG.GCC_BIN),
            "-mabi=32", "-mgp32", "-mfp32", "-mno-abicalls", "-nostdinc", "-fno-PIC",
            "-G", "0", "-Wa,-force-n64align", "-funsigned-char", "-w", "-mips3", "-EB",
            "-fno-builtin", "-fno-common", "-O2", "-fno-asm",
            "-c", "-o", str(o_path), str(c_path),
        ]
        res = subprocess.run(cmd, env=RG.GCC_ENV, capture_output=True, text=True, timeout=10)
        if res.returncode != 0 or not o_path.exists():
            return None
        od = subprocess.run(
            [RG.OBJDUMP_BIN, "-dr", str(o_path)],
            capture_output=True, text=True, timeout=10,
        )
        if od.returncode != 0:
            return None
        words, rel, asm, sig = parse_objdump_words(od.stdout, func_name)
        if not words:
            return None
        return CompiledBinary(src=src, words=words, rel=rel, asm=asm, sig=sig)


@dataclass
class AttributionEntry:
    site_idx: int
    old_tok: str
    new_tok: str
    kind: str
    fovea_sig: str
    primary_kind: str
    xor_masks: tuple[int, ...]
    binary: CompiledBinary


class AttributionMap:
    """Bidirectional compile-time hashmap linking C token sites <-> fished binary XOR regions."""

    def __init__(self, base: CompiledBinary):
        self.base = base
        self.toks = RT.lex_c(base.src)
        self.by_site: dict[int, list[AttributionEntry]] = {}
        self.by_bit_region: dict[tuple[str, tuple[int, ...]], list[AttributionEntry]] = {}
        self.by_primary_kind: dict[str, list[AttributionEntry]] = {}

    def record(self, site_idx: int, new_tok: str, kind: str, mut_bin: CompiledBinary) -> AttributionEntry | None:
        if mut_bin.sig == self.base.sig:
            return None
        fovea = fish_bits(self.base.words, self.base.rel, mut_bin.words, mut_bin.rel)
        if fovea.is_exact_match():
            return None
        pkind = fovea.aligned_diffs[0].primary_kind() if fovea.aligned_diffs else "insert_delete"
        xors = tuple(d.xor_mask for d in fovea.aligned_diffs[:4])
        entry = AttributionEntry(
            site_idx=site_idx,
            old_tok=self.toks[site_idx].text,
            new_tok=new_tok,
            kind=kind,
            fovea_sig=fovea.fovea_signature(),
            primary_kind=pkind,
            xor_masks=xors,
            binary=mut_bin,
        )
        self.by_site.setdefault(site_idx, []).append(entry)
        self.by_bit_region.setdefault((pkind, xors), []).append(entry)
        self.by_primary_kind.setdefault(pkind, []).append(entry)
        return entry

    def lookup_for_residual(self, residual: BitFovea) -> list[AttributionEntry]:
        """Find mutations whose compile-time attribution matches a model's residual bit-diff."""
        if not residual.aligned_diffs:
            return self.by_primary_kind.get("insert_delete", [])
        pkind = residual.aligned_diffs[0].primary_kind()
        xors = tuple(d.xor_mask for d in residual.aligned_diffs[:4])
        exact = self.by_bit_region.get((pkind, xors), [])
        if exact:
            return exact
        # Fall back to overlapping bit-mask region (same primary field bits flipped)
        target_mask = residual.aligned_diffs[0].xor_mask
        hits: list[tuple[int, AttributionEntry]] = []
        for entry in self.by_primary_kind.get(pkind, []):
            overlap = (entry.xor_masks[0] & target_mask).bit_count() if entry.xor_masks else 0
            if overlap > 0:
                hits.append((overlap, entry))
        hits.sort(key=lambda t: -t[0])
        if hits:
            return [e for _, e in hits]
        return self.by_primary_kind.get(pkind, [])


@dataclass
class CounterfactualSample:
    """One training/eval example: (draft, site, target_binary) with candidate pool and exact answer."""
    family_id: str
    kind: str
    draft_src: str
    draft_bin: CompiledBinary
    target_bin: CompiledBinary
    site_idx: int
    target_tok: str
    candidates: list[str]          # Legal candidate spellings at site (includes visible vars/ops/fished consts)
    fovea: BitFovea
    group_draft_key: str           # Shared across target-flip siblings (same draft, diff target bits)
    group_bit_key: str             # Shared across draft-swap siblings (diff draft, same target bit-flip / action)


# Synthetic families covering ALL known RelJ failure modes (registers, operators, widths,
# signedness, 32-bit constants, low-bit increments, scaled array indices, multi-operand exprs).
# Every family crosses ALL draft choices against ALL target choices so NO draft->answer shortcut exists!
_REG_VARS = ("a", "b", "c", "d")
_ARITH_OPS = ("+", "-", "^", "&", "|", "*", "<", "<=", ">", ">=", "==", "!=", "<<", ">>")
_WIDTH_TYPES = ("char", "short", "int")
_SIGN_QUALS = ("signed", "unsigned")


def build_candidate_pool(
    draft_src: str,
    site_idx: int,
    fovea: BitFovea,
    extra_ops: Sequence[str] = (),
) -> list[str]:
    """Build a blind candidate token pool from ONLY visible C tokens + fished binary constants + core C ops."""
    toks = RT.lex_c(draft_src)
    pool: list[str] = []
    seen: set[str] = set()

    def add(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            pool.append(tok)

    # 1. Visible identifiers & types from the draft function itself
    for t in toks:
        if re.match(r"^[A-Za-z_]\w*$", t.text):
            add(t.text)
    # 2. Core C operators, types, and signedness keywords (small fixed grammar)
    for tok in (
        "+", "-", "*", "&", "|", "^", "<<", ">>", "<", "<=", ">", ">=", "==", "!=",
        "char", "short", "int", "signed", "unsigned", "float",
    ):
        add(tok)
    for tok in extra_ops:
        add(tok)
    # 3. Exact constants & symbols fished directly from target binary bits!
    for fc in fovea.fished_constants:
        for sp in fc.spellings[:2]:
            add(sp)
    # Remove exact no-op equal to current draft token at site if desired? Keep it so model learns not to no-op.
    return pool


class AdversarialPermuter:
    """Generates balanced counterfactual families and targeted adversarial batches using real GCC."""

    def __init__(self, forbidden_sigs: set[str] | None = None, seed: int = 20261215, max_workers: int = 8):
        self.forbidden_sigs: set[str] = set(forbidden_sigs or ())
        self.rng = random.Random(seed)
        self.max_workers = max_workers
        self._compile_cache: dict[tuple[str, str], CompiledBinary | None] = {}
        self.attribution_maps: dict[str, AttributionMap] = {}

    def _compile_cached(self, src: str, prefix: str = "") -> CompiledBinary | None:
        key = (prefix, src)
        if key not in self._compile_cache:
            self._compile_cache[key] = compile_standalone_c(src, func_name="probe", prefix=prefix)
        return self._compile_cache[key]

    def _compile_many(self, items: Sequence[tuple[str, str]]) -> list[CompiledBinary | None]:
        missing = [k for k in dict.fromkeys(items) if k not in self._compile_cache]
        if missing:
            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                outs = list(pool.map(lambda kv: compile_standalone_c(kv[1], func_name="probe", prefix=kv[0]), missing))
            for k, b in zip(missing, outs, strict=True):
                self._compile_cache[k] = b
        return [self._compile_cache[k] for k in items]

    def _build_family_samples(
        self,
        family_id: str,
        kind: str,
        template: str,
        choices: Sequence[str],
        draft_choices: Sequence[str],
        prefix: str = "",
    ) -> list[CounterfactualSample]:
        """Compile all `(draft_tok, target_tok)` pairs in a family and attach AttributionMaps."""
        all_toks = list(dict.fromkeys([*choices, *draft_choices]))
        srcs = {tok: template.replace("@", tok) for tok in all_toks}
        bins_list = self._compile_many([(prefix, srcs[tok]) for tok in all_toks])
        bins = {tok: b for tok, b in zip(all_toks, bins_list, strict=True) if b is not None}

        # Filter out any forbidden evaluation signatures!
        bins = {tok: b for tok, b in bins.items() if b.sig not in self.forbidden_sigs}
        if len(bins) < 2:
            return []

        samples: list[CounterfactualSample] = []
        for d_tok in draft_choices:
            if d_tok not in bins:
                continue
            d_bin = bins[d_tok]
            d_lex = RT.lex_c(d_bin.src)
            # Locate the exact mutated token index
            marker_src = template.replace("@", "__SLOT__")
            m_lex = RT.lex_c(marker_src)
            site_idx = next((i for i, t in enumerate(m_lex) if t.text == "__SLOT__"), -1)
            if site_idx < 0 or site_idx >= len(d_lex):
                continue

            amap = self.attribution_maps.setdefault(d_bin.sig, AttributionMap(d_bin))
            for t_tok in choices:
                if t_tok == d_tok or t_tok not in bins:
                    continue
                t_bin = bins[t_tok]
                if t_bin.sig == d_bin.sig:
                    continue
                fovea = fish_bits(d_bin.words, d_bin.rel, t_bin.words, t_bin.rel)
                if fovea.is_exact_match():
                    continue
                amap.record(site_idx, t_tok, kind, t_bin)
                cands = build_candidate_pool(d_bin.src, site_idx, fovea)
                if t_tok not in cands:
                    cands.append(t_tok)
                samples.append(
                    CounterfactualSample(
                        family_id=family_id,
                        kind=kind,
                        draft_src=d_bin.src,
                        draft_bin=d_bin,
                        target_bin=t_bin,
                        site_idx=site_idx,
                        target_tok=t_tok,
                        candidates=cands,
                        fovea=fovea,
                        group_draft_key=f"{family_id}:draft={d_tok}",
                        group_bit_key=f"{family_id}:tgt={t_tok}",
                    )
                )
        return samples

    def generate_initial_dataset(self, n_const_bases: int = 8, n_idx_bases: int = 12) -> list[CounterfactualSample]:
        """Generate a clean, shortcut-free counterfactual training set (zero reserved sigs)."""
        samples: list[CounterfactualSample] = []

        # 1. Register selection across ALL 4 drafts (a,b,c,d) x ALL 4 targets x multiple ops & contexts!
        #    Crossing every draft against every target mathematically eliminates the b->(c,d) shortcut!
        reg_templates = [
            ("reg_bin_imm", "unsigned probe(unsigned a, unsigned b, unsigned c, unsigned d)\n{\n    return @ OP K;\n}"),
            ("reg_bin_var", "unsigned probe(unsigned a, unsigned b, unsigned c, unsigned d)\n{\n    return (@ OP d) + (c ^ 7);\n}"),
            ("reg_rhs", "unsigned probe(unsigned a, unsigned b, unsigned c, unsigned d)\n{\n    return (a + 3) OP @;\n}"),
            ("reg_two", "unsigned probe(unsigned a, unsigned b, unsigned c, unsigned d)\n{\n    unsigned x = a + b;\n    return x OP @;\n}"),
        ]
        for tname, tpl in reg_templates:
            for op in ("+", "-", "^", "&", "|", "*", "<", "=="):
                k_val = self.rng.choice([5, 11, 19, 31, 43])
                body = tpl.replace("OP", op).replace("K", str(k_val))
                samples.extend(
                    self._build_family_samples(
                        f"{tname}_{op}_{k_val}", "register", body, _REG_VARS, _REG_VARS
                    )
                )

        # 2. Operators across diverse operand shapes (register rhs & immediate rhs)
        op_groups = [
            ("+", "-", "^", "&", "|"),
            ("<", "<=", ">", ">=", "==", "!="),
            ("<<", ">>", "&", "|", "^"),
        ]
        for gi, ops in enumerate(op_groups):
            for rhs in ("b", "c", "3", "9", "19"):
                if rhs in ("3", "9", "19") and "<<" in ops:
                    pass
                body = f"unsigned probe(unsigned a, unsigned b, unsigned c, unsigned d)\n{{\n    return a @ {rhs};\n}}"
                samples.extend(
                    self._build_family_samples(f"op_g{gi}_{rhs}", "operator", body, ops, ops[:3])
                )

        # 3. Width & Signedness across types and comparisons
        for rhs in ("7", "15", "b"):
            body_w = f"unsigned probe(unsigned a, unsigned b)\n{{\n    return (unsigned @)a + {rhs};\n}}"
            samples.extend(self._build_family_samples(f"width_{rhs}", "width", body_w, _WIDTH_TYPES, _WIDTH_TYPES))
        for typ in _WIDTH_TYPES:
            for rhs in ("5", "13", "b"):
                body_s = f"unsigned probe(unsigned a, unsigned b)\n{{\n    return (@ {typ})a < {rhs};\n}}"
                samples.extend(self._build_family_samples(f"sign_{typ}_{rhs}", "signedness", body_s, _SIGN_QUALS, _SIGN_QUALS))

        # 4. 32-bit constants (random non-reserved bases + single-bit XOR flips across all 32 bits!)
        for bi in range(n_const_bases):
            base = self.rng.randrange(0x10000000, 0x7FFFFFFF)
            op = self.rng.choice(["^", "+", "|", "&"])
            bit_idxs = self.rng.sample(range(32), 10)
            choices = [str(base)] + [str(base ^ (1 << j)) for j in bit_idxs]
            draft_val = str(base ^ 0x00112233)
            body = f"unsigned probe(unsigned a, unsigned b)\n{{\n    return a {op} @;\n}}"
            samples.extend(self._build_family_samples(f"const32_{bi}_{op}", "literal_bit", body, choices, [draft_val, choices[0]]))

        # 5. Small increments & scaled array indices (including >16384 lui+addu+lw!)
        low_vals = [0, 1, 3, 4, 5, 9, 15, 17, 33, 65, 129, 257, 1025, 4097, 16386, 16387, 32765]
        for li in range(min(n_idx_bases, len(low_vals) - 1)):
            v = low_vals[li]
            choices = [str(v), str(v + 1), str(v + 2)]
            body_low = "unsigned probe(unsigned a, unsigned b)\n{\n    return a + @;\n}"
            samples.extend(self._build_family_samples(f"low_{v}", "low_bit", body_low, choices, ["11", str(v)]))
            body_idx = "unsigned probe(const unsigned *p)\n{\n    return p[@];\n}"
            samples.extend(self._build_family_samples(f"idx_{v}", "index", body_idx, choices, ["11", str(v)]))

        # 6. Float constants (single-precision IEEE-754)
        flts = ("0.5f", "1.25f", "1.5f", "2.5f", "3.0f", "4.5f", "7.5f")
        body_f = "float probe(float a)\n{\n    return a + @;\n}"
        samples.extend(self._build_family_samples("flt_add", "float", body_f, flts, ("1.0f", "2.0f", "5.0f")))

        # 7. Relocation symbol calls
        pre = "extern unsigned f0(unsigned), f1(unsigned), f2(unsigned), f3(unsigned);\n"
        body_r = "unsigned probe(unsigned a, unsigned b, unsigned c)\n{\n    return @(a) + f0(b) + f1(c) + f2(a);\n}"
        samples.extend(self._build_family_samples("reloc_call", "relocation", body_r, ("f0", "f1", "f2", "f3"), ("f3", "f2"), prefix=pre))

        return samples

    def generate_adversarial_round(
        self,
        failures: Sequence[tuple[CounterfactualSample, str]],
        round_idx: int,
        budget_families: int = 16,
    ) -> list[CounterfactualSample]:
        """Use the AttributionMap + failure modes to spawn targeted counterfactuals on exact blind spots."""
        new_samples: list[CounterfactualSample] = []
        seen_keys: set[str] = set()

        for sample, diagnosis in failures:
            if len(seen_keys) >= budget_families:
                break
            amap = self.attribution_maps.get(sample.draft_bin.sig)
            matched_entries = amap.lookup_for_residual(sample.fovea) if amap else []
            pkind = sample.fovea.aligned_diffs[0].primary_kind() if sample.fovea.aligned_diffs else "mixed"
            key = f"{sample.kind}:{pkind}:{diagnosis}:{round_idx}:{len(seen_keys)}"
            if key in seen_keys:
                continue
            seen_keys.add(key)

            if sample.kind == "register" or pkind == "reg_only":
                # Spawn hard counterfactuals with rotated parameter lists & nested live ranges!
                op = self.rng.choice(["+", "-", "^", "&", "|", "*", "<", "=="])
                k1, k2 = self.rng.randint(3, 61), self.rng.randint(3, 61)
                perm = list(_REG_VARS)
                self.rng.shuffle(perm)
                p0, p1, p2, p3 = perm
                if diagnosis == "shortcut_collision":
                    # Same target operation under a fresh draft layout to destroy draft shortcuts!
                    body = f"unsigned probe(unsigned {p0}, unsigned {p1}, unsigned {p2}, unsigned {p3})\n{{\n    return @ {op} {k1};\n}}"
                else:
                    body = f"unsigned probe(unsigned {p0}, unsigned {p1}, unsigned {p2}, unsigned {p3})\n{{\n    unsigned t = ({p0} ^ {k2});\n    return (@ {op} {k1}) + t;\n}}"
                new_samples.extend(self._build_family_samples(f"adv_r{round_idx}_{len(seen_keys)}", "register", body, _REG_VARS, _REG_VARS))

            elif sample.kind in ("literal_bit", "low_bit", "index") or pkind == "imm_only":
                # Flip exact bits matching the failing XOR mask on fresh constants!
                xor_mask = sample.fovea.aligned_diffs[0].xor_mask if sample.fovea.aligned_diffs else 1
                base = self.rng.randrange(0x01000000, 0x7FFFFFFF)
                bit_positions = [b for b in range(32) if (xor_mask >> b) & 1] or [self.rng.randrange(32)]
                extra_bits = [b for b in range(32) if b not in bit_positions]
                pick_bits = bit_positions[:4] + self.rng.sample(extra_bits, min(4, len(extra_bits)))
                choices = [str(base)] + [str(base ^ (1 << b)) for b in pick_bits]
                if sample.kind == "index":
                    v = self.rng.choice([12, 64, 512, 8190, 16380, 16390, 24576])
                    idx_choices = [str(v), str(v + 1), str(v + 2), str(v ^ 1)]
                    body = "unsigned probe(const unsigned *p)\n{\n    return p[@];\n}"
                    new_samples.extend(self._build_family_samples(f"adv_idx_r{round_idx}_{len(seen_keys)}", "index", body, idx_choices, ["5", str(v)]))
                else:
                    op = self.rng.choice(["^", "+", "|"])
                    body = f"unsigned probe(unsigned a, unsigned b)\n{{\n    return a {op} @;\n}}"
                    new_samples.extend(self._build_family_samples(f"adv_lit_r{round_idx}_{len(seen_keys)}", "literal_bit", body, choices, [str(base ^ 0x5555), choices[0]]))

            elif sample.kind in ("operator", "width", "signedness") or pkind == "op_or_sign":
                if sample.kind == "signedness":
                    typ = self.rng.choice(_WIDTH_TYPES)
                    k = self.rng.randint(2, 50)
                    body = f"unsigned probe(unsigned a, unsigned b)\n{{\n    return (@ {typ})a < {k};\n}}"
                    new_samples.extend(self._build_family_samples(f"adv_sgn_r{round_idx}_{len(seen_keys)}", "signedness", body, _SIGN_QUALS, _SIGN_QUALS))
                elif sample.kind == "width":
                    k = self.rng.randint(1, 30)
                    body = f"unsigned probe(unsigned a, unsigned b)\n{{\n    return (unsigned @)a ^ {k};\n}}"
                    new_samples.extend(self._build_family_samples(f"adv_wid_r{round_idx}_{len(seen_keys)}", "width", body, _WIDTH_TYPES, _WIDTH_TYPES))
                else:
                    rhs = self.rng.choice(["b", "c", "d", "7", "13", "29"])
                    ops = self.rng.choice([("+", "-", "^", "&", "|"), ("<", "<=", ">", ">=", "==", "!="), ("<<", ">>", "&", "|")])
                    body = f"unsigned probe(unsigned a, unsigned b, unsigned c, unsigned d)\n{{\n    return a @ {rhs};\n}}"
                    new_samples.extend(self._build_family_samples(f"adv_op_r{round_idx}_{len(seen_keys)}", "operator", body, ops, ops))

            elif matched_entries:
                # Generic fallback: re-expose matched attributed entries from other drafts
                pass

        return new_samples
