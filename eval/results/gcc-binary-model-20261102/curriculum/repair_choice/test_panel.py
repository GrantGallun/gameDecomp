"""Focused evaluator guards: source boundary and distinct compile accounting."""
import unittest

from grade_panel import budget_choices, classify, best_ids, score_ranking, gate, summarize_scores


class BudgetTests(unittest.TestCase):
    def test_primary_keep_is_abstention(self):
        hashes = {'KEEP':'base','a':'one','b':'two'}
        self.assertEqual(budget_choices(['KEEP','a','b'], hashes, 1), ['KEEP'])

    def test_multichoice_budget_skips_keep_and_duplicate_source(self):
        hashes = {'KEEP':'base','a':'one','alias':'one','b':'two','noop':'base','c':'three'}
        ranked = ['KEEP','a','alias','b','noop','c']
        self.assertEqual(budget_choices(ranked, hashes, 2), ['KEEP','a','b'])

    def test_invalid_outcomes_are_not_zero_distance(self):
        failure = dict(linked=False, comparison=None, strict_exact=False)
        keep = dict(linked=True, comparison=dict(word_distance=3,byte_distance=5), strict_exact=False)
        self.assertGreater(classify(failure), classify(keep))

    def test_equally_best_options_are_all_accepted(self):
        outcome = lambda w,b: dict(linked=True, comparison=dict(word_distance=w,byte_distance=b), strict_exact=w==0 and b==0)
        grades = {'KEEP':outcome(3,7),'a':outcome(1,2),'b':outcome(1,2),'c':outcome(1,3)}
        self.assertEqual(best_ids(grades), ['a','b'])

    def test_failed_top1_counts_compile_and_does_not_fall_through(self):
        keep = dict(compiled=True,linked=True,strict_exact=False,comparison=dict(word_distance=3,byte_distance=5),reused_baseline=True)
        failure = dict(compiled=False,linked=False,strict_exact=False,comparison=None)
        exact = dict(compiled=True,linked=True,strict_exact=True,comparison=dict(word_distance=0,byte_distance=0))
        result = score_ranking(['bad','good','KEEP'], {'KEEP':keep,'bad':failure,'good':exact}, {'KEEP':'k','bad':'b','good':'g'}, 1)
        self.assertEqual(result['considered'], ['bad'])
        self.assertEqual(result['selected_compiler_starts'], 1)
        self.assertEqual(result['accepted_id'], 'KEEP')
        self.assertFalse(result['strict_exact'])
        summary = summarize_scores([result],10)
        self.assertEqual(summary['own_comparable']['n'],0)
        self.assertIsNone(summary['mean_best_tested_word_regret'])

    def test_gate_requires_all_four_prediction_arms_before_opening_labels(self):
        with self.assertRaisesRegex(ValueError, 'four'):
            gate(None, {'plain':None,'trace':None})

    def test_duplicate_mask_ignores_relocated_bits_and_alignment_nops(self):
        from freeze_panel import masked_trimmed_key
        first = dict(words=['3c020001','24421234','03e00008','00000000'],relocs=[[0,'R_MIPS_HI16','x'],[1,'R_MIPS_LO16','x']])
        second = dict(words=['3c020002','24425678','03e00008','00000000','00000000'],relocs=[[0,'R_MIPS_HI16','y'],[1,'R_MIPS_LO16','y']])
        self.assertEqual(masked_trimmed_key(first),masked_trimmed_key(second))
        second['words'][0] = '3c030002'
        self.assertNotEqual(masked_trimmed_key(first),masked_trimmed_key(second))

    def test_secondary_byte_delta_is_not_mislabeled_nonnegative_regret(self):
        outcome = lambda w,b:dict(compiled=True,linked=True,strict_exact=False,comparison=dict(word_distance=w,byte_distance=b))
        outcomes = {'KEEP':outcome(3,12),'best':outcome(1,10),'picked':outcome(2,2)}
        result = score_ranking(['picked','best','KEEP'],outcomes,{'KEEP':'k','best':'b','picked':'p'},1)
        self.assertEqual(result['regret_words'],1)
        self.assertEqual(result['byte_delta_from_word_best'],-8)
        self.assertIsNone(result['regret_bytes'])


if __name__ == '__main__': unittest.main()
