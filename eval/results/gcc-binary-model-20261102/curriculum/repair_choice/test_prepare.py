import copy
import hashlib
import unittest

from prepare import choice_order, build_prompts, accepted_indices, validate_input, common_admission, prepared_sequences


def example():
    source='int f(int x) { return x + 1; }\n'
    start=source.index('+')
    return dict(id='p:f:variant',project='p',function='f',flags=['-O2'],
                listing=['0 addiu $2,$4,2','1 jr $31','2 nop'],target_words=['24820002','03e00008','00000000'],
                before=dict(source=source,source_sha256=hashlib.sha256(source.encode()).hexdigest(),distance=1,code_hex='2482000103e0000800000000'),
                trace='line1 uid7 plus:SI => const_int 1',
                options=[dict(id='op',family='operator',start=start,end=start+1,before='+',after='-',line=1)])


class PreparationTests(unittest.TestCase):
    def test_prepared_scores_cannot_point_at_other_vocab_or_bypass_admission(self):
        from types import SimpleNamespace
        class Tokenizer:
            def __call__(self,text,**kw):return SimpleNamespace(input_ids=[ord(x) for x in text])
            def apply_chat_template(self,messages,**kw):return messages[0]['content']
        row=example();p,t=build_prompts(row)
        row.update(plain_prompt=p,trace_prompt=t,plain_tokens=len(p),trace_tokens=len(t),
                   plain_prompt_sha256=hashlib.sha256(p.encode()).hexdigest(),trace_prompt_sha256=hashlib.sha256(t.encode()).hexdigest(),
                   choice_ids=choice_order(row),choice_token_ids=[65,66],pair_length=max(len(p),len(t)),admitted=True)
        prepared_sequences(row,Tokenizer())
        for key,bad in [('choice_token_ids',[65,99]),('admitted',False),('pair_length',1),('plain_prompt_sha256','bad')]:
            changed=copy.deepcopy(row);changed[key]=bad
            with self.assertRaises(ValueError):prepared_sequences(changed,Tokenizer())

    def test_labels_and_metadata_cannot_change_prompts_or_order(self):
        row=example(); changed=copy.deepcopy(row)
        changed.update(best_ids=['op'],after={'source':'SECRET'},kind='synthetic_corruption')
        self.assertEqual(choice_order(row),choice_order(changed))
        self.assertEqual(build_prompts(row),build_prompts(changed))
        self.assertNotIn('SECRET',build_prompts(changed)[0])
        self.assertNotIn('synthetic_corruption',build_prompts(changed)[0])
        self.assertNotIn(row['id'],build_prompts(row)[0])

    def test_trace_is_only_prompt_difference_and_candidate_complete(self):
        row=example();plain,trace=build_prompts(row)
        self.assertTrue(trace.startswith(plain))
        self.assertIn(row['before']['source'],plain)
        self.assertIn(row['listing'][-1],plain)
        self.assertNotIn(row['trace'],plain)
        self.assertIn(row['trace'],trace)
        self.assertIn('KEEP',plain)

    def test_equivalent_targets_are_a_set_not_an_arbitrary_single_label(self):
        row=example();order=choice_order(row)
        self.assertEqual(accepted_indices(order,['KEEP','op']),list(range(2)))
        self.assertEqual(accepted_indices(order,['op']),[order.index('op')])
        with self.assertRaises(ValueError):accepted_indices(order,['missing'])
        with self.assertRaises(ValueError):accepted_indices(order,[])

    def test_source_span_and_teacher_field_refusal(self):
        row=example();validate_input(row)
        bad=copy.deepcopy(row);bad['options'][0]['before']='*'
        with self.assertRaises(ValueError):validate_input(bad)
        bad=copy.deepcopy(row);bad['target_source']='secret'
        with self.assertRaises(ValueError):validate_input(bad)
        bad=copy.deepcopy(row);bad['options'][0]['exact']=True
        with self.assertRaises(ValueError):validate_input(bad)

    def test_whole_input_common_admission_and_order_independence(self):
        self.assertTrue(common_admission(2,8192))
        self.assertFalse(common_admission(2,8193))
        row=example();row['options'].append(dict(row['options'][0],id='op2',after='*'))
        changed=copy.deepcopy(row);changed['options'].reverse()
        self.assertEqual(choice_order(row),choice_order(changed))
        self.assertEqual(len(choice_order(row)),3)


if __name__=='__main__':unittest.main()
