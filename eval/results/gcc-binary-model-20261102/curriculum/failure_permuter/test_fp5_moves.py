"""Each v5 family must FIRE on the TRAIN forensics shape it was written for, and decline its traps."""
import fp5_moves
import fp5_search
import fp_moves


def S(*body, decls=('    register int h2 __asm__("$2");', '    register int h3 __asm__("$3");', '    int h16;')):
    return '\n'.join(['int f(int a0)', '{', *decls, *body, '}'])


def fams(src, sites, **kw):
    out = {}
    for e in fp5_moves.moves(src, sites, **kw):
        out.setdefault(e['family'], []).append(e)
    return out


def test_target_imm_sets_the_targets_constant():            # _tst_map_get
    src = S('    h3 = (h2 & (254));', '    return h3;')
    hint = dict(line=6, target_imm=255, candidate_imm=254, target_imm_unsigned=255, candidate_imm_unsigned=254, opcode=12)
    out = fams(src, [6], imm_hints=[hint])['target_imm']
    assert out[0]['source'].split('\n')[5] == '    h3 = (h2 & (255));'


def test_target_imm_delta_on_the_only_literal_and_negative_values():
    src = S('    h3 = (h2 + (-48));', '    return h3;')
    hint = dict(line=6, target_imm=-44, candidate_imm=-48, target_imm_unsigned=0xffd4, candidate_imm_unsigned=0xffd0, opcode=9)
    out = fams(src, [6], imm_hints=[hint])['target_imm']
    assert any(e['source'].split('\n')[5] == '    h3 = (h2 + (-44));' for e in out)


def test_imm_hints_skip_relocations_branches_and_register_differences():
    addiu = lambda rt, rs, imm: ((9 << 26) | (rs << 21) | (rt << 16) | (imm & 0xffff)).to_bytes(4, 'big')
    edits = [dict(operation='substitute', target_index=i, candidate_index=i) for i in range(3)]
    owners = [dict(line=6), dict(line=7), dict(line=8)]
    target = (addiu(2, 2, 44), addiu(3, 3, 8), addiu(4, 2, 1))
    cand = (addiu(2, 2, 40), addiu(3, 3, 4), addiu(5, 2, 1))
    listing = ['0 addiu $2,$2,44', '1 addiu $3,$3,8 .data', '2 addiu $4,$2,1']
    hints = fp5_search.imm_hints(edits, target, cand, owners, listing)
    assert [(h['line'], h['target_imm'], h['candidate_imm']) for h in hints] == [(6, 44, 40)]


def test_local_compare_fires_on_if_lines_at_any_state():   # getRow
    src = S('    if ((((int)(h2)) < ((int)((0))))) {', '        h3 = (1);', '    }', '    return h3;')
    out = [e['source'].split('\n')[5] for e in fams(src, [6], window=0)['local_compare']]
    assert '    if ((((int)(h2)) <= ((int)((0))))) {' in out and '    if ((((int)(h2)) < ((int)((1))))) {' in out


def test_local_compare_fires_on_a_computed_condition():     # WebPGrabDecBuffer (TRAIN replay)
    src = S('    h3 = ((((unsigned int)((0))) < ((unsigned int)(h2))) & (((unsigned int)((0))) <= ((unsigned int)(h16))));',
            '    if ((h3 != (0))) {', '        h2 = (1);', '    }', '    return h2;')
    out = [e['source'].split('\n')[5] for e in fams(src, [6], window=0).get('local_compare', [])]
    assert any('(((unsigned int)((0))) < ((unsigned int)(h16)))' in s and s.count(' < ') == 2 for s in out)


def test_early_exit_fires_on_if_then_return():              # listTail
    src = S('    if ((h2 != (0))) {', '        h3 = (h2 + (1));', '    }', '    return h3;')
    new = fams(src, [6])['early_exit'][0]['source'].split('\n')
    assert new[5] == '    if (!((h2 != (0)))) return h3;' and new[6] == '        h3 = (h2 + (1));' and new[7] == '    return h3;'


def test_and_merge_and_split_round_trip():                  # WebPGrabDecBuffer
    nested = S('    if ((h2 != (0))) {', '        if ((h3 != (0))) {', '            h16 = (1);', '        }', '    }', '    return h16;')
    merged = fams(nested, [6])['and_merge'][0]['source']
    assert merged.split('\n')[5] == '    if (((h2 != (0))) && ((h3 != (0)))) {' and '        }' not in merged.split('\n')[6:8]
    split = fams(merged, [6])['and_split'][0]['source'].split('\n')
    assert split[5] == '    if (((h2 != (0)))) {' and split[6] == '        if (((h3 != (0)))) {'   # redundant parens are harmless


def test_and_merge_declines_when_inner_if_has_company():
    src = S('    if ((h2 != (0))) {', '        h16 = (2);', '        if ((h3 != (0))) {', '            h16 = (1);', '        }', '    }', '    return h16;')
    assert 'and_merge' not in fams(src, [6])


def test_var_subst_and_bind_site_fire_on_implicated_lines():   # loader_get_hello: h5 = h4 vs $16
    src = S('    h3 = h2;', '    return h3;')
    f = fams(src, [6], window=0)
    assert any(e['source'].split('\n')[5] == '    h3 = h16;' for e in f['var_subst'])
    assert any('register int h2 __asm__("$16");' in e['source'] for e in f['bind_site'])      # a used variable, rebound
    assert not any(e['detail']['name'] == 'h16' for e in f['bind_site']), 'only variables used on implicated lines'


def test_precise_families_come_first_and_v4_is_kept():
    import fp4_moves
    src = S('    if ((((int)(h2)) < ((int)((0))))) {', '        h3 = (h2 & (254));', '    }', '    return h3;')
    hint = dict(line=7, target_imm=255, candidate_imm=254, target_imm_unsigned=255, candidate_imm_unsigned=254, opcode=12)
    out = fp5_moves.moves(src, [6, 7], imm_hints=[hint])
    order = [e['family'] for e in out]
    assert order[0] == 'target_imm'
    first_broad = min(i for i, f in enumerate(order) if f in fp5_moves.LAST)
    assert all(f not in fp5_moves.PRIORITY for f in order[first_broad:])
    assert {e['source'] for e in fp4_moves.moves(src, [6, 7])} <= {e['source'] for e in out}
