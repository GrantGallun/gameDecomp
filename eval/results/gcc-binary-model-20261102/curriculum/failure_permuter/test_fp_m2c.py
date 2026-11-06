"""fp_m2c must FIRE on the refusal classes it was built for (integration; skipped without WSL artifacts)."""
import json
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def fixture(fn):
    for b in sorted((HERE / 'train-r2').glob('b[0-9][0-9]')):
        if (b / 'fixtures.json').exists():
            for f in json.loads((b / 'fixtures.json').read_bytes())['rows']:
                if f['function'] == fn and Path(f['object']).exists():
                    return f
    pytest.skip('WSL TRAIN artifacts not present')


@pytest.mark.parametrize('fn', ['lisp0_intern_', 'tor_log_err', 'perf_cipher_metrics'])   # stack address, variadic, macros+repairs
def test_draft_compiles_for_release_refusals(fn, tmp_path):
    import fp_m2c
    f = fixture(fn)
    source, why = fp_m2c.draft(f['object'], fn, tmp_path, f['flags'])
    assert source is not None and not why.startswith(('m2c', 'compile', 'disasm')), why
    assert fp_m2c._compile(source, f['flags'], tmp_path)[0]


def test_repairs_fire_on_their_errors():
    import fp_m2c
    base = fp_m2c.TYPES + fp_m2c.MACROS + 's32 g(s32, s32);\nvoid f(void) { g(1); x = inf; h(second half of f64, 2); }\n'
    assert '#define inf ' in fp_m2c.repair(base, "u.c:3: `inf' undeclared (first use this function)")
    assert 's32 g();' in fp_m2c.repair(base, "u.c:3: too few arguments to function `g'")
    assert 'second half' not in fp_m2c.repair(base, 'u.c:3: parse error')
    assert fp_m2c.repair('int f(void) { return 0; }', 'u.c:1: parse error') is None


def test_plain_types_spells_typedefs_and_keeps_macros():
    import fp_m2c
    src = fp_m2c.TYPES + fp_m2c.MACROS + 's32 f(u8 *p) { f32 x; return (s32) p[0]; }\n'
    out = fp_m2c.plain_types(src)
    assert 'int f(unsigned char *p) { float x; return (int) p[0]; }' in out
    assert 'typedef int s32;' not in out and 'typedef unsigned char u8;' not in out   # m2c's own typedefs are gone
