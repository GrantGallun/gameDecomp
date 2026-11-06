import importlib.util
import math
from pathlib import Path
import pytest

HERE=Path(__file__).resolve().parent


def api():
    path=HERE/'fitting_diagnostic.py'
    assert path.exists(), 'fitting diagnostic missing'
    spec=importlib.util.spec_from_file_location('choice_fitting_diagnostic',path)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
    return mod


def test_source_free_selection_uses_raw_inputs_not_supervised_prepared_rows():
    m=api()
    raw=[dict(id='a',project='p',partition='train',before={'source':'candidate'},options=[]),
         dict(id='b',project='q',partition='calibration',before={'source':'cal'},options=[]),
         dict(id='c',project='r',partition='train',before={'source':'long'},options=[])]
    prepared=[dict(r,admitted=r['id']!='c',positive_indices=[0],exact_indices=[0]) for r in raw]
    selected=m.select_fitting(raw,prepared)
    assert selected==[raw[0]]
    assert 'positive_indices' not in selected[0] and 'exact_indices' not in selected[0]
    with pytest.raises(ValueError):
        m.select_fitting([dict(raw[0],answer='secret'),*raw[1:]],prepared)


def fixture(bad=False):
    row=dict(id='a',project='p',function='f',choice_ids=['KEEP','x','y'])
    outcomes=[dict(id='KEEP',compiled=True,linked=True,strict_exact=False,word_distance=2,byte_distance=3),
              dict(id='x',compiled=True,linked=True,strict_exact=True,word_distance=0,byte_distance=0),
              dict(id='y',compiled=not bad,linked=not bad,strict_exact=not bad,
                   word_distance=None if bad else 0,byte_distance=None if bad else 0)]
    label=dict(id='a',kind='synthetic_corruption',best_ids=['x'] if bad else ['x','y'],
               exact_ids=['x'] if bad else ['x','y'],outcomes=outcomes)
    prediction=dict(id='a',status='selected',choice_ids=row['choice_ids'],selected_id='y',ranking=['y','x','KEEP'],
                    scores=[math.log(.1),math.log(.2),math.log(.7)],probabilities=[.1,.2,.7])
    return row,label,prediction


def test_scoring_accepts_multiple_best_and_computes_mass_loss_and_regret():
    m=api();case=m.score_case(*fixture())
    assert case['best_correct'] and case['exact_correct'] and case['nonKEEP_required']
    assert case['accepted_set_nll']==pytest.approx(-math.log(.9))
    assert case['uniform_accepted_set_nll']==pytest.approx(math.log(1.5))
    assert case['word_regret']==0 and case['KEEP']['word_regret']==2
    assert case['uniform']['best_accuracy']==pytest.approx(2/3)


def test_noncompiling_selection_remains_a_failure_with_unknown_regret():
    m=api();case=m.score_case(*fixture(bad=True))
    assert not case['best_correct'] and not case['exact_correct'] and not case['linked']
    assert case['word_regret'] is None
    assert case['uniform']['invalid_probability']==pytest.approx(1/3)
    summary=m.summarize([m.score_case(*fixture()),case])
    assert summary['n']==2 and summary['best_accuracy']==.5 and summary['invalid']==1
    assert summary['regret']['comparable']==1 and summary['regret']['mean_word_regret']==0


def test_scores_cannot_be_joined_to_a_different_ranking_or_identity():
    m=api();row,label,pred=fixture()
    with pytest.raises(ValueError):m.score_case(row,label,dict(pred,id='other'))
    with pytest.raises(ValueError):m.score_case(row,label,dict(pred,selected_id='x'))
    with pytest.raises(ValueError):m.score_case(row,label,dict(pred,scores=[float('nan'),0,1]))
