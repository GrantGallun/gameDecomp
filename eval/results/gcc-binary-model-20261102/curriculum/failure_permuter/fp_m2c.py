"""Second front end for functions the release decompiler refuses: fp_disasm -> m2c -> compilable C.

  from fp_m2c import draft
  source, why = draft(object_path, function, work_dir)      # source is None when m2c fails

Binary-only: the input is the function's relocatable object, exactly what the release
decompiler is given. fp_disasm renders relocations symbolically (data as D<section>_<offset>,
the release's naming, so the context linker binds it); m2c (`--target mips-gcc-c`) writes the
C; solver/m2c_placeholders replaces its `?` types (default s32, the repo's tested rule); m2c's
fixed-width typedefs are prepended. Nothing here judges the C -- the compiler and the linked
bytes do.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import subprocess

from fp_disasm import function_asm

M2C = Path('/home/grant/decomp/sbk1/.venv/bin/m2c')
REPO = Path(__file__).resolve().parents[5]
TYPES = ('typedef signed char s8;\ntypedef unsigned char u8;\ntypedef short s16;\ntypedef unsigned short u16;\n'
         'typedef int s32;\ntypedef unsigned int u32;\ntypedef long long s64;\ntypedef unsigned long long u64;\n'
         'typedef float f32;\ntypedef double f64;\n')

# m2c --valid-syntax macros (its m2c_macros.h is not installed here), in C GCC 2.7.2 accepts.
MACROS = ('#define NULL ((void *)0)\n'
          '#define M2C_FIELD(expr, type, offset) (*(type)((char *)(expr) + (offset)))\n'
          '#define M2C_BITWISE(type, expr) ({ __typeof__(expr) m2c_b = (expr); *(type *)&m2c_b; })\n'
          '#define M2C_ERROR(desc) (0)\n'
          '#define M2C_UNK s32\n'
          # lwl/lwr pairs: a packed field makes GCC emit the same unaligned access
          'typedef struct { int v __attribute__((packed)); } m2c_unaligned32;\n'
          '#define M2C_UNALIGNED32(addr) (((m2c_unaligned32 *)(addr))->v)\n')
# Values m2c could not attribute (a callee-saved register read before it is written, a stack
# argument it could not fold into the call). Declared as function locals: no data is created,
# which the context linker would refuse.
UNATTRIBUTED = re.compile(r'\b(saved_reg_\w+|subroutine_arg\w+)\b')

_spec = importlib.util.spec_from_file_location('fp_m2c_placeholders', REPO / 'solver/m2c_placeholders.py')
placeholders = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(placeholders)


GCC = Path('/home/grant/decomp/tools-src/gcc-glass/bin/gcc')
SECOND_HALF = re.compile(r'second half of \w+\s*,\s*')


def _compile(source, flags, work):
    (work / 'u.c').write_text(source)
    r = subprocess.run([str(GCC), *flags, '-c', 'u.c', '-o', 'u.o'], cwd=work, capture_output=True, text=True, timeout=60,
                       env={'COMPILER_PATH': str(GCC.parent), 'PATH': '/usr/bin:/bin'})
    return r.returncode == 0, r.stderr


def repair(source, stderr):
    """One deterministic, error-driven repair of m2c's output, or None. Each rule is m2c notation
    GCC 2.7.2 rejects, not a claim about the program; the linked bytes decide afterwards."""
    if "`inf' undeclared" in stderr and '#define inf ' not in source:
        return source.replace(MACROS, MACROS + '#define inf (1.0f / 0.0f)\n', 1)
    m = re.search(r'too (?:few|many) arguments to function `(\w+)\'', stderr)
    if m:      # m2c inferred one prototype and called with another arity: leave it unprototyped
        new = re.sub(r'(?m)^(.*\b' + re.escape(m[1]) + r')\s*\([^;{}]*\)\s*;', r'\1();', source, count=1)
        return new if new != source else None
    if SECOND_HALF.search(source):
        return SECOND_HALF.sub('', source)
    if re.search(r'second half of \w+', source):           # not an argument: a value placeholder
        return re.sub(r'\(?\s*second half of \w+\s*\)?', '0', source)
    return None


PLAIN = [('u64', 'unsigned long long'), ('s64', 'long long'), ('u32', 'unsigned int'), ('s32', 'int'),
         ('u16', 'unsigned short'), ('s16', 'short'), ('u8', 'unsigned char'), ('s8', 'signed char'),
         ('f32', 'float'), ('f64', 'double')]


def plain_types(source):
    """m2c's fixed-width typedef names spelled as the C types they alias, so the permuter's
    declaration families (written for int/char/short/long) see m2c's declarations. Only kept
    when the object bytes are identical (checked by the caller)."""
    body = source.replace(TYPES, '', 1)
    for name, c in PLAIN:
        body = re.sub(r'\b%s\b' % name, c, body)
    return body


def _object_text(work):
    return subprocess.run(['mips-linux-gnu-objcopy', '-O', 'binary', '-j', '.text', str(work / 'u.o'), '/dev/stdout'],
                          capture_output=True, check=True).stdout


def draft(obj, fn, work, flags=None):
    """m2c draft; with `flags`, compiled locally and repaired (at most 6 rounds) until GCC accepts it,
    then respelled with plain C types when that leaves the compiled bytes unchanged. If m2c's
    structured output cannot compile (e.g. `case` labels it placed outside the switch), the
    draft is retried with m2c's --gotos-only, which skips control-flow structuring."""
    result = None
    for extra in ((), ('--gotos-only',)):
        result = _repaired(obj, fn, work, flags, extra)
        if result[0] is None or flags is None or not result[1].startswith('compile'):
            return result if not extra else (result[0], result[1] + ' (gotos-only)')
    return result


def _repaired(obj, fn, work, flags, extra):
    source, why = _draft(obj, fn, work, extra)
    if source is None or flags is None:
        return source, why
    work = Path(work)
    for k in range(6):
        ok, err = _compile(source, flags, work)
        if ok:
            text = _object_text(work)
            plain = plain_types(source)
            if _compile(plain, flags, work)[0] and _object_text(work) == text:
                source = plain
            return source, why if k == 0 else f'ok after {k} repairs'
        fixed = repair(source, err)
        if fixed is None:
            return source, 'compile: ' + (err.strip().splitlines() or ['?'])[-1][:120]
        source = fixed
    return source, 'compile: repair limit'


def _draft(obj, fn, work, extra=()):
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    try:
        asm = function_asm(obj, fn)
    except (ValueError, StopIteration) as error:
        return None, f'disasm: {error}'
    (work / 'f.s').write_text(asm)
    r = subprocess.run([str(M2C), '--target', 'mips-gcc-c', '--no-cache', '--valid-syntax', *extra, str(work / 'f.s')],
                       capture_output=True, text=True, timeout=120)
    if r.returncode or not r.stdout.strip():
        return None, 'm2c: ' + (r.stderr.strip().splitlines() or ['no output'])[-1][:160]
    code = placeholders.rewrite(r.stdout)[0]
    code = re.sub(r'(?m)^(\s*(?:extern\s+)?)\?(\s)', r'\1s32\2', code)       # anything the rule left
    names = sorted(set(UNATTRIBUTED.findall(code)))
    if names:
        m = re.search(r'(?m)^[^\n;]*\b' + re.escape(fn) + r'\s*\([^;{]*\)\s*\{', code)
        if m:
            code = code[:m.end()] + '\n' + ''.join(f'    s32 {n};\n' for n in names) + code[m.end():]
    return TYPES + MACROS + code, 'ok'
