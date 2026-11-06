"""Real single-span behavior; TRAIN residual is not a synthetic-only fixture."""
import importlib.util
import json
from pathlib import Path
import pytest

HERE = Path(__file__).resolve().parent


def api():
    spec = importlib.util.spec_from_file_location('choice_edits', HERE/'edits.py')
    assert spec and spec.loader and Path(spec.origin).exists(), 'edit grammar missing'
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_real_list_sort_register_guard_repair_is_proposed():
    m = api()
    rows = [json.loads(s) for s in (HERE.parent/'miss_repair/actions/minimized/local/verified-patches.jsonl').read_text().splitlines()]
    r = next(r for r in rows if r['function'] == 'list_sort')
    assert any(m.apply_edit(r['before'], e) == r['after'] for e in m.proposals(r['before']))


def test_comments_strings_character_literals_and_headers_are_untouched():
    m = api()
    source = 'typedef unsigned int U;\nint f(int x) {\n // x < 7 + 1\n char *s="x < 7 + 1"; char c=\'1\'; /* unsigned int */\n return x + 7;\n}\n'
    options = m.proposals(source)
    assert options
    for e in options:
        changed = m.apply_edit(source, e)
        assert changed.startswith('typedef unsigned int U;\n')
        assert '// x < 7 + 1' in changed and '"x < 7 + 1"' in changed
        assert "char c='1'" in changed and '/* unsigned int */' in changed
        assert changed[:e['start']] == source[:e['start']]
        assert changed[e['start']+len(e['after']):] == source[e['end']:]


def test_guarded_apply_rejects_stale_and_invalid_spans():
    m = api()
    source = 'int f(int x) { return x + 7; }'
    edit = next(e for e in m.proposals(source) if e['before'] == '+')
    assert m.apply_edit(source, edit) == 'int f(int x) { return x - 7; }'
    for bad in [dict(edit, before='-'), dict(edit, start=-1), dict(edit, end=len(source)+1), dict(edit, start=True)]:
        with pytest.raises(ValueError):
            m.apply_edit(source, bad)


def test_source_only_deterministic_unique_bounded_and_inverse_present():
    m = api()
    source = 'int f(int x) { int y; y = x + 7; return y < 3; }'
    a = m.proposals(source)
    assert a == m.proposals(source, facts={'target_source':'never use this', 'words':['bad']})
    assert 0 < len(a) <= 16 and len({m.apply_edit(source,e) for e in a}) == len(a)
    assert len(m.proposals(source, limit=2)) == 2
    assert m.proposals(source, limit=0) == []
    for family in ('hardreg', 'arithmetic', 'comparison', 'literal'):
        e = next(e for e in a if e['family'] == family)
        corrupt = m.apply_edit(source, e)
        assert any(m.apply_edit(corrupt, undo) == source for undo in m.proposals(corrupt)), family


def test_release_and_cast_signedness_fire_without_changing_other_text():
    m = api()
    source = 'int f(void) {\n register int h16 __asm__("$16");\n return ((unsigned int)h16) >> 1;\n}\n'
    edited = [m.apply_edit(source,e) for e in m.proposals(source)]
    assert 'int f(void) {\n int h16;\n return ((unsigned int)h16) >> 1;\n}\n' in edited
    assert any('((int)h16)' in s for s in edited)


def test_macro_continuations_and_escaped_literals_protected():
    m = api()
    source = '#define A(x) \\\n ((x) + 7)\nint f(int x) { char *s="escaped \\\" + 7"; return x + 3; }'
    for e in m.proposals(source):
        assert e['start'] >= source.index('int f')
        assert '"escaped \\\" + 7"' in m.apply_edit(source,e)


def test_backslash_newline_keeps_the_rest_of_the_comment_and_macro_protected():
    m=api()
    source='int f(int x) {\n// comment \\\n x + 9;\n#define LOCAL \\\n (x + 8)\n return x + 3;\n}\n'
    for e in m.proposals(source):
        assert e['start'] >= source.index('return'), e
