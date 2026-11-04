"""Source patches for the ledger build of the KMC assembler (GNU as 2.6).

Observation only: wrappers around md_assemble, append_insn and macro, a hook
around directive dispatch and around write_object_file, a reader for
input-scrub.c's private line counters, and gas_rt.o in the link.  Every edit
must match exactly once or the build stops (build.one).
"""
from pathlib import Path

from build import one, wrap

HOOKS = "extern void gl_gas_line (), gl_gas_phase ();\n"

WRAPS = [
    ("config/tc-mips.c", "void", "md_assemble", "(str)\n     char *str;", "str",
     "gl_gas_line (0, str, 0L, (char *) 0);", "gl_gas_line (1, (char *) 0, 0L, (char *) 0);"),
    ("config/tc-mips.c", "static void", "append_insn",
     "(place, ip, address_expr, reloc_type)\n     char *place;\n     struct mips_cl_insn *ip;\n     expressionS *address_expr;\n"
     "     bfd_reloc_code_real_type reloc_type;", "place, ip, address_expr, reloc_type",
     "gl_gas_line (4, ip->insn_mo && ip->insn_mo->name ? ip->insn_mo->name : \"\", ip->insn_opcode, place);",
     "gl_gas_line (5, (char *) 0, 0L, (char *) 0);"),
    ("config/tc-mips.c", "static void", "macro", "(ip)\n     struct mips_cl_insn *ip;", "ip",
     "gl_gas_line (6, ip->insn_mo && ip->insn_mo->name ? ip->insn_mo->name : \"\", ip->insn_opcode, (char *) 0);",
     "gl_gas_line (7, (char *) 0, 0L, (char *) 0);"),
    ("write.c", "void ", "write_object_file", "()", "",
     "gl_gas_phase (1, \"write_object_file\");", "gl_gas_phase (0, \"write_object_file\");"),
]
PATCHED = ["config/tc-mips.c", "write.c", "read.c", "input-scrub.c", "input-file.c", "Makefile.in"]


def patch(src):
    gas = Path(src) / "gas"
    text = {f: (gas / f).read_text(encoding="latin1") for f in PATCHED}
    for f, ret, name, sig, args, pre, post in WRAPS:
        text[f] = wrap(text[f], ret, name, sig, args, pre, post)
    text["read.c"] = one(text["read.c"], "\t\t      (*pop->poc_handler) (pop->poc_val);\n",
                         "\t\t      gl_gas_line (2, pop->poc_name, 0L, (char *) 0);\n"
                         "\t\t      (*pop->poc_handler) (pop->poc_val);\n"
                         "\t\t      gl_gas_line (3, (char *) 0, 0L, (char *) 0);\n")
    text["input-scrub.c"] += ("\n/* GAS ledger: where the assembler is, without the side effects of as_where.  */\n"
                              "void\ngl_where (namep, plinep, llinep)\n     char **namep;\n     unsigned int *plinep;\n"
                              "     int *llinep;\n{\n  *namep = physical_input_file;\n  *plinep = physical_input_line;\n"
                              "  *llinep = logical_input_line;\n}\n")
    # read_asm (KMC's VR4300 multiply fix) rewrites the source before parsing.
    text["input-file.c"] = one(text["input-file.c"], "      char* processed = read_asm(filename, &processed_size);\n",
                               "      char* processed = read_asm(filename, &processed_size);\n"
                               "      gl_gas_input (filename, processed, processed_size);\n")
    text["Makefile.in"] = one(text["Makefile.in"], "OBJS = \\\n\ttarg-cpu.o \\\n", "OBJS = \\\n\tgas_rt.o \\\n\ttarg-cpu.o \\\n")
    for f in PATCHED:
        body = text[f] if f == "Makefile.in" else HOOKS + text[f]
        (gas / f).write_text(body, encoding="latin1")
