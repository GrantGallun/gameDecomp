"""Zero-Shot Real N64 Game Stress Test: `v6` (`0.5B`) on Real `sbk2` (`GCC 2.7.2` KMC) Functions.

Generalizes our causal pipeline (`-g` + perturbation `J` + PC-rel branches + `@S#` + generalized `REGS:` + `VP1->VP3`)
to arbitrary real C functions (zero hardcoded line indices, arbitrary identifiers, real `sbk2` headers & flags),
and tests `v6` 100% ZERO-SHOT on 100 perturbed real `sbk2` game functions to diagnose what breaks first!
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, "/mnt/c/Code/gameDecomp/eval/results/gcc-selflearn-20261203")
import train_eval_gcc as TE

SBK2_DIR = Path("/home/grant/decomp/sbk2")
GCC_DIR = str(SBK2_DIR / "tools/gcc_kmc")
GCC_BIN = f"{GCC_DIR}/gcc"
OBJDUMP_BIN = "mips-linux-gnu-objdump"
GCC_ENV = dict(os.environ, COMPILER_PATH=GCC_DIR)

SBK2_FLAGS = [
    "-mabi=32", "-mgp32", "-mfp32", "-mno-abicalls", "-nostdinc", "-fno-PIC",
    "-G", "0", "-Wa,-force-n64align", "-funsigned-char", "-w", "-mips3", "-EB",
    "-fno-builtin", "-fno-common", "-O2", "-fno-asm",
    "-I", "include", "-I", "lib/ultralib/include", "-I", "lib/ultralib/include/PR",
    "-I", "lib/libmus/include/PR", "-I", "lib/libmus/src", "-I", "lib/f3dex2/PR",
    "-I", "src", "-I", "assets/courses", "-I", "assets/modelpayload", "-I", "build/include",
    "-D_LANGUAGE_C", "-D_MIPS_SZLONG=32", "-D_MIPS_SZINT=32", "-D__USE_ISOC99",
    "-DF3DEX_GBI_2", "-DNDEBUG", "-D_FINALROM",
]

_TMP_ROOT = Path("/tmp/gcc_realgame_scratch")
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
_TID_LOCK = threading.Lock()
_TID_CTR = 0
_LOCAL = threading.local()
_POOL = ThreadPoolExecutor(max_workers=12)


def _worker_dir() -> Path:
    global _TID_CTR
    d = getattr(_LOCAL, "dir", None)
    if d is None:
        with _TID_LOCK:
            _TID_CTR += 1
            wid = _TID_CTR
        d = _TMP_ROOT / f"w_{os.getpid()}_{wid}"
        d.mkdir(parents=True, exist_ok=True)
        _LOCAL.dir = d
    return d


@dataclass(frozen=True)
class CompiledRealFunc:
    asm: tuple[str, ...]
    byte_sig: str
    line_to_asm: tuple[tuple[int, ...], ...] | None = None


_INSN_RE = re.compile(r"^\s*([0-9a-f]+):\s+([0-9a-f]{8})\s+(.*)$")
_RELOC_RE = re.compile(r"^\s*([0-9a-f]+):\s+(R_MIPS_\S+\s+\S.*)$")
_LINE_RE = re.compile(r"^.*:(\d+)(?:\s+\(discriminator \d+\))?\s*$")
_BRANCH_RE = re.compile(r"^((?:b[a-z0-9]*|j)\s+(?:[^,]+,)*)([0-9a-f]+)$")
_FUNC_HDR_RE = re.compile(r"^([0-9a-f]+)\s+<([A-Za-z_][A-Za-z0-9_]*)>:$")
_JAL_ADDR_RE = re.compile(r"\bjal\s+([0-9a-f]+)\b")
_LUI_IMM_RE = re.compile(r"\blui\s+([a-z0-9]+),\s*(0x[0-9a-fA-F]+|-?\d+)\b")
_ADDIU_IMM_RE = re.compile(r"\baddiu\s+([a-z0-9]+),\s*([a-z0-9]+),\s*(0x[0-9a-fA-F]+|-?\d+)\b")
_MEM_LO_RE = re.compile(r"\b(?:lw|sw|lh|lhu|sh|lb|lbu|sb|lwc1|swc1|ldc1|sdc1)\s+[a-z0-9]+,\s*(-?(?:0x[0-9a-fA-F]+|\d+))\(([a-z0-9]+)\)")
_SYMTAB_RE = re.compile(r"^([0-9a-f]{8,16})\s+[lg u!wCWIidDFO]{7}\s+(\.[A-Za-z0-9_.]+)\s+[0-9a-f]+\s+([A-Za-z_][A-Za-z0-9_]*)$")


_RODATA_LINE_RE = re.compile(r"^\s*([0-9a-f]+)\s+((?:[0-9a-f]{8}\s+){1,4})")


def _parse_rodata_bytes(rodata_dump: str) -> bytes:
    """Parse `objdump -s -j .rodata` hex dump into raw .rodata bytes (100% binary-only!)."""
    buf = bytearray()
    for ln in rodata_dump.splitlines():
        m = _RODATA_LINE_RE.match(ln)
        if not m:
            continue
        off = int(m.group(1), 16)
        hex_chunks = m.group(2).split()
        raw = b"".join(bytes.fromhex(h) for h in hex_chunks)
        if off + len(raw) > len(buf):
            buf.extend(b"\x00" * (off + len(raw) - len(buf)))
        buf[off : off + len(raw)] = raw
    return bytes(buf)


def _extract_c_string_at(rodata: bytes, addr: int) -> str | None:
    """Extract a printable NUL-terminated C string literal from .rodata at `addr`, formatted as a C string."""
    if not rodata or addr < 0 or addr >= len(rodata):
        return None
    end = rodata.find(b"\x00", addr, min(len(rodata), addr + 128))
    if end <= addr:
        return None
    raw = rodata[addr:end]
    # Must be printable ASCII / common C escapes
    if any(b < 9 or (13 < b < 32) or b > 126 for b in raw):
        return None
    out = []
    for b in raw:
        ch = chr(b)
        if ch == "\\": out.append("\\\\")
        elif ch == '"': out.append('\\"')
        elif ch == "\n": out.append("\\n")
        elif ch == "\r": out.append("\\r")
        elif ch == "\t": out.append("\\t")
        else: out.append(ch)
    return '"' + "".join(out) + '"'


def _parse_func_objdump(text: str, func_name: str, func_start_line: int, n_func_lines: int, with_lines: bool, rodata: bytes = b"") -> CompiledRealFunc | None:
    lines = text.splitlines()
    # Black-box ELF .symtab symbol table for .text, .data, .bss, .sdata, .sbss, .rodata (zero target peeking!)
    sec_syms: dict[str, dict[int, str]] = {".text": {}}
    for raw in lines:
        mh = _FUNC_HDR_RE.match(raw)
        if mh:
            sec_syms[".text"][int(mh.group(1), 16)] = mh.group(2)
            continue
        ms = _SYMTAB_RE.match(raw)
        if ms:
            s_addr, s_sec, s_name = int(ms.group(1), 16), ms.group(2), ms.group(3)
            if not s_name.startswith("."):
                sec_syms.setdefault(s_sec, {})[s_addr] = s_name

    asm_lines: list[str] = []
    raw_words: list[str] = []
    line_map: list[list[int]] = [[] for _ in range(n_func_lines)] if with_lines else []
    cur_line: int | None = None
    in_func = False
    target_hdr = f"<{func_name}>:"
    hi16_reg: dict[tuple[str, str], int] = {}

    for raw in lines:
        if raw.endswith(">:"):
            if target_hdr in raw:
                in_func = True
                continue
            if in_func:
                break
        if not in_func:
            continue
        if with_lines:
            ml = _LINE_RE.match(raw)
            if ml and ("u.c:" in raw or raw.startswith("/")):
                fline = int(ml.group(1))
                rel_i = fline - func_start_line
                if 0 <= rel_i < n_func_lines:
                    cur_line = rel_i
                continue
        mi = _INSN_RE.match(raw)
        if mi:
            off_hex, word_hex, insn = mi.group(1), mi.group(2), mi.group(3).strip()
            insn_clean = re.sub(r"\s+", " ", insn)
            insn_clean = re.sub(rf"\s+<{re.escape(func_name)}\+0x[0-9a-f]+>", "", insn_clean)
            mb = _BRANCH_RE.match(insn_clean)
            if mb:
                delta = int(mb.group(2), 16) - int(off_hex, 16)
                insn_clean = f"{mb.group(1)}{delta:+d}"
            idx = len(asm_lines)
            asm_lines.append(insn_clean)
            raw_words.append(f"{off_hex}:{word_hex}")
            if with_lines and cur_line is not None:
                line_map[cur_line].append(idx)
            continue
        mr = _RELOC_RE.match(raw)
        if mr:
            off_hex, rel = mr.group(1), re.sub(r"\s+", " ", mr.group(2).strip())
            raw_words.append(f"R:{off_hex}:{rel}")
            if asm_lines:
                rparts = rel.split()
                rtype, sym = rparts[0], rparts[-1]
                s_map = sec_syms.get(sym)
                if s_map or (sym == ".rodata" and rodata):
                    cur_i = asm_lines[-1]
                    if rtype == "R_MIPS_26" and s_map:
                        mj = _JAL_ADDR_RE.search(cur_i)
                        if mj and int(mj.group(1), 16) in s_map:
                            sym = s_map[int(mj.group(1), 16)]
                    elif rtype == "R_MIPS_HI16":
                        mlui = _LUI_IMM_RE.search(cur_i)
                        if mlui:
                            hi16_reg[(sym, mlui.group(1))] = int(mlui.group(2), 0)
                    elif rtype == "R_MIPS_LO16":
                        madd = _ADDIU_IMM_RE.search(cur_i)
                        mmem = _MEM_LO_RE.search(cur_i) if not madd else None
                        if madd:
                            src_r, lo_v = madd.group(2), int(madd.group(3), 0)
                        elif mmem:
                            src_r, lo_v = mmem.group(2), int(mmem.group(1), 0)
                        else:
                            src_r, lo_v = "", 0
                        if src_r:
                            hi_v = hi16_reg.get((sym, src_r), 0)
                            addr = (hi_v << 16) + lo_v
                            if s_map and addr in s_map:
                                sym = s_map[addr]
                            elif sym == ".rodata" and rodata:
                                cstr = _extract_c_string_at(rodata, addr)
                                if cstr is not None:
                                    sym = cstr
                asm_lines[-1] = f"{asm_lines[-1]}  ; {sym}"

    if not asm_lines:
        return None
    sig = hashlib.sha256("\n".join(raw_words).encode("utf-8")).hexdigest()[:24]
    return CompiledRealFunc(asm=tuple(asm_lines), byte_sig=sig, line_to_asm=(tuple(tuple(v) for v in line_map) if with_lines else None))


def compile_real_sbk2_func(
    prefix_code: str, func_code: str, suffix_code: str, func_name: str, rel_dir: str, with_lines: bool = False
) -> CompiledRealFunc | None:
    wdir = _worker_dir()
    cpath = wdir / "u.c"
    opath = wdir / "u.o"
    # Ensure exact line accounting: func_code starts at 1-based line `func_start_line`
    prefix_clean = prefix_code.rstrip("\n") + "\n" if prefix_code.strip() else ""
    func_clean = func_code.strip("\n") + "\n"
    full_c = prefix_clean + func_clean + suffix_code
    cpath.write_text(full_c, encoding="utf-8")
    func_start_line = prefix_clean.count("\n") + 1
    n_func_lines = len(func_clean.rstrip("\n").split("\n"))

    inc_extra = ["-I", f"src/{rel_dir}", "-I", f"build/src/{rel_dir}"] if rel_dir else []
    cmd = [GCC_BIN] + SBK2_FLAGS + inc_extra + ["-x", "c", "-c", str(cpath), "-o", str(opath)]
    try:
        r = subprocess.run(cmd, cwd=str(SBK2_DIR), env=GCC_ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4)
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0:
        return None
    try:
        od = subprocess.run([OBJDUMP_BIN, "-t", "-d", "-r", str(opath)], capture_output=True, text=True, errors="replace", timeout=4)
    except subprocess.TimeoutExpired:
        return None
    if od.returncode != 0:
        return None
    res = _parse_func_objdump(od.stdout, func_name, func_start_line, n_func_lines, with_lines=False)
    if res is None or not with_lines:
        return res

    opath_g = wdir / "u_g.o"
    try:
        r2 = subprocess.run([GCC_BIN] + SBK2_FLAGS + inc_extra + ["-g", "-x", "c", "-c", str(cpath), "-o", str(opath_g)],
                            cwd=str(SBK2_DIR), env=GCC_ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4)
    except subprocess.TimeoutExpired:
        return res
    if r2.returncode != 0:
        return res
    try:
        od2 = subprocess.run([OBJDUMP_BIN, "-t", "-d", "-l", "-r", str(opath_g)], capture_output=True, text=True, timeout=4)
    except subprocess.TimeoutExpired:
        return res
    if od2.returncode != 0:
        return res
    res_g = _parse_func_objdump(od2.stdout, func_name, func_start_line, n_func_lines, with_lines=True)
    if res_g is None or res_g.line_to_asm is None:
        return res
    if len(res_g.asm) == len(res.asm):
        return CompiledRealFunc(asm=res.asm, byte_sig=res.byte_sig, line_to_asm=res_g.line_to_asm)
    # SequenceMatcher transfer (equal + same-mnemonic replace)
    g2s: dict[int, list[int]] = {}
    for s_i, ais in enumerate(res_g.line_to_asm):
        for ai in ais:
            g2s.setdefault(ai, []).append(s_i)
    transferred: list[list[int]] = [[] for _ in range(n_func_lines)]
    sm = difflib.SequenceMatcher(None, res_g.asm, res.asm, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                for s_i in g2s.get(i1 + k, ()):
                    transferred[s_i].append(j1 + k)
        elif tag == "replace" and (i2 - i1) == (j2 - j1):
            for k in range(i2 - i1):
                if res_g.asm[i1 + k].split()[0] == res.asm[j1 + k].split()[0]:
                    for s_i in g2s.get(i1 + k, ()):
                        transferred[s_i].append(j1 + k)
    return CompiledRealFunc(asm=res.asm, byte_sig=res.byte_sig, line_to_asm=tuple(tuple(v) for v in transferred))


# ------------------------------------------------------------------ Generalized Real-C Causal Map & Prompting

_REAL_LHS_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?:\+|-|\*|&|\||\^)?=")
_C_KW = frozenset({"if", "else", "for", "while", "switch", "case", "return", "break", "continue", "goto", "default", "do", "sizeof"})


def infer_real_regmap(func_src: str, cur_asm: list[str], g_sets: list[set[int]], selected: list[int] | None = None) -> str:
    """Generalized collision-free REGS: map for arbitrary real C variable names & params."""
    lines = func_src.strip("\n").split("\n")
    # Parse parameter names from signature (line 0..first '{')
    sig = ""
    for ln in lines[:5]:
        sig += " " + ln.strip()
        if "{" in ln:
            break
    param_names: list[str] = []
    m_p = re.search(r"\(([^)]*)\)", sig)
    if m_p:
        raw_p = m_p.group(1).strip()
        if raw_p and raw_p != "void":
            for p in raw_p.split(","):
                toks = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", p)
                if toks:
                    param_names.append(toks[-1])
    arg_regs = ("a0", "a1", "a2", "a3")
    arg_by_reg = {arg_regs[i]: param_names[i] for i in range(min(4, len(param_names)))}
    arg_map = {name: reg for reg, name in arg_by_reg.items()}
    arg_saved: set[str] = set()
    for insn in cur_asm[:18]:
        m = TE._MOVE_ARG_RE.match(insn.strip())
        if m and m.group(2) in arg_by_reg:
            arg_map[arg_by_reg[m.group(2)]] = f"{m.group(1)}({m.group(2)})"
            arg_saved.add(m.group(1))

    def _tally(idxs):
        vr: dict[str, Counter] = {}
        for i in idxs:
            if not (0 <= i < len(lines)) or i >= len(g_sets) or not g_sets[i]:
                continue
            m_l = _REAL_LHS_RE.match(lines[i])
            if not m_l or m_l.group(1) in _C_KW:
                continue
            v = m_l.group(1)
            regs = []
            for ai in sorted(g_sets[i]):
                if 0 <= ai < len(cur_asm):
                    m_r = TE._DST_REG_RE.match(cur_asm[ai].strip())
                    if m_r and m_r.group(1) in TE._SAVED_REGS:
                        regs.append(m_r.group(1))
            if regs:
                vr.setdefault(v, Counter())[regs[-1]] += 1
        return vr

    vp_r = _tally(selected) if selected is not None else {}
    all_r = _tally(range(len(lines)))
    cand: dict[str, str] = {}
    for v in sorted(set(vp_r) | set(all_r)):
        if v in arg_map:
            continue
        cnt = vp_r.get(v) or all_r.get(v)
        if cnt:
            top_r, _ = cnt.most_common(1)[0]
            if top_r not in arg_saved:
                cand[v] = top_r
    rc = Counter(cand.values())
    parts = [f"{k}={v}" for k, v in arg_map.items()]
    for v, r in cand.items():
        if rc[r] == 1:
            parts.append(f"{v}={r}")
    return " ".join(parts)


def compute_real_causal_map(prefix: str, func_src: str, suffix: str, func_name: str, rel_dir: str, cur_asm: list[str]) -> tuple[list[set[int]], list[str], list[set[int]]]:
    lines = func_src.strip("\n").split("\n")
    n_src = len(lines)
    n_asm = len(cur_asm)
    comp_g = compile_real_sbk2_func(prefix, func_src, suffix, func_name, rel_dir, with_lines=True)
    g_sets: list[set[int]] = [set() for _ in range(n_src)]
    jac: list[set[int]] = [set() for _ in range(n_src)]
    if comp_g and comp_g.line_to_asm:
        for i in range(min(n_src, len(comp_g.line_to_asm))):
            g_sets[i].update(comp_g.line_to_asm[i])
            jac[i].update(comp_g.line_to_asm[i])

    # Lightweight black-box perturbation on non-brace body lines (parallel on 12 threads)
    jobs: list[tuple[int, str]] = []
    for i in range(1, n_src - 1):
        st = lines[i].strip()
        if not st or st in ("{", "}", "};") or st.startswith("//") or st.startswith("/*"):
            continue
        m = re.search(r"\b(\d+)\b", st)
        if m and not st.startswith("for") and not st.startswith("case"):
            v = int(m.group(1))
            nl = lines[i][:lines[i].find(m.group(1))] + str(v + 1) + lines[i][lines[i].find(m.group(1)) + len(m.group(1)):]
            jobs.append((i, "\n".join(lines[:i] + [nl] + lines[i + 1:])))
        elif st.endswith(";") and not any(st.startswith(k) for k in ("return", "break", "continue", "goto")) and not re.match(r"^(?:const\s+|static\s+|volatile\s+)?(?:s32|u32|s16|u16|s8|u8|f32|f64|int|unsigned|short|char|void|struct|\w+\s*\*)\s+\w+", st):
            jobs.append((i, "\n".join(lines[:i] + lines[i + 1:])))

    def _run(item):
        idx, sp = item
        c = compile_real_sbk2_func(prefix, sp, suffix, func_name, rel_dir, with_lines=False)
        return idx, (list(c.asm) if c is not None else None)

    for idx, ap in _POOL.map(_run, jobs):
        if ap is None or ap == cur_asm:
            continue
        sm = difflib.SequenceMatcher(None, cur_asm, ap, autojunk=False)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag in ("replace", "delete"):
                jac[idx].update(range(i1, min(n_asm, i2)))
            elif tag == "insert":
                if i1 < n_asm: jac[idx].add(i1)
                if i1 > 0: jac[idx].add(i1 - 1)

    tags = [""] * n_src
    for i in range(n_src):
        direct = sorted(g_sets[i])
        if direct:
            tags[i] = "; ".join(cur_asm[j] for j in direct[:2] if j < n_asm)
        elif jac[i]:
            tags[i] = "~" + "; ".join(cur_asm[j] for j in sorted(jac[i])[:2] if j < n_asm)
    return jac, tags, g_sets


def format_real_causal_prompt(
    func_src: str, cur_asm: list[str], target_asm: list[str],
    jac: list[set[int]], tags: list[str], g_sets: list[set[int]],
    max_lines: int = 14, exclude_lines: set[int] | None = None,
) -> tuple[str, list[int], int]:
    """Zero-hardcoded-index causal viewport prompt for arbitrary real C functions!"""
    lines = func_src.strip("\n").split("\n")
    n = len(lines)
    hunks = TE.extract_hunks(cur_asm, target_asm)
    chg: set[int] = set()
    for op in hunks:
        chg.update(TE._hunk_indices(op, len(cur_asm)))
    n_chg = max(1, len(chg))
    # Find signature end (first '{')
    sig_end = 0
    for i, ln in enumerate(lines):
        if "{" in ln:
            sig_end = i
            break
    body_idxs = [i for i in range(sig_end + 1, n - 1) if lines[i].strip() and not lines[i].strip().startswith("//")]
    # Identify local declaration lines (syntactically, near top of body)
    decl_idxs = []
    for i in body_idxs[:6]:
        st = lines[i].strip()
        if st.endswith(";") and "(" not in st and "=" not in st and re.match(r"^(?:const\s+|volatile\s+)?[A-Za-z_]\w*\s+\*?\s*[A-Za-z_]\w*(?:\[[^\]]*\])?\s*;", st):
            decl_idxs.append(i)
        else:
            break

    if len(body_idxs) <= max_lines:
        selected = body_idxs[:]
        center = body_idxs[len(body_idxs) // 2] if body_idxs else 0
    elif exclude_lines is not None:
        sel_set: set[int] = set(decl_idxs[:2])
        for i in body_idxs:
            if i not in exclude_lines and len(g_sets[i]) == 0 and len(sel_set) < max_lines:
                sel_set.add(i)
        g_rem = sorted(((len(g_sets[i] & chg) / max(1, len(g_sets[i])), len(g_sets[i] & chg), i)
                        for i in body_idxs if i not in exclude_lines and i not in sel_set and (g_sets[i] & chg)), reverse=True)
        for _, _, i in g_rem:
            if len(sel_set) < max_lines: sel_set.add(i)
        j_rem = sorted((((2.0 * len(jac[i] & chg)) / (len(jac[i]) + n_chg), i)
                        for i in body_idxs if i not in exclude_lines and i not in sel_set and (jac[i] & chg)), reverse=True)
        for _, i in j_rem:
            if len(sel_set) < max_lines: sel_set.add(i)
        for i in body_idxs:
            if i not in exclude_lines and i not in sel_set and len(sel_set) < max_lines:
                sel_set.add(i)
        selected = sorted(sel_set)
        center = j_rem[0][1] if j_rem else (selected[0] if selected else 0)
    else:
        scores = []
        for i in body_idxs:
            ov = len(jac[i] & chg)
            if ov > 0:
                dice = (2.0 * ov) / (len(jac[i]) + n_chg)
                prec = ov / max(1, len(jac[i]))
                scores.append((dice + 0.25 * prec, ov, i))
        coupled = [i for _, _, i in sorted(scores, reverse=True)]
        center = coupled[0] if coupled else body_idxs[len(body_idxs) // 2]
        sel_set = set(decl_idxs[:2])
        for i in coupled[:8]:
            if len(sel_set) < max_lines: sel_set.add(i)
        a2g: dict[int, list[int]] = {}
        for i in body_idxs:
            for a in g_sets[i]:
                a2g.setdefault(a, []).append(i)
        for tag, i1, i2, j1, j2 in hunks[:4]:
            lb = a2g.get(i1 - 1, [])
            la = a2g.get(i2, [])
            if lb and la:
                s_lo, s_hi = min(lb), max(la)
                if 0 < s_hi - s_lo <= 5:
                    for k in range(s_lo, s_hi + 1):
                        if k in body_idxs and len(sel_set) < max_lines:
                            sel_set.add(k)
        for anc in (coupled[:3] if coupled else [center]):
            for d in (-1, 1, -2, 2):
                k = anc + d
                if k in body_idxs and len(sel_set) < max_lines:
                    sel_set.add(k)
        selected = sorted(sel_set)

    slot_of = {src_idx: f"S{k}" for k, src_idx in enumerate(selected)}
    asm_tag: dict[int, str] = {}
    for src_idx in selected:
        lbl = slot_of[src_idx]
        for ai in g_sets[src_idx]:
            asm_tag[ai] = lbl
    diff_str, _ = TE.render_diff_hunks(cur_asm, target_asm, hunks, asm_tag=asm_tag)
    reg_str = infer_real_regmap(func_src, cur_asm, g_sets, selected=selected)

    out_src: list[str] = [ln.strip() for ln in lines[:sig_end + 1]]
    prev = sig_end
    for idx in selected:
        if idx > prev + 1:
            out_src.append("...")
        txt = lines[idx].strip()
        pfx = f"{slot_of[idx]}: "
        out_src.append(f"{pfx}{txt}  # [{tags[idx]}]" if tags[idx] else f"{pfx}{txt}")
        prev = idx
    if prev < n - 2:
        out_src.append("...")
    reg_hdr = f"REGS: {reg_str}\n" if reg_str else ""
    prompt = f"TASK: GCC_CAUSAL_INV\n{reg_hdr}SRC:\n" + "\n".join(out_src) + f"\nDIFF:\n{diff_str}\nEDIT:\n"
    return prompt, selected, center


# ------------------------------------------------------------------ Extract Real sbk2 Functions & Perturbations

_FUNC_START_RE = re.compile(r"^(?:static\s+)?(?:void|s32|u32|s16|u16|s8|u8|f32|f64|int|unsigned|short|char|[A-Za-z_]\w*\s*\*?)\s+([A-Za-z_]\w*)\s*\([^;]*\)\s*\{?\s*$")


def extract_sbk2_functions(max_files: int = 80, min_lines: int = 8, max_lines: int = 42) -> list[dict]:
    funcs: list[dict] = []
    c_files = sorted(SBK2_DIR.glob("src/**/*.c"))
    rng = random.Random(20261204)
    rng.shuffle(c_files)
    for cf in c_files:
        if "src/data/" in str(cf):
            continue
        rel_dir = str(cf.parent.relative_to(SBK2_DIR / "src"))
        text = cf.read_text(encoding="utf-8", errors="ignore")
        if "#ifdef NON_MATCHING" in text or "INCLUDE_ASM" in text:
            continue
        lines = text.splitlines()
        i = 0
        while i < len(lines):
            m = _FUNC_START_RE.match(lines[i])
            if m and not lines[i].startswith(" ") and not lines[i].startswith("\t"):
                fname = m.group(1)
                if fname in _C_KW:
                    i += 1; continue
                # Find matching closing brace at column 0
                j = i
                depth = 0
                saw_open = False
                while j < len(lines):
                    depth += lines[j].count("{") - lines[j].count("}")
                    if "{" in lines[j]:
                        saw_open = True
                    if saw_open and depth == 0:
                        break
                    j += 1
                n_ln = j - i + 1
                if saw_open and min_lines <= n_ln <= max_lines:
                    fsrc = "\n".join(lines[i:j + 1])
                    if "asm(" not in fsrc and "__asm__" not in fsrc:
                        funcs.append({
                            "file": str(cf.relative_to(SBK2_DIR)),
                            "rel_dir": rel_dir,
                            "name": fname,
                            "prefix": "\n".join(lines[:i]),
                            "func": fsrc,
                            "suffix": "\n".join(lines[j + 1:]),
                            "n_lines": n_ln,
                        })
                i = j + 1
            else:
                i += 1
        if len(funcs) >= 350:
            break
    return funcs


def sample_real_perturbation(fn: dict, comp_gt: CompiledRealFunc, rng: random.Random) -> dict | None:
    """Create a realistic 1-edit draft -> real game target transition (target = real sbk2 function!)."""
    lines = fn["func"].split("\n")
    sig_end = next((i for i, l in enumerate(lines) if "{" in l), 0)
    body = [i for i in range(sig_end + 1, len(lines) - 1)
            if lines[i].strip() and lines[i].strip() not in ("{", "}") and not lines[i].strip().startswith("//")]
    kinds = ["const", "cmp", "op", "type", "drop"]
    rng.shuffle(kinds)
    for kind in kinds:
        cands = list(body)
        rng.shuffle(cands)
        for idx in cands:
            ln = lines[idx]
            st = ln.strip()
            new_ln = None
            gt_edit_op = "replace"
            if kind == "const":
                ms = list(re.finditer(r"(?<![A-Za-z0-9_])(0x[0-9a-fA-F]+|\d+)(?![A-Za-z0-9_])", st))
                if not ms or "case " in st or "[" in st:
                    continue
                m = rng.choice(ms)
                tok = m.group(1)
                val = int(tok, 16) if tok.startswith("0x") else int(tok)
                if val > 0x4000:
                    continue
                nval = val + rng.choice((-1, 1, 2))
                if nval < 0: nval = val + 1
                ntok = hex(nval) if tok.startswith("0x") else str(nval)
                pos = ln.find(tok)
                new_ln = ln[:pos] + ntok + ln[pos + len(tok):]
            elif kind == "cmp":
                m = re.search(r" (<=|>=|==|!=|<|>) ", ln)
                if not m:
                    continue
                alt = rng.choice([c for c in ("<", "<=", ">", ">=", "==", "!=") if c != m.group(1)])
                new_ln = ln[:m.start(1)] + alt + ln[m.end(1):]
            elif kind == "op":
                m = re.search(r" (\+|-|&|\||\^) ", ln)
                if not m:
                    continue
                alt = rng.choice([o for o in ("+", "-", "&", "|", "^") if o != m.group(1)])
                new_ln = ln[:m.start(1)] + alt + ln[m.end(1):]
            elif kind == "type":
                m = re.search(r"\b(s32|u32|s16|u16|s8|u8)\b", ln)
                if not m or "(" in ln:
                    continue
                swap = {"s32": "u32", "u32": "s32", "s16": "u16", "u16": "s16", "s8": "u8", "u8": "s8"}
                new_ln = ln[:m.start(1)] + swap[m.group(1)] + ln[m.end(1):]
            elif kind == "drop":
                # Delete a real line in the draft -> ground truth is INS_AFTER prev_line => deleted_line!
                if idx <= sig_end + 1 or not st.endswith(";") or "return" in st or "{" in st or "}" in st:
                    continue
                if re.match(r"^(?:const\s+|static\s+)?[A-Za-z_]\w*\s+\*?\s*[A-Za-z_]\w*\s*;", st):
                    continue
                draft_lines = lines[:idx] + lines[idx + 1:]
                draft_src = "\n".join(draft_lines)
                c_dr = compile_real_sbk2_func(fn["prefix"], draft_src, fn["suffix"], fn["name"], fn["rel_dir"], with_lines=False)
                if c_dr is None or c_dr.byte_sig == comp_gt.byte_sig:
                    continue
                # Find previous non-empty line in draft_lines
                prev_i = idx - 1
                while prev_i > sig_end and not draft_lines[prev_i].strip():
                    prev_i -= 1
                if prev_i <= sig_end:
                    continue
                return {
                    **fn, "kind": "insert", "draft_src": draft_src, "draft_asm": list(c_dr.asm), "draft_sig": c_dr.byte_sig,
                    "target_asm": list(comp_gt.asm), "target_sig": comp_gt.byte_sig,
                    "gt_line_idx": prev_i, "gt_edit": f"INS_AFTER {draft_lines[prev_i].strip()} => {st}",
                }

            if new_ln is None or new_ln == ln:
                continue
            draft_lines = lines[:idx] + [new_ln] + lines[idx + 1:]
            draft_src = "\n".join(draft_lines)
            c_dr = compile_real_sbk2_func(fn["prefix"], draft_src, fn["suffix"], fn["name"], fn["rel_dir"], with_lines=False)
            if c_dr is None or c_dr.byte_sig == comp_gt.byte_sig:
                continue
            return {
                **fn, "kind": kind, "draft_src": draft_src, "draft_asm": list(c_dr.asm), "draft_sig": c_dr.byte_sig,
                "target_asm": list(comp_gt.asm), "target_sig": comp_gt.byte_sig,
                "gt_line_idx": idx, "gt_edit": f"REP {new_ln.strip()} => {st}",
            }
    return None


def verify_real_edit(item: dict, pred_text: str, selected: list[int], center: int) -> dict:
    s = pred_text.strip().split("\n", 1)[0].strip()
    lines = item["draft_src"].split("\n")

    def _find_all(tl: str) -> list[int]:
        t = TE._strip_inline(tl)
        cs = [i for i in selected if lines[i].strip() == t]
        cs.sort(key=lambda idx: abs(idx - center))
        return cs

    cands: list[str] = []
    if s.startswith("REP ") and " => " in s:
        ol, nl = s[4:].split(" => ", 1)
        nl_s = TE._strip_inline(nl)
        for idx in _find_all(ol):
            indent = lines[idx][:len(lines[idx]) - len(lines[idx].lstrip())]
            cands.append("\n".join(lines[:idx] + [indent + nl_s] + lines[idx + 1:]))
    elif s.startswith("DEL "):
        for idx in _find_all(s[4:]):
            cands.append("\n".join(lines[:idx] + lines[idx + 1:]))
    elif s.startswith("INS_AFTER ") and " => " in s:
        pl, nl = s[10:].split(" => ", 1)
        nl_s = TE._strip_inline(nl)
        for idx in _find_all(pl):
            indent = lines[idx][:len(lines[idx]) - len(lines[idx].lstrip())]
            cands.append("\n".join(lines[:idx + 1] + [indent + nl_s] + lines[idx + 1:]))
    else:
        return {"exact": False, "status": "parse_fail", "best_comp": None, "best_dist": 10**9}

    if not cands:
        return {"exact": False, "status": "match_fail", "best_comp": None, "best_dist": 10**9}

    best_comp, best_dist, best_st = None, 10**9, "compile_fail"
    for ns in cands:
        nc = compile_real_sbk2_func(item["prefix"], ns, item["suffix"], item["name"], item["rel_dir"], with_lines=False)
        if nc is None:
            continue
        if nc.byte_sig == item["target_sig"]:
            return {"exact": True, "status": "exact", "best_comp": nc, "best_dist": 0}
        if nc.byte_sig == item["draft_sig"]:
            if best_st == "compile_fail":
                best_st = "noop_asm"
            continue
        d = TE.asm_edit_distance(list(nc.asm), item["target_asm"])
        if d < best_dist:
            best_dist, best_comp, best_st = d, nc, "wrong_asm"
    return {"exact": False, "status": best_st, "best_comp": best_comp, "best_dist": best_dist}


def main():
    t0 = time.time()
    raw_funcs = extract_sbk2_functions()
    print(f"Extracted {len(raw_funcs)} candidate real sbk2 C functions (8..42 lines)", flush=True)
    rng = random.Random(20261204)
    rng.shuffle(raw_funcs)

    items: list[dict] = []
    for fn in raw_funcs:
        if len(items) >= 80:
            break
        c_gt = compile_real_sbk2_func(fn["prefix"], fn["func"], fn["suffix"], fn["name"], fn["rel_dir"], with_lines=False)
        if c_gt is None or len(c_gt.asm) < 4 or len(c_gt.asm) > 160:
            continue
        it = sample_real_perturbation(fn, c_gt, rng)
        if it is not None:
            items.append(it)
    print(f"Built {len(items)} verified real-sbk2 1-edit problems in {time.time() - t0:.1f}s | kinds={Counter(x['kind'] for x in items)}", flush=True)

    # Compute causal maps & measure -g completeness + VP1/VP1+VP2 blind coverage!
    cmaps = []
    tot_insns, mapped_insns, cov1, cov12 = 0, 0, 0, 0
    prompts, sels, ctrs = [], [], []
    for it in items:
        jac, tags, gs = compute_real_causal_map(it["prefix"], it["draft_src"], it["suffix"], it["name"], it["rel_dir"], it["draft_asm"])
        cmaps.append((jac, tags, gs))
        tot_insns += len(it["draft_asm"])
        mapped_insns += len(set().union(*gs)) if gs else 0
        p, sel, ctr = format_real_causal_prompt(it["draft_src"], it["draft_asm"], it["target_asm"], jac, tags, gs)
        prompts.append(p); sels.append(sel); ctrs.append(ctr)
        if it["gt_line_idx"] in sel:
            cov1 += 1; cov12 += 1
        else:
            _, sel2, _ = format_real_causal_prompt(it["draft_src"], it["draft_asm"], it["target_asm"], jac, tags, gs, exclude_lines=set(sel))
            if it["gt_line_idx"] in sel2:
                cov12 += 1

    print(f"Real sbk2 -g coverage: {mapped_insns}/{tot_insns} insns ({100.0 * mapped_insns / max(1, tot_insns):.1f}%)", flush=True)
    print(f"Real sbk2 blind viewport coverage: VP1={cov1}/{len(items)} ({100.0 * cov1 / len(items):.1f}%) | VP1+VP2={cov12}/{len(items)} ({100.0 * cov12 / len(items):.1f}%)", flush=True)

    # Zero-shot evaluation of our v6 0.5B model!
    model, tok = TE.load_model("/home/grant/decomp/experiments/gcc-selflearn-20261203/gcc_v6_05b_stack/final", grad_ckpt=False)
    p1 = TE.generate_batch_clean(model, tok, prompts, max_new_tokens=64, num_beams=1, num_return=1, batch_size=16)
    p16 = TE.generate_batch_clean(model, tok, prompts, max_new_tokens=64, num_beams=16, num_return=16, batch_size=4)

    stats = {"all": Counter(), "by_kind": {k: Counter() for k in set(x["kind"] for x in items)}, "statuses": Counter()}
    miss_examples = []
    for i, it in enumerate(items):
        v1 = verify_real_edit(it, p1[i][0], sels[i], ctrs[i])
        stats["statuses"][v1["status"]] += 1
        for b in (stats["all"], stats["by_kind"][it["kind"]]):
            b["n"] += 1
            if v1["exact"]: b["k1"] += 1
        first_hit = None
        for idx_c, c in enumerate(p16[i]):
            if verify_real_edit(it, c, sels[i], ctrs[i])["exact"]:
                first_hit = idx_c + 1
                break
        for K in (4, 8, 16):
            if first_hit is not None and first_hit <= K:
                for b in (stats["all"], stats["by_kind"][it["kind"]]):
                    b[f"k{K}"] += 1
        if first_hit is None:
            miss_examples.append({
                "file": it["file"], "func": it["name"], "n_lines": it["n_lines"], "kind": it["kind"],
                "covered": it["gt_line_idx"] in sels[i], "status_k1": v1["status"],
                "gt": it["gt_edit"], "p1": p1[i][0], "p2": p16[i][1] if len(p16[i]) > 1 else "",
            })

    def _f(c):
        n = max(1, c["n"])
        return {k: round(100.0 * c[k] / n, 1) for k in ("k1", "k4", "k8", "k16")}
    out = {
        "n_problems": len(items),
        "g_insn_cov_pct": round(100.0 * mapped_insns / max(1, tot_insns), 1),
        "vp1_cov_pct": round(100.0 * cov1 / len(items), 1),
        "vp12_cov_pct": round(100.0 * cov12 / len(items), 1),
        "zero_shot_v6": {
            "all": _f(stats["all"]),
            "by_kind": {k: _f(v) for k, v in stats["by_kind"].items()},
            "statuses_k1": dict(stats["statuses"]),
        },
        "sample_misses": miss_examples[:20],
    }
    out_dir = Path("/mnt/c/Code/gameDecomp/eval/results/gcc-realgame-20261204")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary_zeroshot_sbk2.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"\nZERO-SHOT v6 ON REAL SBK2: {out['zero_shot_v6']}", flush=True)
    print("\nSample misses:", flush=True)
    for m in miss_examples[:12]:
        print(f"  [{m['kind']:6s}] {m['func']} (L={m['n_lines']}, cov={m['covered']}, st={m['status_k1']})", flush=True)
        print(f"     GT: {m['gt']}", flush=True)
        print(f"     P1: {m['p1']}", flush=True)


if __name__ == "__main__":
    main()
