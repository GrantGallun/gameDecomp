"""Build the ledger cc1: a private GCC 2.7.2 cc1 that records everything it does.

Every cc1 module except the runtime, the RTL printer and the allocator is
compiled with -fsanitize-coverage=trace-pc,trace-cmp and
-finstrument-functions; ledger_rt.c receives the callbacks.  toplev.c's
TIMEVAR macro also reports each pass and dump.  Nothing else in GCC changes.

  wsl: python3 build.py [--work ~/decomp/experiments/gcc-ledger-v1]

Writes <work>/bin (cc1 plus links to the stock driver and tools) and
build-receipt.json beside this file.  The stock tree is never modified.
"""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
ORIG = Path.home() / "decomp/tools-src/gcc-glass"
PIN = "b215408ab93875ec3e0d040f67bac762c7d8c6e1d026e1a19d7179d6fb8fb2f8"
IMAGE = "gcc-ledger-builder:22.04"
PLAIN = {"rtl.o", "print-rtl.o", "obstack.o"}


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def one(text, old, new):
    if text.count(old) != 1:
        raise ValueError("unrecognised compiler source: " + old[:60])
    return text.replace(old, new)


def cc1_objects():
    """The objects in the stock cc1 link line, read from the stock build log."""
    log = (ORIG / "make.log").read_text(encoding="latin1")
    lines = [ln for ln in log.splitlines() if re.search(r"\s-o cc1\s", ln)]
    if len(lines) != 1:
        raise ValueError("expected one cc1 link line in make.log, found %d" % len(lines))
    return [w for w in lines[0].split() if w.endswith(".o")]


def wrap(s, ret, name, sig, args, pre, post):
    """Rename a K&R definition to a static gl_impl_NAME and put a wrapper with
    the original name, signature and linkage in front of it.  Callers are
    unchanged; the wrapper runs PRE, the original, then POST (with the result
    in `r` when there is one)."""
    old = f"{ret}\n{name} {sig}\n{{"
    base = ret.replace("static", "").strip()     # "static void" and "void " (as written in gas) both work
    call = f"gl_impl_{name} ({args});"
    body = (f"{base} r;\n  {pre}\n  r = {call}\n  {post}\n  return r;" if base != "void"
            else f"{pre}\n  {call}\n  {post}")
    new = (f"static {base} gl_impl_{name} ();\n{ret}\n{name} {sig}\n{{\n  {body}\n}}\n"
           f"static {base}\ngl_impl_{name} {sig}\n{{")
    return one(s, old, new)


# (file, return type, name, K&R signature, argument list, before, after)
WRAPS = [
    ("tree.c", "tree", "make_node", "(code)\n     enum tree_code code;", "code",
     "", "gl_node (r, (int) code, 0, (tree) 0, __builtin_return_address (0));"),
    ("tree.c", "tree", "copy_node", "(node)\n     tree node;", "node",
     "", "gl_node (r, (int) TREE_CODE (r), 1, node, __builtin_return_address (0));"),
    # These three allocate nodes themselves instead of calling make_node.
    ("tree.c", "tree", "build1", "(code, type, node)\n     enum tree_code code;\n     tree type;\n     tree node;",
     "code, type, node", "", "gl_node (r, (int) code, 0, (tree) 0, __builtin_return_address (0));"),
    ("tree.c", "tree", "tree_cons", "(purpose, value, chain)\n     tree purpose, value, chain;", "purpose, value, chain",
     "", "gl_node (r, (int) TREE_LIST, 0, (tree) 0, __builtin_return_address (0));"),
    ("tree.c", "tree", "make_tree_vec", "(len)\n     int len;", "len",
     "", "gl_node (r, (int) TREE_VEC, 0, (tree) 0, __builtin_return_address (0));"),
    ("expr.c", "rtx", "expand_expr",
     "(exp, target, tmode, modifier)\n     register tree exp;\n     rtx target;\n     enum machine_mode tmode;\n"
     "     enum expand_modifier modifier;", "exp, target, tmode, modifier",
     "gl_expand (0, exp, (tree) 0, 1, (rtx) 0);", "gl_expand (0, exp, (tree) 0, 0, r);"),
    ("expr.c", "rtx", "expand_assignment",
     "(to, from, want_value, suggest_reg)\n     tree to, from;\n     int want_value;\n     int suggest_reg;",
     "to, from, want_value, suggest_reg",
     "gl_expand (1, to, from, 1, (rtx) 0);", "gl_expand (1, to, from, 0, r);"),
    ("expr.c", "void", "do_jump",
     "(exp, if_false_label, if_true_label)\n     tree exp;\n     rtx if_false_label, if_true_label;",
     "exp, if_false_label, if_true_label",
     "gl_expand (2, exp, (tree) 0, 1, (rtx) 0);", "gl_expand (2, exp, (tree) 0, 0, (rtx) 0);"),
    ("stmt.c", "void", "expand_expr_stmt", "(exp)\n     tree exp;", "exp",
     "gl_expand (3, exp, (tree) 0, 1, (rtx) 0);", "gl_expand (3, exp, (tree) 0, 0, (rtx) 0);"),
    ("final.c", "rtx", "final_scan_insn",
     "(insn, file, optimize, prescan, nopeepholes)\n     rtx insn;\n     FILE *file;\n     int optimize;\n"
     "     int prescan;\n     int nopeepholes;", "insn, file, optimize, prescan, nopeepholes",
     "gl_asm (0, insn, file, (char *) 0);", "gl_asm (1, insn, file, (char *) 0);"),
    ("final.c", "void", "output_asm_insn", "(template, operands)\n     char *template;\n     rtx *operands;",
     "template, operands",
     "gl_asm (2, (rtx) 0, asm_out_file, template);", "gl_asm (3, (rtx) 0, asm_out_file, (char *) 0);"),
    ("config/mips/mips.c", "void", "function_prologue", "(file, size)\n     FILE *file;\n     int size;", "file, size",
     "gl_asm (4, (rtx) 0, file, (char *) 0);", "gl_asm (5, (rtx) 0, file, (char *) 0);"),
    ("config/mips/mips.c", "void", "function_epilogue", "(file, size)\n     FILE *file;\n     int size;", "file, size",
     "gl_asm (6, (rtx) 0, file, (char *) 0);", "gl_asm (7, (rtx) 0, file, (char *) 0);"),
    ("varasm.c", "void", "assemble_variable",
     "(decl, top_level, at_end, dont_output_data)\n     tree decl;\n     int top_level;\n     int at_end;\n"
     "     int dont_output_data;", "decl, top_level, at_end, dont_output_data",
     "gl_asm (8, (rtx) 0, asm_out_file, DECL_NAME (decl) ? IDENTIFIER_POINTER (DECL_NAME (decl)) : (char *) 0);",
     "gl_asm (9, (rtx) 0, asm_out_file, (char *) 0);"),
]
HOOKS = ("extern void gl_phase (), gl_node (), gl_expand (), gl_birth (), gl_asm (), gl_token (), gl_lexing ();\n"
         "extern int gl_getc (), gl_ungetc ();\n")
PATCHED = ["toplev.c", "tree.c", "expr.c", "stmt.c", "final.c", "config/mips/mips.c", "varasm.c", "emit-rtl.c", "c-lex.c",
           "c-lang.c"]


def patch(src):
    text = {f: (src / f).read_text(encoding="latin1") for f in PATCHED}
    s = text["toplev.c"]
    s = one(s,
            "#define TIMEVAR(VAR, BODY)    \\\n"
            "do { int otime = get_run_time (); BODY; VAR += get_run_time () - otime; } while (0)\n",
            "#define TIMEVAR(VAR, BODY)    \\\n"
            "do { int otime = get_run_time (); gl_phase (#VAR, __LINE__, 1); BODY; "
            "gl_phase (#VAR, __LINE__, 0); VAR += get_run_time () - otime; } while (0)\n")
    text["toplev.c"] = s
    for f, ret, name, sig, args, pre, post in WRAPS:
        text[f] = wrap(text[f], ret, name, sig, args, pre, post)
    # Every uid handed to an insn, note, label or barrier.
    s = text["emit-rtl.c"]
    births = re.findall(r"INSN_UID \((\w+)\) = cur_insn_uid\+\+;", s)
    if len(births) != 12:
        raise ValueError("expected 12 uid assignments in emit-rtl.c, found %d" % len(births))
    s = re.sub(r"(INSN_UID \((\w+)\) = cur_insn_uid\+\+;)", r"\1 gl_birth (\2);", s)
    text["emit-rtl.c"] = s
    # The lexer: count input bytes, and report each token yylex returns.
    s = text["c-lex.c"]
    s = one(s, "/* Buffered-back input character; faster than using ungetc.  */\n",
            "#undef getc\n#undef ungetc\n#define getc(F) gl_getc (F)\n#define ungetc(C, F) gl_ungetc (C, F)\n\n"
            "/* Buffered-back input character; faster than using ungetc.  */\n")
    s = one(s, "int\nyylex ()\n{", "int\ngl_real_yylex ()\n{")
    s += ("\n/* GCC ledger: every token the parser receives.  */\nint\nyylex ()\n{\n  int t;\n  gl_lexing (1);\n"
          "  t = gl_real_yylex ();\n  gl_lexing (0);\n"
          "  gl_token (t, nextchar >= 0, lineno, (t == IDENTIFIER || t == TYPENAME || t == CONSTANT || t == STRING)\n"
          "            ? (char *) yylval.ttype : (char *) 0);\n  return t;\n}\n")
    text["c-lex.c"] = s
    # lang_init pushes back the character after the first line directive.
    text["c-lang.c"] = one(text["c-lang.c"], "  ungetc (check_newline (), finput);",
                           "  gl_ungetc (check_newline (), finput);")
    for f in PATCHED:
        (src / f).write_text(HOOKS + text[f], encoding="latin1")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", type=Path, default=Path.home() / "decomp/experiments/gcc-ledger-v1")
    ap.add_argument("--jobs", type=int, default=12)
    a = ap.parse_args()
    assert sha(ORIG / "bin/cc1") == PIN, "stock cc1 drifted"
    work = a.work
    work.mkdir(parents=True, exist_ok=False)
    src = work / "src"
    shutil.copytree(ORIG / "src", src, symlinks=True)
    for f in PATCHED:
        if (src / f).is_symlink() or not (src / f).resolve().is_relative_to(src.resolve()):
            raise ValueError("linked compiler source: " + f)
    before = {f: sha(ORIG / "src" / f) for f in PATCHED}
    patch(src)
    shutil.copy(HERE / "ledger_rt.c", src / "ledger_rt.c")
    shutil.copy(HERE / "glcc", src / "glcc")
    (src / "glcc").chmod(0o755)
    objs = cc1_objects()
    for o in objs:
        if o not in PLAIN and (src / o).exists():
            (src / o).unlink()
    (src / "cc1").unlink(missing_ok=True)
    cflags = "-static -std=gnu89 -m32 -g"
    # genattrtab links rtlanal.o too; it gets a plain copy so the generator
    # needs no callbacks, while cc1's rtlanal.o is instrumented.
    script = (
        "gcc -c -O2 -std=gnu89 -m32 -g -DCROSS_COMPILE -DIN_GCC -I. -I./config -w ledger_rt.c -o ledger_rt.o && "
        f"gcc -c -DCROSS_COMPILE -DIN_GCC {cflags} -I. -I./config -w rtlanal.c -o gl-rtlanal.o && "
        f'make -j{a.jobs} cc1 CC=/work/glcc CFLAGS="{cflags}" LIBS="obstack.o ledger_rt.o" HOST_RTLANAL=gl-rtlanal.o'
    )
    cmd = ["docker", "run", "--rm", "--user", "1000:1000", "--mount", f"type=bind,source={src},target=/work",
           "--workdir", "/work", IMAGE, "bash", "-ec", script]
    with (work / "build.log").open("w") as log:
        subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=1800)
    bindir = work / "bin"
    bindir.mkdir()
    for tool in (ORIG / "bin").iterdir():
        if tool.name == "cc1":
            shutil.copy2(src / "cc1", bindir / "cc1")
        elif tool.is_file():
            (bindir / tool.name).symlink_to(tool)
    assert sha(ORIG / "bin/cc1") == PIN and before == {f: sha(ORIG / "src" / f) for f in PATCHED}
    info = {
        "stock_cc1": PIN,
        "ledger_cc1": sha(bindir / "cc1"),
        "work": str(work),
        "image": subprocess.check_output(["docker", "image", "inspect", IMAGE, "--format", "{{.Id}}"], text=True).strip(),
        "script": script,
        "instrumented_objects": [o for o in objs if o not in PLAIN],
        "plain_objects": sorted(PLAIN) + ["ledger_rt.o"],
        "sources": {"ledger_rt.c": sha(HERE / "ledger_rt.c"), "glcc": sha(HERE / "glcc"), "build.py": sha(Path(__file__))},
        "patched": {f: {"before": before[f], "after": sha(src / f)} for f in PATCHED},
        "wrapped": [w[2] for w in WRAPS],
        "build_log": sha(work / "build.log"),
    }
    (HERE / "build-receipt.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(info["ledger_cc1"])


if __name__ == "__main__":
    main()
