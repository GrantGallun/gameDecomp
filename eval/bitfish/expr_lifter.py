"""General Deterministic MIPS32 -> Symbolic C Expression Lifter (Zero Templates).

Lifts missing (`+` inserted) MIPS instruction blocks from raw 32-bit binary words,
relocations, and blind `context_c` declarations into clean C statements, using:
  1. Blind C89 header & struct-layout parser (function prototypes/arities, 1-level
     and 2-level nested struct member offset resolution, global/array types).
  2. MIPS32 delay-slot-aware symbolic value-flow execution across the full target
     function (so live-in registers like `$s0` or `$a0` trace all the way back to
     function entry or earlier unchanged loads/assignments).
  3. Register & `$sp`-slot grounding to real C parameter/local variable names via
     ABI entry slots + local `-g` PC-window liveness.
  4. Exact PC-gap insertion site anchoring into `draft_src`.

Designed both as:
  - A standalone zero-shot symbolic lifter (Pass 1), and
  - A structural front-end whose lifted draft turns hard 8-12 token multi-token
    `insert` tasks into 1-token lock-and-key repairs for our 14.6M neural polisher!
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import re
import struct
from typing import Any, Sequence

import relj_tok as RT  # type: ignore
from eval.bitfish.canonical_v3 import (
    FIXED_SET_V3,
    _local_var_liveness,
    _sp_offset_of_word,
    extract_context_typedefs,
)
from eval.bitfish.effect_graph import (
    EffectGraphDiff,
    ProbeBitDecoder,
    _is_frame_spill_word,
)
from eval.bitfish.fovea import (
    MIPS_REGS,
    decode_word,
    parse_reloc_map,
    reloc_symbols,
    word_defs_uses,
)

# Standard MIPS32 C89 primitive sizes & alignments (bytes)
_PRIM_LAYOUT: dict[str, tuple[int, int]] = {
    "char": (1, 1), "signed char": (1, 1), "unsigned char": (1, 1), "u8": (1, 1), "s8": (1, 1), "byte": (1, 1), "uint8_t": (1, 1), "int8_t": (1, 1),
    "short": (2, 2), "signed short": (2, 2), "unsigned short": (2, 2), "u16": (2, 2), "s16": (2, 2), "uint16_t": (2, 2), "int16_t": (2, 2),
    "int": (4, 4), "signed int": (4, 4), "unsigned int": (4, 4), "unsigned": (4, 4), "signed": (4, 4),
    "long": (4, 4), "unsigned long": (4, 4), "signed long": (4, 4),
    "u32": (4, 4), "s32": (4, 4), "uint32_t": (4, 4), "int32_t": (4, 4), "size_t": (4, 4), "ptrdiff_t": (4, 4), "qboolean": (4, 4), "bool": (4, 4),
    "float": (4, 4), "f32": (4, 4), "vec_t": (4, 4),
    "double": (8, 8), "f64": (8, 8), "long long": (8, 8), "unsigned long long": (8, 8), "u64": (8, 8), "s64": (8, 8),
}

_C_KEYWORDS = frozenset({
    "auto", "break", "case", "char", "const", "continue", "default", "do", "double",
    "else", "enum", "extern", "float", "for", "goto", "if", "int", "long", "register",
    "return", "short", "signed", "sizeof", "static", "struct", "switch", "typedef",
    "union", "unsigned", "void", "volatile", "while",
})

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# ---------------------------------------------------------------------------
# 1. Blind C89 Context Parser (Structs, Nested Offsets, Prototypes, Locals)
# ---------------------------------------------------------------------------

@dataclass
class StructFieldInfo:
    name: str
    offset: int
    size: int
    type_name: str
    is_ptr: bool = False
    is_array: bool = False
    array_len: int = 0
    elem_size: int = 4


@dataclass
class CContextInfo:
    """Blindly parsed type/prototype/symbol knowledge from `context_c` + `draft_src`."""
    func_ret_type: str = "void"
    func_ret_is_void: bool = True
    func_ret_is_float: bool = False
    params: list[tuple[str, str, bool]] = field(default_factory=list)   # (name, base_type, is_ptr)
    locals: list[tuple[str, str, bool]] = field(default_factory=list)   # (name, base_type, is_ptr)
    var_types: dict[str, tuple[str, bool, bool]] = field(default_factory=dict)  # name -> (base_type, is_ptr, is_array)
    func_arities: dict[str, tuple[int, list[str]]] = field(default_factory=dict)  # fn -> (n_args, [arg_types])
    func_ret_types: dict[str, str] = field(default_factory=dict)
    structs: dict[str, list[StructFieldInfo]] = field(default_factory=dict)  # type_name -> fields
    struct_sizes: dict[str, tuple[int, int]] = field(default_factory=dict)  # type_name -> (size, align)
    typedef_aliases: dict[str, tuple[str, int, bool]] = field(default_factory=dict)  # name -> (base, arr_len, is_ptr)
    global_vars: dict[str, tuple[str, bool, bool]] = field(default_factory=dict)  # name -> (base_type, is_ptr, is_array)
    typedef_names: set[str] = field(default_factory=set)
    field_offsets: dict[str, set[int]] = field(default_factory=dict)
    field_sizes: dict[str, set[int]] = field(default_factory=dict)

    def resolve_member_path(self, base_type: str, offset: int, width: int = 0, is_ptr: bool = True) -> list[str]:
        """Resolve byte `offset` on `base_type` to 1-level or 2-level C member paths."""
        sep = "->" if is_ptr else "."
        out: list[str] = []
        btype = base_type.replace("struct ", "").replace("const ", "").strip()
        if btype in self.typedef_aliases:
            btype = self.typedef_aliases[btype][0]
        fields = self.structs.get(btype)
        if fields:
            # 1-level exact match
            for f in fields:
                if f.offset == offset:
                    if width == 0 or f.size == width or f.is_array or (f.is_ptr and width == 4):
                        out.append(f"{sep}{f.name}")
                elif f.is_array and f.elem_size > 0 and f.offset <= offset < f.offset + f.size:
                    rem = offset - f.offset
                    if rem % f.elem_size == 0:
                        idx = rem // f.elem_size
                        out.append(f"{sep}{f.name}[{idx}]")
            # 2-level nested struct match (e.g. `ent->v.waterlevel`!)
            for f in fields:
                if not f.is_ptr and not f.is_array and f.offset <= offset < f.offset + f.size:
                    sub_t = f.type_name.replace("struct ", "").replace("const ", "").strip()
                    if sub_t in self.typedef_aliases:
                        sub_t = self.typedef_aliases[sub_t][0]
                    sub_fields = self.structs.get(sub_t)
                    if sub_fields:
                        sub_off = offset - f.offset
                        for sf in sub_fields:
                            if sf.offset == sub_off:
                                if width == 0 or sf.size == width or sf.is_array or (sf.is_ptr and width == 4):
                                    p = f"{sep}{f.name}.{sf.name}"
                                    if p not in out:
                                        out.append(p)
                            elif sf.is_array and sf.elem_size > 0 and sf.offset <= sub_off < sf.offset + sf.size:
                                rem = sub_off - sf.offset
                                if rem % sf.elem_size == 0:
                                    idx = rem // sf.elem_size
                                    p = f"{sep}{f.name}.{sf.name}[{idx}]"
                                    if p not in out:
                                        out.append(p)
        if out:
            return out
        # Fallback: match against flat `field_offsets` / `field_sizes` from the compiler context
        if self.field_offsets:
            cands = []
            for fname, offs in self.field_offsets.items():
                if offset in offs:
                    szs = self.field_sizes.get(fname, set())
                    score = 2 if (width > 0 and width in szs) else 1
                    cands.append((score, fname))
            cands.sort(key=lambda x: (-x[0], x[1]))
            for _sc, fname in cands[:3]:
                out.append(f"{sep}{fname}")
        return out


def _strip_comments(code: str) -> str:
    code = re.sub(r"/\*.*?\*/", " ", code, flags=re.S)
    code = re.sub(r"//[^\n]*", " ", code)
    return code


def _clean_type_str(raw: str) -> tuple[str, bool]:
    s = re.sub(r"\b(static|extern|register|const|volatile|inline)\b", " ", raw)
    is_ptr = "*" in s
    s = s.replace("*", " ")
    s = " ".join(s.split())
    return s, is_ptr


def _type_layout(
    tstr: str,
    is_ptr: bool,
    structs: dict[str, list[StructFieldInfo]],
    struct_sizes: dict[str, tuple[int, int]],
    typedef_aliases: dict[str, tuple[str, int, bool]],
    typedef_info: dict[str, tuple[int, int]],
) -> tuple[int, int]:
    if is_ptr:
        return (4, 4)
    t = tstr.replace("struct ", "").replace("union ", "").strip()
    if t in _PRIM_LAYOUT:
        return _PRIM_LAYOUT[t]
    if t in struct_sizes:
        return struct_sizes[t]
    if t in typedef_aliases:
        base, arr_len, alias_ptr = typedef_aliases[t]
        if alias_ptr:
            return (4, 4)
        es, ea = _type_layout(base, False, structs, struct_sizes, typedef_aliases, typedef_info)
        return (es * max(1, arr_len), ea)
    if t in typedef_info and typedef_info[t][0] > 0:
        w = typedef_info[t][0]
        return (w, min(w, 8))
    return (4, 4)


def parse_c_context(
    context_c: str,
    draft_src: str,
    field_offsets: dict[str, set[int]] | None = None,
    field_sizes: dict[str, set[int]] | None = None,
) -> CContextInfo:
    """Blindly parse structs, typedefs, function prototypes, params, and locals."""
    info = CContextInfo(
        field_offsets=dict(field_offsets or {}),
        field_sizes=dict(field_sizes or {}),
    )
    ctx = _strip_comments(context_c or "")
    typedef_info = extract_context_typedefs(ctx)
    info.typedef_names = set(typedef_info.keys())

    # 1. Simple typedef aliases (including array typedefs like `typedef float vec3_t[3];`)
    for m in re.finditer(r"\btypedef\s+([^;{}]{1,100}?)\s+([A-Za-z_]\w*)\s*(?:\[(\d+)\])?\s*;", ctx):
        lhs, name, arr_s = m.group(1), m.group(2), m.group(3)
        base, is_ptr = _clean_type_str(lhs)
        arr_len = int(arr_s) if arr_s else 0
        if name not in _C_KEYWORDS:
            info.typedef_aliases[name] = (base, arr_len, is_ptr)

    # 2. Parse struct definitions in order (so nested structs resolve cleanly!)
    # Match `typedef struct [tag] { body } Name;` or `struct tag { body };`
    struct_pat = re.compile(
        r"(typedef\s+)?(struct|union)\s*([A-Za-z_]\w*)?\s*\{([^{}]*)\}\s*([A-Za-z_]\w*)?\s*;",
        flags=re.S,
    )
    for m in struct_pat.finditer(ctx):
        is_union = (m.group(2) == "union")
        tag = m.group(3) or ""
        body = m.group(4) or ""
        tname = m.group(5) or ""
        names = [n for n in (tag, tname) if n and n not in _C_KEYWORDS]
        if not names:
            continue
        fields: list[StructFieldInfo] = []
        off = 0
        max_align = 1
        max_size = 0
        for decl in body.split(";"):
            decl = decl.strip()
            if not decl or decl.startswith("#"):
                continue
            # Handle function pointer fields: `ret (*name)(args)`
            fp_m = re.search(r"\(\s*\*\s*([A-Za-z_]\w*)\s*\)\s*\(", decl)
            if fp_m:
                fname = fp_m.group(1)
                if not is_union:
                    off = (off + 3) & ~3
                fields.append(StructFieldInfo(fname, 0 if is_union else off, 4, "void", is_ptr=True, elem_size=4))
                max_align = max(max_align, 4)
                if is_union:
                    max_size = max(max_size, 4)
                else:
                    off += 4
                continue
            # Split multi-declarator lines: `int a, b[4], *c`
            # Find base type before first declarator
            parts = decl.split(",")
            first = parts[0].strip()
            fm = re.match(r"^(.*?)(\**\s*[A-Za-z_]\w*(?:\s*\[\s*[^]]*\s*\])*)\s*$", first)
            if not fm:
                continue
            raw_base = fm.group(1).strip()
            if not raw_base:
                continue
            decls = [fm.group(2).strip()] + [p.strip() for p in parts[1:]]
            base_clean, base_ptr = _clean_type_str(raw_base)
            for d_item in decls:
                dm = re.match(r"^(\**)\s*([A-Za-z_]\w*)(.*)$", d_item)
                if not dm:
                    continue
                stars, fname, suffix = dm.group(1), dm.group(2), dm.group(3)
                is_ptr = base_ptr or bool(stars)
                arr_dims = [int(x) for x in re.findall(r"\[\s*(\d+)\s*\]", suffix)]
                is_arr = bool(arr_dims)
                arr_len = 1
                for ad in arr_dims:
                    arr_len *= ad
                # Check if base_clean itself is an array typedef like `vec3_t`
                if not is_ptr and not is_arr and base_clean in info.typedef_aliases:
                    ab, al, ap = info.typedef_aliases[base_clean]
                    if al > 0 and not ap:
                        is_arr = True
                        arr_len = al
                        elem_sz, align = _type_layout(ab, False, info.structs, info.struct_sizes, info.typedef_aliases, typedef_info)
                        f_sz = elem_sz * arr_len
                    else:
                        elem_sz, align = _type_layout(base_clean, is_ptr, info.structs, info.struct_sizes, info.typedef_aliases, typedef_info)
                        f_sz = elem_sz
                else:
                    elem_sz, align = _type_layout(base_clean, is_ptr, info.structs, info.struct_sizes, info.typedef_aliases, typedef_info)
                    f_sz = elem_sz * arr_len if is_arr else elem_sz
                max_align = max(max_align, align)
                if is_union:
                    f_off = 0
                    max_size = max(max_size, f_sz)
                else:
                    off = (off + align - 1) & ~(align - 1)
                    f_off = off
                    off += f_sz
                fields.append(StructFieldInfo(
                    name=fname, offset=f_off, size=f_sz, type_name=base_clean,
                    is_ptr=is_ptr, is_array=is_arr, array_len=arr_len if is_arr else 0, elem_size=elem_sz,
                ))
        tot_sz = max_size if is_union else off
        tot_sz = (tot_sz + max_align - 1) & ~(max_align - 1)
        for nm in names:
            info.structs[nm] = fields
            info.struct_sizes[nm] = (max(tot_sz, 1), max_align)

    # 3. Parse function prototypes in `context_c`: `ret fn_name(arg1, arg2);`
    proto_pat = re.compile(r"([A-Za-z_][\w\s\*]{0,60}?)\b([A-Za-z_]\w*)\s*\(([^;{}()]{0,240})\)\s*;")
    for m in proto_pat.finditer(ctx):
        ret_raw, fname, args_raw = m.group(1).strip(), m.group(2), m.group(3).strip()
        if fname in _C_KEYWORDS or ret_raw.startswith("typedef") or ret_raw.startswith("#"):
            continue
        if not args_raw or args_raw == "void":
            info.func_arities[fname] = (0, [])
        else:
            arg_list = [a.strip() for a in args_raw.split(",") if a.strip()]
            if any(a == "..." for a in arg_list):
                # Variadic: store minimum fixed arg count as negative marker? Better: keep fixed count
                fixed = [a for a in arg_list if a != "..."]
                info.func_arities[fname] = (len(fixed), fixed)
            else:
                info.func_arities[fname] = (len(arg_list), arg_list)
        info.func_ret_types[fname] = ret_raw

    # 4. Parse global variable declarations in `context_c`
    for m in re.finditer(r"(?:^|\n)\s*(?:extern\s+|static\s+)?((?:const\s+|unsigned\s+|signed\s+|struct\s+|union\s+)?[A-Za-z_]\w*(?:\s*\*)*)\s+(\**\s*[A-Za-z_]\w*)(\s*\[\s*[^]]*\s*\])?\s*(?:=|;)", ctx):
        t_raw, name_raw, arr_raw = m.group(1).strip(), m.group(2).strip(), m.group(3)
        if any(k in t_raw.split() for k in ("typedef", "return", "if", "else", "for", "while", "switch", "case")):
            continue
        is_ptr = ("*" in t_raw) or ("*" in name_raw)
        gname = name_raw.lstrip("*").strip()
        if not _IDENT_RE.match(gname) or gname in _C_KEYWORDS:
            continue
        btype, _ = _clean_type_str(t_raw)
        is_arr = bool(arr_raw)
        info.global_vars[gname] = (btype, is_ptr, is_arr)

    # 5. Parse current function signature and local declarations from `draft_src`
    src_clean = _strip_comments(draft_src or "")
    brace_pos = src_clean.find("{")
    if brace_pos > 0:
        header = src_clean[:brace_pos]
        hm = re.search(r"^(.*?)\b([A-Za-z_]\w*)\s*\(([^)]*)\)\s*$", header, flags=re.S)
        if hm:
            ret_t, is_ret_ptr = _clean_type_str(hm.group(1))
            info.func_ret_type = ret_t + ("*" if is_ret_ptr else "")
            info.func_ret_is_void = (ret_t == "void" and not is_ret_ptr)
            info.func_ret_is_float = (not is_ret_ptr and ret_t in ("float", "double", "f32", "f64", "vec_t"))
            p_raw = hm.group(3).strip()
            if p_raw and p_raw != "void":
                for p in p_raw.split(","):
                    p = p.strip()
                    if not p or p == "...":
                        continue
                    pm = re.match(r"^(.*?)(\**\s*[A-Za-z_]\w*)(?:\s*\[[^]]*\])?\s*$", p)
                    if pm:
                        bt, bp = _clean_type_str(pm.group(1))
                        nr = pm.group(2).strip()
                        ip = bp or ("*" in nr) or ("[" in p)
                        pn = nr.lstrip("*").strip()
                        if _IDENT_RE.match(pn) and pn not in _C_KEYWORDS:
                            info.params.append((pn, bt, ip))
                            info.var_types[pn] = (bt, ip, "[" in p)

        # Parse local variable declarations inside function body (leading block before first non-decl stmt)
        body = src_clean[brace_pos + 1:]
        for line in body.splitlines():
            ln = line.strip()
            if not ln or ln.startswith("#") or ln == "{":
                continue
            if ln.startswith("}"):
                break
            # Match local declaration: `type [*]name[= init], ...;`
            # Avoid matching statements like `a = b;` or `fn(x);`
            dm = re.match(
                r"^((?:register\s+|const\s+|static\s+|unsigned\s+|signed\s+|struct\s+|union\s+)?[A-Za-z_]\w*(?:\s*\*)*)\s+(.+);$",
                ln,
            )
            if not dm:
                continue
            lead_tok = dm.group(1).split()[0]
            if lead_tok in ("return", "if", "else", "for", "while", "switch", "case", "goto", "break", "continue"):
                continue
            # Check that first token looks like a type (primitive, typedef, struct, or ends with _t)
            bt, bp = _clean_type_str(dm.group(1))
            if (
                bt not in _PRIM_LAYOUT
                and bt not in info.structs
                and bt not in info.typedef_aliases
                and bt not in typedef_info
                and not dm.group(1).startswith(("struct ", "union ", "unsigned ", "signed ", "const ", "static ", "register "))
                and not bt.endswith("_t")
                and bt != "void"
            ):
                continue
            rest = dm.group(2)
            # Split declarators by top-level commas
            for item in rest.split(","):
                item = item.split("=", 1)[0].strip()
                im = re.match(r"^(\**)\s*([A-Za-z_]\w*)(\s*\[[^]]*\])?$", item)
                if im:
                    stars, vname, arr = im.group(1), im.group(2), im.group(3)
                    if _IDENT_RE.match(vname) and vname not in _C_KEYWORDS:
                        ip = bp or bool(stars)
                        ia = bool(arr)
                        info.locals.append((vname, bt, ip))
                        info.var_types[vname] = (bt, ip, ia)

    # Also merge globals into var_types
    for gn, gt in info.global_vars.items():
        if gn not in info.var_types:
            info.var_types[gn] = gt

    return info


# ---------------------------------------------------------------------------
# 2. Symbolic Expression AST
# ---------------------------------------------------------------------------

@dataclass
class SymExpr:
    kind: str  # "const", "fconst", "var", "reg", "addr", "load", "binop", "unop", "call", "hi", "raw"
    val: Any = None
    op: str = ""
    lhs: "SymExpr | None" = None
    rhs: "SymExpr | None" = None
    args: list["SymExpr"] = field(default_factory=list)
    off: int = 0
    width: int = 4
    signed: bool = True
    is_fp: bool = False
    c_type: str = ""
    is_ptr: bool = False


def _fmt_const(v: int) -> str:
    if -4096 <= v <= 65535:
        return str(v)
    if v < 0 and v >= -65536:
        return str(v)
    return hex(v & 0xFFFFFFFF)


def _fmt_float(f: float) -> str:
    if f == 0.0:
        return "0.0f"
    s = f"{f:.6g}"
    if "." not in s and "e" not in s and "E" not in s:
        s += ".0"
    return s + "f"


def render_expr(e: SymExpr, ctx: CContextInfo, reg_map: dict[int, str], sp_map: dict[int, str], depth: int = 0) -> str | None:
    """Render a `SymExpr` into clean C syntax; returns None if ungrounded/opaque."""
    if depth > 12 or e is None:
        return None
    k = e.kind
    if k == "const":
        return _fmt_const(int(e.val))
    if k == "fconst":
        return _fmt_float(float(e.val))
    if k == "var":
        return str(e.val)
    if k == "reg":
        r = int(e.val)
        if r == 0:
            return "0"
        return reg_map.get(r)
    if k == "addr":
        sym = str(e.val)
        off = int(e.off)
        gt = ctx.global_vars.get(sym)
        if off == 0:
            if gt and gt[2]:  # array global -> decays to pointer
                return sym
            return f"&{sym}"
        # Pointer arithmetic into global array: `&sym[idx]`
        if gt:
            bt, is_p, is_a = gt
            esz = _PRIM_LAYOUT.get(bt, (4, 4))[0]
            if esz > 0 and off % esz == 0:
                idx = off // esz
                return f"&{sym}[{idx}]"
        if off % 4 == 0:
            return f"&{sym}[{off // 4}]"
        return f"((char *)&{sym} + {off})"
    if k == "load":
        base = e.lhs
        off = int(e.off)
        if base is None:
            return None
        # Stack-slot local variable!
        if base.kind == "reg" and int(base.val) == 29:
            v = sp_map.get(off)
            return v
        # Direct global scalar/array load
        if base.kind == "addr":
            sym = str(base.val)
            tot_off = base.off + off
            if tot_off == 0:
                return sym
            gt = ctx.global_vars.get(sym)
            if gt:
                bt, _ip, is_a = gt
                if is_a:
                    esz = _PRIM_LAYOUT.get(bt, (4, 4))[0]
                    if esz > 0 and tot_off % esz == 0:
                        return f"{sym}[{tot_off // esz}]"
                paths = ctx.resolve_member_path(bt, tot_off, width=e.width, is_ptr=False)
                if paths:
                    return f"{sym}{paths[0]}"
            if tot_off % max(1, e.width) == 0:
                return f"{sym}[{tot_off // max(1, e.width)}]"
            return None
        # Array indexing: `load(base = addr_or_var + (idx << shift), off=0)`
        if base.kind == "binop" and base.op == "+" and off == 0:
            arr_s, idx_s = _try_match_array_index(base, e.width, ctx, reg_map, sp_map, depth + 1)
            if arr_s and idx_s:
                return f"{arr_s}[{idx_s}]"
        # Struct pointer dereference: `ptr->field` or `ptr->sub.field`
        bs = render_expr(base, ctx, reg_map, sp_map, depth + 1)
        if not bs:
            return None
        btype = _infer_expr_type(base, ctx)
        if btype:
            paths = ctx.resolve_member_path(btype, off, width=e.width, is_ptr=True)
            if paths:
                return f"{bs}{paths[0]}"
        if off == 0:
            return f"*{bs}"
        # Fallback to field_offsets lookup if any struct field matches this exact offset
        paths = ctx.resolve_member_path("", off, width=e.width, is_ptr=True)
        if paths:
            return f"{bs}{paths[0]}"
        if e.width > 0 and off % e.width == 0:
            return f"{bs}[{off // e.width}]"
        return None
    if k == "binop":
        # Check for `&arr[idx]` or `ptr + idx`
        if e.op == "+":
            arr_s, idx_s = _try_match_array_index(e, 4, ctx, reg_map, sp_map, depth + 1)
            if arr_s and idx_s:
                # Could be `&arr[idx]` if arr_s is global/array
                return f"&{arr_s}[{idx_s}]"
            # Address of struct member `ptr + off` -> `ptr->field` (when field is an array like `ent->v.origin`!)
            if e.lhs is not None and e.rhs is not None and e.rhs.kind == "const":
                off_v = int(e.rhs.val)
                btype = _infer_expr_type(e.lhs, ctx)
                if btype and off_v > 0:
                    ls = render_expr(e.lhs, ctx, reg_map, sp_map, depth + 1)
                    if ls:
                        paths = ctx.resolve_member_path(btype, off_v, width=0, is_ptr=True)
                        if paths:
                            # If target field is an array (e.g. vec3_t origin), `ent->v.origin` decays to pointer!
                            return f"{ls}{paths[0]}"
        ls = render_expr(e.lhs, ctx, reg_map, sp_map, depth + 1)
        rs = render_expr(e.rhs, ctx, reg_map, sp_map, depth + 1)
        if not ls or not rs:
            return None
        # Simplify `x + -k` -> `x - k`
        if e.op == "+" and e.rhs and e.rhs.kind == "const" and int(e.rhs.val) < 0:
            return f"{ls} - {-int(e.rhs.val)}"
        if depth > 0:
            return f"({ls} {e.op} {rs})"
        return f"{ls} {e.op} {rs}"
    if k == "unop":
        xs = render_expr(e.lhs, ctx, reg_map, sp_map, depth + 1)
        if not xs:
            return None
        return f"{e.op}{xs}"
    if k == "call":
        fn = str(e.val)
        arg_types = ctx.func_arities.get(fn, (0, []))[1]
        r_args = []
        for ai, a in enumerate(e.args):
            as_ = render_expr(a, ctx, reg_map, sp_map, depth + 1)
            # If arg is ungrounded (`None`) or section-reloc (`.data`/`.bss`), match by prototype arg type!
            if (not as_ or (a.kind == "addr" and str(a.val).startswith("."))) and ai < len(arg_types):
                as_ = _type_matched_arg_fallback(arg_types[ai], a, ctx)
            if not as_:
                return None
            r_args.append(as_)
        return f"{fn}({', '.join(r_args)})"
    return None


def _type_matched_arg_fallback(raw_arg_type: str, arg_expr: SymExpr, ctx: CContextInfo) -> str | None:
    """Resolve an ungrounded call argument by matching its C prototype type against locals/params/globals."""
    bt, is_ptr = _clean_type_str(raw_arg_type)
    if not bt or bt == "void":
        return None
    is_sec_addr = (arg_expr.kind == "addr" and str(arg_expr.val).startswith("."))
    # 1. If `.data`/`.bss` address, prefer matching global variable of type `bt`
    if is_sec_addr:
        matches = [gn for gn, (gt, gp, ga) in ctx.global_vars.items() if gt == bt]
        if len(matches) == 1:
            gt, gp, ga = ctx.global_vars[matches[0]]
            return matches[0] if (gp or ga or not is_ptr) else f"&{matches[0]}"
    # 2. Match locals & params of exact type `(bt, is_ptr)`
    cands = [vn for vn, vt, vp in (ctx.locals + ctx.params) if vt == bt and vp == is_ptr]
    if cands:
        return cands[0]
    # 3. Relax pointer match for arrays/structs
    cands2 = [vn for vn, vt, vp in (ctx.locals + ctx.params) if vt == bt]
    if cands2:
        vn = cands2[0]
        vt, vp, va = ctx.var_types.get(vn, (bt, False, False))
        return f"&{vn}" if (is_ptr and not vp and not va) else vn
    return None


def _infer_expr_type(e: SymExpr, ctx: CContextInfo) -> str:
    if e.c_type:
        return e.c_type
    if e.kind == "var":
        vt = ctx.var_types.get(str(e.val))
        if vt:
            return vt[0]
    if e.kind == "addr":
        gt = ctx.global_vars.get(str(e.val))
        if gt:
            return gt[0]
    return ""


def _try_match_array_index(
    add_expr: SymExpr,
    width: int,
    ctx: CContextInfo,
    reg_map: dict[int, str],
    sp_map: dict[int, str],
    depth: int,
) -> tuple[str | None, str | None]:
    """Match `base + (idx << k)` or `(idx << k) + base` or `addr + idx` (for byte arrays)."""
    if add_expr.lhs is None or add_expr.rhs is None:
        return None, None
    for a, b in ((add_expr.lhs, add_expr.rhs), (add_expr.rhs, add_expr.lhs)):
        # `b` is scaled index `(idx << shift)`
        if b.kind == "binop" and b.op == "<<" and b.rhs and b.rhs.kind == "const":
            sh = int(b.rhs.val)
            if (1 << sh) == width or width == 0:
                base_s = _render_array_base(a, ctx, reg_map, sp_map, depth)
                idx_s = render_expr(b.lhs, ctx, reg_map, sp_map, depth)
                if base_s and idx_s:
                    return base_s, idx_s
        # Byte array: `addr(arr) + idx` (no shift needed when width == 1)
        if width == 1 and a.kind == "addr" and a.off == 0:
            idx_s = render_expr(b, ctx, reg_map, sp_map, depth)
            if idx_s:
                return str(a.val), idx_s
    return None, None


def _render_array_base(e: SymExpr, ctx: CContextInfo, reg_map: dict[int, str], sp_map: dict[int, str], depth: int) -> str | None:
    if e.kind == "addr" and e.off == 0:
        return str(e.val)
    return render_expr(e, ctx, reg_map, sp_map, depth)


# ---------------------------------------------------------------------------
# 3. MIPS32 Delay-Slot-Aware Symbolic Executor
# ---------------------------------------------------------------------------

@dataclass
class LiftedEffect:
    tgt_idx: int
    kind: str  # "store", "call", "assign_var", "return", "branch", "jump"
    lhs: SymExpr | None = None
    rhs: SymExpr | None = None
    fn_name: str = ""
    args: list[SymExpr] = field(default_factory=list)
    cond_op: str = ""
    branch_target_idx: int = -1
    dest_reg: int = -1
    sp_off: int | None = None


def _is_branch_or_jump(w: int) -> bool:
    op = (w >> 26) & 0x3F
    if op in (0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x14, 0x15, 0x16, 0x17):
        return True
    if op == 0x11 and ((w >> 21) & 0x1F) == 0x08:  # bc1t / bc1f
        return True
    if op == 0x00 and (w & 0x3F) in (0x08, 0x09):  # jr / jalr
        return True
    return False


def _reorder_delay_slots(words: Sequence[tuple[int, int]]) -> list[int]:
    """Return execution-ordered `tgt_idx` list with MIPS branch/jump delay slots hoisted before the branch/call."""
    n = len(words)
    order: list[int] = []
    i = 0
    while i < n:
        w = words[i][1]
        if _is_branch_or_jump(w) and i + 1 < n:
            # Delay slot `i + 1` executes BEFORE the branch/call `i`!
            if words[i + 1][1] != 0:  # skip nop
                order.append(i + 1)
            order.append(i)
            i += 2
        else:
            order.append(i)
            i += 1
    return order


def _rodata_float_map(rodata: Sequence[tuple[int, bytes]] | Sequence[Any] | None) -> dict[int, float]:
    """Extract float32 values from rodata entries if available."""
    out: dict[int, float] = {}
    if not rodata:
        return out
    for item in rodata:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            off, raw = item[0], item[1]
            if isinstance(off, int) and isinstance(raw, (bytes, bytearray)) and len(raw) >= 4:
                try:
                    out[off] = struct.unpack(">f", raw[:4])[0]
                except Exception:
                    pass
    return out


def lift_mips_effects(
    tgt_words: Sequence[tuple[int, int]],
    tgt_relocs: Sequence[str],
    ctx: CContextInfo,
    tgt_rodata: Sequence[Any] | None = None,
    reg_map: dict[int, str] | None = None,
    changed_tgt_idxs: set[int] | None = None,
) -> tuple[list[LiftedEffect], dict[int, SymExpr]]:
    """Symbolically execute `tgt_words` (with delay-slot hoisting) to produce lifted effects."""
    rel_map = parse_reloc_map(tgt_relocs, tgt_words)
    ro_floats = _rodata_float_map(tgt_rodata)
    n = len(tgt_words)
    rmap = reg_map or {}
    changed_set = changed_tgt_idxs if changed_tgt_idxs is not None else set(range(n))

    # Symbolic register file: GPR 0..31, FPR 32..63
    regs: dict[int, SymExpr] = {0: SymExpr("const", 0)}
    for r in range(1, 32):
        regs[r] = SymExpr("reg", r)
    for fr in range(32, 64):
        regs[fr] = SymExpr("reg", fr)

    # Initialize ABI parameter registers (`$a0..$a3` and `$f12/$f14` for leading floats/doubles)
    gpr_slot = 0
    fpr_slot = 0
    for idx_p, (pname, ptype, is_ptr) in enumerate(ctx.params):
        if idx_p < 4:
            is_flt = (not is_ptr and ptype in ("float", "double", "f32", "f64", "vec_t"))
            if is_flt and gpr_slot == 0 and fpr_slot < 2:
                fr = 32 + 12 + 2 * fpr_slot
                regs[fr] = SymExpr("var", pname, c_type=ptype, is_ptr=False, is_fp=True)
                fpr_slot += 1
            elif gpr_slot < 4:
                regs[4 + gpr_slot] = SymExpr("var", pname, c_type=ptype, is_ptr=is_ptr)
                gpr_slot += 1

    # Track last `lui` reloc/imm per register for HI16/LO16 pairing
    hi_sym: dict[int, str] = {}
    hi_val: dict[int, int] = {}
    # Track caller-written arg regs since last call (for unknown-arity fallback)
    written_arg_regs: set[int] = set()
    written_fp_arg_regs: set[int] = set()
    # Track `$lo` / `$hi` from `mult`/`div`
    lo_expr: SymExpr | None = None
    hi_expr: SymExpr | None = None
    fp_cond_expr: tuple[str, SymExpr, SymExpr] | None = None

    def _bind_unchanged(ti_cur: int, dest_r: int) -> None:
        """If an unchanged instruction defines a register mapped to a local/param var, bind it cleanly!"""
        if ti_cur not in changed_set and dest_r in rmap:
            vn = rmap[dest_r]
            vt = ctx.var_types.get(vn)
            regs[dest_r] = SymExpr("var", vn, c_type=(vt[0] if vt else ""), is_ptr=(vt[1] if vt else False), is_fp=(dest_r >= 32))

    effects: list[LiftedEffect] = []
    exec_order = _reorder_delay_slots(tgt_words)

    for ti in exec_order:
        addr, w = tgt_words[ti]
        if w == 0:  # nop
            continue
        rels = rel_map.get(ti, [])
        d = decode_word(w)
        op, rs, rt, rd, sh, fn, imm16, simm16 = (
            d["op"], d["rs"], d["rt"], d["rd"], d["shamt"], d["funct"], d["imm16"], d["simm16"],
        )

        # Skip pure prologue/epilogue callee-saved frame spills (`sw/lw $s*/$ra, off($sp)`, `addiu $sp, $sp, ±k`)
        if _is_frame_spill_word(w, rels):
            continue

        # --- LUI (0x0F) ---
        if op == 0x0F:
            syms = reloc_symbols(rels)
            if syms:
                hi_sym[rt] = syms[0]
                regs[rt] = SymExpr("addr", syms[0], off=0)
            elif any((".data" in r or ".bss" in r or ".sdata" in r) for r in rels):
                hi_sym[rt] = ".data"
                regs[rt] = SymExpr("addr", ".data", off=0)
            else:
                hi_sym.pop(rt, None)
                val = (imm16 << 16)
                hi_val[rt] = val
                regs[rt] = SymExpr("const", val)
            if 4 <= rt <= 7:
                written_arg_regs.add(rt)
            continue

        # --- JAL (0x03) ---
        if op == 0x03:
            syms = reloc_symbols(rels)
            fn_name = syms[0] if syms else f"func_{w & 0x03FFFFFF:08x}"
            # Determine exact argument list from `context_c` prototype!
            call_args: list[SymExpr] = []
            if fn_name in ctx.func_arities:
                n_args, arg_types = ctx.func_arities[fn_name]
                g_i = 0
                f_i = 0
                for ai in range(n_args):
                    at = arg_types[ai] if ai < len(arg_types) else ""
                    is_f = ("*" not in at and any(k in at.split() for k in ("float", "double", "f32", "f64")))
                    if is_f and g_i == 0 and f_i < 2:
                        call_args.append(regs[32 + 12 + 2 * f_i])
                        f_i += 1
                    elif g_i < 4:
                        call_args.append(regs[4 + g_i])
                        g_i += 1
            else:
                # Fallback: use contiguous written `$a0..$a3` (or `$f12/$f14` if FP args written!)
                if not written_arg_regs and written_fp_arg_regs:
                    for fr in (44, 46):
                        if fr in written_fp_arg_regs:
                            call_args.append(regs[fr])
                        else:
                            break
                else:
                    for r in range(4, 8):
                        if r in written_arg_regs:
                            call_args.append(regs[r])
                        else:
                            break
            call_expr = SymExpr("call", fn_name, args=call_args)
            effects.append(LiftedEffect(tgt_idx=ti, kind="call", fn_name=fn_name, args=call_args, rhs=call_expr))
            # Return value lives in `$v0` (2) and `$f0` (32)
            regs[2] = call_expr
            regs[32] = call_expr
            written_arg_regs.clear()
            written_fp_arg_regs.clear()
            continue

        # --- JR $ra (return) ---
        if op == 0x00 and fn == 0x08 and rs == 31:
            ret_e = None
            if not ctx.func_ret_is_void:
                ret_e = regs[32] if ctx.func_ret_is_float else regs[2]
            effects.append(LiftedEffect(tgt_idx=ti, kind="return", rhs=ret_e))
            continue

        # --- Unconditional jump J (0x02) or `beq $zero, $zero` (b) ---
        if op == 0x02 or (op == 0x04 and rs == 0 and rt == 0):
            tgt_i = (ti + 1 + simm16) if op == 0x04 else -1
            effects.append(LiftedEffect(tgt_idx=ti, kind="jump", branch_target_idx=tgt_i))
            continue

        # --- Conditional branches ---
        if op in (0x01, 0x04, 0x05, 0x06, 0x07, 0x14, 0x15, 0x16, 0x17):
            tgt_i = ti + 1 + simm16
            if op in (0x04, 0x14):  # beq / beql
                cop = "=="
                lhs_e, rhs_e = regs[rs], regs[rt]
            elif op in (0x05, 0x15):  # bne / bnel
                cop = "!="
                lhs_e, rhs_e = regs[rs], regs[rt]
            elif op in (0x06, 0x16):  # blez
                cop = "<="
                lhs_e, rhs_e = regs[rs], SymExpr("const", 0)
            elif op in (0x07, 0x17):  # bgtz
                cop = ">"
                lhs_e, rhs_e = regs[rs], SymExpr("const", 0)
            else:  # REGIMM (bltz / bgez)
                cop = "<" if rt in (0, 2) else ">="
                lhs_e, rhs_e = regs[rs], SymExpr("const", 0)
            effects.append(LiftedEffect(
                tgt_idx=ti, kind="branch", cond_op=cop, lhs=lhs_e, rhs=rhs_e, branch_target_idx=tgt_i,
            ))
            continue

        # --- I-type ALU ---
        if op in (0x08, 0x09):  # addi / addiu
            syms = reloc_symbols(rels)
            if syms:
                res = SymExpr("addr", syms[0], off=simm16)
            elif rs in hi_sym:
                res = SymExpr("addr", hi_sym[rs], off=simm16)
            elif rs == 0:
                res = SymExpr("const", simm16)
            elif simm16 == 0:
                res = regs[rs]
            elif regs[rs].kind == "const":
                res = SymExpr("const", int(regs[rs].val) + simm16)
            elif regs[rs].kind == "addr":
                res = SymExpr("addr", regs[rs].val, off=regs[rs].off + simm16)
            else:
                res = SymExpr("binop", op="+", lhs=regs[rs], rhs=SymExpr("const", simm16))
            regs[rt] = res
            hi_sym.pop(rt, None)
            if 4 <= rt <= 7:
                written_arg_regs.add(rt)
            if rt != 0:
                effects.append(LiftedEffect(tgt_idx=ti, kind="assign_var", dest_reg=rt, rhs=res))
            continue

        if op == 0x0D:  # ori
            if rs == 0:
                res = SymExpr("const", imm16)
            elif rs in hi_val:
                res = SymExpr("const", hi_val[rs] | imm16)
            elif regs[rs].kind == "const":
                res = SymExpr("const", int(regs[rs].val) | imm16)
            else:
                res = SymExpr("binop", op="|", lhs=regs[rs], rhs=SymExpr("const", imm16))
            regs[rt] = res
            hi_sym.pop(rt, None)
            hi_val.pop(rt, None)
            if 4 <= rt <= 7:
                written_arg_regs.add(rt)
            if rt != 0:
                effects.append(LiftedEffect(tgt_idx=ti, kind="assign_var", dest_reg=rt, rhs=res))
            continue

        if op == 0x0C:  # andi
            res = SymExpr("binop", op="&", lhs=regs[rs], rhs=SymExpr("const", imm16))
            regs[rt] = res
            if 4 <= rt <= 7:
                written_arg_regs.add(rt)
            effects.append(LiftedEffect(tgt_idx=ti, kind="assign_var", dest_reg=rt, rhs=res))
            continue

        if op == 0x0E:  # xori
            res = SymExpr("binop", op="^", lhs=regs[rs], rhs=SymExpr("const", imm16))
            regs[rt] = res
            if 4 <= rt <= 7:
                written_arg_regs.add(rt)
            effects.append(LiftedEffect(tgt_idx=ti, kind="assign_var", dest_reg=rt, rhs=res))
            continue

        if op in (0x0A, 0x0B):  # slti / sltiu
            if op == 0x0B and imm16 == 1:
                res = SymExpr("unop", op="!", lhs=regs[rs])
            else:
                res = SymExpr("binop", op="<", lhs=regs[rs], rhs=SymExpr("const", simm16))
            regs[rt] = res
            if 4 <= rt <= 7:
                written_arg_regs.add(rt)
            continue

        # --- Loads (lb, lh, lw, lbu, lhu, lwc1, ldc1) ---
        if op in (0x20, 0x21, 0x23, 0x24, 0x25, 0x31, 0x35):
            w_map = {0x20: (1, True, False), 0x21: (2, True, False), 0x23: (4, True, False),
                     0x24: (1, False, False), 0x25: (2, False, False), 0x31: (4, True, True), 0x35: (8, True, True)}
            width, signed, is_fp = w_map[op]
            dest = (32 + rt) if is_fp else rt
            syms = reloc_symbols(rels)
            if syms:
                base_e = SymExpr("addr", syms[0], off=0)
                load_e = SymExpr("load", lhs=base_e, off=simm16, width=width, signed=signed, is_fp=is_fp)
            elif rs in hi_sym:
                base_e = SymExpr("addr", hi_sym[rs], off=0)
                load_e = SymExpr("load", lhs=base_e, off=simm16, width=width, signed=signed, is_fp=is_fp)
            elif is_fp and simm16 in ro_floats and rs != 29 and any(".rodata" in r for r in rels):
                load_e = SymExpr("fconst", ro_floats[simm16], is_fp=True)
            else:
                load_e = SymExpr("load", lhs=regs[rs], off=simm16, width=width, signed=signed, is_fp=is_fp)
            regs[dest] = load_e
            if not is_fp:
                hi_sym.pop(dest, None)
                if 4 <= dest <= 7:
                    written_arg_regs.add(dest)
            effects.append(LiftedEffect(tgt_idx=ti, kind="assign_var", dest_reg=dest, rhs=load_e))
            continue

        # --- Stores (sb, sh, sw, swc1, sdc1) ---
        if op in (0x28, 0x29, 0x2B, 0x39, 0x3D):
            w_map = {0x28: (1, False), 0x29: (2, False), 0x2B: (4, False), 0x39: (4, True), 0x3D: (8, True)}
            width, is_fp = w_map[op]
            val_e = regs[32 + rt] if is_fp else regs[rt]
            syms = reloc_symbols(rels)
            if syms:
                lhs_e = SymExpr("load", lhs=SymExpr("addr", syms[0], off=0), off=simm16, width=width, is_fp=is_fp)
            elif rs in hi_sym:
                lhs_e = SymExpr("load", lhs=SymExpr("addr", hi_sym[rs], off=0), off=simm16, width=width, is_fp=is_fp)
            else:
                lhs_e = SymExpr("load", lhs=regs[rs], off=simm16, width=width, is_fp=is_fp)
            sp_off = simm16 if rs == 29 else None
            effects.append(LiftedEffect(tgt_idx=ti, kind="store", lhs=lhs_e, rhs=val_e, sp_off=sp_off))
            continue

        # --- SPECIAL R-type (op == 0x00) ---
        if op == 0x00:
            if fn in (0x20, 0x21):  # add / addu
                if rt == 0:
                    res = regs[rs]
                elif rs == 0:
                    res = regs[rt]
                else:
                    res = SymExpr("binop", op="+", lhs=regs[rs], rhs=regs[rt])
                regs[rd] = res
            elif fn in (0x22, 0x23):  # sub / subu
                if rs == 0:
                    res = SymExpr("unop", op="-", lhs=regs[rt])
                else:
                    res = SymExpr("binop", op="-", lhs=regs[rs], rhs=regs[rt])
                regs[rd] = res
            elif fn == 0x24:  # and
                res = SymExpr("binop", op="&", lhs=regs[rs], rhs=regs[rt])
                regs[rd] = res
            elif fn == 0x25:  # or (including `move rd, rs` = `or rd, rs, $zero`!)
                if rt == 0:
                    res = regs[rs]
                elif rs == 0:
                    res = regs[rt]
                else:
                    res = SymExpr("binop", op="|", lhs=regs[rs], rhs=regs[rt])
                regs[rd] = res
            elif fn == 0x26:  # xor
                res = SymExpr("binop", op="^", lhs=regs[rs], rhs=regs[rt])
                regs[rd] = res
            elif fn == 0x27:  # nor
                res = SymExpr("unop", op="~", lhs=regs[rs] if rt == 0 else SymExpr("binop", op="|", lhs=regs[rs], rhs=regs[rt]))
                regs[rd] = res
            elif fn == 0x00:  # sll
                res = SymExpr("binop", op="<<", lhs=regs[rt], rhs=SymExpr("const", sh))
                regs[rd] = res
            elif fn in (0x02, 0x03):  # srl / sra
                res = SymExpr("binop", op=">>", lhs=regs[rt], rhs=SymExpr("const", sh))
                regs[rd] = res
            elif fn == 0x04:  # sllv
                res = SymExpr("binop", op="<<", lhs=regs[rt], rhs=regs[rs])
                regs[rd] = res
            elif fn in (0x06, 0x07):  # srlv / srav
                res = SymExpr("binop", op=">>", lhs=regs[rt], rhs=regs[rs])
                regs[rd] = res
            elif fn in (0x2A, 0x2B):  # slt / sltu
                res = SymExpr("binop", op="<", lhs=regs[rs], rhs=regs[rt])
                regs[rd] = res
            elif fn in (0x18, 0x19):  # mult / multu
                lo_expr = SymExpr("binop", op="*", lhs=regs[rs], rhs=regs[rt])
                continue
            elif fn in (0x1A, 0x1B):  # div / divu
                lo_expr = SymExpr("binop", op="/", lhs=regs[rs], rhs=regs[rt])
                hi_expr = SymExpr("binop", op="%", lhs=regs[rs], rhs=regs[rt])
                continue
            elif fn == 0x12 and lo_expr is not None:  # mflo
                res = lo_expr
                regs[rd] = res
            elif fn == 0x10 and hi_expr is not None:  # mfhi
                res = hi_expr
                regs[rd] = res
            else:
                continue
            hi_sym.pop(rd, None)
            if 4 <= rd <= 7:
                written_arg_regs.add(rd)
            if rd != 0:
                effects.append(LiftedEffect(tgt_idx=ti, kind="assign_var", dest_reg=rd, rhs=regs[rd]))
                _bind_unchanged(ti, rd)
            continue

        # --- COP1 Floating-Point (op == 0x11) ---
        if op == 0x11:
            fmt = rs
            fs = rd
            ft = rt
            fd = sh
            if fmt == 0x00:  # mfc1 rt, fs
                regs[rt] = regs[32 + fs]
                if 4 <= rt <= 7:
                    written_arg_regs.add(rt)
            elif fmt == 0x04:  # mtc1 rt, fs
                regs[32 + fs] = regs[rt]
                if (32 + fs) in (44, 46):
                    written_fp_arg_regs.add(32 + fs)
            elif fmt in (0x10, 0x11):  # .s / .d
                if fn == 0x00:
                    regs[32 + fd] = SymExpr("binop", op="+", lhs=regs[32 + fs], rhs=regs[32 + ft], is_fp=True)
                elif fn == 0x01:
                    regs[32 + fd] = SymExpr("binop", op="-", lhs=regs[32 + fs], rhs=regs[32 + ft], is_fp=True)
                elif fn == 0x02:
                    regs[32 + fd] = SymExpr("binop", op="*", lhs=regs[32 + fs], rhs=regs[32 + ft], is_fp=True)
                elif fn == 0x03:
                    regs[32 + fd] = SymExpr("binop", op="/", lhs=regs[32 + fs], rhs=regs[32 + ft], is_fp=True)
                elif fn == 0x04:  # sqrt.s / sqrt.d
                    regs[32 + fd] = SymExpr("call", "sqrt", args=[regs[32 + fs]], is_fp=True)
                elif fn == 0x06:  # mov.s / mov.d
                    regs[32 + fd] = regs[32 + fs]
                elif fn == 0x07:  # neg.s / neg.d
                    regs[32 + fd] = SymExpr("unop", op="-", lhs=regs[32 + fs], is_fp=True)
                elif fn in (0x20, 0x21, 0x24):  # cvt.s / cvt.d / cvt.w
                    regs[32 + fd] = regs[32 + fs]
                elif fn >= 0x30:  # c.eq / c.lt / c.le
                    cc = {0x32: "==", 0x3C: "<", 0x3E: "<="}.get(fn, "==")
                    fp_cond_expr = (cc, regs[32 + fs], regs[32 + ft])
                if fn <= 0x24:
                    if (32 + fd) in (44, 46):
                        written_fp_arg_regs.add(32 + fd)
                    effects.append(LiftedEffect(tgt_idx=ti, kind="assign_var", dest_reg=32 + fd, rhs=regs[32 + fd]))
                    _bind_unchanged(ti, 32 + fd)
            elif fmt == 0x08 and fp_cond_expr is not None:  # bc1t / bc1f
                cc, fl, fr_e = fp_cond_expr
                tgt_i = ti + 1 + simm16
                effects.append(LiftedEffect(tgt_idx=ti, kind="branch", cond_op=cc, lhs=fl, rhs=fr_e, branch_target_idx=tgt_i))

    return effects, regs


# ---------------------------------------------------------------------------
# 4. Statement Extraction, Register Grounding & PC-Gap Insertion Anchoring
# ---------------------------------------------------------------------------

def _build_reg_and_sp_maps(
    ctx: CContextInfo,
    draft_src: str,
    draft_words: Sequence[tuple[int, int]],
    draft_line_to_asm: Sequence[set[int]],
    eg: EffectGraphDiff | None,
) -> tuple[dict[int, str], dict[int, str]]:
    """Map MIPS registers & `$sp` offsets -> real C variable names using ABI + `-g` liveness."""
    reg_map: dict[int, str] = {}
    sp_map: dict[int, str] = {}

    # 1. ABI parameter slots (`$a0..$a3`)
    for i, (pn, _pt, _ip) in enumerate(ctx.params[:4]):
        reg_map[4 + i] = pn

    # 2. Local PC-window liveness from `-g` line map
    dtoks = [t.text for t in RT.lex_c(draft_src)]
    tok_lines = _token_lines(draft_src, dtoks)
    div_lines: set[int] = set()
    if eg is not None:
        sem_cur = {n.cur_idx for n in eg.nodes if not n.is_frame_spill and n.cur_idx >= 0}
        fdiv = eg.fovea.first_div_cur_idx
        for ln, insns in enumerate(draft_line_to_asm):
            if (insns & sem_cur) or (fdiv >= 0 and fdiv in insns):
                div_lines.add(ln)
    if not div_lines:
        div_lines = set(range(len(draft_line_to_asm)))

    live = _local_var_liveness(dtoks, tok_lines, draft_words, draft_line_to_asm, div_lines)
    # Best variable per register by Jaccard overlap (exclude keywords, functions, typedefs/structs!)
    not_vars = _C_KEYWORDS | set(ctx.func_arities.keys()) | ctx.typedef_names | set(ctx.typedef_aliases.keys()) | set(ctx.structs.keys())
    best_r: dict[int, tuple[float, str]] = {}
    for (v, r), sc in live["local_jacc"].items():
        if v in not_vars:
            continue
        if r not in best_r or sc > best_r[r][0]:
            best_r[r] = (sc, v)
    for r, (sc, v) in best_r.items():
        if r not in reg_map or sc >= 0.45:
            reg_map[r] = v

    best_sp: dict[int, tuple[float, str]] = {}
    for (v, off), sc in live["sp_jacc"].items():
        if v in not_vars:
            continue
        if off not in best_sp or sc > best_sp[off][0]:
            best_sp[off] = (sc, v)
    for off, (_sc, v) in best_sp.items():
        sp_map[off] = v

    return reg_map, sp_map


def _token_lines(src: str, toks: Sequence[str]) -> list[int]:
    lines: list[int] = []
    pos = 0
    cur_line = 0
    for tok in toks:
        idx = src.find(tok, pos)
        if idx < 0:
            lines.append(cur_line)
            continue
        cur_line += src.count("\n", pos, idx)
        lines.append(cur_line)
        pos = idx + len(tok)
    return lines


def _simplify_compound_store(lhs_s: str, rhs_s: str) -> str:
    """Turn `x = x + 1` -> `x++` or `x = x + c` -> `x += c` when clean."""
    if rhs_s == f"{lhs_s} + 1":
        return f"{lhs_s}++;"
    if rhs_s == f"{lhs_s} - 1":
        return f"{lhs_s}--;"
    for op in ("+", "-", "|", "&", "^"):
        pref = f"{lhs_s} {op} "
        if rhs_s.startswith(pref):
            rest = rhs_s[len(pref):]
            return f"{lhs_s} {op}= {rest};"
    return f"{lhs_s} = {rhs_s};"


def _lift_block_statements(
    effects: Sequence[LiftedEffect],
    ins_tgt_idxs: set[int],
    n_tgt_words: int,
    ctx: CContextInfo,
    reg_map: dict[int, str],
    sp_map: dict[int, str],
    draft_src: str,
    net_new_calls: Counter | None = None,
    draft_has_jr_ra: bool = False,
) -> list[str]:
    """Lift observable C statements from the `+` inserted `tgt_idx` set."""
    if not ins_tgt_idxs:
        return []
    blk_effs = [e for e in effects if e.tgt_idx in ins_tgt_idxs]
    if not blk_effs:
        return []

    stmts: list[str] = []
    seen_calls: set[int] = set()
    used_vars_in_draft = {t.text for t in RT.lex_c(draft_src)}
    unused_locals = [v for v, _t, _p in ctx.locals if v not in used_vars_in_draft]

    # Check if a call's return value is immediately consumed by a store or return in this block
    consumed_calls: set[int] = set()
    for i, e in enumerate(blk_effs):
        if e.kind == "store" and e.rhs and e.rhs.kind == "call":
            for j in range(i - 1, -1, -1):
                if blk_effs[j].kind == "call" and blk_effs[j].rhs is e.rhs:
                    consumed_calls.add(j)
                    break
        elif e.kind == "return" and e.rhs and e.rhs.kind == "call":
            for j in range(i - 1, -1, -1):
                if blk_effs[j].kind == "call" and blk_effs[j].rhs is e.rhs:
                    consumed_calls.add(j)
                    break

    for i, e in enumerate(blk_effs):
        if e.kind == "store":
            if e.sp_off is not None and e.sp_off not in sp_map:
                if unused_locals:
                    sp_map[e.sp_off] = unused_locals[0]
                else:
                    continue
            ls = render_expr(e.lhs, ctx, reg_map, sp_map) if e.lhs else None
            rs = render_expr(e.rhs, ctx, reg_map, sp_map) if e.rhs else None
            if ls and rs:
                stmts.append(_simplify_compound_store(ls, rs))

        elif e.kind == "call":
            if i in consumed_calls:
                continue
            # Skip calls that already appear with the same count in `draft_src` (difflib alignment noise!)
            if net_new_calls is not None and e.fn_name and net_new_calls.get(e.fn_name, 0) <= 0:
                continue
            cs = render_expr(e.rhs, ctx, reg_map, sp_map) if e.rhs else None
            if not cs:
                fn = e.fn_name
                if fn and not e.args:
                    cs = f"{fn}();"
            if cs:
                if not ctx.func_ret_is_void and e.tgt_idx >= n_tgt_words - 6:
                    stmts.append(f"return {cs};")
                else:
                    stmts.append(f"{cs};")
                seen_calls.add(i)

        elif e.kind == "return":
            # Skip lone trailing `jr $ra` if `draft_words` ALREADY ends with `jr $ra` (epilogue shift!)
            if draft_has_jr_ra and e.tgt_idx >= n_tgt_words - 2 and len(ins_tgt_idxs) <= 2:
                continue
            if ctx.func_ret_is_void:
                stmts.append("return;")
            else:
                rs = render_expr(e.rhs, ctx, reg_map, sp_map) if e.rhs else None
                if rs:
                    stmts.append(f"return {rs};")
                else:
                    stmts.append("return 0;")

        elif e.kind == "jump":
            # Forward jump to near epilogue -> `return;` or `break;`
            if e.branch_target_idx >= n_tgt_words - 4:
                if "for" in used_vars_in_draft or "while" in used_vars_in_draft or "switch" in used_vars_in_draft:
                    stmts.append("break;")
                elif ctx.func_ret_is_void:
                    stmts.append("return;")
            elif "for" in used_vars_in_draft or "while" in used_vars_in_draft:
                stmts.append("break;" if e.branch_target_idx > e.tgt_idx else "continue;")

    # If no store/call/return was emitted, check if a live-out register assignment maps to a local variable!
    if not stmts:
        for e in reversed(blk_effs):
            if e.kind == "assign_var" and e.rhs is not None:
                vname = reg_map.get(e.dest_reg)
                if not vname and unused_locals:
                    vname = unused_locals[0]
                rs = render_expr(e.rhs, ctx, reg_map, sp_map)
                if vname and rs and rs != vname:
                    stmts.append(_simplify_compound_store(vname, rs))
                    break

    # Deduplicate preserving order
    dedup: list[str] = []
    for s in stmts:
        if s not in dedup:
            dedup.append(s)
    return dedup


def _find_insertion_sites(
    draft_src: str,
    draft_line_to_asm: Sequence[set[int]],
    cur_anchor: int,
    max_sites: int = 3,
) -> list[int]:
    """Return ranked character offsets in `draft_src` where the lifted statement should be inserted."""
    lines = draft_src.splitlines(keepends=True)
    if not lines:
        return []

    # Map line index -> char offset of end-of-line
    line_ends: list[int] = []
    pos = 0
    for ln in lines:
        pos += len(ln)
        line_ends.append(pos)

    # Identify valid statement-boundary lines inside function body (after `{`, before final `}`)
    body_start_line = 0
    for li, ln in enumerate(lines):
        if "{" in ln:
            body_start_line = li
            break
    body_end_line = len(lines) - 1
    for li in range(len(lines) - 1, -1, -1):
        if "}" in lines[li]:
            body_end_line = li
            break

    # Build (line_idx, min_pc, max_pc) for lines that emit code
    coded_lines: list[tuple[int, int, int]] = []
    for li, insns in enumerate(draft_line_to_asm):
        if body_start_line <= li < body_end_line and insns:
            coded_lines.append((li, min(insns), max(insns)))

    ranked_lines: list[int] = []
    if coded_lines and cur_anchor >= 0:
        # Exact PC-gap match: insert right after the last line whose max_pc <= cur_anchor
        prev_li = body_start_line
        for li, mn, mx in coded_lines:
            if mx <= cur_anchor:
                prev_li = li
            elif mn <= cur_anchor <= mx:
                prev_li = li
                break
        ranked_lines.append(prev_li)
        # Also consider right before the next coded line (if different)
        for li, mn, _mx in coded_lines:
            if mn >= cur_anchor and li - 1 >= body_start_line and (li - 1) not in ranked_lines:
                ranked_lines.append(li - 1)
                break
    else:
        # Empty body or no coded lines: insert right after the last declaration line (or after `{`)
        last_decl = body_start_line
        for li in range(body_start_line + 1, body_end_line):
            s = lines[li].strip()
            if s.endswith(";") and not s.startswith(("return", "if", "for", "while", "break", "continue")):
                last_decl = li
            elif s and not s.startswith(("//", "/*", "*")):
                break
        ranked_lines.append(last_decl)

    # Fallback: also include right before closing `}`
    if body_end_line - 1 >= body_start_line and (body_end_line - 1) not in ranked_lines:
        ranked_lines.append(body_end_line - 1)

    return [line_ends[li] for li in ranked_lines[:max_sites]]


def lift_insert_candidates(
    draft_src: str,
    draft_words: Sequence[tuple[int, int]],
    draft_relocs: Sequence[str],
    target_words: Sequence[tuple[int, int]],
    target_relocs: Sequence[str],
    draft_line_to_asm: Sequence[set[int]],
    field_offsets: dict[str, set[int]] | None = None,
    field_sizes: dict[str, set[int]] | None = None,
    context_c: str = "",
    eg: EffectGraphDiff | None = None,
    target_rodata: Sequence[Any] | None = None,
    max_candidates: int = 6,
) -> list[tuple[str, str]]:
    """Generate ranked `(lifted_stmt_str, patched_full_src)` candidates for missing MIPS blocks.

    Zero templates, 100% blind from binary words + relocs + `context_c` + `draft_src`.
    """
    ctx = parse_c_context(context_c, draft_src, field_offsets=field_offsets, field_sizes=field_sizes)
    reg_map, sp_map = _build_reg_and_sp_maps(ctx, draft_src, draft_words, draft_line_to_asm, eg)

    # Compute net-new call callees (`tgt_calls - draft_calls`) so we never re-emit unchanged calls!
    def _call_counter(rels: Sequence[str]) -> Counter:
        c: Counter = Counter()
        for r in rels:
            if "R_MIPS_26" in r:
                for sym in reloc_symbols((r,)):
                    c[sym] += 1
        return c

    draft_calls = _call_counter(draft_relocs)
    tgt_calls = _call_counter(target_relocs)
    net_new_calls = (tgt_calls - draft_calls) if len(draft_words) > 2 else None
    draft_has_jr_ra = any(w == 0x03E00008 for _a, w in draft_words)

    # Collect `+` inserted `tgt_idx` blocks AND `aligned_diffs` (`diff_kind == 0`) non-spill diffs!
    blocks: list[tuple[int, set[int]]] = []  # (cur_anchor, set_of_tgt_idxs)
    changed_tgt_idxs: set[int] = set()
    if eg is not None and eg.fovea.insert_blocks:
        for blk in eg.fovea.insert_blocks:
            tset = set(range(blk.tgt_start, blk.tgt_end))
            if tset:
                blocks.append((blk.cur_anchor, tset))
                changed_tgt_idxs.update(tset)
    if eg is not None:
        # Also include aligned diffs (`diff_kind == 0`) when difflib aligned a missing store/call against another word!
        aligned_tset = {n.tgt_idx for n in eg.nodes if n.diff_kind == 0 and not n.is_frame_spill and n.tgt_idx >= 0}
        if aligned_tset:
            changed_tgt_idxs.update(aligned_tset)
            blocks.append((eg.fovea.first_div_cur_idx, aligned_tset))
        if not blocks:
            ins_nodes = {n.tgt_idx for n in eg.nodes if n.diff_kind == 1 and not n.is_frame_spill and n.tgt_idx >= 0}
            if ins_nodes:
                changed_tgt_idxs.update(ins_nodes)
                blocks.append((eg.fovea.first_div_cur_idx, ins_nodes))
    if not blocks and len(target_words) > len(draft_words):
        all_t = {i for i, (_a, w) in enumerate(target_words) if not _is_frame_spill_word(w, ())}
        changed_tgt_idxs.update(all_t)
        blocks.append((0, all_t))

    effects, _regs = lift_mips_effects(
        target_words, target_relocs, ctx, tgt_rodata=target_rodata,
        reg_map=reg_map, changed_tgt_idxs=changed_tgt_idxs,
    )

    candidates: list[tuple[str, str]] = []
    seen_srcs: set[str] = {draft_src}

    for cur_anchor, tset in blocks:
        stmts = _lift_block_statements(
            effects, tset, len(target_words), ctx, reg_map, sp_map, draft_src,
            net_new_calls=net_new_calls, draft_has_jr_ra=draft_has_jr_ra,
        )
        if not stmts:
            continue
        # Combine multi-stmt block AND also try individual leading statements
        stmt_variants: list[str] = []
        if len(stmts) > 1:
            stmt_variants.append("\n    ".join(stmts))
        for s in stmts[:3]:
            if s not in stmt_variants:
                stmt_variants.append(s)

        # Also add variable-disambiguation variant for bare call -> `local = call(...)`
        if len(stmts) == 1 and stmts[0].endswith(");") and "=" not in stmts[0] and not stmts[0].startswith("return "):
            for vname, _vt, _vp in ctx.locals[:2]:
                alt = f"{vname} = {stmts[0]}"
                if alt not in stmt_variants:
                    stmt_variants.append(alt)

        sites = _find_insertion_sites(draft_src, draft_line_to_asm, cur_anchor, max_sites=2)
        for sv in stmt_variants:
            for char_pos in sites:
                patched = draft_src[:char_pos] + f"    {sv}\n" + draft_src[char_pos:]
                if patched not in seen_srcs:
                    seen_srcs.add(patched)
                    candidates.append((sv, patched))
                    if len(candidates) >= max_candidates:
                        return candidates

    return candidates
