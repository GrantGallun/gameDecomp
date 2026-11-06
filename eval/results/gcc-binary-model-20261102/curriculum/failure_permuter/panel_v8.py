"""Fresh panel v8: the untouched test of budget (300 vs 1,000) x families (v1 vs v4).

  wsl: python panel_v8.py select|fixtures|baseline|inputs

panel_v7's exclusions (every earlier panel and all TRAIN batches) plus v7 itself, a new salt,
and the same selection-time skip of non-UTF-8 units.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import fp_env as env
import panel_v7 as v7

v6, v4, rc, prior, old, check = v7.v6, v7.v4, v7.rc, v7.prior, v7.old, v7.check
HERE = env.HERE
OUT = HERE / 'panel/v8'
WORK = Path('/home/grant/decomp/experiments/failure-permuter-panel-v8')
SALT = 'gcc-failure-site-permuter-fresh-project-20261105-v8:'
V7 = v7.OUT

_v7_selections, _v7_content = v7.panel_selections, v7.prior_content


def panel_selections():
    out = sorted(set(_v7_selections_unchecked()) | {V7 / 'selection.json'})
    check(not any(OUT in p.parents for p in out), 'v8 must not exclude itself')
    return out


def _v7_selections_unchecked():
    return sorted(set(v7._v6_selections()) | {v7.V6 / 'selection.json'})


def prior_content():
    sources, bodies, identities, receipts, traces = _v7_content()
    path = V7 / 'fixtures.json'
    receipts[str(path.relative_to(env.CUR))] = old.hashed(path)
    for row in json.loads(path.read_bytes())['rows']:
        sources.add(row['source_sha256'])
        bodies.add(row['tokenized_body_sha256'])
        check(old.hashed(Path(row['object'])) == row['object_sha256'], 'Earlier fixture changed')
        for kind, value in prior.fingerprint_keys(Path(row['object']), row['function']).items():
            identities[kind].setdefault(value, set()).add(row['id'])
    return sources, bodies, identities, receipts, traces


v6.OUT = v7.OUT = OUT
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
