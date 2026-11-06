import importlib.util
from pathlib import Path
import pytest
import shutil

HERE = Path(__file__).resolve().parent


def api():
    p = HERE/'collect.py'
    assert p.exists(), 'collector missing'
    s = importlib.util.spec_from_file_location('choice_collect',p)
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


@pytest.mark.parametrize('left,right,want',[(b'',b'abc',3),(b'abc',b'',3),(b'abc',b'axc',1),(b'abcd',b'bcd',1),(b'kitten',b'sitting',3),(b'aaaa',b'aa',2)])
def test_exact_distance_handles_insertions_substitutions_and_deletions(left,right,want):
    assert api().distance(left,right) == want


def test_best_set_preserves_all_ties_and_excludes_failed_compiles():
    m = api()
    grades = [dict(id='KEEP',linked=True,strict_exact=False,word_distance=2,byte_distance=3),
              dict(id='a',linked=True,strict_exact=False,word_distance=1,byte_distance=4),
              dict(id='b',linked=True,strict_exact=False,word_distance=1,byte_distance=4),
              dict(id='c',linked=False,strict_exact=False,word_distance=0,byte_distance=0)]
    assert m.label_set(grades) == dict(best_ids=['a','b'],exact_ids=[],best_distance=[1,4])


def test_full_project_split_is_independent_of_variant_counts():
    m=api()
    rows=[dict(project='p'+str(i)) for i in range(100)]
    p=m.partitions(rows)
    assert len(p)==100 and sum(v=='calibration' for v in p.values())==16
    assert m.partitions(rows+[rows[3]]*17)==p


@pytest.mark.skipif(shutil.which('mips-linux-gnu-objdump') is None,reason='MIPS binary listing is verified in WSL')
def test_source_free_row_drops_training_answer_and_keeps_binary_facts():
    m=api()
    bank=dict(id='x',project='p',function='f',flags=['-O2'],facts={'words':['00000000'],'relocs':[]},
              reference_elf='/native/reference.elf',context_sha256='r',after={'source':'SECRET'})
    before=dict(source='int f(void) { return 1; }',source_sha256='c',directory='/native/c')
    row=m.input_row(bank,'x-1','train',before,[])
    assert 'after' not in row and 'SECRET' not in str(row)
    assert row['facts']==bank['facts'] and row['before']==before
    assert row['listing']==['0 sll $0,$0,0x0']


def test_real_local_row_authenticates_its_own_seed_instead_of_bank_choice():
    m=api()
    p=HERE.parent/'miss_repair/actions/minimized/local/verified-patches.jsonl'
    import json
    patches=[json.loads(s) for s in p.read_text().splitlines()]
    bank={r['id']:r for r in map(json.loads,(HERE.parent/'miss_repair/bank/rows.jsonl').read_text().splitlines())}
    different=next(p for p in patches if p['before']!=bank[p['id']]['before']['source'])
    assert m.validate_real(different,bank[different['id']])==different['before']
    with pytest.raises(ValueError):
        m.validate_real(dict(different,before=different['before']+' '),bank[different['id']])
