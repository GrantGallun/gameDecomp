"""Frozen source-only local edit grammar. No target, labels or compiler queries.

Offsets are Python character offsets. Strings/comments/macros are protected;
the one structural exception is removing a complete GCC register declaration's
binding literal. Families are interleaved, with two hard-register slots per
round so local register residuals are not hidden behind long expression lists.
"""
from __future__ import annotations
import hashlib
import re

VERSION = 'source-local-choice-v1'
TOKEN = re.compile(r'(?P<protect>//[^\n]*(?:\\\n[^\n]*)*|/\*[\s\S]*?\*/|"(?:\\[\s\S]|[^"\\])*"|\'(?:\\[\s\S]|[^\'\\])*\')|(?P<word>[A-Za-z_]\w*)|(?P<number>0[xX][0-9a-fA-F]+[uUlL]*|\d+[uUlL]*)|(?P<operator><<=|>>=|==|!=|<=|>=|<<|>>|\+\+|--|->|&&|\|\||[+*/%<>&|^!-]=?|[{}()\[\];,=:~?.])')
DECL = re.compile(r'\b(?:(register)\s+)?((?:unsigned\s+|signed\s+)?int)\s+([A-Za-z_]\w*)(\s+__asm__\s*\(\s*"\$(\d+)"\s*\))?\s*;')


def apply_edit(source, edit):
    start, end = edit.get('start'), edit.get('end')
    if (type(start) is not int or type(end) is not int or
            not 0 <= start <= end <= len(source) or
            not isinstance(edit.get('after'), str) or source[start:end] != edit.get('before')):
        raise ValueError('Stale or invalid source span')
    return source[:start] + edit['after'] + source[end:]


def proposals(source: str, facts: dict | None = None, limit: int = 16) -> list[dict]:
    """Enumerate at most16 distinct mutations, without consulting facts/labels."""
    if not isinstance(source, str) or type(limit) is not int or not 0 <= limit <= 16:
        raise ValueError('Expected source text and limit in 0..16')
    if not limit:
        return []
    protected = [(m.start(),m.end()) for m in re.finditer(r'(?m)^[ \t]*#[^\n]*(?:\\\n[^\n]*)*',source)]
    ts = []
    for m in TOKEN.finditer(source):
        if any(a <= m.start() < b for a,b in protected):
            continue
        ts.append(m)
        if m.lastgroup == 'protect':
            protected.append((m.start(),m.end()))
    active, depth, previous, body_ranges, body_start = False, 0, '', [], 0
    for m in ts:
        if m.lastgroup == 'protect':
            continue
        t = m.group()
        if t == '{':
            if depth == 0 and previous == ')':
                active, body_start = True, m.end()
            depth += 1
        elif t == '}':
            depth -= 1
            if depth == 0 and active:
                body_ranges.append((body_start,m.start()))
                active = False
        previous = t
    inside = lambda a,b: any(lo <= a <= b <= hi for lo,hi in body_ranges)
    clean = lambda a,b: not any(a < hi and b > lo for lo,hi in protected)
    groups = {k:[] for k in ('hardreg','comparison','arithmetic','signedness','literal')}
    seen = set()

    def add(family, start, end, after, structural=False):
        if not inside(start,end) or (not structural and not clean(start,end)):
            return
        before = source[start:end]
        if before == after:
            return
        changed = source[:start]+after+source[end:]
        if changed in seen:
            return
        seen.add(changed)
        key = f'{VERSION}:{family}:{start}:{end}:{before}:{after}'
        groups[family].append(dict(id='e'+hashlib.sha256(key.encode()).hexdigest()[:12], family=family,
                                  start=start,end=end,before=before,after=after,line=source.count('\n',0,start)+1))

    declaration_spans = []
    for m in DECL.finditer(source):
        if not inside(m.start(),m.end()):
            continue
        # Permit only the known binding string, never a comment or unrelated string.
        overlaps = [(a,b) for a,b in protected if m.start() < b and m.end() > a]
        if overlaps and (not m.group(4) or len(overlaps) != 1 or source[overlaps[0][0]:overlaps[0][1]] != '"$'+m.group(5)+'"'):
            continue
        declaration_spans.append((m.start(),m.end()))
        typ, name = m.group(2), m.group(3)
        if m.group(4):
            after = f'{typ} {name};'
        else:
            named = re.fullmatch(r'h([0-9]+)',name)
            reg = named.group(1) if named and 2 <= int(named.group(1)) <= 25 else '2'
            after = f'register {typ} {name} __asm__("${reg}");'
        add('hardreg',m.start(),m.end(),after,structural=True)
    swaps = {'==':'!=','!=':'==','<':'<=','<=':'<','>':'>=','>=':'>',
             '+':'-','-':'+','*':'/','/':'*','&':'|','|':'&','^':'|','<<':'>>','>>':'<<'}
    body_tokens = [m for m in ts if inside(m.start(),m.end()) and m.lastgroup != 'protect']
    for i,m in enumerate(body_tokens):
        t = m.group()
        in_decl = any(a <= m.start() < b for a,b in declaration_spans)
        prev = body_tokens[i-1].group() if i else ''
        if t in swaps and not in_decl:
            # Skip likely declarator/dereference/unary operators, compound tokens
            # were lexed atomically above. GCC remains validity authority.
            if t in ('*','&','+','-') and (prev in ('(', '=', ',', ';','{','return','int','char','void') or not prev):
                continue
            family = 'comparison' if t in ('==','!=','<','<=','>','>=') else 'arithmetic'
            add(family,m.start(),m.end(),swaps[t])
        if m.lastgroup == 'number' and not in_decl:
            v = re.fullmatch(r'(0[xX][0-9a-fA-F]+|\d+)([uUlL]*)',t)
            digits, suffix = v.groups()
            # Avoid octal parsing surprises and floating-number fragments.
            if (len(digits)>1 and digits[0]=='0' and digits[1] not in 'xX') or prev == '.' or (i+1 < len(body_tokens) and body_tokens[i+1].group()=='.'):
                continue
            n = int(digits,16 if digits.lower().startswith('0x') else 10)
            for delta in (-1,1):
                if n+delta >= 0:
                    replacement = hex(n+delta) if digits.lower().startswith('0x') else str(n+delta)
                    add('literal',m.start(),m.end(),replacement+suffix)
    # Signedness of explicit integer types and casts, never header typedefs.
    for m in re.finditer(r'\b(?:unsigned\s+int|signed\s+int|int)\b', source):
        before = m.group()
        after = 'int' if before.startswith(('unsigned','signed')) else 'unsigned int'
        add('signedness',m.start(),m.end(),after)
    order = ('hardreg','hardreg','comparison','arithmetic','signedness','literal')
    result = []
    while len(result) < limit and any(groups.values()):
        for family in order:
            if groups[family] and len(result) < limit:
                result.append(groups[family].pop(0))
    return result
