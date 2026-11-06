from types import SimpleNamespace
import unittest
from common import tokens,BASE


class TokenTests(unittest.TestCase):
    def test_structured_chat_template_result_is_not_treated_as_token_sequence(self):
        class Tokenizer:
            def apply_chat_template(self,messages,tokenize,add_generation_prompt):
                return {'input_ids':[11,12,13]} if tokenize else 'framed text'
            def __call__(self,frame,add_special_tokens):
                assert frame=='framed text' and add_special_tokens is False
                return SimpleNamespace(input_ids=[11,12,13])
        self.assertEqual(tokens(Tokenizer(),'hello'),[11,12,13])

    def test_installed_tokenizer_returns_actual_ids_and_count(self):
        from transformers import AutoTokenizer
        tok=AutoTokenizer.from_pretrained(BASE,local_files_only=True)
        result=tokens(tok,'Choose A or B for the local C repair.')
        self.assertIsInstance(result,list)
        self.assertGreater(len(result),10)
        self.assertTrue(all(type(x)==int for x in result))


if __name__=='__main__':unittest.main()
