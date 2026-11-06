"""Permuter v5: v1's search loop unchanged, fp5 families, hints read from the diff's content.

  wsl: python fp5_search.py --rows ROWS --out results/NAME --work ~/decomp/experiments/NAME [--budget 1000] [--prune-work]

localize = v4's (sites, offset branches, destination-register hints) plus immediate hints:
substitutions whose opcode and registers match and only the 16-bit immediate differs, on a
branch-free, non-relocated target word (the target listing marks relocations with a trailing
symbol), each carrying both values signed and unsigned. --prune-work deletes a function's
compile directory once its search is logged (every source and outcome stays in attempts.jsonl;
user-approved 2026-11-05 for these regenerable directories).
"""
from __future__ import annotations

import shutil
import sys

import fp_search
import fp4_search
import fp5_moves

IMM_HINTS = {}
ROWS = {}
BRANCH_OPS = {1, 4, 5, 6, 7, 20, 21, 22, 23}
ZERO_EXTENDED = {12, 13, 14}           # andi, ori, xori


def imm_hints(edits, target, candidate, owners, listing):
    out = []
    for e in edits:
        if e['operation'] != 'substitute':
            continue
        t, c = int.from_bytes(target[e['target_index']], 'big'), int.from_bytes(candidate[e['candidate_index']], 'big')
        op = t >> 26
        line = owners[e['candidate_index']]['line']
        if op == 0 or op in BRANCH_OPS or op == 15 or t >> 16 != c >> 16 or line is None:
            continue
        lt = listing[e['target_index']] if e['target_index'] < len(listing) else ''
        if len(lt.split()) >= 4:
            continue                               # relocated: an address, not a constant
        signed = lambda x: (x & 0xffff) - 0x10000 if x & 0x8000 and op not in ZERO_EXTENDED else x & 0xffff
        out.append(dict(line=line, target_imm=signed(t), candidate_imm=signed(c),
                        target_imm_unsigned=t & 0xffff, candidate_imm_unsigned=c & 0xffff, opcode=op))
    return out


def localize(case, source, state, max_sites):
    """fp4_search.localize's computation, plus immediate hints, from one trace of the state."""
    owners = fp4_search.word_owners(source, case.fn, case.flags, state['object_code'])
    if 'refused' in owners:
        fp4_search.HINTS[source], IMM_HINTS[source] = [], []
        return dict(refused=owners['refused'], lines=[], frame=False)
    edits = state['comparison']['word_alignment']['edits']
    sites = fp4_search.failing_sites(edits, owners['words'], len(owners['words']))
    lines = [s['line'] for s in sites if s['line'] != fp4_search.FRAME]
    words = lambda b: tuple(b[i:i + 4] for i in range(0, len(b), 4))
    target, cand = words(case.target), words(state['code'])
    fp4_search.HINTS[source] = fp4_search.reg_hints(edits, target, cand, owners['words'])
    IMM_HINTS[source] = imm_hints(edits, target, cand, owners['words'], ROWS.get(case.fn, {}).get('listing', []))
    return dict(lines=lines[:max_sites], all_lines=lines, frame=any(s['line'] == fp4_search.FRAME for s in sites),
                offset_branches=fp4_search.offset_only_branches(edits, target, cand, owners['words']),
                words=owners['n'], lines_known=owners['lines_known'],
                reg_hints=len(fp4_search.HINTS[source]), imm_hints=len(IMM_HINTS[source]))


def moves(source, site_lines, frame=False, offset_branch_lines=()):
    return fp5_moves.moves(source, site_lines, frame=frame, offset_branch_lines=offset_branch_lines,
                           reg_hints=fp4_search.HINTS.get(source, ()), imm_hints=IMM_HINTS.get(source, ()))


_search = fp_search.search


def search(row, work, log, *args, **kwargs):
    ROWS[row['function']] = row
    try:
        return _search(row, work, log, *args, **kwargs)
    finally:
        if PRUNE:
            shutil.rmtree(work, ignore_errors=True)


PRUNE = '--prune-work' in sys.argv
if PRUNE:
    sys.argv.remove('--prune-work')
fp_search.localize, fp_search.moves, fp_search.search = localize, moves, search

if __name__ == '__main__':
    fp_search.main()
