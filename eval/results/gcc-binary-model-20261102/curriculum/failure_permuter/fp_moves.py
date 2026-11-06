"""Source permutations aimed at the lines a diff implicates. No target C, labels or model.

The C is treated as lines, which is how the release decompiler (and most model output) is
laid out: one statement per line, braces on if/else lines. A move never needs to preserve
meaning -- the compiled bytes are the only judge, and byte-exact output IS the target's
behaviour -- but every family here is one a human uses on GCC near misses:

  move        statement moved up/down 1..3 within its straight-line segment (scheduling and
              CSE order follow source order)
  decl_bind   hard-register binding added/removed for a variable used on a failing line
  decl_order  that variable's declaration moved first/last (pseudo numbering -> allocation ties)
  register    `register` keyword toggled on an unbound local
  invert_if   if/else arms swapped under a negated condition (branch layout)
  swap        operands of a commutative operator swapped on a failing line
  frame_size  `frame[N]` resized when prologue/epilogue words are implicated
  label_move  the label of a `goto` whose branch differs only in offset, moved past 1..2
              neighbouring statements (the branch is right; its distance is not)
"""
from __future__ import annotations

import re

import fp_env as env

LABEL = re.compile(r'^\s*[A-Za-z_]\w*:\s*;?\s*$')
DECL_LINE = re.compile(r'^(?P<indent>\s*)(?P<register>register\s+)?(?P<type>(?:unsigned\s+|signed\s+)?(?:int|char|short|long))\s+'
                       r'(?P<name>[A-Za-z_]\w*)(?P<asm>\s+__asm__\s*\(\s*"\$(?P<reg>\d+)"\s*\))?\s*;\s*$')
FRAME_LINE = re.compile(r'^(?P<head>\s*int\s+frame\s*\[)(?P<n>\d+)(?P<tail>\]\s*;\s*)$')
IF_OPEN = re.compile(r'^(?P<indent>\s*)if\s*\((?P<cond>.*)\)\s*\{\s*$')
ELSE_LINE = re.compile(r'^\s*\}\s*else\s*\{\s*$')
ATOM = r'(?:[A-Za-z_]\w*|\d+|\(-?\d+\)|\([A-Za-z_]\w*\))'
COMMUTATIVE = re.compile(r'\((' + ATOM + r') (\+|\*|&|\||\^|==|!=) (' + ATOM + r')\)')
IDENT = re.compile(r'[A-Za-z_]\w*')


def depths(source):
    """Brace depth at the start of each line, ignoring braces in strings/comments."""
    tokens = env.frozen_edits().TOKEN
    starts = [0]
    for i, ch in enumerate(source):
        if ch == '\n':
            starts.append(i + 1)
    delta = [0] * len(starts)
    line = 0
    for m in tokens.finditer(source):
        if m.lastgroup == 'protect':
            continue
        while line + 1 < len(starts) and starts[line + 1] <= m.start():
            line += 1
        if m.group() == '{':
            delta[line] += 1
        elif m.group() == '}':
            delta[line] -= 1
    out, d = [], 0
    for x in delta:
        out.append(d)
        d += x
    return out


def structure(source):
    lines = source.split('\n')
    depth = depths(source)
    kinds = []
    seen_stmt = False
    for i, text in enumerate(lines):
        code = text.split('//', 1)[0].rstrip()
        after = depth[i + 1] if i + 1 < len(lines) else 0
        if depth[i] < 1:
            kinds.append('outside')
        elif '{' in code or '}' in code:
            kinds.append('brace')
        elif LABEL.match(code):
            kinds.append('label')
        elif depth[i] == 1 and not seen_stmt and (DECL_LINE.match(code) or FRAME_LINE.match(code)
                                                  or re.match(r'^\s*(?:register\s+)?(?:unsigned\s+|signed\s+)?(?:int|char|short|long|struct\s+\w+)\b[^=(]*;\s*$', code)):
            kinds.append('decl')
        elif code.endswith(';') and depth[i] == after:
            kinds.append('stmt')
            seen_stmt = True
        else:
            kinds.append('other')
    segment, seg_id, prev = [], -1, None
    for i, k in enumerate(kinds):
        if k == 'stmt' and prev == 'stmt' and depth[i] == depth[i - 1]:
            segment.append(seg_id)
        elif k == 'stmt':
            seg_id += 1
            segment.append(seg_id)
        else:
            segment.append(None)
        prev = k
    return lines, depth, kinds, segment


def _edit(kind, detail, lines):
    return dict(family=kind, detail=detail, source='\n'.join(lines))


GOTO = re.compile(r'\bgoto\s+([A-Za-z_]\w*)\s*;')


def moves(source, site_lines, frame=False, window=1, offset_branch_lines=()):
    """Permutations of `source` aimed at 1-based `site_lines`; deduplicated, source != input."""
    lines, depth, kinds, segment = structure(source)
    n = len(lines)
    out = []

    # label_move: a label only moves past statements at its own depth, never past a brace
    for b in offset_branch_lines:
        if not 1 <= b <= n:
            continue
        for name in GOTO.findall(lines[b - 1]):
            at = next((i for i, t in enumerate(lines) if kinds[i] == 'label' and t.strip().rstrip(';').rstrip(':').strip() == name), None)
            if at is None:
                continue
            for d in (-1, 1, -2, 2):
                step = 1 if d > 0 else -1
                path = [at + step * k for k in range(1, abs(d) + 1)]
                if all(0 <= j < n and kinds[j] == 'stmt' and depth[j] == depth[at] for j in path):
                    new = list(lines)
                    del new[at]
                    new.insert(at + d, lines[at])
                    out.append(_edit('label_move', dict(label=name, by=d, branch_line=b), new))
    targets = []
    for s in site_lines:
        for k in range(s - window, s + window + 1):
            if 1 <= k <= n and k - 1 not in targets:
                targets.append(k - 1)

    # move: statement within its straight-line segment
    for i in targets:
        if kinds[i] != 'stmt':
            continue
        members = [j for j in range(n) if segment[j] == segment[i]]
        pos = members.index(i)
        for d in (-1, 1, -2, 2, -3, 3):
            q = pos + d
            if 0 <= q < len(members):
                order = members[:pos] + members[pos + 1:]
                order.insert(q, i)
                new = list(lines)
                for slot, j in zip(members, order):
                    new[slot] = lines[j]
                out.append(_edit('move', dict(line=i + 1, by=d), new))

    # declarations of variables used on failing lines
    decls = {}
    for i, k in enumerate(kinds):
        m = DECL_LINE.match(lines[i]) if k == 'decl' else None
        if m:
            decls[m['name']] = (i, m)
    used = []
    for i in targets:
        if kinds[i] in ('stmt', 'brace'):
            for name in IDENT.findall(lines[i]):
                if name in decls and name not in used:
                    used.append(name)
    decl_rows = [i for i, k in enumerate(kinds) if k == 'decl']
    for name in used:
        i, m = decls[name]
        typ, ind = m['type'], m['indent']
        if m['asm']:
            new = list(lines)
            new[i] = f'{ind}{typ} {name};'
            out.append(_edit('decl_bind', dict(name=name, to='unbound'), new))
        else:
            h = re.fullmatch(r'h(\d+)', name)
            if h and 2 <= int(h[1]) <= 25:
                new = list(lines)
                new[i] = f'{ind}register {typ} {name} __asm__("${h[1]}");'
                out.append(_edit('decl_bind', dict(name=name, to='$' + h[1]), new))
            new = list(lines)
            new[i] = f'{ind}{typ} {name};' if m['register'] else f'{ind}register {typ} {name};'
            out.append(_edit('register', dict(name=name, to=not m['register']), new))
        for where, slot in (('first', decl_rows[0]), ('last', decl_rows[-1])):
            if slot != i:
                order = [r for r in decl_rows if r != i]
                order.insert(0 if where == 'first' else len(order), i)
                new = list(lines)
                for s, r in zip(decl_rows, order):
                    new[s] = lines[r]
                out.append(_edit('decl_order', dict(name=name, to=where), new))

    # invert_if: an if/else (or bare if) whose header or arms contain a target line
    for i, text in enumerate(lines):
        m = IF_OPEN.match(text)
        if not m:
            continue
        # An arm's closing line starts at the if's depth + 1 and begins with '}'; nested blocks
        # close deeper, so the first such line after the header closes the then-arm.
        d = depth[i]
        closing = lambda start: next((j for j in range(start, n) if depth[j] == d + 1 and lines[j].strip().startswith('}')), None)
        mid = closing(i + 1)
        if mid is None:
            continue
        if ELSE_LINE.match(lines[mid]):
            close = closing(mid + 1)
            if close is None or lines[close].strip() != '}':
                continue
            then, other, had_else = lines[i + 1:mid], lines[mid + 1:close], True
        elif lines[mid].strip() == '}':
            close, then, other, had_else = mid, lines[i + 1:mid], [], False
        else:
            continue  # `} else if (...) {` chains are not inverted
        if not any(i <= t <= close for t in targets):
            continue
        ind = m['indent']
        new = lines[:i] + [f'{ind}if (!({m["cond"]})) {{'] + other + [f'{ind}}} else {{'] + then + [f'{ind}}}'] + lines[close + 1:]
        out.append(_edit('invert_if', dict(line=i + 1, had_else=had_else), new))

    # swap commutative operands on target lines
    for i in targets:
        if kinds[i] not in ('stmt', 'brace'):
            continue
        for m in COMMUTATIVE.finditer(lines[i]):
            a, op, b = m.groups()
            if a == b:
                continue
            new = list(lines)
            new[i] = lines[i][:m.start()] + f'({b} {op} {a})' + lines[i][m.end():]
            out.append(_edit('swap', dict(line=i + 1, op=op), new))

    if frame:
        for i, text in enumerate(lines):
            m = FRAME_LINE.match(text)
            if m:
                for d in (-2, -1, 1, 2):
                    if int(m['n']) + d > 0:
                        new = list(lines)
                        new[i] = f'{m["head"]}{int(m["n"]) + d}{m["tail"]}'
                        out.append(_edit('frame_size', dict(line=i + 1, by=d), new))

    seen, unique = {source}, []
    for e in out:
        if e['source'] not in seen:
            seen.add(e['source'])
            unique.append(e)
    return unique
