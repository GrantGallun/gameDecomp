"""Where in the source a candidate goes wrong: mismatched words -> insn uids -> source lines.

The candidate is our own C, so compiling it with GCC's dumps is decompile-time information;
the target contributes only its bytes. trace.trace_unit refuses when the traced build differs
from the plain build, and keeps a uid -> line table only when the -g build's first RTL equals
the plain one (-g changes code on GCC 2.7.2). The traced object must also equal the graded
object word for word, or localization is refused: we never point at lines of a different build.
"""
from __future__ import annotations

from collections import OrderedDict

import fp_env as env

FRAME = 'frame'  # words with no insn (prologue/epilogue text, hazard nops)


def word_owners(source, function, flags, graded_object_code: bytes):
    """[{word, uid, role, line}] per candidate word, or {'refused': reason}."""
    unit = env.trace().trace_unit(source, flags)
    if unit.get('gate') != 'ok':
        return dict(refused='trace_gate: ' + str(unit.get('gate')))
    fn = unit['functions'].get(function)
    if fn is None:
        return dict(refused='function_unpaired: ' + str(unit.get('unpaired', {}).get(function)))
    words = fn['words']
    traced = bytes.fromhex(''.join(w['word'] for w in words))
    # trace.function_words cuts at the next symbol (or .text end), so the last function also
    # carries the section's alignment padding: zero words that trace itself labels 'hazard'.
    # Only that exact tail is trimmed; any other difference still refuses.
    n = len(graded_object_code) // 4
    tail = words[n:]
    if (traced[:len(graded_object_code)] != graded_object_code or len(graded_object_code) % 4
            or any(w['word'] != '00000000' or w.get('role') != 'hazard' for w in tail)):
        return dict(refused='traced_object_differs_from_graded_object')
    words = words[:n]
    lines = fn.get('lines') or {}
    out = []
    for w in words:
        uid = w.get('uid')
        line = lines.get(uid) if uid is not None else None
        out.append(dict(word=w['word'].lower(), uid=uid, role=w.get('role'), line=line))
    return dict(words=out, line_table=bool(lines),
                lines_known=sum(o['line'] is not None for o in out), n=len(out))


BRANCH_OPS = {1, 4, 5, 6, 7, 20, 21, 22, 23}


def offset_only_branches(alignment_edits, target, candidate, owners):
    """Source lines of branches that differ from the target ONLY in their 16-bit offset.

    Same opcode and registers, different displacement: the instruction is right and the
    distance to its label is wrong, so the error is where the label sits, not on this line.
    """
    out = []
    for e in alignment_edits:
        if e['operation'] != 'substitute':
            continue
        x = int.from_bytes(target[e['target_index']], 'big')
        y = int.from_bytes(candidate[e['candidate_index']], 'big')
        if x >> 26 in BRANCH_OPS and x >> 16 == y >> 16 and x != y:
            line = owners[e['candidate_index']]['line']
            if line is not None and line not in out:
                out.append(line)
    return out


def failing_sites(alignment_edits, owners, candidate_words):
    """Ordered source sites implicated by the word diff, first mismatch first.

    substitute / insert_candidate name a candidate word directly. delete_target means the
    candidate lacks a target word at candidate_index, so both candidate neighbours are named.
    A word without a source line is reported as FRAME, never silently dropped.
    """
    sites = OrderedDict()

    def add(index, why):
        if not 0 <= index < candidate_words:
            return
        o = owners[index]
        key = o['line'] if o['line'] is not None else FRAME
        sites.setdefault(key, []).append(dict(candidate_index=index, why=why, uid=o['uid'], role=o['role']))

    for e in alignment_edits:
        j = e['candidate_index']
        if e['operation'] in ('substitute', 'insert_candidate'):
            add(j, e['operation'])
        else:
            add(j - 1, 'delete_neighbour_before')
            add(j, 'delete_neighbour_after')
    return [dict(line=k, evidence=v) for k, v in sites.items()]
