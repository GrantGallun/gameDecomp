"""Permuter v4: v1's search loop and acceptance, unchanged, with the fp4 coverage families.

  wsl: python fp4_search.py --rows ROWS --out results/NAME --work ~/decomp/experiments/NAME [--budget 300]

fp_search.search is reused as is; only its two module-level helpers are replaced:
`localize` (v1's, plus `reg_hints` from the same single trace and diff: substitutions whose
destination register alone differs from the target's) and `moves` (fp4_moves.moves). The
hints for a state are handed from localize to moves through HINTS, keyed by the state's
source, because v1's loop passes moves only the line list.
"""
from __future__ import annotations

import fp_search
import fp4_moves
from fp_localize import FRAME, failing_sites, offset_only_branches, word_owners

HINTS = {}
LOADS = range(32, 38)


def destination(word):
    x = int.from_bytes(word, 'big')
    op = x >> 26
    if op == 0:
        return (x >> 11) & 31, ('R', x & 63)
    if 8 <= op <= 15 or op in LOADS:
        return (x >> 16) & 31, ('I', op)
    return None, None


def reg_hints(edits, target, candidate, owners):
    out = []
    for e in edits:
        if e['operation'] != 'substitute':
            continue
        (dt, kt), (dc, kc) = destination(target[e['target_index']]), destination(candidate[e['candidate_index']])
        line = owners[e['candidate_index']]['line']
        if dt is not None and dc is not None and dt != dc and kt == kc and line is not None:
            out.append(dict(line=line, target_reg=dt, candidate_reg=dc))
    return out


def localize(case, source, state, max_sites):
    owners = word_owners(source, case.fn, case.flags, state['object_code'])
    if 'refused' in owners:
        HINTS[source] = []
        return dict(refused=owners['refused'], lines=[], frame=False)
    edits = state['comparison']['word_alignment']['edits']
    sites = failing_sites(edits, owners['words'], len(owners['words']))
    lines = [s['line'] for s in sites if s['line'] != FRAME]
    words = lambda b: tuple(b[i:i + 4] for i in range(0, len(b), 4))
    target, cand = words(case.target), words(state['code'])
    HINTS[source] = reg_hints(edits, target, cand, owners['words'])
    return dict(lines=lines[:max_sites], all_lines=lines, frame=any(s['line'] == FRAME for s in sites),
                offset_branches=offset_only_branches(edits, target, cand, owners['words']),
                words=owners['n'], lines_known=owners['lines_known'], reg_hints=len(HINTS[source]))


def moves(source, site_lines, frame=False, offset_branch_lines=()):
    return fp4_moves.moves(source, site_lines, frame=frame, offset_branch_lines=offset_branch_lines,
                           reg_hints=HINTS.get(source, ()))


fp_search.localize, fp_search.moves = localize, moves

if __name__ == '__main__':
    fp_search.main()
