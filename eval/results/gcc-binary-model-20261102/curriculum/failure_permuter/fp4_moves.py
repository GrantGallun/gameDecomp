"""Permuter v4 coverage families, added to every fp2 move (v1 families + long moves).

Each targets a residual class the TRAIN census found no family could express
(results/coverage/census.json; examples read with coverage_view.py, TRAIN only):

  copy_subst       given a copy `v = u;`, swap v and u in one use on an implicated line.
                   GCC picks which of two equal values to read (dtree_get passes r1006
                   before `r1006 = r1000`; `h4 = h17` compiles to `move $4,$5` because h17==h5).
  target_reg_bind  an instruction that differs from the target only in its destination
                   register: bind the variable assigned on that line to the TARGET's register,
                   or swap bindings with the variable already there. The register comes from
                   the target bytes (decompile-time information), via `reg_hints`.
  rematerialize    replace one use of v on an implicated line with v's defining expression
                   (call-free, from the same straight-line segment, operands not reassigned in
                   between): forces GCC to recompute or reload instead of reusing a register.
  temp_extract     pull one memory load `*(T *)(...)` on an implicated line out into a new
                   temporary assigned just before the line.
"""
from __future__ import annotations

import re

import fp2_moves
import fp_moves

COPY = re.compile(r'^\s*([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*;\s*$')
ASSIGN = re.compile(r'^(\s*)([A-Za-z_]\w*)\s*=\s*(.*);\s*$')
CALL = re.compile(r'\b(?!int\b|char\b|short\b|long\b|unsigned\b|signed\b|struct\b|sizeof\b|if\b|while\b)[A-Za-z_]\w*\s*\(')
DEREF = re.compile(r'\*\s*\(\s*(?:unsigned\s+|signed\s+)?(?:int|char|short|long|struct\s+\w+)\s*\*\s*\)\s*\(')
IDENT = re.compile(r'[A-Za-z_]\w*')
REGS = range(2, 26)


def _targets(n, site_lines, window):
    out = []
    for s in site_lines:
        for k in range(s - window, s + window + 1):
            if 1 <= k <= n and k - 1 not in out:
                out.append(k - 1)
    return out


def _uses(line, name):
    """Character spans of `name` read on this line (an assignment's own target is not a read)."""
    m = ASSIGN.match(line)
    start = m.end(2) if m and not line.lstrip().startswith(('if', 'while', 'return')) else 0
    return [x.span() for x in re.finditer(r'\b%s\b' % re.escape(name), line) if x.start() >= start]


def _balanced(text, open_at):
    depth = 0
    for i in range(open_at, len(text)):
        depth += text[i] == '('
        depth -= text[i] == ')'
        if depth == 0:
            return i
    return None


def _edit(family, detail, lines):
    return dict(family=family, detail=detail, source='\n'.join(lines))


def copy_subst(lines, kinds, targets):
    copies = [(i, m[1], m[2]) for i, t in enumerate(lines) if kinds[i] == 'stmt' and (m := COPY.match(t)) and m[1] != m[2]]
    out = []
    for i in targets:
        if kinds[i] not in ('stmt', 'brace'):
            continue
        for ci, v, u in copies:
            if ci == i:
                continue
            for a, b in ((v, u), (u, v)):
                for k, (s, e) in enumerate(_uses(lines[i], a)):
                    new = list(lines)
                    new[i] = lines[i][:s] + b + lines[i][e:]
                    out.append(_edit('copy_subst', dict(line=i + 1, replace=a, by=b, occurrence=k, copy_line=ci + 1), new))
    return out


def target_reg_bind(lines, kinds, hints):
    decls = {}
    for i, k in enumerate(kinds):
        m = fp_moves.DECL_LINE.match(lines[i]) if k == 'decl' else None
        if m:
            decls[m['name']] = (i, m)
    bound = {m['reg']: name for name, (i, m) in decls.items() if m['reg']}
    out = []
    for h in hints:
        t = h['target_reg']
        if t not in REGS or not 1 <= h['line'] <= len(lines):
            continue
        m = ASSIGN.match(lines[h['line'] - 1])
        if not m or m[2] not in decls:
            continue
        v = m[2]
        i, d = decls[v]
        if d['reg'] == str(t):
            continue
        new = list(lines)
        new[i] = f"{d['indent']}register {d['type']} {v} __asm__(\"${t}\");"
        out.append(_edit('target_reg_bind', dict(line=h['line'], name=v, to=f'${t}', mode='bind'), new))
        w = bound.get(str(t))
        if w and w != v and d['reg']:
            j, e = decls[w]
            new = list(lines)
            new[i] = f"{d['indent']}register {d['type']} {v} __asm__(\"${t}\");"
            new[j] = f"{e['indent']}register {e['type']} {w} __asm__(\"${d['reg']}\");"
            out.append(_edit('target_reg_bind', dict(line=h['line'], name=v, to=f'${t}', mode='swap', with_=w), new))
    return out


def rematerialize(lines, kinds, segment, targets):
    out = []
    for i in targets:
        if kinds[i] not in ('stmt', 'brace'):
            continue
        for name in dict.fromkeys(IDENT.findall(lines[i])):
            spans = _uses(lines[i], name)
            if not spans:
                continue
            # most recent definition of `name` above i in the same straight-line segment
            j, expr = i - 1, None
            while j >= 0 and segment[j] is not None and segment[j] == segment[i]:
                m = ASSIGN.match(lines[j])
                if m and m[2] == name:
                    expr = m[3]
                    break
                j -= 1
            if expr is None or CALL.search(expr) or re.search(r'\b%s\b' % re.escape(name), expr):
                continue
            operands = set(IDENT.findall(expr))
            between = [ASSIGN.match(lines[x]) for x in range(j + 1, i)]
            if any(b and b[2] in operands for b in between):
                continue
            for k, (s, e) in enumerate(spans):
                new = list(lines)
                new[i] = lines[i][:s] + '(' + expr + ')' + lines[i][e:]
                out.append(_edit('rematerialize', dict(line=i + 1, name=name, occurrence=k, def_line=j + 1), new))
    return out


def temp_extract(lines, kinds, targets):
    decl_rows = [i for i, k in enumerate(kinds) if k == 'decl']
    if not decl_rows:
        return []
    names = set(IDENT.findall('\n'.join(lines)))
    temp = next(f't{k}' for k in range(9000, 99999) if f't{k}' not in names)
    out = []
    for i in targets:
        if kinds[i] != 'stmt':
            continue
        m = ASSIGN.match(lines[i])
        body_start = m.start(3) if m else 0
        for k, d in enumerate(DEREF.finditer(lines[i])):
            if d.start() < body_start:
                continue
            end = _balanced(lines[i], d.end() - 1)
            if end is None:
                continue
            load = lines[i][d.start():end + 1]
            indent = re.match(r'\s*', lines[i])[0]
            new = list(lines)
            new[i] = lines[i][:d.start()] + temp + lines[i][end + 1:]
            new.insert(i, f'{indent}{temp} = {load};')
            new.insert(decl_rows[-1] + 1, re.match(r'\s*', lines[decl_rows[-1]])[0] + f'int {temp};')
            out.append(_edit('temp_extract', dict(line=i + 1, occurrence=k, load=load[:60]), new))
    return out


def moves(source, site_lines, frame=False, window=1, offset_branch_lines=(), reg_hints=()):
    base = fp2_moves.moves(source, site_lines, frame=frame, window=window, offset_branch_lines=offset_branch_lines)
    lines, depth, kinds, segment = fp_moves.structure(source)
    targets = _targets(len(lines), site_lines, window)
    new = (copy_subst(lines, kinds, targets) + target_reg_bind(lines, kinds, reg_hints)
           + rematerialize(lines, kinds, segment, targets) + temp_extract(lines, kinds, targets))
    return fp2_moves.arrange(base + new, source)
