"""Relocation-aware disassembly of one function in a relocatable MIPS ELF (KMC GCC), as m2c input.

  from fp_disasm import function_asm
  text = function_asm(object_path, 'lisp0_intern_')

Built on `mips-linux-gnu-objdump -dr` (instruction words plus their relocations), rendered in
the GNU-as form m2c reads:

  R_MIPS_26 to a named symbol        jal name
  R_MIPS_26 to .text                 jal <function at that address>, or a `.L` label inside this one
  R_MIPS_HI16 / R_MIPS_LO16          %hi(SYM) / %lo(SYM), where SYM is the named symbol (plus any
                                     offset) or, for a section symbol, D<section>_<offset> -- the
                                     release decompiler's own naming, so the context linker binds it
  branch targets in the function     .L<offset> labels

The offset of a HI16/LO16 pair is the REL addend recombined from both immediates
(AHL = hi << 16 + sign-extended lo), paired the way the ABI pairs them: each LO16 with the
nearest preceding HI16 on the same symbol, each HI16 with its first following LO16.
`roundtrip(...)` reassembles the output with the KMC assembler and checks the function's
bytes against the original with only relocated fields masked; the tests run it.
"""
from __future__ import annotations

from pathlib import Path
import re
import subprocess

INSN = re.compile(r'^\s*([0-9a-f]+):\t([0-9a-f]{8})\s+\t?(\S+)\s*(.*)$')
RELOC = re.compile(r'^\s*([0-9a-f]+): (R_MIPS_\w+)\t(\S+)$')
TARGET = re.compile(r'([0-9a-f]+) <[^>]*>$')
REG = re.compile(r'(?<![\w$%.])(zero|at|v[01]|a[0-3]|t[0-9]|s[0-8]|k[01]|gp|sp|fp|ra)(?![\w(])')
BRANCHES = {'b', 'beq', 'bne', 'beqz', 'bnez', 'blez', 'bgtz', 'bltz', 'bgez', 'bal', 'bltzal', 'bgezal',
            'beql', 'bnel', 'beqzl', 'bnezl', 'blezl', 'bgtzl', 'bltzl', 'bgezl', 'bc1t', 'bc1f', 'bc1tl', 'bc1fl', 'j'}
HEADER = '.set noat\n.set noreorder\n'
GLABEL = '.macro glabel label\n    .global \\label\n    \\label:\n.endm\n'


def sext16(x):
    return (x & 0xffff) - 0x10000 if x & 0x8000 else x & 0xffff


def _symbols(obj):
    out = subprocess.run(['mips-linux-gnu-readelf', '-sW', str(obj)], capture_output=True, text=True, check=True).stdout
    syms = []
    for line in out.splitlines():
        p = line.split()
        if len(p) >= 8 and p[0].rstrip(':').isdigit():
            # readelf prints sizes of 100000 and more in hex ("0x3273a0"), smaller ones in decimal
            syms.append(dict(value=int(p[1], 16), size=int(p[2], 0), type=p[3], bind=p[4], ndx=p[6], name=p[7]))
    return syms


def _text_index(obj):
    out = subprocess.run(['mips-linux-gnu-readelf', '-SW', str(obj)], capture_output=True, text=True, check=True).stdout
    for line in out.splitlines():
        m = re.match(r'\s*\[\s*(\d+)\]\s+\.text\s', line)
        if m:
            return m[1]
    raise ValueError('no .text section')


def _name(sym, off):
    if sym.startswith('.'):
        return f'D{sym[1:]}_{off:x}'
    return sym if off == 0 else f'{sym}+0x{off:x}' if off > 0 else f'{sym}-0x{-off:x}'


def _section_bytes(obj, name):
    """Section contents via `readelf -x` (works for the KMC non-ALLOC .rodata, which objcopy skips)."""
    out = subprocess.run(['mips-linux-gnu-readelf', '-x', name, str(obj)], capture_output=True, text=True).stdout
    data = bytearray()
    for line in out.splitlines():
        m = re.match(r'\s*0x([0-9a-f]+)\s+((?:[0-9a-f]{2,8}\s){1,4})', line)
        if m:
            data += bytes.fromhex(''.join(m[2].split()))
    return bytes(data)


def _section_relocs(obj, name):
    out = subprocess.run(['mips-linux-gnu-objdump', '-r', '-j', name, str(obj)], capture_output=True, text=True).stdout
    return {int(p[0], 16): (p[1], p[2]) for p in (l.split() for l in out.splitlines()) if len(p) == 3 and p[1].startswith('R_MIPS')}


def jump_tables(obj, insns, relocs, ahl, start, end):
    """{(section, offset): [target addresses]} for every `jr` dispatch through a relocated table.

    The dispatch is `lw rX, %lo(T)(rB)` ... `jr rX`; the table is consecutive R_MIPS_32 words
    against .text at T, whose REL values are the case targets, all inside this function."""
    tables = {}
    for k, i in enumerate(insns):
        if i['op'] != 'jr' or i['ops'] == 'ra':
            continue
        for p in reversed(insns[max(0, k - 8):k]):
            rel = relocs.get(p['addr'])
            if p['op'] == 'lw' and p['ops'].startswith(i['ops'] + ',') and rel and rel[0] == 'R_MIPS_LO16' and rel[1].startswith('.'):
                sec, off = rel[1], ahl[p['addr']]
                data, rr = _section_bytes(obj, sec), _section_relocs(obj, sec)
                targets, at = [], off
                while rr.get(at) == ('R_MIPS_32', '.text') and at + 4 <= len(data):
                    t = int.from_bytes(data[at:at + 4], 'big')
                    if not start <= t < end:
                        break
                    targets.append(t)
                    at += 4
                if targets:
                    tables[(sec, off)] = targets
                break
    return tables


def function_asm(obj, fn, glabel_macro=False, tables=True):
    obj = Path(obj)
    syms = _symbols(obj)
    text = _text_index(obj)
    f = [s for s in syms if s['name'] == fn and s['type'] == 'FUNC' and s['ndx'] == text]
    if len(f) != 1:
        raise ValueError(f'function {fn} not found exactly once')
    start, end = f[0]['value'], f[0]['value'] + f[0]['size']
    funcs = {s['value']: s['name'] for s in syms if s['type'] == 'FUNC' and s['ndx'] == text}
    # -z: objdump otherwise collapses runs of zero words (nops) into '...', which dropped
    # instructions and made `scaled` fail the instruction-count check.
    dump = subprocess.run(['mips-linux-gnu-objdump', '-drz', '-j', '.text', str(obj)], capture_output=True, text=True, check=True).stdout
    insns, relocs = [], {}
    for line in dump.splitlines():
        if m := INSN.match(line):
            a = int(m[1], 16)
            if start <= a < end:
                insns.append(dict(addr=a, word=int(m[2], 16), op=m[3], ops=m[4].strip()))
        elif m := RELOC.match(line):
            a = int(m[1], 16)
            if start <= a < end:
                relocs[a] = (m[2], m[3])
    if len(insns) * 4 != end - start:
        raise ValueError('instruction count does not match the symbol size')
    by_addr = {i['addr']: i for i in insns}
    # REL addends for HI16/LO16 pairs
    ahl = {}
    order = sorted(relocs)
    for a in order:
        kind, sym = relocs[a]
        if kind == 'R_MIPS_LO16':
            hi = next((h for h in reversed([x for x in order if x < a]) if relocs[h] == ('R_MIPS_HI16', sym)), None)
            hi_imm = by_addr[hi]['word'] & 0xffff if hi is not None else 0
            ahl[a] = (hi_imm << 16) + sext16(by_addr[a]['word'])
    for a in order:
        kind, sym = relocs[a]
        if kind == 'R_MIPS_HI16':
            lo = next((x for x in order if x > a and relocs[x] == ('R_MIPS_LO16', sym)), None)
            ahl[a] = ahl[lo] if lo is not None else (by_addr[a]['word'] & 0xffff) << 16
    targets = set()
    for i in insns:
        m = TARGET.search(i['ops'])
        if m and i['op'] in BRANCHES and start <= int(m[1], 16) < end:
            targets.add(int(m[1], 16))
    data, tabled = [], {}
    if tables:
        # m2c only recognises a jump table whose symbol starts with jtbl/jpt_/lbl_/jumptable_
        for (sec, off), entries in sorted(jump_tables(obj, insns, relocs, ahl, start, end).items()):
            targets.update(entries)
            tabled[(sec, off)] = 'jtbl_' + _name(sec, off)
            data += [f'glabel {tabled[(sec, off)]}'] + [f'    .word .L{t - start:x}' for t in entries]
    head = HEADER + (GLABEL if glabel_macro else '')
    head += ('.section .rodata\n' + '\n'.join(data) + '\n') if data else ''
    lines = [head + '.text', f'glabel {fn}']
    for i in insns:
        a, op, ops = i['addr'], i['op'], i['ops']
        if a in targets and a != start:
            lines.append(f'.L{a - start:x}:')
        rel = relocs.get(a)
        m = TARGET.search(ops)
        if rel and rel[0] == 'R_MIPS_26':
            dest = int(m[1], 16) if m else None
            if rel[1] == '.text' and dest is not None and start <= dest < end and op == 'j':
                ops = f'.L{dest - start:x}'
            elif rel[1] == '.text':
                if dest not in funcs:
                    raise ValueError(f'call to unnamed .text address {dest:#x}')
                ops = funcs[dest]
            else:
                ops = rel[1]
        elif rel and rel[0] in ('R_MIPS_HI16', 'R_MIPS_LO16'):
            name = tabled.get((rel[1], ahl[a])) or _name(rel[1], ahl[a])
            wrap = '%hi' if rel[0] == 'R_MIPS_HI16' else '%lo'
            if op == 'lui':
                ops = re.sub(r',[^,]+$', f',{wrap}({name})', ops)
            elif re.search(r'-?(0x)?[0-9a-f]+\(\w+\)$', ops):
                ops = re.sub(r'-?(0x)?[0-9a-f]+\((\w+)\)$', lambda mm: f'{wrap}({name})({mm[2]})', ops)
            else:
                ops = re.sub(r',[^,]+$', f',{wrap}({name})', ops)
        elif rel:
            raise ValueError(f'unsupported relocation {rel[0]} at {a:#x}')
        elif m and op in BRANCHES:
            dest = int(m[1], 16)
            if not start <= dest < end:
                raise ValueError(f'branch leaves the function at {a:#x}')
            ops = ops[:m.start()] + (f'.L{dest - start:x}' if dest != start else fn)
        lines.append(f'    {op} {REG.sub(lambda r: "$" + r[1], ops)}'.rstrip())
    return '\n'.join(lines) + '\n'


def roundtrip(obj, fn, gas, flags, work):
    """Reassemble function_asm's output; return (equal_masked, n_words, n_reloc_words)."""
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    (work / 'rt.s').write_text(function_asm(obj, fn, glabel_macro=True))
    subprocess.run([str(gas), *flags, '-c', 'rt.s', '-o', 'rt.o'], cwd=work, check=True, capture_output=True,
                   env={'COMPILER_PATH': str(Path(gas).parent), 'PATH': '/usr/bin:/bin'})

    def code(o, name):
        syms = _symbols(o)
        # the KMC assembler types a bare global label in .text as OBJECT
        s = next(x for x in syms if x['name'] == name and x['type'] in ('FUNC', 'NOTYPE', 'OBJECT') and x['ndx'] == _text_index(o))
        blob = subprocess.run(['mips-linux-gnu-objcopy', '-O', 'binary', '-j', '.text', str(o), '/dev/stdout'], capture_output=True, check=True).stdout
        return blob[s['value']:s['value'] + (s['size'] or len(blob) - s['value'])], s['value']

    def reloc_types(o, base):
        out = subprocess.run(['mips-linux-gnu-objdump', '-r', '-j', '.text', str(o)], capture_output=True, text=True).stdout
        return {int(p.split()[0], 16) - base: p.split()[1] for p in out.splitlines() if re.match(r'^[0-9a-f]{8} R_MIPS', p)}

    orig, ob = code(obj, fn)
    new, nb = code(work / 'rt.o', fn)
    new = new[:len(orig)]
    types = {**reloc_types(work / 'rt.o', nb), **reloc_types(obj, ob)}
    W = lambda b: [int.from_bytes(b[i:i + 4], 'big') for i in range(0, len(b), 4)]
    ow, nw = W(orig), W(new)

    def keep(k, w):
        t = types.get(k * 4)
        if t == 'R_MIPS_26':
            return w >> 26                     # the whole target field is relocation
        if t in ('R_MIPS_HI16', 'R_MIPS_LO16'):
            return w >> 16                     # opcode and registers; the immediate is relocation
        return w

    equal = len(ow) == len(nw) and all(keep(k, x) == keep(k, y) for k, (x, y) in enumerate(zip(ow, nw)))
    return equal, len(ow), len([k for k in range(len(ow)) if k * 4 in types])
