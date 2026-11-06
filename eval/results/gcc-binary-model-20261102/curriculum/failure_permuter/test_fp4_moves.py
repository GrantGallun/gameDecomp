"""Each v4 family must FIRE on the TRAIN residual shape it was written for, and decline its traps."""
import fp4_moves
import fp_moves
import fp4_search


def run(fn, src, *args):
    lines, depth, kinds, segment = fp_moves.structure(src)
    return fn(lines, kinds, *args) if fn is not fp4_moves.rematerialize else fn(lines, kinds, segment, *args)


DTREE = '\n'.join([                                       # dtree_get (TRAIN): r1006 read before r1006 = r1000
    'int f(int r1000, int r1001)', '{', '    int r1006;', '    int r1009;',
    '    r1009 = g(r1006, r1001, (1), (0));',               # 5
    '    r1006 = r1000;',                                   # 6
    '    return r1009;', '}'])


def test_copy_subst_fires_on_use_before_copy():
    out = run(fp4_moves.copy_subst, DTREE, [4])
    assert any('g(r1000, r1001' in e['source'] for e in out)
    assert not any(e['source'].split('\n')[5] != '    r1006 = r1000;' for e in out), 'the copy line itself is never rewritten'


PINNED = '\n'.join([
    'int f(void)', '{', '    register int h2 __asm__("$2");', '    register int h6 __asm__("$6");',
    '    register int h7 __asm__("$7");', '    int r1004;',
    '    h7 = h2;',                                         # 7
    '    r1004 = h2;',                                      # 8
    '    return h7;', '}'])


def test_target_reg_bind_binds_and_swaps():
    out = run(fp4_moves.target_reg_bind, PINNED, [dict(line=7, target_reg=6, candidate_reg=7), dict(line=8, target_reg=9, candidate_reg=3)])
    src = [e['source'].split('\n') for e in out]
    assert any(s[4] == '    register int h7 __asm__("$6");' and s[3] == '    register int h6 __asm__("$6");' for s in src)   # bind
    assert any(s[4] == '    register int h7 __asm__("$6");' and s[3] == '    register int h6 __asm__("$7");' for s in src)   # swap
    assert any(s[5] == '    register int r1004 __asm__("$9");' for s in src)                                              # unbound -> bind
    assert not run(fp4_moves.target_reg_bind, PINNED, [dict(line=7, target_reg=29, candidate_reg=7)]), 'never $sp/$ra'


def test_reg_hints_only_for_destination_register_differences():
    owners = [dict(line=7), dict(line=8)]
    move = lambda rd, rs: ((rs << 21) | (rd << 11) | 33).to_bytes(4, 'big')        # addu rd, rs, $0
    edits = [dict(operation='substitute', target_index=0, candidate_index=0), dict(operation='substitute', target_index=1, candidate_index=1)]
    hints = fp4_search.reg_hints(edits, (move(6, 2), move(4, 16)), (move(7, 2), move(4, 3)), owners)
    assert hints == [dict(line=7, target_reg=6, candidate_reg=7)], 'source-register-only differences are not destination hints'


REMAT = '\n'.join([
    'int f(int r1000)', '{', '    int r1006;', '    int r1023;',
    '    r1023 = *(int *)((r1000 + (4)));',                 # 5
    '    r1006 = (r1023 & (2));',                           # 6
    '    r1000 = (r1000 + (1));',                           # 7
    '    r1006 = (r1023 + r1006);',                         # 8
    '    return r1006;', '}'])


def test_rematerialize_fires_and_respects_reassignment():
    out = run(fp4_moves.rematerialize, REMAT, [5])
    assert any(e['source'].split('\n')[5] == '    r1006 = ((*(int *)((r1000 + (4)))) & (2));' for e in out)
    late = run(fp4_moves.rematerialize, REMAT, [7])
    assert not any(e['detail']['name'] == 'r1023' for e in late), 'r1000 was reassigned between definition and use'


def test_rematerialize_never_duplicates_a_call():
    src = DTREE.replace('    r1006 = r1000;', '    r1006 = h(r1000);').replace('g(r1006', 'g(r1009').replace('r1009 = g', 'r1001 = g')
    src += ''
    lines = src.split('\n')
    lines.insert(6, '    r1009 = (r1006 + (1));')
    out = run(fp4_moves.rematerialize, '\n'.join(lines), [7])
    assert not any(e['detail']['name'] == 'r1006' for e in out)


def test_temp_extract_fires():
    src = REMAT.replace('    r1006 = (r1023 & (2));', '    r1006 = (*(int *)((r1000 + (44))) & (2));')
    out = run(fp4_moves.temp_extract, src, [5])
    s = out[0]['source'].split('\n')
    assert s[4] == '    int t9000;' and s[6] == '    t9000 = *(int *)((r1000 + (44)));' and s[7] == '    r1006 = (t9000 & (2));'


def test_moves_include_every_v2_candidate():
    import fp2_moves
    v2 = {e['source'] for e in fp2_moves.moves(REMAT, [5, 6])}
    v4 = {e['source'] for e in fp4_moves.moves(REMAT, [5, 6])}
    assert v2 <= v4 and len(v4) > len(v2)
