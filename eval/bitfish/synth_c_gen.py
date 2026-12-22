"""Procedural KMC-Compiled C89 Function Generator for Breaking the 7.4k-Function Corpus Ceiling.

Synthesizes diverse, realistic N64/C89 functions with randomized struct layouts, local
variable live ranges, array indexing, bit-twiddling, float ops, helper calls, guards, and
2-5 statement bodies, compiles them with real KMC GCC 2.7.2 `-O2`, and harvests:
  - Single-token repairs (`var`, `field`, `op`, `const`, `type`) + sibling pairs,
  - Multi-token statement deletions (`insert`),
  - Full prefix from-scratch construction trajectories (`{ decls; }` -> `S_1` -> ... -> `S_k`).

Strictly zero-leakage: skips any function whose target `byte_sig` matches any val signature.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import random
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[2]
_RELJ_DIR = REPO_ROOT / "eval" / "results" / "relj-scratch-20261204"
for _p in (REPO_ROOT, _RELJ_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import relj_tok as RT  # type: ignore  # noqa: E402
from eval.bitfish.canon_data import UnifiedTask  # noqa: E402
from eval.bitfish.canon_model import MAX_OUT_LEN  # noqa: E402
from eval.bitfish.construct_curriculum import extract_top_level_body_statements  # noqa: E402
from eval.bitfish.effect_graph import (  # noqa: E402
    ProbeBitDecoder,
    build_effect_graph_diff,
    normalize_corpus_relocs,
    normalize_corpus_words,
)
from eval.bitfish.effect_model import MAX_C_TOKS  # noqa: E402
from eval.bitfish.realc_permuter import (  # noqa: E402
    compile_unit_with_linemap,
    extract_struct_field_map,
    propose_realc_mutations,
)
from eval.bitfish.skeleton import extract_deletable_statements  # noqa: E402

_FIELD_TYPES = ("int", "unsigned int", "short", "unsigned short", "signed char", "unsigned char", "float")
_INT_OPS = ("+", "-", "&", "|", "^")
_SHIFT_OPS = ("<<", ">>")
_CMP_OPS = ("<", "<=", ">", ">=", "==", "!=")
_SMALL_CONSTS = ("0", "1", "2", "3", "4", "7", "8", "15", "16", "31", "32", "64", "255", "-1")
_BIG_CONSTS = ("0x100", "0x3FF", "0x1000", "0x7FFF", "1000", "1024", "4096")
_FLOAT_CONSTS = ("0.5f", "1.0f", "2.0f", "0.25f", "-1.0f", "4.0f")


def _generate_one_unit(idx: int, rng: random.Random) -> dict:
    """Procedurally generate one self-contained C89 compilation unit + function."""
    # Randomized struct layout so CTypeDB byte offsets vary widely!
    n_fields = rng.randint(4, 7)
    field_specs = []
    int_fields = []
    flt_fields = []
    for fi in range(n_fields):
        ft = rng.choice(_FIELD_TYPES)
        fname = f"f{fi}_{rng.choice(('x','y','z','hp','id','cnt','flg','val','idx','pos','vel','st'))}"
        # Ensure unique field name
        fname = f"{fname}_{fi}"
        field_specs.append(f"    {ft} {fname};")
        if ft == "float":
            flt_fields.append(fname)
        else:
            int_fields.append(fname)
    if not int_fields:
        field_specs.append("    int f_i0;")
        int_fields.append("f_i0")
    if not flt_fields:
        field_specs.append("    float f_r0;")
        flt_fields.append("f_r0")

    ctx_lines = [
        "typedef struct SynthObj {",
        *field_specs,
        "} SynthObj;",
        "extern int ext_i1(int a);",
        "extern int ext_i2(int a, int b);",
        "extern void ext_v1(int a);",
        "extern void ext_v2(int a, int b);",
        "extern void ext_p1(SynthObj *p);",
        "extern float ext_f1(float x);",
        "extern int g_state;",
        "extern int g_limit;",
        "extern float g_scale;",
        "extern SynthObj g_obj;",
    ]
    context_c = "\n".join(ctx_lines) + "\n"

    # Function signature: mix of void/int/float return, struct ptr, int params, array ptr
    ret_kind = rng.choice(("int", "int", "void", "float"))
    use_ptr = rng.random() < 0.70
    use_arr = rng.random() < 0.35
    use_flt = (ret_kind == "float") or (rng.random() < 0.30)

    params = []
    int_vars = []
    flt_vars = []
    if use_ptr:
        params.append("SynthObj *obj")
    n_ip = rng.randint(1, 3)
    for pi in range(n_ip):
        pname = ("a", "b", "c")[pi]
        ptype = rng.choice(("int", "int", "unsigned int", "short"))
        params.append(f"{ptype} {pname}")
        int_vars.append(pname)
    if use_arr:
        params.append("int *arr")
    if use_flt:
        params.append("float fv")
        flt_vars.append("fv")

    # Local variables (creates real live-range & register-coloring diversity!)
    decls = []
    n_loc = rng.randint(1, 3)
    for li in range(n_loc):
        lname = f"t{li}"
        decls.append(f"    int {lname};")
        int_vars.append(lname)
    if use_flt and rng.random() < 0.6:
        decls.append("    float fx;")
        flt_vars.append("fx")

    def _i_expr() -> str:
        r = rng.random()
        if r < 0.35:
            return rng.choice(int_vars)
        if r < 0.55 and use_ptr:
            return f"obj->{rng.choice(int_fields)}"
        if r < 0.70:
            return f"{rng.choice(int_vars)} {rng.choice(_INT_OPS)} {rng.choice(int_vars)}"
        if r < 0.85:
            c = rng.choice(_SMALL_CONSTS if rng.random() < 0.8 else _BIG_CONSTS)
            return f"{rng.choice(int_vars)} {rng.choice(_INT_OPS)} {c}"
        if use_arr and r < 0.93:
            return f"arr[{rng.choice(int_vars[:n_ip])}]"
        return f"g_state"

    def _f_expr() -> str:
        r = rng.random()
        if r < 0.4 and flt_vars:
            return f"{rng.choice(flt_vars)} {rng.choice(('+', '-', '*'))} {rng.choice(_FLOAT_CONSTS)}"
        if use_ptr and r < 0.75:
            return f"obj->{rng.choice(flt_fields)} {rng.choice(('+', '-', '*'))} g_scale"
        return f"ext_f1({rng.choice(flt_vars) if flt_vars else 'g_scale'})"

    # Build 2..6 statements ensuring locals are defined before use so KMC GCC keeps them alive!
    stmts = []
    defined_locals = set(int_vars[:n_ip]) | set(flt_vars[:1] if use_flt else ())
    n_stmts = rng.randint(2, 6)
    for si in range(n_stmts - 1):
        # First initialize any undefined local if chosen
        undef_int = [v for v in int_vars if v not in defined_locals]
        if undef_int and rng.random() < 0.65:
            lhs = undef_int[0]
            defined_locals.add(lhs)
            kind = rng.choice(("arith", "call", "field", "shift", "cast", "ternary"))
            vsrc = rng.choice(list(defined_locals - {lhs}) or ["g_state"])
            if kind == "call":
                stmts.append(f"    {lhs} = ext_i1({vsrc});")
            elif kind == "field" and use_ptr:
                stmts.append(f"    {lhs} = obj->{rng.choice(int_fields)} + {rng.choice(_SMALL_CONSTS)};")
            elif kind == "shift":
                stmts.append(f"    {lhs} = ({vsrc} {rng.choice(_SHIFT_OPS)} {rng.choice(('1','2','3','4'))}) + {rng.choice(_SMALL_CONSTS)};")
            elif kind == "cast":
                ctype = rng.choice(("short", "unsigned short", "signed char", "unsigned char"))
                stmts.append(f"    {lhs} = ({ctype})({vsrc} + {rng.choice(_SMALL_CONSTS)});")
            elif kind == "ternary":
                stmts.append(f"    {lhs} = ({vsrc} {rng.choice(_CMP_OPS)} {rng.choice(_SMALL_CONSTS)}) ? {vsrc} : {rng.choice(_SMALL_CONSTS)};")
            else:
                stmts.append(f"    {lhs} = {vsrc} {rng.choice(_INT_OPS)} {rng.choice(_SMALL_CONSTS)};")
            continue

        avail_int = [v for v in int_vars if v in defined_locals] or ["g_state"]
        act = rng.choice((
            "ptr_write", "arr_write", "guard", "call_v", "global_upd",
            "flt_upd", "local_upd", "for_loop", "while_loop", "switch_stmt",
            "if_else", "compound_field", "ptr_field_const",
        ))
        if act == "ptr_write" and use_ptr:
            stmts.append(f"    obj->{rng.choice(int_fields)} = {rng.choice(avail_int)} {rng.choice(_INT_OPS)} {rng.choice(_SMALL_CONSTS)};")
        elif act == "ptr_field_const" and use_ptr:
            stmts.append(f"    obj->{rng.choice(int_fields)} = {rng.choice(_SMALL_CONSTS)};")
        elif act == "compound_field" and use_ptr:
            cop = rng.choice(("+=", "-=", "|=", "&=", "^="))
            stmts.append(f"    obj->{rng.choice(int_fields)} {cop} {rng.choice(avail_int)};")
        elif act == "arr_write" and use_arr:
            stmts.append(f"    arr[{rng.choice(avail_int)}] = {rng.choice(avail_int)} + {rng.choice(_SMALL_CONSTS)};")
        elif act == "for_loop" and use_arr and len(avail_int) >= 2:
            idx_v = avail_int[0]
            acc_v = avail_int[-1]
            bound = rng.choice(("4", "8", "16", "g_limit"))
            if rng.random() < 0.45:
                stmts.append(f"    for ({idx_v} = 0; {idx_v} < {bound}; {idx_v}++) {{ if (arr[{idx_v}] == 0) {rng.choice(('break;', 'continue;'))} {acc_v} += arr[{idx_v}]; }}")
            else:
                stmts.append(f"    for ({idx_v} = 0; {idx_v} < {bound}; {idx_v}++) {{ {acc_v} += arr[{idx_v}]; }}")
        elif act == "while_loop" and len(avail_int) >= 2:
            v1, v2 = avail_int[0], avail_int[-1]
            stmts.append(f"    while ({v1} > 0) {{ {v2} += {v1}; {v1}--; if ({v2} > {rng.choice(('16', '32', '64'))}) break; }}")
        elif act == "switch_stmt" and use_ptr:
            v1 = rng.choice(avail_int)
            f1 = rng.choice(int_fields)
            stmts.append(
                f"    switch ({v1}) {{ case 0: obj->{f1} = {rng.choice(_SMALL_CONSTS)}; break; "
                f"case 1: obj->{f1} = {rng.choice(_SMALL_CONSTS)}; break; "
                f"default: obj->{f1} = 0; break; }}"
            )
        elif act == "if_else" and len(avail_int) >= 2:
            v1, v2 = avail_int[0], avail_int[-1]
            stmts.append(f"    if ({v1} {rng.choice(_CMP_OPS)} {rng.choice(_SMALL_CONSTS)}) {{ {v2} = {v1} + {rng.choice(_SMALL_CONSTS)}; }} else {{ {v2} = {v1} - {rng.choice(_SMALL_CONSTS)}; }}")
        elif act == "guard":
            v1 = rng.choice(avail_int)
            rhs = rng.choice(avail_int) if rng.random() < 0.5 else rng.choice(_SMALL_CONSTS)
            if ret_kind == "int":
                stmts.append(f"    if ({v1} {rng.choice(_CMP_OPS)} {rhs}) return {rng.choice(_SMALL_CONSTS)};")
            elif ret_kind == "void":
                stmts.append(f"    if ({v1} {rng.choice(_CMP_OPS)} {rhs}) return;")
            else:
                stmts.append(f"    if ({v1} {rng.choice(_CMP_OPS)} {rhs}) return {rng.choice(_FLOAT_CONSTS)};")
        elif act == "call_v":
            if use_ptr and rng.random() < 0.35:
                stmts.append("    ext_p1(obj);")
            elif rng.random() < 0.5:
                stmts.append(f"    ext_v1({rng.choice(avail_int)});")
            else:
                stmts.append(f"    ext_v2({rng.choice(avail_int)}, {rng.choice(avail_int)});")
        elif act == "flt_upd" and use_flt:
            if "fx" in flt_vars and "fx" not in defined_locals:
                defined_locals.add("fx")
                stmts.append(f"    fx = {_f_expr()};")
            elif use_ptr:
                stmts.append(f"    obj->{rng.choice(flt_fields)} = {_f_expr()};")
            else:
                stmts.append(f"    g_scale = {_f_expr()};")
        elif act == "global_upd":
            stmts.append(f"    g_state = {rng.choice(avail_int)} {rng.choice(_INT_OPS)} g_limit;")
        else:
            v1 = rng.choice(avail_int)
            stmts.append(f"    {v1} = {v1} {rng.choice(_INT_OPS)} {rng.choice(_SMALL_CONSTS)};")

    # Final statement: use defined locals so they aren't dead-code eliminated!
    avail_int = [v for v in int_vars if v in defined_locals] or ["g_state"]
    if ret_kind == "int":
        if len(avail_int) >= 2:
            stmts.append(f"    return {avail_int[-1]} {rng.choice(('+', '-', '^'))} {avail_int[0]};")
        else:
            stmts.append(f"    return {avail_int[0]};")
    elif ret_kind == "float":
        if "fx" in defined_locals:
            stmts.append("    return fx;")
        elif use_ptr:
            stmts.append(f"    return obj->{rng.choice(flt_fields)};")
        else:
            stmts.append("    return fv + g_scale;")
    else:
        if use_ptr:
            stmts.append(f"    obj->{rng.choice(int_fields)} = {avail_int[-1]};")
        else:
            stmts.append(f"    g_state = {avail_int[-1]};")

    fn_name = f"synth_fn_{idx}"
    fn_c = f"{ret_kind} {fn_name}({', '.join(params)}) {{\n" + "\n".join(decls + stmts) + "\n}\n"
    return {
        "id": f"synth_{idx}",
        "project": "synth_kmc",
        "function": fn_name,
        "recipe": "kmc-O2",
        "context_c": context_c,
        "fn_c": fn_c,
    }


def harvest_procedural_kmc_tasks(
    n_funcs: int = 2400,
    forbidden_sigs: set[str] | None = None,
    seed: int = 20261220,
    max_workers: int = 10,
) -> tuple[list[UnifiedTask], dict[str, int]]:
    """Generate, compile, and harvest tasks from `n_funcs` brand-new procedural C89 functions."""
    rng = random.Random(seed)
    forbidden = set(forbidden_sigs or ())
    dec = ProbeBitDecoder()

    units = [_generate_one_unit(i, rng) for i in range(n_funcs)]
    fmaps = [extract_struct_field_map(u["context_c"]) for u in units]

    jobs = []
    for u_idx, u in enumerate(units):
        dtoks = RT.lex_c(u["fn_c"])
        if len(dtoks) >= MAX_C_TOKS - 4:
            continue
        f_offs, _ = fmaps[u_idx]

        # 1. Single-token mutations (var, field, op, const, type)
        muts = propose_realc_mutations(u["fn_c"], u["context_c"], f_offs, rng, max_sites=4, alts_per_site=2)
        for kind, site_idx, orig_tok, mut_tok in muts:
            mut_src = RT.apply_span_edit(u["fn_c"], dtoks, site_idx, site_idx + 1, [mut_tok])
            if mut_src != u["fn_c"]:
                jobs.append((u_idx, 1, kind, site_idx, [orig_tok], f"sm_{mut_tok}", mut_src))

        # 2. Single-statement deletions (insert)
        stmts = extract_deletable_statements(dtoks)
        if stmts:
            rng.shuffle(stmts)
            for start_i, end_i, stmt_toks in stmts[:3]:
                if len(stmt_toks) <= MAX_OUT_LEN - 1:
                    red_src = RT.apply_span_edit(u["fn_c"], dtoks, start_i, end_i, [])
                    if red_src != u["fn_c"]:
                        jobs.append((u_idx, 0, "insert", start_i, list(stmt_toks), f"sd_{start_i}_{end_i}", red_src))

        # 3. Full prefix construction trajectories (`{}` -> S_1 -> ... -> S_k)
        _rs, _bc, top_stmts = extract_top_level_body_statements(dtoks)
        if top_stmts:
            for m in range(len(top_stmts)):
                del_s = top_stmts[m][0]
                del_e = top_stmts[-1][1]
                pref_src = RT.apply_span_edit(u["fn_c"], dtoks, del_s, del_e, [])
                if pref_src != u["fn_c"]:
                    jobs.append((u_idx, 0, "construct", del_s, list(top_stmts[m][2]), f"sp_{m}", pref_src))

    stats = Counter()
    stats["synth_funcs_gen"] = n_funcs
    stats["synth_jobs"] = len(jobs)

    base_elfs: dict[int, dict] = {}
    compiled_by_func: dict[int, list] = defaultdict(list)

    with tempfile.TemporaryDirectory(prefix="synth_kmc_") as work, ThreadPoolExecutor(max_workers=max_workers) as pool:
        work_p = Path(work)

        def run_base(item):
            u_idx, u = item
            elf, _ = compile_unit_with_linemap(u["recipe"], u["context_c"], u["fn_c"], u["function"], work_p, f"sb{u_idx}", with_lines=False)
            return u_idx, elf

        for u_idx, elf in pool.map(run_base, enumerate(units)):
            if elf and 4 <= len(elf["words"]) <= 110 and elf["byte_sig"] not in forbidden:
                base_elfs[u_idx] = elf
        stats["synth_base_ok"] = len(base_elfs)

        def run_job(item):
            ji, (u_idx, mode, kind, site_idx, tgt_toks, lbl, draft_src) = item
            if u_idx not in base_elfs:
                return u_idx, mode, kind, site_idx, tgt_toks, lbl, draft_src, None, []
            u = units[u_idx]
            elf, lmap = compile_unit_with_linemap(u["recipe"], u["context_c"], draft_src, u["function"], work_p, f"sj{ji}", with_lines=True)
            return u_idx, mode, kind, site_idx, tgt_toks, lbl, draft_src, elf, lmap

        for u_idx, mode, kind, site_idx, tgt_toks, lbl, draft_src, elf, lmap in pool.map(run_job, enumerate(jobs)):
            if not elf:
                stats["compile_fail"] += 1
                continue
            b_elf = base_elfs[u_idx]
            if elf["byte_sig"] == b_elf["byte_sig"]:
                stats["noop_asm"] += 1
                continue
            stats["compile_ok"] += 1
            compiled_by_func[u_idx].append((mode, kind, site_idx, tgt_toks, lbl, draft_src, elf, lmap))

    tasks: list[UnifiedTask] = []
    for u_idx, entries in compiled_by_func.items():
        u = units[u_idx]
        b_elf = base_elfs[u_idx]
        f_offs, f_sizes = fmaps[u_idx]
        t_words = normalize_corpus_words(b_elf["words"])
        t_rels = normalize_corpus_relocs(b_elf["relocs"])

        for mode, kind, site_idx, tgt_toks, lbl, draft_src, elf, lmap in entries:
            d_toks = RT.lex_c(draft_src)
            if site_idx >= len(d_toks) or len(d_toks) >= MAX_C_TOKS:
                continue
            d_words = normalize_corpus_words(elf["words"])
            d_rels = normalize_corpus_relocs(elf["relocs"])
            eg = build_effect_graph_diff(
                d_words, d_rels, t_words, t_rels, decoder=dec, max_nodes=64,
                cur_rodata=elf.get("rodata"), tgt_rodata=b_elf.get("rodata"),
            )
            if eg.fovea.is_exact_match() or not eg.nodes:
                continue
            tasks.append(UnifiedTask(
                task_id=f"{u['id']}_{lbl}",
                project=u["project"], function=u["function"], split="train",
                kind=kind, edit_mode=mode, recipe=u["recipe"], context_c=u["context_c"],
                draft_src=draft_src, target_src=u["fn_c"], site_idx=site_idx,
                target_tokens=tgt_toks, draft_words=d_words, draft_relocs=d_rels,
                target_words=t_words, target_relocs=t_rels,
                draft_sig=elf["byte_sig"], target_sig=b_elf["byte_sig"],
                group_draft_key=f"{u['id']}:s{site_idx}:d={elf['byte_sig']}",
                group_bit_key=f"{u['id']}:s{site_idx}:t={b_elf['byte_sig']}",
                family_key=f"{u['id']}:s{site_idx}",
                draft_line_to_asm=lmap, field_offsets=f_offs, field_sizes=f_sizes,
                draft_rodata=elf.get("rodata") or [], target_rodata=b_elf.get("rodata") or [],
                eg=eg,
            ))
            stats[f"kind:{kind}"] += 1

    stats["total_synth_tasks"] = len(tasks)
    return tasks, dict(stats)
