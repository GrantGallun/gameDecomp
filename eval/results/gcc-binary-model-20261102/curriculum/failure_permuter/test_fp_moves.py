"""Each family must FIRE on the shape it exists for, not only decline elsewhere (CLAUDE.md)."""
import fp_moves

SRC = '\n'.join([
    'extern int f();',                                   # 1
    'int g(int a0, int a1)',                             # 2
    '{',                                                 # 3
    '    register int h2 __asm__("$2");',                # 4
    '    register int h4 __asm__("$4");',                # 5
    '    int h16;',                                      # 6
    '    int frame[4];',                                 # 7
    '    h16 = h4;',                                     # 8
    '    h2 = (h16 + (-48));',                           # 9
    '    *(int *)((h2 + (4))) = (0);',                   # 10
    '    if ((h2 != (0))) {',                            # 11
    '        h2 = (h16 + (1));',                         # 12
    '    } else {',                                      # 13
    '        h2 = (-1);',                                # 14
    '    }',                                             # 15
    'L1:;',                                              # 16
    '    return h2;',                                    # 17
    '}',                                                 # 18
])


def fams(edits):
    return {e['family'] for e in edits}


def test_structure_kinds():
    lines, depth, kinds, segment = fp_moves.structure(SRC)
    assert kinds[3] == kinds[5] == kinds[6] == 'decl'
    assert kinds[7] == kinds[8] == kinds[9] == 'stmt' and segment[7] == segment[9]
    assert kinds[10] == kinds[12] == kinds[14] == 'brace'
    assert kinds[15] == 'label' and kinds[16] == 'stmt' and segment[16] != segment[9]


def test_move_fires_and_stays_in_segment():
    edits = [e for e in fp_moves.moves(SRC, [10], window=0) if e['family'] == 'move']
    assert edits, 'move must fire on a statement line'
    for e in edits:
        new = e['source'].split('\n')
        assert sorted(new[7:10]) == sorted(SRC.split('\n')[7:10]) and new[10:] == SRC.split('\n')[10:]


def test_declaration_families_fire_from_a_use_site():
    edits = fp_moves.moves(SRC, [8], window=0)
    got = {(e['family'], e['detail'].get('name'), str(e['detail'].get('to'))) for e in edits}
    assert ('decl_bind', 'h4', 'unbound') in got
    assert ('decl_bind', 'h16', '$16') in got
    assert ('register', 'h16', 'True') in got
    assert any(f == 'decl_order' and n == 'h16' for f, n, _ in got)


def test_invert_if_with_else():
    e = next(e for e in fp_moves.moves(SRC, [12], window=0) if e['family'] == 'invert_if')
    new = e['source'].split('\n')
    assert new[10] == '    if (!((h2 != (0)))) {' and new[11] == '        h2 = (-1);'
    assert new[12] == '    } else {' and new[13] == '        h2 = (h16 + (1));' and new[14] == '    }'


def test_swap_commutative():
    e = [e for e in fp_moves.moves(SRC, [9], window=0) if e['family'] == 'swap']
    assert any('h2 = ((-48) + h16);' in x['source'] for x in e)


def test_frame_size_only_when_frame_implicated():
    assert 'frame_size' not in fams(fp_moves.moves(SRC, [9], window=0))
    assert 'frame_size' in fams(fp_moves.moves(SRC, [9], frame=True, window=0))


LOOP = '\n'.join([
    'int p(void)',                                       # 1
    '{',                                                 # 2
    '    register int h2 __asm__("$2");',                # 3
    '    register int h17 __asm__("$17");',              # 4
    '    if ((h2 != (0))) {',                            # 5
    '        h17 = ((int)&D);',                          # 6
    '    L1004:;',                                       # 7
    '        h2 = D;',                                   # 8
    '        if ((h2 != h17)) goto L1004;',              # 9
    '    }',                                             # 10
    '    return h2;',                                    # 11
    '}',
])


def test_label_move_fires_on_offset_only_branch():
    """processReceive (TRAIN): the loop label belongs one statement earlier."""
    edits = [e for e in fp_moves.moves(LOOP, [9], offset_branch_lines=[9]) if e['family'] == 'label_move']
    by = {e['detail']['by']: e['source'].split('\n') for e in edits}
    assert -1 in by and by[-1][5] == '    L1004:;' and by[-1][6] == '        h17 = ((int)&D);'
    assert 1 in by and by[1][6] == '        h2 = D;' and by[1][7] == '    L1004:;'
    assert -2 not in by, 'a label never moves past the brace line'
    assert not [e for e in fp_moves.moves(LOOP, [9]) if e['family'] == 'label_move'], 'only on offset-only branches'


def test_offset_only_branch_detection():
    from fp_localize import offset_only_branches
    owners = [dict(line=9), dict(line=8)]
    bne = lambda imm: (0x14620000 | imm).to_bytes(4, 'big')
    edits = [dict(operation='substitute', target_index=0, candidate_index=0)]
    assert offset_only_branches(edits, (bne(0xffe6),), (bne(0xffe8),), owners) == [9]
    other = (0x14630000 | 0xffe6).to_bytes(4, 'big')            # different register: not offset-only
    assert offset_only_branches(edits, (bne(0xffe6),), (other,), owners) == []


def test_no_duplicates_and_never_identity():
    edits = fp_moves.moves(SRC, [8, 9, 10, 12], frame=True)
    sources = [e['source'] for e in edits]
    assert len(sources) == len(set(sources)) and SRC not in sources
