"""Fit and apply the feature ranker (logistic regression) as a saved JSON model.

  wsl: python ranker_fit.py --exclude-fold K   -> results/ranker/features-not{K}.json
       python ranker_fit.py                    -> results/ranker/features-all.json

Same objective as ranker_cv.feature_scores (standardized features, positive weight
negatives/positives, L2 1e-3, Adam 0.05 x 800 full-batch steps); the test checks that
the saved model reproduces ranker_cv's held-out scores.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / 'results/ranker'


def fit(train):
    import ranker_cv
    import torch
    names = sorted(train[0]['x'])
    X = torch.tensor([[r['x'][n] for n in names] for r in train], dtype=torch.float64)
    mu, sd = X.mean(0), X.std(0).clamp_min(1e-6)
    scores, _ = ranker_cv.feature_scores(train, train[:1])
    # Re-run the identical optimisation to read out the parameters (ranker_cv returns scores only).
    Xn = (X - mu) / sd
    Y = torch.tensor([float(r['improved']) for r in train], dtype=torch.float64)
    w = torch.zeros(Xn.shape[1], dtype=torch.float64, requires_grad=True)
    b = torch.zeros(1, dtype=torch.float64, requires_grad=True)
    pos = Y.mean()
    weight = torch.where(Y > 0, (1 - pos) / pos, torch.ones_like(Y))
    opt = torch.optim.Adam([w, b], lr=0.05)
    for _ in range(800):
        opt.zero_grad()
        loss = torch.nn.functional.binary_cross_entropy_with_logits(Xn @ w + b, Y, weight=weight) + 1e-3 * (w * w).sum()
        loss.backward()
        opt.step()
    model = dict(names=names, mu=mu.tolist(), sd=sd.tolist(), w=w.detach().tolist(), b=float(b.detach()[0]))
    check = score(model, train[0]['x'])
    if abs(check - scores[0]) > 1e-6:
        raise ValueError('Saved model does not reproduce ranker_cv scores')
    return model


def score(model, x):
    return sum(((x[n] - m) / s) * w for n, m, s, w in zip(model['names'], model['mu'], model['sd'], model['w'])) + model['b']


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--exclude-fold', type=int)
    a = p.parse_args()
    data = [json.loads(x) for x in (OUT / 'data.jsonl').read_bytes().splitlines()]
    train = [r for r in data if a.exclude_fold is None or r['fold'] != a.exclude_fold]
    model = fit(train)
    model.update(exclude_fold=a.exclude_fold, rows=len(train), data_sha256=hashlib.sha256((OUT / 'data.jsonl').read_bytes()).hexdigest())
    name = 'features-all.json' if a.exclude_fold is None else f'features-not{a.exclude_fold}.json'
    (OUT / name).write_text(json.dumps(model, indent=1))
    print(name, 'rows', len(train))


if __name__ == '__main__':
    main()
