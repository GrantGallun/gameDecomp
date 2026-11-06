"""Fresh panel v7: the untouched test for permuter v4's coverage families.

  wsl: python panel_v7.py select|fixtures|baseline|inputs

panel_v6's exclusions (every earlier panel, v4, v5 records, all TRAIN batches) plus v6
itself, its salt replaced, and the same selection-time skip of non-UTF-8 units.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import fp_env as env
import panel_v6 as v6

v4, rc, prior, old, check = v6.v4, v6.rc, v6.prior, v6.old, v6.check
HERE = env.HERE
OUT = HERE / 'panel/v7'
WORK = Path('/home/grant/decomp/experiments/failure-permuter-panel-v7')
SALT = 'gcc-failure-site-permuter-fresh-project-20261105-v7:'
V6 = v6.OUT

_v6_selections, _v6_content = v6.panel_selections, v6.prior_content


def panel_selections():
    out = sorted(set(_v6_selections()) | {V6 / 'selection.json'})
    check(not any(OUT in p.parents for p in out), 'v7 must not exclude itself')
    return out


def prior_content():
    sources, bodies, identities, receipts, traces = _v6_content()
    path = V6 / 'fixtures.json'
    receipts[str(path.relative_to(env.CUR))] = old.hashed(path)
    for row in json.loads(path.read_bytes())['rows']:
        sources.add(row['source_sha256'])
        bodies.add(row['tokenized_body_sha256'])
        check(old.hashed(Path(row['object'])) == row['object_sha256'], 'Earlier fixture changed')
        for kind, value in prior.fingerprint_keys(Path(row['object']), row['function']).items():
            identities[kind].setdefault(value, set()).add(row['id'])
    return sources, bodies, identities, receipts, traces


# panel_v6.panel_selections checks against its own OUT; v7 is a new OUT, so check here instead.
v6.OUT = OUT
rc.panel_selections, rc.prior_content = panel_selections, prior_content
v4.panel_selections, v4.OUT, v4.WORK, v4.SALT = panel_selections, OUT, WORK, SALT


def select():
    v6.SKIPPED['units_not_utf8'] = 0
    old.project_trace = v6.project_trace
    try:
        v4.select()
    finally:
        old.project_trace = v6._project_trace
    old.write(OUT / 'utf8-skip.json', dict(v6.SKIPPED, rule='units whose source is not UTF-8 skipped at selection; only encodability tested'))
    print('skipped non-UTF-8 units:', v6.SKIPPED['units_not_utf8'], flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stage', choices=('select', 'fixtures', 'baseline', 'inputs'))
    stage = p.parse_args().stage
    select() if stage == 'select' else getattr(v4, stage)()
