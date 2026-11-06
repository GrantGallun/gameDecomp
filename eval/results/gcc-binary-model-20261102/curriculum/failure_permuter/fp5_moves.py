"""Permuter v5: families that read WHAT the diff says, not only where (TRAIN forensics,
results/broad2/forensics.json). Added to every v4 candidate, precise families first:

  target_imm     an instruction that differs from the target only in its 16-bit immediate
                 (and is not relocated): on its source line, a literal equal to the
                 candidate's value becomes the target's value; a line's only literal also gets
                 the same delta (_tst_map_get: `& (254)` vs andi 0xff -> `& (255)`)
  local_compare  on implicated `if` lines at every state (v1-v4 only did this from the root's
                 frozen 16): < <-> <=, > <-> >=, == <-> !=, and each literal +-1
                 (getRow: `< (0)` where the target branches as `< 1`)
  early_exit     `if (C) { BODY }` directly followed by `return R;` becomes
                 `if (!(C)) return R;` then BODY (listTail)
  and_merge      `if (A) { if (B) { BODY } }` with no else -> `if ((A) && (B)) { BODY }`
  and_split      `if ((A) && (B)) {` -> nested ifs  (WebPGrabDecBuffer)
  var_subst      a variable read on an implicated line replaced by any other declared
                 variable (the broad probe's most productive single edit, 122 improvements)
  bind_site      a variable used on an implicated line bound to each register $2..$25
"""
from __future__ import annotations

import re

import fp4_moves
import fp_moves

NUM = re.compile(r'(?<![\w.])(-?)(0[xX][0-9a-fA-F]+|\d+)(?![\w.])')
IF_OPEN = fp_moves.IF_OPEN
SWAPS = {'<': '<=', '<=': '<', '>': '>=', '>=': '>', '==': '!=', '!=': '=='}
CMP = re.compile(r'(?<![<>=!])(<=|>=|==|!=|<|>)(?![<>=])')
RETURN = re.compile(r'^\s*return\b.*;\s*$')
PRIORITY = ['target_imm', 'local_compare', 'early_exit', 'and_merge', 'and_split']
LAST = ['var_subst', 'bind_site']


def _edit(family, detail, lines):
    return dict(family=family, detail=detail, source='\n'.join(lines))


def _literal(text):
    return int(text, 16) if text.lower().startswith('0x') else int(text)


def _fmt(value, like):
    return (hex(value) if like.lower().startswith('0x') else str(value)) if value >= 0 else '-' + (hex(-value) if like.lower().startswith('0x') else str(-value))


def target_imm(lines, hints):
    out = []
    for h in hints:
        i = h['line'] - 1
        if not 0 <= i < len(lines):
            continue
        found = list(NUM.finditer(lines[i]))
        for k, m in enumerate(found):
            v = _literal(m[2]) * (-1 if m[1] else 1)
            options = set()
            if v in (h['candidate_imm'], h['candidate_imm_unsigned']):
                options.add(h['target_imm'] if v == h['candidate_imm'] else h['target_imm_unsigned'])
            if len(found) == 1:
                options.add(v + h['target_imm'] - h['candidate_imm'])
            for new_value in options - {v}:
                new = list(lines)
                new[i] = lines[i][:m.start()] + _fmt(new_value, m[2]) + lines[i][m.end():]
                out.append(_edit('target_imm', dict(line=i + 1, literal=v, to=new_value), new))
    return out


def local_compare(lines, kinds, targets):
    # Any implicated statement, not only `if` lines: the decompiler often computes a condition
    # into a variable first (WebPGrabDecBuffer: `r1005 = ((0 < r1000) & (0 <= r1001));`, where
    # the target has `<` for the second test). The if-only version declined on exactly that.
    out = []
    for i in targets:
        if kinds[i] not in ('stmt', 'brace') or not CMP.search(lines[i]):
            continue
        for m in CMP.finditer(lines[i]):
            new = list(lines)
            new[i] = lines[i][:m.start()] + SWAPS[m[1]] + lines[i][m.end():]
            out.append(_edit('local_compare', dict(line=i + 1, op=m[1], to=SWAPS[m[1]]), new))
        for m in NUM.finditer(lines[i]):
            v = _literal(m[2]) * (-1 if m[1] else 1)
            for d in (-1, 1):
                new = list(lines)
                new[i] = lines[i][:m.start()] + _fmt(v + d, m[2]) + lines[i][m.end():]
                out.append(_edit('local_compare', dict(line=i + 1, literal=v, by=d), new))
    return out


def _block(lines, depth, i):
    """(then_close, else_close or None) for the braced if opening at i, else None."""
    d, n = depth[i], len(lines)
    closing = lambda start: next((j for j in range(start, n) if depth[j] == d + 1 and lines[j].strip().startswith('}')), None)
    mid = closing(i + 1)
    if mid is None:
        return None
    if fp_moves.ELSE_LINE.match(lines[mid]):
        return mid, closing(mid + 1)
    return (mid, None) if lines[mid].strip() == '}' else None


def early_exit(lines, depth, targets):
    out = []
    for i, text in enumerate(lines):
        m = IF_OPEN.match(text)
        b = _block(lines, depth, i) if m else None
        if not b or b[1] is not None:
            continue
        close = b[0]
        nxt = next((j for j in range(close + 1, len(lines)) if lines[j].strip()), None)
        if nxt is None or not RETURN.match(lines[nxt]) or depth[nxt] != depth[i]:
            continue
        if not any(i <= t <= close for t in targets):
            continue
        new = lines[:i] + [f"{m['indent']}if (!({m['cond']})) {lines[nxt].strip()}"] + lines[i + 1:close] + lines[close + 1:]
        out.append(_edit('early_exit', dict(line=i + 1), new))
    return out


def _split_and(cond):
    """Top-level `A && B` of a condition string, or None."""
    s = cond.strip()
    while s.startswith('(') and s.endswith(')') and fp4_moves._balanced(s, 0) == len(s) - 1:
        s = s[1:-1].strip()
    depth = 0
    for k in range(len(s) - 1):
        depth += s[k] == '('
        depth -= s[k] == ')'
        if depth == 0 and s[k:k + 2] == '&&':
            return s[:k].strip(), s[k + 2:].strip()
    return None


def and_forms(lines, depth, targets):
    out = []
    for i, text in enumerate(lines):
        m = IF_OPEN.match(text)
        if not m or not any(abs(t - i) <= 2 for t in targets):
            continue
        b = _block(lines, depth, i)
        inner = IF_OPEN.match(lines[i + 1]) if i + 1 < len(lines) else None
        if b and b[1] is None and inner:
            ib = _block(lines, depth, i + 1)
            if ib and ib[1] is None and ib[0] == b[0] - 1:
                new = lines[:i] + [f"{m['indent']}if (({m['cond']}) && ({inner['cond']})) {{"] + lines[i + 2:ib[0]] + lines[b[0]:]
                out.append(_edit('and_merge', dict(line=i + 1), new))
        parts = _split_and(m['cond'])
        if parts and b and b[1] is None:
            ind = m['indent']
            new = (lines[:i] + [f'{ind}if ({parts[0]}) {{', f'{ind}    if ({parts[1]}) {{'] + lines[i + 1:b[0]]
                   + [f'{ind}    }}'] + lines[b[0]:])
            out.append(_edit('and_split', dict(line=i + 1), new))
    return out


def var_subst(lines, kinds, targets, names):
    out = []
    for i in targets:
        if kinds[i] not in ('stmt', 'brace'):
            continue
        for v in names:
            for occ, (s, e) in enumerate(fp4_moves._uses(lines[i], v)):
                for u in names:
                    if u != v:
                        new = list(lines)
                        new[i] = lines[i][:s] + u + lines[i][e:]
                        out.append(_edit('var_subst', dict(line=i + 1, replace=v, by=u, occurrence=occ), new))
    return out


def bind_site(lines, kinds, targets, decls):
    used = {n for i in targets for n in fp_moves.IDENT.findall(lines[i])}
    out = []
    for name, (i, m) in decls.items():
        if name not in used:
            continue
        for r in range(2, 26):
            if m['reg'] != str(r):
                new = list(lines)
                new[i] = f"{m['indent']}register {m['type']} {name} __asm__(\"${r}\");"
                out.append(_edit('bind_site', dict(name=name, to=f'${r}', decl_line=i + 1), new))
    return out


def moves(source, site_lines, frame=False, window=1, offset_branch_lines=(), reg_hints=(), imm_hints=()):
    lines, depth, kinds, segment = fp_moves.structure(source)
    targets = fp4_moves._targets(len(lines), site_lines, window)
    decls = {m['name']: (i, m) for i, k in enumerate(kinds) if k == 'decl' and (m := fp_moves.DECL_LINE.match(lines[i]))}
    precise = target_imm(lines, imm_hints) + local_compare(lines, kinds, targets) + early_exit(lines, depth, targets) + and_forms(lines, depth, targets)
    base = fp4_moves.moves(source, site_lines, frame=frame, window=window, offset_branch_lines=offset_branch_lines, reg_hints=reg_hints)
    broad = var_subst(lines, kinds, targets, list(decls)) + bind_site(lines, kinds, targets, decls)
    seen, out = {source}, []
    for c in precise + base + broad:      # precise first: under a binding budget they are always tried
        if c['source'] not in seen:
            seen.add(c['source'])
            out.append(c)
    return out
