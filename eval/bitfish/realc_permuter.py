"""Multi-Repo Real-C Attribution Permuter over `kmc_o2_v1.jsonl` (v2: -g J, CTypeDB offsets, siblings).

Generates real-world C repair examples & counterfactual sibling pairs strictly preserving
the repository-level split:
  - Train repos: stb, libdragon, raylib, zstd, libxmp, sokol, physfs, minimp3, FreeRTOS-Kernel,
                 flecs, sqlite, 8cc, DOOM, chibicc, etc.
  - Val repos (100% unseen projects): Quake, cJSON, zlib, openlibm, tiny-AES-c, microui.

Upgrades over v1:
  1. Single-pass `-g` compilation of every draft gives exact `draft_line_to_asm` (`J_SA`)
     with zero extra compiler calls and zero target peeking.
  2. `CTypeDB(context_c)` extracts exact MIPS32 struct field byte offsets and widths for
     both blind candidate-pool retrieval and bipartite field<->offset matching.
  3. Multi-sibling mutations at the same site (`train` split) supply real-C same-draft /
     different-target pairs AND different-draft / same-target pairs for `CrossRelationalHead`.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
from typing import Any, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
_GCC_REAL_DIR = REPO_ROOT / "eval" / "results" / "gcc-realgame-20261204"
for _p in (REPO_ROOT, _RELJ_DIR, _GCC_REAL_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import c_context as CC  # type: ignore  # noqa: E402
import realgame_gcc_stress as RG  # type: ignore  # noqa: E402
import relj_tok as RT  # type: ignore  # noqa: E402
from tools import compiler_recipes as cr  # noqa: E402
from tools.raw_binary_units import VAL_PROJECTS, extract_elf_function  # noqa: E402
from eval.bitfish.effect_graph import (  # noqa: E402
    EffectGraphDiff,
    ProbeBitDecoder,
    build_effect_graph_diff,
    normalize_corpus_relocs,
    normalize_corpus_words,
)
from eval.bitfish.model import parse_c_number  # noqa: E402
from eval.bitfish.skeleton import (  # noqa: E402
    anonymize_statement,
    extract_deletable_statements,
)

CORPUS_PATH = Path("/home/grant/decomp/raw-binary-corpus/kmc_o2_v1.jsonl")

_OP_SWAPS: dict[str, tuple[str, ...]] = {
    "+": ("-", "^", "|"),
    "-": ("+", "^"),
    "*": ("+", "-"),
    "&": ("|", "^"),
    "|": ("&", "^"),
    "^": ("|", "&", "+"),
    "<<": (">>",),
    ">>": ("<<",),
    "<": ("<=", ">", "!=", "=="),
    "<=": ("<", ">=", "=="),
    ">": (">=", "<", "!="),
    ">=": (">", "<=", "=="),
    "==": ("!=", "<", "<="),
    "!=": ("==", ">", "<"),
    "+=": ("-=", "|=", "^="),
    "-=": ("+=",),
    "|=": ("&=", "^="),
    "&=": ("|=", "^="),
}

_TYPE_SWAPS: dict[str, tuple[str, ...]] = {
    "int": ("short", "char", "unsigned"),
    "short": ("int", "char"),
    "char": ("short", "int"),
    "signed": ("unsigned",),
    "unsigned": ("signed",),
    "int32_t": ("uint32_t", "int16_t"),
    "uint32_t": ("int32_t", "uint16_t"),
    "int16_t": ("uint16_t", "int32_t", "int8_t"),
    "uint16_t": ("int16_t", "uint32_t", "uint8_t"),
    "int8_t": ("uint8_t", "int16_t"),
    "uint8_t": ("int8_t", "uint16_t"),
    "s32": ("u32", "s16"),
    "u32": ("s32", "u16"),
    "s16": ("u16", "s32", "s8"),
    "u16": ("s16", "u32", "u8"),
    "s8": ("u8", "s16"),
    "u8": ("s8", "u16"),
}

_IDENT_RE = re.compile(r"^[A-Za-z_]\w*$")
_C_KEYWORDS = {
    "if", "else", "for", "while", "do", "switch", "case", "default", "break", "continue",
    "return", "goto", "sizeof", "struct", "union", "enum", "typedef", "static", "extern",
    "const", "volatile", "register", "inline", "void", "char", "short", "int", "long",
    "float", "double", "signed", "unsigned", "NULL",
}


def compile_unit_with_linemap(
    recipe: str,
    context_c: str,
    fn_c: str,
    fn_name: str,
    workdir: Path,
    tag: str,
    with_lines: bool = True,
) -> tuple[dict[str, Any] | None, list[set[int]]]:
    """Single-pass compile returning `(elf_record, line_to_asm)` using identical compiler flags."""
    prefix_lines = context_c.count("\n") + 1
    full_c = context_c + "\n" + fn_c
    extra = ("-g",) if with_lines else ()
    try:
        obj, _msgs = cr.compile_unit(recipe, full_c, workdir, tag, extra=extra)
    except UnicodeDecodeError:
        return None, []
    if obj is None or not obj.is_file():
        return None, []

    fn_lines = len(fn_c.split("\n"))
    lmap: list[set[int]] = [set() for _ in range(fn_lines)]
    try:
        raw = obj.read_bytes()
        elf = extract_elf_function(raw, fn_name)
        if elf is not None and with_lines:
            od = subprocess.run(
                [RG.OBJDUMP_BIN, "-dl", str(obj)],
                capture_output=True, text=True, timeout=10,
            )
            if od.returncode == 0:
                inside = False
                cur_line = -1
                insn_i = 0
                n_words = len(elf["words"])
                for line in od.stdout.splitlines():
                    if line.endswith(">:"):
                        if inside:
                            break
                        inside = f"<{fn_name}>:" in line
                        continue
                    if not inside:
                        continue
                    ml = RG._LINE_RE.match(line)
                    if ml and ".c:" in line:
                        cur_line = int(ml.group(1)) - 1 - prefix_lines
                        continue
                    mi = RG._INSN_RE.match(line)
                    if mi:
                        if 0 <= cur_line < fn_lines and insn_i < n_words:
                            lmap[cur_line].add(insn_i)
                        insn_i += 1
    finally:
        obj.unlink(missing_ok=True)
    return elf, lmap


def extract_struct_field_map(context_c: str) -> tuple[dict[str, set[int]], dict[str, set[int]]]:
    """Parse exact MIPS32 struct field byte offsets and field sizes from `context_c` via `CTypeDB`."""
    offsets: dict[str, set[int]] = defaultdict(set)
    sizes: dict[str, set[int]] = defaultdict(set)
    if not context_c or ("struct" not in context_c and "union" not in context_c):
        return {}, {}
    try:
        db = CC.CTypeDB(context_c)
    except Exception:
        return {}, {}
    seen_names = list(dict.fromkeys(list(db.agg_defs.keys()) + list(db.typedefs.keys())))
    for name in seen_names:
        try:
            lay = db.get_layout(name)
        except Exception:
            continue
        if lay is None:
            continue
        for off, fname, _ftype, fsize in lay.fields:
            if fname and _IDENT_RE.match(fname):
                offsets[fname].add(int(off))
                sizes[fname].add(int(fsize))
    return dict(offsets), dict(sizes)


@dataclass
class RealCSample:
    sample_id: str
    project: str
    function: str
    split: str                  # "train" | "val"
    kind: str                   # "const" | "op" | "var" | "field" | "type"
    recipe: str
    context_c: str
    draft_src: str
    target_src: str
    site_idx: int
    old_tok: str
    target_tok: str
    draft_words: list[tuple[int, int]]
    draft_relocs: list[str]
    target_words: list[tuple[int, int]]
    target_relocs: list[str]
    draft_sig: str
    target_sig: str
    candidates: list[str]
    group_draft_key: str
    group_bit_key: str
    family_key: str
    draft_line_to_asm: list[set[int]] = field(default_factory=list)
    field_offsets: dict[str, set[int]] = field(default_factory=dict)
    field_sizes: dict[str, set[int]] = field(default_factory=dict)
    draft_rodata: list[dict] = field(default_factory=list)
    target_rodata: list[dict] = field(default_factory=list)


@dataclass
class RealCInsertSample:
    """Real multi-token C statement insertion example (created by deleting a real statement)."""
    sample_id: str
    project: str
    function: str
    split: str
    recipe: str
    context_c: str
    draft_src: str
    target_src: str
    insert_site_idx: int             # token index in `draft_src` where deleted statement belongs
    deleted_stmt: list[str]
    skeleton_str: str
    slot_bindings: list[tuple[str, str]]  # [(role, concrete_tok), ...]
    draft_words: list[tuple[int, int]]
    draft_relocs: list[str]
    target_words: list[tuple[int, int]]
    target_relocs: list[str]
    draft_sig: str
    target_sig: str
    candidates: list[str]
    draft_line_to_asm: list[set[int]] = field(default_factory=list)
    field_offsets: dict[str, set[int]] = field(default_factory=dict)
    field_sizes: dict[str, set[int]] = field(default_factory=dict)
    draft_rodata: list[dict] = field(default_factory=list)
    target_rodata: list[dict] = field(default_factory=list)


def build_realc_candidate_pool(
    draft_src: str,
    context_c: str,
    eg: EffectGraphDiff,
    field_offsets: dict[str, set[int]] | None = None,
    max_cands: int = 128,
) -> list[str]:
    """Strictly blind candidate pool: fished constants/floats/folded-ints/relocs + offset-matched fields + visible C."""
    dtoks = RT.lex_c(draft_src)
    pool: list[str] = []
    seen: set[str] = set()

    def add(tok: str) -> None:
        if tok and tok not in seen and len(pool) < max_cands:
            seen.add(tok)
            pool.append(tok)

    # 1. Exact constants, `.rodata` floats, folded pre-images, multipliers, and reloc symbols from target binary!
    for fc in eg.fovea.fished_constants:
        for sp in fc.spellings[:2]:
            add(sp)
    for flt_s in eg.fished_rodata_floats[:8]:
        add(flt_s)
    for fi in eg.fished_folded_ints[:14]:
        add(str(fi))
    for m in eg.fished_muls[:4]:
        add(str(m))
    for sym in eg.fished_relocs[:8]:
        add(sym)
    for tiny in ("0", "1", "2", "-1"):
        add(tiny)

    # 2. Struct fields whose exact CTypeDB byte offset matches a target load/store immediate!
    if field_offsets:
        tgt_imms: set[int] = set()
        for node in eg.nodes:
            if not node.is_frame_spill:
                if node.imm_tgt is not None:
                    tgt_imms.add(node.imm_tgt)
                if node.const32_tgt is not None:
                    tgt_imms.add(node.const32_tgt)
        for fname, offs in field_offsets.items():
            if offs & tgt_imms:
                add(fname)

    # 3. Visible identifiers & literals from the draft function itself
    for t in dtoks:
        if _IDENT_RE.match(t.text) or parse_c_number(t.text)[0] is not None:
            add(t.text)

    # 4. Core C operators & types
    for tok in (
        "+", "-", "*", "&", "|", "^", "<<", ">>", "<", "<=", ">", ">=", "==", "!=",
        "+=", "-=", "|=", "&=", "^=",
        "char", "short", "int", "signed", "unsigned", "float",
        "int8_t", "uint8_t", "int16_t", "uint16_t", "int32_t", "uint32_t",
        "s8", "u8", "s16", "u16", "s32", "u32",
    ):
        add(tok)

    # 5. Remaining struct field names from CTypeDB / context_c
    if field_offsets:
        for fname in field_offsets:
            add(fname)
    if context_c and len(pool) < max_cands:
        for m in re.finditer(r"\b(?:struct|union)\s+\w*\s*\{([^}]{1,1200})\}", context_c):
            for fm in re.finditer(r"\b([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*;", m.group(1)):
                add(fm.group(1))
                if len(pool) >= max_cands:
                    break
            if len(pool) >= max_cands:
                break
    return pool


def propose_realc_mutations(
    fn_c: str,
    context_c: str,
    field_offsets: dict[str, set[int]],
    rng: random.Random,
    max_sites: int = 6,
    alts_per_site: int = 1,
) -> list[tuple[str, int, str, str]]:
    """Propose stratified single-token mutations `(kind, site_idx, orig_tok, mut_tok)` with optional multi-siblings."""
    dtoks = RT.lex_c(fn_c)
    body_start = next((i for i, t in enumerate(dtoks) if t.text == "{"), -1)
    if body_start < 0 or len(dtoks) < 8:
        return []

    vars_in_fn: list[str] = []
    fields_in_fn: list[str] = []
    for i in range(body_start + 1, len(dtoks)):
        txt = dtoks[i].text
        prev = dtoks[i - 1].text if i > 0 else ""
        nxt = dtoks[i + 1].text if i + 1 < len(dtoks) else ""
        if not _IDENT_RE.match(txt) or txt in _C_KEYWORDS:
            continue
        if prev in ("->", "."):
            if txt not in fields_in_fn:
                fields_in_fn.append(txt)
        elif nxt != "(" and txt not in vars_in_fn:
            vars_in_fn.append(txt)

    all_ctx_fields = list(dict.fromkeys(fields_in_fn + list(field_offsets.keys())))

    # Collect (kind, site_idx, orig_tok, list_of_alts)
    site_pool: list[tuple[str, int, str, list[str]]] = []
    for i in range(body_start + 1, len(dtoks) - 1):
        txt = dtoks[i].text
        prev = dtoks[i - 1].text if i > 0 else ""
        nxt = dtoks[i + 1].text if i + 1 < len(dtoks) else ""

        num_bits, fv = parse_c_number(txt)
        if num_bits is not None and fv is None and prev not in ("case",):
            s32 = num_bits - 0x100000000 if num_bits >= 0x80000000 else num_bits
            deltas = [1, -1, 2, 4] if abs(s32) < 65536 else [1, 16, 256]
            alts = [str(s32 + d) for d in deltas if (s32 + d) >= 0 or s32 < 0]
            if s32 > 0:
                alts.append(str(s32 ^ (1 << rng.randrange(min(16, max(1, s32.bit_length()))))))
            alts = [a for a in dict.fromkeys(alts) if a != txt]
            if alts:
                rng.shuffle(alts)
                site_pool.append(("const", i, txt, alts))
            continue

        if txt in _OP_SWAPS and prev not in ("(", ",", "return", "=", "?") and nxt not in (";", ")", ","):
            if txt in ("*", "&", "-") and prev in ("(", ",", "=", "return", "{", ";", "?", ":"):
                continue
            alts = list(_OP_SWAPS[txt])
            rng.shuffle(alts)
            site_pool.append(("op", i, txt, alts))
            continue

        if prev in ("->", ".") and _IDENT_RE.match(txt):
            alts = [f for f in all_ctx_fields if f != txt]
            if alts:
                rng.shuffle(alts)
                site_pool.append(("field", i, txt, alts[:6]))
            continue

        if (
            _IDENT_RE.match(txt)
            and txt not in _C_KEYWORDS
            and prev not in ("->", ".", "struct", "union", "enum", "goto")
            and nxt not in ("(", ":")
            and len(vars_in_fn) >= 2
        ):
            alts = [v for v in vars_in_fn if v != txt]
            if alts:
                rng.shuffle(alts)
                site_pool.append(("var", i, txt, alts[:5]))
            continue

        if txt in _TYPE_SWAPS:
            alts = list(_TYPE_SWAPS[txt])
            rng.shuffle(alts)
            site_pool.append(("type", i, txt, alts))

    by_kind: dict[str, list[tuple[str, int, str, list[str]]]] = defaultdict(list)
    for item in site_pool:
        by_kind[item[0]].append(item)
    kinds = list(by_kind.keys())
    rng.shuffle(kinds)
    for k in kinds:
        rng.shuffle(by_kind[k])

    picked_sites: list[tuple[str, int, str, list[str]]] = []
    while len(picked_sites) < max_sites and any(by_kind.values()):
        for k in kinds:
            if by_kind[k]:
                picked_sites.append(by_kind[k].pop())
                if len(picked_sites) >= max_sites:
                    break

    muts: list[tuple[str, int, str, str]] = []
    for kind, site_idx, orig_tok, alts in picked_sites:
        for alt in alts[:alts_per_site]:
            muts.append((kind, site_idx, orig_tok, alt))
    return muts


def harvest_realc_dataset(
    split: str,
    max_functions: int = 240,
    sites_per_func: int = 6,
    alts_per_site: int = 1,
    add_sibling_pairs: bool = False,
    seed: int = 20261215,
    max_workers: int = 10,
    forbidden_sigs: set[str] | None = None,
) -> tuple[list[RealCSample], dict[str, int]]:
    """Harvest real-GCC-compiled reverse-repair examples with `-g` line maps & `CTypeDB` offsets."""
    rng = random.Random(seed)
    forbidden = set(forbidden_sigs or ())
    dec = ProbeBitDecoder()

    pool_rows = []
    for line in CORPUS_PATH.read_text(encoding="utf8").splitlines():
        r = json.loads(line)
        is_val = (r["project"] in VAL_PROJECTS) or (r.get("split") == "val")
        if split == "val" and not is_val:
            continue
        if split == "train" and is_val:
            continue
        if not (6 <= len(r["words"]) <= 96):
            continue
        if len(r["fn_c"]) > 3200:
            continue
        pool_rows.append(r)

    rng.shuffle(pool_rows)
    selected = pool_rows[:max_functions]

    # Pre-parse CTypeDB struct field byte offsets per unique context_c (fast ~0.1ms/fn)
    ctx_cache: dict[str, tuple[dict[str, set[int]], dict[str, set[int]]]] = {}
    row_field_maps: list[tuple[dict[str, set[int]], dict[str, set[int]]]] = []
    for r in selected:
        c = r["context_c"]
        if c not in ctx_cache:
            ctx_cache[c] = extract_struct_field_map(c)
        row_field_maps.append(ctx_cache[c])

    jobs: list[tuple[int, str, int, str, str, str]] = []
    for r_idx, r in enumerate(selected):
        dtoks = RT.lex_c(r["fn_c"])
        if len(dtoks) > 220:
            continue
        f_offs, _ = row_field_maps[r_idx]
        muts = propose_realc_mutations(
            r["fn_c"], r["context_c"], f_offs, rng,
            max_sites=sites_per_func, alts_per_site=alts_per_site,
        )
        for kind, site_idx, orig_tok, mut_tok in muts:
            mut_src = RT.apply_span_edit(r["fn_c"], dtoks, site_idx, site_idx + 1, [mut_tok])
            if mut_src != r["fn_c"]:
                jobs.append((r_idx, kind, site_idx, orig_tok, mut_tok, mut_src))

    stats = Counter()
    stats["selected_funcs"] = len(selected)
    stats["compile_jobs"] = len(jobs)

    base_elfs: dict[int, dict] = {}
    compiled_by_func: dict[int, list[tuple[str, int, str, str, str, dict, list[set[int]]]]] = defaultdict(list)

    with tempfile.TemporaryDirectory(prefix=f"realc2_{split}_") as work, ThreadPoolExecutor(max_workers=max_workers) as pool:
        work_p = Path(work)

        def run_base(item):
            r_idx, r = item
            elf, _ = compile_unit_with_linemap(r["recipe"], r["context_c"], r["fn_c"], r["function"], work_p, f"b{r_idx}", with_lines=False)
            return r_idx, elf

        for r_idx, elf in pool.map(run_base, enumerate(selected)):
            if elf and elf["words"] == selected[r_idx]["words"]:
                base_elfs[r_idx] = elf

        def run_job(item):
            ji, (r_idx, kind, site_idx, orig_tok, mut_tok, mut_src) = item
            if r_idx not in base_elfs:
                return ji, r_idx, kind, site_idx, orig_tok, mut_tok, mut_src, None, []
            r = selected[r_idx]
            elf, lmap = compile_unit_with_linemap(
                r["recipe"], r["context_c"], mut_src, r["function"], work_p, f"m{ji}", with_lines=True,
            )
            return ji, r_idx, kind, site_idx, orig_tok, mut_tok, mut_src, elf, lmap

        for ji, r_idx, kind, site_idx, orig_tok, mut_tok, mut_src, elf, lmap in pool.map(run_job, enumerate(jobs)):
            if not elf:
                stats["compile_fail"] += 1
                continue
            b_elf = base_elfs[r_idx]
            if elf["byte_sig"] == b_elf["byte_sig"]:
                stats["noop_asm"] += 1
                continue
            if elf["byte_sig"] in forbidden or b_elf["byte_sig"] in forbidden:
                stats["forbidden_skip"] += 1
                continue
            stats["compile_distinct"] += 1
            compiled_by_func[r_idx].append((kind, site_idx, orig_tok, mut_tok, mut_src, elf, lmap))

    samples: list[RealCSample] = []

    def make_sample(
        r: dict,
        kind: str,
        site_idx: int,
        draft_src: str,
        target_src: str,
        old_tok: str,
        target_tok: str,
        d_elf: dict,
        d_lmap: list[set[int]],
        t_elf: dict,
        f_offs: dict[str, set[int]],
        f_sizes: dict[str, set[int]],
        tag: str,
    ) -> RealCSample | None:
        d_words = normalize_corpus_words(d_elf["words"])
        d_rels = normalize_corpus_relocs(d_elf["relocs"])
        t_words = normalize_corpus_words(t_elf["words"])
        t_rels = normalize_corpus_relocs(t_elf["relocs"])
        eg = build_effect_graph_diff(
            d_words, d_rels, t_words, t_rels, decoder=dec,
            cur_rodata=d_elf.get("rodata"), tgt_rodata=t_elf.get("rodata"),
        )
        if eg.fovea.is_exact_match() or not eg.nodes:
            return None
        cands = build_realc_candidate_pool(draft_src, r["context_c"], eg, field_offsets=f_offs)
        if target_tok not in cands:
            stats["cand_pool_miss"] += 1
            if split == "train":
                cands.append(target_tok)
        else:
            stats["cand_pool_hit"] += 1
        return RealCSample(
            sample_id=f"{r['id']}_s{site_idx}_{tag}",
            project=r["project"],
            function=r["function"],
            split=split,
            kind=kind,
            recipe=r["recipe"],
            context_c=r["context_c"],
            draft_src=draft_src,
            target_src=target_src,
            site_idx=site_idx,
            old_tok=old_tok,
            target_tok=target_tok,
            draft_words=d_words,
            draft_relocs=d_rels,
            target_words=t_words,
            target_relocs=t_rels,
            draft_sig=d_elf["byte_sig"],
            target_sig=t_elf["byte_sig"],
            candidates=cands,
            group_draft_key=f"{r['id']}:s{site_idx}:d={d_elf['byte_sig']}",
            group_bit_key=f"{r['id']}:s{site_idx}:t={t_elf['byte_sig']}",
            family_key=f"{r['id']}:s{site_idx}",
            draft_line_to_asm=d_lmap,
            field_offsets=f_offs,
            field_sizes=f_sizes,
            draft_rodata=d_elf.get("rodata") or [],
            target_rodata=t_elf.get("rodata") or [],
        )

    for r_idx, mut_list in compiled_by_func.items():
        r = selected[r_idx]
        b_elf = base_elfs[r_idx]
        f_offs, f_sizes = row_field_maps[r_idx]

        by_site: dict[int, list[tuple[str, str, str, str, dict, list[set[int]]]]] = defaultdict(list)
        for kind, site_idx, orig_tok, mut_tok, mut_src, elf, lmap in mut_list:
            smp = make_sample(
                r, kind, site_idx, mut_src, r["fn_c"], mut_tok, orig_tok,
                elf, lmap, b_elf, f_offs, f_sizes, f"{mut_tok}_to_{orig_tok}",
            )
            if smp is not None:
                samples.append(smp)
                stats[f"kind:{kind}"] += 1
                by_site[site_idx].append((kind, orig_tok, mut_tok, mut_src, elf, lmap))

        # Add real-C counterfactual sibling pairs (same draft -> alternative sibling target!)
        # so CrossRelationalHead gets BOTH same-draft/diff-target push AND diff-draft/same-target pull!
        if add_sibling_pairs:
            for site_idx, entries in by_site.items():
                if len(entries) < 2:
                    continue
                k0, _orig, tok0, src0, elf0, lmap0 = entries[0]
                for _k1, _orig1, tok1, src1, elf1, _lmap1 in entries[1:3]:
                    if elf0["byte_sig"] == elf1["byte_sig"] or tok0 == tok1:
                        continue
                    smp_sib = make_sample(
                        r, k0, site_idx, src0, src1, tok0, tok1,
                        elf0, lmap0, elf1, f_offs, f_sizes, f"sib_{tok0}_to_{tok1}",
                    )
                    if smp_sib is not None:
                        samples.append(smp_sib)
                        stats["sibling_pairs_added"] += 1
                        stats[f"kind:{k0}"] += 1

    stats["total_samples"] = len(samples)
    return samples, dict(stats)
