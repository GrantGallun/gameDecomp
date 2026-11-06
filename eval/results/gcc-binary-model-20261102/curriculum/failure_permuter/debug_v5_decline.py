"""Why do target_imm and and_merge barely fire? Replay v5 localization on their motivating states."""
import json
import fp_env as env
import fp5_search
import fp5_moves
import broad_probe
from fp_search import Case
from pathlib import Path

work = Path('/home/grant/decomp/experiments/failure-permuter-debug-v5')
work.mkdir(parents=True, exist_ok=True)
for n, (row, source, summary) in enumerate(broad_probe.stalled()):
    if row['function'] not in ('_tst_map_get', 'WebPGrabDecBuffer', 'getRow'):
        continue
    fp5_search.ROWS[row['function']] = row
    case = Case(row, work / f'{n:02d}-{row["function"]}', 4, 300)
    state = case.evaluate(source, 'stalled')
    loc = fp5_search.localize(case, source, state, 6)
    hints = fp5_search.IMM_HINTS[source]
    print('==', row['function'], summary['best'], 'localized', loc.get('lines'), 'imm hints', hints)
    edits = state['comparison']['word_alignment']['edits']
    for e in edits:
        if e['operation'] == 'substitute':
            t = row['target_words'][e['target_index']]
            print('   substitute T', row['listing'][e['target_index']], '| C word', state['code'][4 * e['candidate_index']:4 * e['candidate_index'] + 4].hex(), 'target word', t)
    cands = fp5_moves.moves(source, loc['lines'], frame=loc['frame'], offset_branch_lines=loc.get('offset_branches', ()),
                            imm_hints=hints)
    print('   families:', sorted({c['family'] for c in cands}))
    lines = source.split('\n')
    for s in loc['lines'][:3]:
        print(f'   L{s}: {lines[s - 1]}')
        for k in range(s, min(s + 3, len(lines))):
            print(f'   L{k + 1}: {lines[k]}')
