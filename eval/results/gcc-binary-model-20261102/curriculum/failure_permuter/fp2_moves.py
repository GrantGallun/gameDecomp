"""Permuter v2 moves: every v1 family (fp_moves, unchanged) plus long statement moves.

long_move  a statement on an implicated line moved 4..16 positions within its straight-line
           segment (v1 stops at 3; packet_handler-shaped residuals need about 13)

`order` (a list of family names, derived from TRAIN attempts only) sorts candidates by
family; within a family the site order of the diff is kept. With `shuffle_seed`, candidates
are shuffled deterministically instead -- the exploration mode used to collect unbiased
per-family statistics on TRAIN.
"""
from __future__ import annotations

import hashlib
import random

import fp_moves

LONG = [d for k in range(4, 17) for d in (-k, k)]


def long_moves(source, site_lines, window=1):
    lines, depth, kinds, segment = fp_moves.structure(source)
    n, out, targets = len(lines), [], []
    for s in site_lines:
        for k in range(s - window, s + window + 1):
            if 1 <= k <= n and k - 1 not in targets:
                targets.append(k - 1)
    for i in targets:
        if kinds[i] != 'stmt':
            continue
        members = [j for j in range(n) if segment[j] == segment[i]]
        pos = members.index(i)
        for d in LONG:
            q = pos + d
            if 0 <= q < len(members):
                order = members[:pos] + members[pos + 1:]
                order.insert(q, i)
                new = list(lines)
                for slot, j in zip(members, order):
                    new[slot] = lines[j]
                out.append(dict(family='long_move', detail=dict(line=i + 1, by=d), source='\n'.join(new)))
    return out


def arrange(cands, source, order=None, shuffle_seed=None):
    seen, unique = {source}, []
    for c in cands:
        if c['source'] not in seen:
            seen.add(c['source'])
            unique.append(c)
    if shuffle_seed is not None:
        rng = random.Random(hashlib.sha256((shuffle_seed + source).encode()).hexdigest())
        rng.shuffle(unique)
    elif order:
        rank = {f: i for i, f in enumerate(order)}
        unique.sort(key=lambda c: rank.get(c['family'], len(rank)))
    return unique


def moves(source, site_lines, frame=False, window=1, offset_branch_lines=()):
    return (fp_moves.moves(source, site_lines, frame=frame, window=window, offset_branch_lines=offset_branch_lines)
            + long_moves(source, site_lines, window))
