import math
import unittest

from predict import ranking, selected_source


class PredictionTests(unittest.TestCase):
    def test_ranking_is_complete_and_stable_without_labels(self):
        self.assertEqual(ranking([1.,3.,3.],['x','KEEP','y']),['KEEP','y','x'])
        with self.assertRaises(ValueError):ranking([float('nan')],['KEEP'])
        with self.assertRaises(ValueError):ranking([1.],['KEEP','x'])

    def test_selection_preserves_prefix_and_suffix_exactly(self):
        source='int f(void) { /* protected */ return 1; }\n'
        start=source.index('1;')
        row=dict(before={'source':source},options=[dict(id='n',family='literal',start=start,end=start+1,before='1',after='2',line=1)])
        self.assertEqual(selected_source(row,'KEEP'),source)
        self.assertEqual(selected_source(row,'n'),source[:start]+'2'+source[start+1:])
        with self.assertRaises(ValueError):selected_source(row,'missing')


if __name__=='__main__':unittest.main()
