"""Shared paths and immutable artifact helpers for the bounded-choice test."""
import hashlib
import json
from pathlib import Path

HERE=Path(__file__).resolve().parent
CUR=HERE.parent
BASE=Path('/mnt/c/Users/grant/.cache/huggingface/hub/models--HuggingFaceTB--SmolLM2-360M-Instruct/snapshots/a10cc1512eabd3dde888204e902eca88bddb4951')
BASE_SHA='e6bffe7435d7ddc10fd3b9a9efd429dafbacb1cb17015fb5562664e7532bf86e'
RUN=Path.home()/'decomp/experiments/repair-choice-model-v1'
LIMIT=8192
LABELS='ABCDEFGHIJKLMNOPQ'
SEED=173


def sha(path):
    with Path(path).open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()


def text_sha(value):return hashlib.sha256(value.encode('utf8')).hexdigest()


def rows(path):return [json.loads(s) for s in Path(path).read_bytes().splitlines()]


def write_json(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('x',encoding='utf8') as f:json.dump(value,f,indent=2);f.write('\n')


def write_rows(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('x',encoding='utf8') as f:
        for r in value:f.write(json.dumps(r,ensure_ascii=True,separators=(',',':'))+'\n')


def append(path,value):
    with Path(path).open('a',encoding='utf8') as f:f.write(json.dumps(value,separators=(',',':'))+'\n')


def tokens(tok,prompt):
    frame=tok.apply_chat_template([dict(role='user',content=prompt)],tokenize=False,add_generation_prompt=True)
    result=tok(frame,add_special_tokens=False).input_ids
    if not isinstance(result,list) or not result or any(type(x)!=int for x in result):
        raise ValueError('Tokenizer did not return a token ID sequence')
    return result


def label_tokens(tok):
    result=[tok(x,add_special_tokens=False).input_ids for x in LABELS]
    if any(len(x)!=1 for x in result) or len({x[0] for x in result})!=len(LABELS):
        raise ValueError('Choice labels are not distinct single tokens')
    return [x[0] for x in result]
