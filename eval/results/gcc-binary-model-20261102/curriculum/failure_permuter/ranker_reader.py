"""The `reader` arm: SmolLM2-360M-Instruct fine-tuned to score a move from its text window.

  wsl: python ranker_reader.py FOLD      -> results/ranker/reader-fold{FOLD}.jsonl (+ .receipt.json)

Trains on the other two folds only (disjoint by function), one pass, full weights, FP32
master weights with BF16 autocast, positive-class weight = negatives/positives, score =
linear head on the last token's hidden state. Shares the GPU guards of repair_choice/model.py
(7,936 MiB cap, 3,072 MiB free-memory reserve, base checkpoint hash). No model is saved.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time

os.environ.update(HF_HUB_OFFLINE='1', TOKENIZERS_PARALLELISM='false')
import torch  # noqa: E402

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'repair_choice'))
from common import BASE, BASE_SHA, sha  # noqa: E402

OUT = HERE / 'results/ranker'
MIB = 2 ** 20
MAXLEN, BATCH, LR, SEED = 512, 16, 2e-5, 7
PROMPT = 'Compiled-C repair move. Does this edit bring the compiled function closer to the target bytes?\n'


def guard():
    if torch.cuda.mem_get_info()[0] < 3072 * MIB:
        raise RuntimeError('Shared GPU reserve')


def main(fold):
    torch.manual_seed(SEED)
    if sha(BASE / 'model.safetensors') != BASE_SHA:
        raise ValueError('Base checkpoint drift')
    torch.cuda.set_per_process_memory_fraction(7936 * MIB / torch.cuda.get_device_properties(0).total_memory)
    guard()
    from transformers import AutoModelForCausalLM, AutoTokenizer
    tok = AutoTokenizer.from_pretrained(BASE, local_files_only=True)
    data = [json.loads(x) for x in (OUT / 'data.jsonl').read_bytes().splitlines()]
    for i, r in enumerate(data):
        r['i'] = i
        r['ids'] = tok(PROMPT + r['window'], add_special_tokens=False, truncation=True, max_length=MAXLEN).input_ids
    train = [r for r in data if r['fold'] != fold]
    test = [r for r in data if r['fold'] == fold]
    pos = sum(r['improved'] for r in train)
    pos_weight = torch.tensor((len(train) - pos) / pos, device='cuda')
    m = AutoModelForCausalLM.from_pretrained(BASE, local_files_only=True, dtype=torch.float32,
                                             attn_implementation='sdpa', device_map={'': 'cuda:0'})
    m.config.use_cache = False
    m.gradient_checkpointing_enable(gradient_checkpointing_kwargs={'use_reentrant': False})
    head = torch.nn.Linear(m.config.hidden_size, 1, device='cuda')
    torch.nn.init.zeros_(head.weight)
    torch.nn.init.zeros_(head.bias)
    params = list(m.parameters()) + list(head.parameters())
    opt = torch.optim.AdamW(params, lr=LR, weight_decay=0.01, fused=True)

    def scores(batch):
        width = max(len(r['ids']) for r in batch)
        ids = torch.full((len(batch), width), tok.eos_token_id, device='cuda')
        mask = torch.zeros_like(ids)
        for j, r in enumerate(batch):
            ids[j, :len(r['ids'])] = torch.tensor(r['ids'], device='cuda')
            mask[j, :len(r['ids'])] = 1
        with torch.autocast('cuda', dtype=torch.bfloat16):
            h = m.model(input_ids=ids, attention_mask=mask, use_cache=False).last_hidden_state
        last = torch.stack([h[j, len(r['ids']) - 1] for j, r in enumerate(batch)]).float()
        return head(last).squeeze(-1)

    g = torch.Generator().manual_seed(SEED + fold)
    order = [train[j] for j in torch.randperm(len(train), generator=g).tolist()]
    steps, started = math.ceil(len(order) / BATCH), time.monotonic()
    m.train()
    warm = max(1, int(0.05 * steps))
    for s in range(steps):
        guard()
        batch = order[s * BATCH:(s + 1) * BATCH]
        for group in opt.param_groups:
            group['lr'] = LR * min(1, (s + 1) / warm) * (0.5 * (1 + math.cos(math.pi * s / steps)) if s >= warm else 1)
        y = torch.tensor([float(r['improved']) for r in batch], device='cuda')
        loss = torch.nn.functional.binary_cross_entropy_with_logits(scores(batch), y, pos_weight=pos_weight)
        opt.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(params, 1.0)
        opt.step()
        if s % 100 == 0:
            print(f'fold {fold} step {s}/{steps} loss {loss.item():.4f} {time.monotonic() - started:.0f}s', flush=True)
    m.eval()
    out = OUT / f'reader-fold{fold}.jsonl'
    with torch.no_grad(), out.open('x') as f:
        for s in range(0, len(test), 32):
            batch = test[s:s + 32]
            for r, v in zip(batch, scores(batch).tolist()):
                f.write(json.dumps(dict(i=r['i'], score=v)) + '\n')
    (OUT / f'reader-fold{fold}.receipt.json').write_text(json.dumps(dict(fold=fold, train_rows=len(train), test_rows=len(test),
        positives=pos, steps=steps, batch=BATCH, lr=LR, maxlen=MAXLEN, seed=SEED, base_sha256=BASE_SHA,
        data_sha256=sha(OUT / 'data.jsonl'), code_sha256=sha(Path(__file__)), seconds=time.monotonic() - started,
        peak_mib=torch.cuda.max_memory_reserved() / MIB), indent=1))
    print('fold', fold, 'done', flush=True)


if __name__ == '__main__':
    main(int(sys.argv[1]))
