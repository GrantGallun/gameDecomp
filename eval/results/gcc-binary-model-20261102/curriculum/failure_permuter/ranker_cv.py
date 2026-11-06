"""Offline grouped CV of move rankers on the TRAIN exploration (folds disjoint by function).

  wsl: python ranker_cv.py            -> results/ranker/cv.json

Arms: prior (family rate), features (logistic regression), reader (360M scores, read from
results/ranker/reader-fold{k}.jsonl when present), random (analytic). For each held-out state
the scorer orders that state's tried candidates (the shuffle makes them a uniform sample of
its candidates); ties break by a fixed hash. Metric and selection rule: protocol.json.
"""
from __future__ import annotations

from collections import defaultdict
import hashlib
import json
from math import comb
from pathlib import Path

import torch

HERE = Path(__file__).resolve().parent
OUT = HERE / 'results/ranker'
KS = (10, 20)


def load():
    data = [json.loads(x) for x in (OUT / 'data.jsonl').read_bytes().splitlines()]
    for i, r in enumerate(data):
        r['i'] = i
        r['tie'] = hashlib.sha256(f"{r['state']}:{i}".encode()).hexdigest()
    return data


def prior_scores(train, test):
    tried, imp = defaultdict(int), defaultdict(int)
    for r in train:
        tried[r['family']] += 1
        imp[r['family']] += r['improved']
    return [(imp[r['family']] + 1) / (tried[r['family']] + 2) for r in test]


def feature_scores(train, test, l2=1e-3, steps=800):
    names = sorted(train[0]['x'])
    X = torch.tensor([[r['x'][n] for n in names] for r in train], dtype=torch.float64)
    Y = torch.tensor([float(r['improved']) for r in train], dtype=torch.float64)
    mu, sd = X.mean(0), X.std(0).clamp_min(1e-6)
    X = (X - mu) / sd
    w = torch.zeros(X.shape[1], dtype=torch.float64, requires_grad=True)
    b = torch.zeros(1, dtype=torch.float64, requires_grad=True)
    pos = Y.mean()
    weight = torch.where(Y > 0, (1 - pos) / pos, torch.ones_like(Y))
    opt = torch.optim.Adam([w, b], lr=0.05)
    for _ in range(steps):
        opt.zero_grad()
        loss = torch.nn.functional.binary_cross_entropy_with_logits(X @ w + b, Y, weight=weight) + l2 * (w * w).sum()
        loss.backward()
        opt.step()
    T = (torch.tensor([[r['x'][n] for n in names] for r in test], dtype=torch.float64) - mu) / sd
    with torch.no_grad():
        return (T @ w + b).tolist(), dict(zip(names, [round(v, 3) for v in w.detach().tolist()]))


def evaluate(test, scores):
    states = defaultdict(list)
    for r, s in zip(test, scores):
        states[r['state']].append((s, r))
    out = dict(informative=0, **{f'first_in_top{k}': 0 for k in KS}, norm_rank=0.0, captured20=0, positives=0)
    for items in states.values():
        items.sort(key=lambda t: (-t[0], t[1]['tie']))
        labels = [t[1]['improved'] for t in items]
        if not any(labels):
            continue
        out['informative'] += 1
        first = labels.index(True) + 1
        for k in KS:
            out[f'first_in_top{k}'] += first <= k
        out['norm_rank'] += (first - 1) / max(1, len(labels) - 1)
        out['captured20'] += sum(labels[:20])
        out['positives'] += sum(labels)
    out['norm_rank'] = round(out['norm_rank'] / max(1, out['informative']), 4)
    return out


def random_expectation(test):
    states = defaultdict(list)
    for r in test:
        states[r['state']].append(r['improved'])
    out = dict(informative=0, **{f'first_in_top{k}': 0.0 for k in KS}, norm_rank=0.0, captured20=0.0, positives=0)
    for labels in states.values():
        n, p = len(labels), sum(labels)
        if not p:
            continue
        out['informative'] += 1
        for k in KS:
            out[f'first_in_top{k}'] += 1 - (comb(n - p, k) / comb(n, k) if k <= n - p else 0)
        out['norm_rank'] += ((n + 1) / (p + 1) - 1) / max(1, n - 1)
        out['captured20'] += p * min(20, n) / n
        out['positives'] += p
    for k in list(out):
        if isinstance(out[k], float):
            out[k] = round(out[k], 3)
    out['norm_rank'] = round(out['norm_rank'] / max(1, out['informative']), 4)
    return out


def auc(test, scores):
    pairs = sorted(zip(scores, [r['improved'] for r in test]), key=lambda t: t[0])
    ranks, i = [0.0] * len(pairs), 0
    while i < len(pairs):
        j = i
        while j + 1 < len(pairs) and pairs[j + 1][0] == pairs[i][0]:
            j += 1
        for k in range(i, j + 1):
            ranks[k] = (i + j) / 2 + 1
        i = j + 1
    pos = [rk for rk, (_, y) in zip(ranks, pairs) if y]
    n1, n0 = len(pos), len(pairs) - len(pos)
    return round((sum(pos) - n1 * (n1 + 1) / 2) / (n1 * n0), 4) if n1 and n0 else None


def main():
    data = load()
    result = dict(folds={}, totals={})
    for k in range(3):
        train = [r for r in data if r['fold'] != k]
        test = [r for r in data if r['fold'] == k]
        arms = {'prior': prior_scores(train, test)}
        arms['features'], weights = feature_scores(train, test)
        reader = OUT / f'reader-fold{k}.jsonl'
        if reader.exists():
            scored = {json.loads(x)['i']: json.loads(x)['score'] for x in reader.read_bytes().splitlines()}
            if set(scored) == {r['i'] for r in test}:
                arms['reader'] = [scored[r['i']] for r in test]
        fold = {name: dict(evaluate(test, s), auc=auc(test, s)) for name, s in arms.items()}
        fold['random'] = random_expectation(test)
        fold['feature_weights'] = weights
        result['folds'][k] = fold
    for name in ('prior', 'features', 'reader', 'random'):
        if all(name in result['folds'][k] for k in range(3)):
            t = {m: sum(result['folds'][k][name][m] for k in range(3)) for m in ('informative', 'first_in_top10', 'first_in_top20', 'captured20', 'positives')}
            t['folds_beating_prior_top20'] = sum(result['folds'][k][name]['first_in_top20'] > result['folds'][k]['prior']['first_in_top20'] for k in range(3)) if name != 'prior' else None
            result['totals'][name] = t
    (OUT / 'cv.json').write_text(json.dumps(result, indent=1))
    for name, t in result['totals'].items():
        print(f"{name:9}", {k: (round(v, 1) if isinstance(v, float) else v) for k, v in t.items()})
    for k in range(3):
        print('fold', k, {n: (result['folds'][k][n]['first_in_top20'], result['folds'][k][n].get('auc'), result['folds'][k][n]['norm_rank']) for n in result['folds'][k] if n != 'feature_weights'})


if __name__ == '__main__':
    main()
