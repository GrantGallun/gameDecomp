"""Extract lossless raw-binary (32-bit words + relocs + rodata, C bytes) units from real C repos.

Usage (inside WSL with N64 compilers):
    ~/decomp/train-venv/bin/python -m tools.raw_binary_units \
        --roots ~/decomp/general-c ~/decomp/corpus-builder \
        --out ~/decomp/raw-binary-corpus/kmc_o2_v1.jsonl \
        --recipes kmc-O2 --jobs 12 --max-per-project 1500

Every record preserves the exact big-endian 32-bit instruction words, relocation
records, referenced read-only data bytes, minimal C89 context closure, and
function C source. Held-out SBK1/SBK2 sources are blocked via EvaluationIndex.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import copy
import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import compiler_recipes as cr
from tools import context_closure as cc
from tools.corpus_grabber import EvaluationIndex, Refused

# Held-out repositories for clean repo-level validation (never seen in training).
VAL_PROJECTS = frozenset({
    "Chipmunk2D",
    "Quake",
    "zlib",
    "openlibm",
    "cJSON",
    "tiny-AES-c",
    "microui",
})

# Default C89 preprocessor defines for GNU cpp against pycparser fake libc.
DEFINES = [
    "-D__attribute__(x)=",
    "-D__extension__=",
    "-D__restrict=",
    "-D__restrict__=",
    "-D__inline=",
    "-D__inline__=",
    "-Dinline=",
    "-D__asm__(x)=",
    "-D__volatile__=",
    "-DNDEBUG",
]

# ELF32 constants (big-endian MIPS)
ELF_MAGIC = b"\x7fELF"
ELFCLASS32 = 1
ELFDATA2MSB = 2
EM_MIPS = 8
SHT_PROGBITS = 1
SHT_SYMTAB = 2
SHT_RELA = 4
SHT_REL = 9
STT_SECTION = 3
SHT_NOBITS = 8
SHF_EXECINSTR = 4
STT_FUNC = 2

MIPS_RELOC_NAMES = {
    0: "R_MIPS_NONE",
    1: "R_MIPS_16",
    2: "R_MIPS_32",
    3: "R_MIPS_REL32",
    4: "R_MIPS_26",
    5: "R_MIPS_HI16",
    6: "R_MIPS_LO16",
    7: "R_MIPS_GPREL16",
    8: "R_MIPS_LITERAL",
    9: "R_MIPS_GOT16",
    10: "R_MIPS_PC16",
    11: "R_MIPS_CALL16",
    12: "R_MIPS_GPREL32",
}


def _cstr(buf: bytes, off: int) -> str:
    if off < 0 or off >= len(buf):
        return ""
    end = buf.find(b"\x00", off)
    if end < 0:
        end = len(buf)
    return buf[off:end].decode("utf-8", errors="replace")


def extract_elf_function(
    obj_bytes: bytes,
    fn_name: str,
    *,
    max_rodata_bytes: int = 4096,
) -> dict[str, Any] | None:
    """Parse a 32-bit big-endian MIPS ELF .o and return lossless words, relocs, rodata, sig.

    Returns None if the ELF is invalid or `fn_name` cannot be located with non-empty code.
    """
    if len(obj_bytes) < 52 or obj_bytes[:4] != ELF_MAGIC:
        return None
    if obj_bytes[4] != ELFCLASS32 or obj_bytes[5] != ELFDATA2MSB:
        return None
    (
        _e_ident, _e_type, e_machine, _e_version, _e_entry, _e_phoff, e_shoff,
        _e_flags, _e_ehsize, _e_phentsize, _e_phnum, e_shentsize, e_shnum, e_shstrndx,
    ) = struct.unpack_from(">16sHHIIIIIHHHHHH", obj_bytes, 0)
    if e_machine != EM_MIPS or e_shoff == 0 or e_shnum == 0 or e_shentsize < 40:
        return None

    sections: list[dict[str, Any]] = []
    for idx in range(e_shnum):
        pos = e_shoff + idx * e_shentsize
        if pos + 40 > len(obj_bytes):
            return None
        sh = struct.unpack_from(">10I", obj_bytes, pos)
        sections.append({
            "idx": idx,
            "name_off": sh[0],
            "type": sh[1],
            "flags": sh[2],
            "addr": sh[3],
            "offset": sh[4],
            "size": sh[5],
            "link": sh[6],
            "info": sh[7],
            "addralign": sh[8],
            "entsize": sh[9],
            "name": "",
        })

    if e_shstrndx >= len(sections):
        return None
    shstr_sec = sections[e_shstrndx]
    shstr = obj_bytes[shstr_sec["offset"]:shstr_sec["offset"] + shstr_sec["size"]]
    for s in sections:
        if s["type"] != SHT_NOBITS and s["offset"] + s["size"] > len(obj_bytes):
            return None
        s["name"] = _cstr(shstr, s["name_off"])

    symtab_sec = next((s for s in sections if s["type"] == SHT_SYMTAB), None)
    if symtab_sec is None or symtab_sec["link"] >= len(sections):
        return None
    strtab_sec = sections[symtab_sec["link"]]
    strtab = obj_bytes[strtab_sec["offset"]:strtab_sec["offset"] + strtab_sec["size"]]

    entsize = symtab_sec["entsize"] or 16
    if entsize < 16 or symtab_sec["size"] % entsize:
        return None
    n_syms = symtab_sec["size"] // entsize
    symbols: list[dict[str, Any]] = []
    for i in range(n_syms):
        pos = symtab_sec["offset"] + i * entsize
        st_name, st_value, st_size, st_info, st_other, st_shndx = struct.unpack_from(">IIIBBH", obj_bytes, pos)
        symbols.append({
            "idx": i,
            "name": _cstr(strtab, st_name),
            "value": st_value,
            "size": st_size,
            "bind": st_info >> 4,
            "type": st_info & 0xF,
            "other": st_other,
            "shndx": st_shndx,
        })

    matches = [s for s in symbols if s["name"] == fn_name and s["type"] in (0, STT_FUNC)
               and 0 < s["shndx"] < len(sections)]
    if len(matches) != 1:
        return None
    target_sym = matches[0]
    text_sec = sections[target_sym["shndx"]]
    if text_sec["type"] != SHT_PROGBITS or not text_sec["flags"] & SHF_EXECINSTR:
        return None
    text_bytes = obj_bytes[text_sec["offset"]:text_sec["offset"] + text_sec["size"]]
    start = target_sym["value"]
    if target_sym["size"] > 0:
        end = start + target_sym["size"]
    else:
        # KMC GCC 2.7.2 sometimes omits st_size on functions: end at next symbol in section or section end.
        later = sorted(
            s["value"] for s in symbols
            if s["shndx"] == target_sym["shndx"] and s["value"] > start
            and (s["type"] == STT_FUNC or (s["bind"] and s["type"] == 0))
            and s["name"] and not s["name"].startswith(("$", ".L"))
        )
        end = later[0] if later else len(text_bytes)

    if end <= start or end > len(text_bytes) or (end - start) % 4 != 0:
        return None

    fn_bytes = text_bytes[start:end]
    n_words = len(fn_bytes) // 4
    words = list(struct.unpack(f">{n_words}I", fn_bytes))

    relocs: list[dict[str, Any]] = []
    # Walk the referenced section closure, including data pointers and switch
    # tables. Preserve ELF entry order (MIPS HI16/LO16 pairing is order-sensitive).
    pending = [text_sec["idx"]]
    seen = {text_sec["name"]: text_sec["idx"]}
    rodata = []
    rodata_truncated = False
    for idx in pending:
        src = sections[idx]
        is_text = idx == text_sec["idx"]
        lo, hi = (start, end) if is_text else (0, src["size"])
        if not is_text:
            record = {"section": src["name"], "size": hi}
            if src["type"] == SHT_NOBITS:
                record.update(nobits=True, hex="")
            elif src["type"] == SHT_PROGBITS:
                rodata_truncated |= hi > max_rodata_bytes
                size = min(hi, max_rodata_bytes)
                record["hex"] = obj_bytes[src["offset"]:src["offset"] + size].hex()
            else:
                return None
            rodata.append(record)
        for sec in sections:
            if sec["type"] not in (SHT_REL, SHT_RELA) or sec["info"] != idx:
                continue
            rela = sec["type"] == SHT_RELA
            width = 12 if rela else 8
            stride = sec["entsize"] or width
            if stride < width or sec["size"] % stride or sec["link"] != symtab_sec["idx"]:
                return None
            for pos in range(sec["offset"], sec["offset"] + sec["size"], stride):
                off, info = struct.unpack_from(">II", obj_bytes, pos)
                if off >= src["size"] or (info >> 8) >= len(symbols):
                    return None
                if not lo <= off < hi:
                    continue
                sym = symbols[info >> 8]
                dest = sym["shndx"]
                name = ""
                if 0 < dest < len(sections):
                    name = sections[dest]["name"]
                    if not name or seen.get(name, dest) != dest:
                        return None
                    if name not in seen:
                        if sections[dest]["flags"] & SHF_EXECINSTR:
                            return None
                        seen[name] = dest
                        pending.append(dest)
                elif dest:
                    if dest < 0xff00:
                        return None
                    name = f"SHN_{dest:x}"
                kind = info & 255
                relocs.append({
                    "src": src["name"], "off": off - lo, "rtype": kind,
                    "rname": MIPS_RELOC_NAMES.get(kind, f"R_MIPS_{kind}"),
                    "sym": name if sym["type"] == STT_SECTION else sym["name"],
                    "sec": name, "sym_off": sym["value"], "rela": rela,
                    "addend": struct.unpack_from(">i", obj_bytes, pos + 8)[0] if rela else 0,
                })

    sig_payload = json.dumps(
        {"version": 2, "words": words, "relocs": relocs, "data": rodata},
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    byte_sig = hashlib.sha256(sig_payload).hexdigest()[:24]

    return {
        "words": words,
        "relocs": relocs,
        "rodata": rodata,
        "rodata_truncated": rodata_truncated,
        "byte_sig": byte_sig,
    }


def _external(decl) -> None:
    decl.storage = [s for s in decl.storage if s != "static"]
    decl.funcspec = [s for s in decl.funcspec if s != "inline"]


def _c89_context(nodes: list) -> list:
    from pycparser import c_ast
    out, typedefs = [], set()
    for n in nodes:
        if isinstance(n, c_ast.FuncDef):
            n = copy.deepcopy(n)
            _external(n.decl)
        elif isinstance(n, c_ast.Decl) and isinstance(n.type, c_ast.FuncDecl):
            n = copy.deepcopy(n)
            _external(n)
        elif isinstance(n, c_ast.Typedef):
            if n.name in typedefs:
                continue
            typedefs.add(n.name)
        out.append(n)
    return out


def _project_include_dirs(project_root: Path) -> list[Path]:
    """Find up to 16 header directories inside a C project (depth <= 2)."""
    dirs: list[Path] = [project_root]
    seen = {project_root}
    for sub in sorted(project_root.glob("*")):
        if sub.is_dir() and not sub.name.startswith("."):
            if any(sub.glob("*.h")) and sub not in seen:
                dirs.append(sub)
                seen.add(sub)
            for sub2 in sorted(sub.glob("*")):
                if sub2.is_dir() and not sub2.name.startswith("."):
                    if any(sub2.glob("*.h")) and sub2 not in seen:
                        dirs.append(sub2)
                        seen.add(sub2)
        if len(dirs) >= 16:
            break
    return dirs


def preprocess_c(path: Path, project_root: Path, fake: Path, extra_inc: list[Path]) -> str | None:
    inc_flags: list[str] = ["-I", str(path.parent)]
    for d in extra_inc:
        if d != path.parent:
            inc_flags.extend(["-I", str(d)])
    inc_flags.extend(["-I", str(fake)])
    cmd = ["cpp", "-P", "-nostdinc", *inc_flags, *DEFINES, str(path)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
    except subprocess.TimeoutExpired:
        return None
    return p.stdout if p.returncode == 0 else None


def extract_c_units(
    path: Path,
    project: str,
    project_root: Path,
    fake: Path,
    extra_inc: list[Path],
    tally: collections.Counter,
    max_context_bytes: int,
    max_fn_bytes: int,
) -> list[tuple[str, str, str]]:
    pre = preprocess_c(path, project_root, fake, extra_inc)
    if pre is None:
        tally["preprocess-failed"] += 1
        return []
    try:
        ast = cc.parse(pre)
    except Exception:
        tally["parse-failed"] += 1
        return []
    out: list[tuple[str, str, str]] = []
    for e in ast.ext:
        if type(e).__name__ != "FuncDef":
            continue
        name = e.decl.name
        try:
            nodes = _c89_context([ast.ext[i] for i in cc.closure(ast, name)])
            context = cc.render(nodes)
            target = copy.deepcopy(e)
            _external(target.decl)
            fn = cc.render_function(target)
        except Exception:
            tally["closure-failed"] += 1
            continue
        if len(context.encode("utf-8")) > max_context_bytes:
            tally["context-too-long"] += 1
            continue
        if len(fn.encode("utf-8")) > max_fn_bytes:
            tally["fn-too-long"] += 1
            continue
        out.append((name, context, fn))
    return out


# Built-in base projects under general-c predating corpus_manifest.json.
BASE_GENERAL_PROJECTS = frozenset({
    "lua", "zlib", "cJSON", "inih", "jsmn", "miniz", "tinyexpr", "linenoise",
})


def discover_projects(roots: list[Path], only_projects: set[str] | None = None) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    seen_names: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        manifest_path = root / "corpus_manifest.json"
        allowed: set[str] | None = None
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            allowed = set(BASE_GENERAL_PROJECTS) | {
                n for n, m in manifest.items() if m.get("verdict") == "permissive"
            }
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith(".") or child.name == "pycparser":
                continue
            if allowed is not None and child.name not in allowed:
                continue
            if only_projects is not None and child.name not in only_projects:
                continue
            if child.name in seen_names:
                continue
            seen_names.add(child.name)
            found.append((child.name, child))
    return found


def compile_and_extract_unit(
    recipe: str,
    context: str,
    fn: str,
    fn_name: str,
    workdir: Path,
    tag: str,
) -> dict[str, Any] | None:
    """Compile standalone C89 (context + fn) with `recipe` and return lossless ELF record or None."""
    try:
        obj, _msgs = cr.compile_unit(recipe, context + "\n" + fn, workdir, tag)
    except UnicodeDecodeError:
        return None
    if obj is None or not obj.is_file():
        return None
    try:
        raw = obj.read_bytes()
    finally:
        obj.unlink(missing_ok=True)
    return extract_elf_function(raw, fn_name)


def _extract_file_task(
    task: tuple[str, Path, Path, Path, list[Path], int, int],
) -> tuple[str, str, list[tuple[str, str, str]], dict[str, int]]:
    project, proj_root, c_path, fake_libc, extra_inc, max_ctx, max_fn = task
    rel = str(c_path.relative_to(proj_root))
    local_tally: collections.Counter = collections.Counter()
    extracted = extract_c_units(
        c_path, project, proj_root, fake_libc, extra_inc, local_tally, max_ctx, max_fn
    )
    return project, rel, extracted, dict(local_tally)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Extract lossless raw-binary C89 units for fine-resolution training.")
    ap.add_argument("--roots", type=Path, nargs="+",
                    default=[Path.home() / "decomp/general-c", Path.home() / "decomp/corpus-builder"])
    ap.add_argument("--fake-libc", type=Path,
                    default=Path.home() / "decomp/general-c/pycparser/utils/fake_libc_include")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--projects", default="", help="comma-separated subset of projects (default: all discovered)")
    ap.add_argument("--recipes", default="kmc-O2")
    ap.add_argument("--min-words", type=int, default=4)
    ap.add_argument("--max-words", type=int, default=256)
    ap.add_argument("--max-context-bytes", type=int, default=3000)
    ap.add_argument("--max-fn-bytes", type=int, default=3000)
    ap.add_argument("--max-per-project", type=int, default=1500)
    ap.add_argument("--jobs", type=int, default=10)
    ap.add_argument("--no-eval-guard", action="store_true", help="ONLY for isolated synthetic unit tests")
    args = ap.parse_args(argv)

    recipes = [r.strip() for r in args.recipes.split(",") if r.strip() and cr.available(r.strip())]
    if not recipes:
        raise RuntimeError(f"No available compiler recipes from: {args.recipes}")

    eval_index = None if args.no_eval_guard else EvaluationIndex.build()
    only = {p.strip() for p in args.projects.split(",") if p.strip()} or None
    projects = discover_projects(args.roots, only)
    if not projects:
        raise RuntimeError(f"No C projects discovered under {args.roots}")

    tally: collections.Counter = collections.Counter()
    units: list[tuple[str, str, str, str, str]] = []

    file_tasks = []
    for project, proj_root in projects:
        extra_inc = _project_include_dirs(proj_root)
        for c_path in sorted(proj_root.rglob("*.c")):
            file_tasks.append((
                project, proj_root, c_path, args.fake_libc, extra_inc,
                args.max_context_bytes, args.max_fn_bytes,
            ))

    print(
        f"Extracting C89 closures from {len(projects)} projects ({len(file_tasks)} .c files) "
        f"with {args.jobs} processes...",
        flush=True,
    )
    proj_counts: collections.Counter = collections.Counter()
    with concurrent.futures.ProcessPoolExecutor(max_workers=args.jobs) as pool:
        for project, rel, extracted, lt in pool.map(_extract_file_task, file_tasks, chunksize=4):
            tally.update(lt)
            for fn_name, context, fn in extracted:
                if eval_index is not None:
                    verdict = eval_index.verdict(fn)
                    if verdict != "clean":
                        tally[f"eval-blocked/{verdict}"] += 1
                        continue
                units.append((project, rel, fn_name, context, fn))
                proj_counts[project] += 1
    for project, cnt in sorted(proj_counts.items()):
        print(f"  {project}: {cnt} candidate units", flush=True)

    # Deduplicate by (project, fn_name, fn)
    seen: set[tuple[str, str, str]] = set()
    deduped = []
    for u in units:
        key = (u[0], u[2], u[4])
        if key not in seen:
            seen.add(key)
            deduped.append(u)
    tally["dedup-dropped"] = len(units) - len(deduped)
    units = deduped

    if args.max_per_project > 0:
        by_proj: dict[str, list[tuple[str, str, str, str, str]]] = {}
        for u in sorted(units, key=lambda x: hashlib.sha256(f"{x[0]}:{x[1]}:{x[2]}".encode()).hexdigest()):
            bucket = by_proj.setdefault(u[0], [])
            if len(bucket) < args.max_per_project:
                bucket.append(u)
        capped = [u for bucket in by_proj.values() for u in bucket]
        tally["capped-units"] = len(units) - len(capped)
        units = capped

    print(f"Compiling {len(units)} unique units across {recipes} with {args.jobs} workers...", flush=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="raw_binary_units_"))

    def _worker(idx_u: tuple[int, tuple[str, str, str, str, str]]):
        idx, (project, rel, fn_name, context, fn) = idx_u
        local_rows = []
        local_tally: collections.Counter = collections.Counter()
        split = "val" if project in VAL_PROJECTS else "train"
        for recipe in recipes:
            elf_rec = compile_and_extract_unit(recipe, context, fn, fn_name, work, f"u{idx}_{recipe}")
            if elf_rec is None:
                local_tally[f"{recipe}/compile-or-elf-failed"] += 1
                continue
            n_words = len(elf_rec["words"])
            if not (args.min_words <= n_words <= args.max_words):
                local_tally[f"{recipe}/words-out-of-range"] += 1
                continue
            if elf_rec["rodata_truncated"]:
                local_tally[f"{recipe}/rodata-truncated"] += 1
                continue
            local_rows.append({
                "id": f"raw:{recipe}:{project}:{rel}:{fn_name}",
                "project": project,
                "file": rel,
                "function": fn_name,
                "split": split,
                "recipe": recipe,
                "context_c": context,
                "fn_c": fn,
                "words": elf_rec["words"],
                "relocs": elf_rec["relocs"],
                "rodata": elf_rec["rodata"],
                "byte_sig": elf_rec["byte_sig"],
            })
            local_tally[f"{recipe}/ok"] += 1
            local_tally[f"split/{split}"] += 1
        return local_rows, local_tally

    written = 0
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as ex, args.out.open("w", encoding="utf-8") as f:
            for rows, lt in ex.map(_worker, enumerate(units)):
                tally.update(lt)
                for row in rows:
                    f.write(json.dumps(row, separators=(",", ":")) + "\n")
                    written += 1
                if written and written % 2000 < len(rows):
                    print(f"  compiled & wrote {written} rows...", flush=True)
    finally:
        # Clean workdir
        for p in work.glob("*"):
            p.unlink(missing_ok=True)
        work.rmdir()

    receipt = {
        "units_considered": len(units),
        "rows_written": written,
        "recipes": recipes,
        "val_projects": sorted(VAL_PROJECTS),
        "eval_guarded": not args.no_eval_guard,
        "eval_index_functions": eval_index.functions if eval_index else 0,
        "tally": dict(sorted(tally.items())),
        "out_sha256": hashlib.sha256(args.out.read_bytes()).hexdigest(),
    }
    receipt_path = args.out.with_suffix(".receipt.json")
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
