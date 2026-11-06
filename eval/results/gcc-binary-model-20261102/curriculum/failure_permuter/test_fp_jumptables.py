"""fp_jumptables must FIRE on GCC switch candidates and still refuse any other candidate data."""
import json
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def test_dispatch_decodes_the_gcc_table_address():
    import fp_jumptables as jt
    words = [0x3c018001,   # lui   at,0x8001
             0x00220821,   # addu  at,at,v0
             0x8c2210b0,   # lw    v0,0x10b0(at)
             0x00400008,   # jr    v0
             0x03e00008]   # jr    ra (never a dispatch)
    code = b''.join(w.to_bytes(4, 'big') for w in words)
    assert jt.dispatch_tables(code) == [0x800110b0]


def fixture(fn):
    for b in sorted((HERE / 'train-r2').glob('b[0-9][0-9]')):
        if (b / 'fixtures.json').exists():
            base = {r['id']: r for r in json.loads((b / 'release/baseline.json').read_bytes())['rows']}
            for f in json.loads((b / 'fixtures.json').read_bytes())['rows']:
                if f['function'] == fn and Path(f['object']).exists():
                    return f, Path(base[f['id']]['directory']) / 'context/reference.elf'
    pytest.skip('WSL TRAIN artifacts not present')


def case_for(fn, tmp_path):
    import fp_env as env
    from fp_search import Case
    f, image = fixture(fn)
    target = env.release().Elf(image.read_bytes()).code(fn)
    row = dict(id=f['id'], function=fn, flags=f['flags'], reference_elf=str(image), context_sha256=f['context_sha256'],
               target_words=[target[i:i + 4].hex() for i in range(0, len(target), 4)])
    return f, Case(row, tmp_path / 'case', 4, 300)


def test_switch_candidate_links_and_is_exact_with_its_table(tmp_path):     # dncp_trust_verdict_to_string
    import fp_jumptables  # noqa: F401
    import fp_m2c
    f, case = case_for('dncp_trust_verdict_to_string', tmp_path)
    source, why = fp_m2c.draft(f['object'], 'dncp_trust_verdict_to_string', tmp_path / 'm2c', f['flags'])
    o = case.evaluate(source, 'm2c')
    receipt = json.loads((case.ck.work / 'm2c/check/receipt.json').read_bytes())
    assert o['exact'] and receipt['jump_tables']['equal'] and receipt['jump_tables']['words'] == 6


def test_candidate_with_other_data_is_still_refused(tmp_path):
    import fp_jumptables  # noqa: F401
    f, case = case_for('dncp_trust_verdict_to_string', tmp_path)
    o = case.evaluate('char *dncp_trust_verdict_to_string(int v) { return v ? "yes" : "no"; }\n', 'strings')
    receipt = json.loads((case.ck.work / 'strings/check/receipt.json').read_bytes())
    assert not o['linked'] and receipt['status'] == 'refused' and 'jump_tables' not in receipt
