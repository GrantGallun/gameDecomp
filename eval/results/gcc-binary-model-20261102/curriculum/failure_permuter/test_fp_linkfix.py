"""fp_linkfix must FIRE on the KMC non-ALLOC .rodata case and decline everything else.

Integration test on a real TRAIN context image (skipped where the WSL artifacts are absent).
"""
from pathlib import Path

import pytest

POLY = Path('/home/grant/decomp/experiments/failure-permuter-train-r2/b00/release/28-base/context/reference.elf')


@pytest.mark.skipif(not POLY.exists(), reason='WSL TRAIN artifacts not present')
def test_resolves_nonalloc_rodata_like_the_reference_link():
    import fp_linkfix
    import context_link as cl
    ctx = cl.Elf(POLY.read_bytes())
    with pytest.raises(ValueError, match='unknown binary address'):
        fp_linkfix._original(ctx, ['Drodata_8'])                     # the original declines
    rodata = next(s for s in ctx.sections if s['name'] == '.rodata')
    assert not rodata['flags'] & 2, 'the motivating case: .rodata without ALLOC'
    assert cl.bindings_for(ctx, ['Drodata_8']) == {'Drodata_8': rodata['address'] + 8}


@pytest.mark.skipif(not POLY.exists(), reason='WSL TRAIN artifacts not present')
def test_negative_addends_resolve_like_the_reference_link():          # js_dtoa_max_len: Ddata_fffffff8
    import fp_linkfix
    import context_link as cl
    ctx = cl.Elf(POLY.read_bytes())
    sec = next(s for s in ctx.sections if s['name'] == '.rodata')
    assert fp_linkfix.nonalloc_address(ctx, 'Drodata_fffffff8') == sec['address'] - 8
    assert fp_linkfix.nonalloc_address(ctx, 'Drodata_80000000') is None, 'only small negative addends'


@pytest.mark.skipif(not POLY.exists(), reason='WSL TRAIN artifacts not present')
def test_still_declines_unknown_sections_and_out_of_range_offsets():
    import fp_linkfix  # noqa: F401
    import context_link as cl
    ctx = cl.Elf(POLY.read_bytes())
    for name in ('Dnosuchsection_0', 'Drodata_ffff', 'not_a_d_name', 'Drodata_80000000'):
        with pytest.raises(ValueError):
            cl.bindings_for(ctx, [name])
