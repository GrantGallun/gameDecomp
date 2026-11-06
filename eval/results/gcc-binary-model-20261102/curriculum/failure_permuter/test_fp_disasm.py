"""fp_disasm.function_asm must render relocations symbolically and round-trip through the KMC assembler.

Integration tests on real TRAIN objects (skipped where the WSL artifacts are absent).
"""
import json
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
GCC = Path('/home/grant/decomp/tools-src/gcc-glass/bin/gcc')


def fixture(fn):
    for b in sorted((HERE / 'train-r2').glob('b[0-9][0-9]')):
        if (b / 'fixtures.json').exists():
            for f in json.loads((b / 'fixtures.json').read_bytes())['rows']:
                if f['function'] == fn and Path(f['object']).exists():
                    return f
    pytest.skip('WSL TRAIN artifacts not present')


def test_renders_calls_data_and_branches_symbolically():          # lisp0_intern_ (stack-address refusal)
    from fp_disasm import function_asm
    f = fixture('lisp0_intern_')
    text = function_asm(f['object'], 'lisp0_intern_')
    assert 'jal lispd_hold_value' in text
    assert 'lui $v0,%hi(lisp_nil_object)' in text and 'lw $v0,%lo(lisp_nil_object)($v0)' in text
    assert 'jal lisp0_package_' in text, 'a call into .text resolves to the static function there'
    assert 'beq $a0,$v0,.L54' in text and '.L54:' in text


def test_section_relative_data_uses_the_release_naming():         # poly: FP constants in .rodata
    from fp_disasm import function_asm
    f = fixture('poly')
    text = function_asm(f['object'], 'poly')
    assert '%hi(Drodata_' in text and '%lo(Drodata_' in text


@pytest.mark.parametrize('fn', ['lisp0_intern_', 'poly', 'hash', 'tor_log_err', 'l_timer_getFPS'])
def test_roundtrip_reassembles_the_same_function(fn, tmp_path):
    from fp_disasm import roundtrip
    f = fixture(fn)
    equal, words, relocated = roundtrip(f['object'], fn, GCC, f['flags'], tmp_path)
    assert equal, f'{fn}: reassembled bytes differ ({words} words, {relocated} relocated)'
