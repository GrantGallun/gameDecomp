"""Permuter v2 additions must fire on their motivating shapes (v1 tests stay in test_fp_moves.py)."""
import fp2_moves
from test_fp_moves import SRC

LONG = '\n'.join(['int q(void)', '{', '    int r1;'] + [f'    r1 = (r1 + ({k}));' for k in range(20)] + ['    return r1;', '}'])


def test_long_move_fires_beyond_three():
    """packet_handler-shaped: a statement whose right place is ~13 statements away."""
    edits = [e for e in fp2_moves.moves(LONG, [17], window=0) if e['family'] == 'long_move']
    by = {e['detail']['by'] for e in edits}
    assert -13 in by and 4 in by and not by & {-3, -2, -1, 1, 2, 3}
    e = next(e for e in edits if e['detail']['by'] == -13)
    new = e['source'].split('\n')
    assert new[3] == '    r1 = (r1 + (13));' and sorted(new[3:23]) == sorted(LONG.split('\n')[3:23])


def test_v2_keeps_every_v1_candidate():
    import fp_moves
    v1 = {e['source'] for e in fp_moves.moves(SRC, [8, 9, 10, 12], frame=True)}
    v2 = {e['source'] for e in fp2_moves.moves(SRC, [8, 9, 10, 12], frame=True)}
    assert v1 <= v2


def test_arrange_order_and_shuffle_are_deterministic():
    cands = fp2_moves.moves(SRC, [8, 9, 10, 12], frame=True)
    ordered = fp2_moves.arrange(cands, SRC, order=['swap', 'invert_if'])
    fams = [c['family'] for c in ordered]
    assert fams[:fams.count('swap')] == ['swap'] * fams.count('swap')
    assert fams.index('invert_if') < min(i for i, f in enumerate(fams) if f not in ('swap', 'invert_if'))
    a, b = fp2_moves.arrange(cands, SRC, shuffle_seed='s'), fp2_moves.arrange(cands, SRC, shuffle_seed='s')
    assert [c['source'] for c in a] == [c['source'] for c in b] != [c['source'] for c in cands]
