"""Fresh panel v6: the untouched test for the learned move ranker.

  wsl: python panel_v6.py select|fixtures|baseline|inputs      (in that order)

panel_v4's stages with v6 paths and salt. Exclusions: everything panel_v5 excludes (all
earlier panels, v4, every TRAIN batch) plus v5s and its records (v5, v5r). Unlike v5,
units whose source text is not UTF-8 -- which the inherited compiler wrapper cannot hash --
are skipped during selection (only encodability is tested), so no post-hoc replacement and
no selector cascade can occur. v6 is never added to its own exclusions.
"""
from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path

import fp_env as env
import panel_v5 as v5

v4, rc, prior, old, check = v5.v4, v5.rc, v5.prior, v5.old, v5.check
HERE = env.HERE
OUT = HERE / 'panel/v6'
WORK = Path('/home/grant/decomp/experiments/failure-permuter-panel-v6')
SALT = 'gcc-failure-site-permuter-fresh-project-20261105-v6:'
V5_DIRS = (HERE / 'panel/v5', HERE / 'panel/v5r', HERE / 'panel/v5s')
SKIPPED = {'units_not_utf8': 0}

_v5_selections, _v5_content = v5.panel_selections, v5.prior_content


def panel_selections():
    base = [p for p in _v5_selections_unchecked()]
    extra = [d / 'selection.json' for d in V5_DIRS if (d / 'selection.json').exists()]
    check(not any(OUT in p.parents for p in base + extra), 'v6 must not exclude itself')
    return sorted(set(base) | set(extra))


def _v5_selections_unchecked():
    # panel_v5.panel_selections refuses any path under panel/v5*; v6 wants exactly those
    # added, so rebuild its list from the same parts without that self-check.
    return sorted(set(v5._base_selections()) | set(v5.earlier_selections()))


def prior_content():
    sources, bodies, identities, receipts, traces = _v5_content()
    for path in [d / 'fixtures.json' for d in V5_DIRS if (d / 'fixtures.json').exists()]:
        receipts[str(path.relative_to(env.CUR))] = old.hashed(path)
        for row in json.loads(path.read_bytes())['rows']:
            sources.add(row['source_sha256'])
            bodies.add(row['tokenized_body_sha256'])
            check(old.hashed(Path(row['object'])) == row['object_sha256'], 'Earlier fixture changed')
            for kind, value in prior.fingerprint_keys(Path(row['object']), row['function']).items():
                identities[kind].setdefault(value, set()).add(row['id'])
    return sources, bodies, identities, receipts, traces


_project_trace = old.project_trace


def project_trace(blob):
    unit, functions = _project_trace(blob)
    try:
        json.loads(gzip.decompress(blob))['source'].encode('utf-8')   # encodability only
    except UnicodeEncodeError:
        SKIPPED['units_not_utf8'] += 1
        return unit, []
    return unit, functions


rc.panel_selections, rc.prior_content = panel_selections, prior_content
v4.panel_selections, v4.OUT, v4.WORK, v4.SALT = panel_selections, OUT, WORK, SALT


def select():
    old.project_trace = project_trace
    try:
        v4.select()
    finally:
        old.project_trace = _project_trace
    old.write(OUT / 'utf8-skip.json', dict(SKIPPED, rule='units whose source is not UTF-8 skipped at selection; only encodability tested'))
    print('skipped non-UTF-8 units:', SKIPPED['units_not_utf8'], flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stage', choices=('select', 'fixtures', 'baseline', 'inputs'))
    stage = p.parse_args().stage
    select() if stage == 'select' else getattr(v4, stage)()
