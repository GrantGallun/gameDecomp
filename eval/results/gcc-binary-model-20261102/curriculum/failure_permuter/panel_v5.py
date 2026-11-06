"""Fresh panel v5: the untouched test for permuter v2 against v1 and the blind pool.

  wsl: python panel_v5.py select|fixtures|baseline|inputs      (in that order)

Runs panel_v4's own stages with v5 paths and salt. Exclusions are v4's plus fresh panel v4
itself and every TRAIN batch the v2 order was learned from (train/ round 1 and train-r2/),
so no function the order saw can reappear here. v5 is never added to its own exclusions.
"""
from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path

import fp_env as env
import panel_v4 as v4

rc, prior, old, check = v4.rc, v4.prior, v4.old, v4.check
HERE = env.HERE
# Attempt 1 (panel/v5) froze 32 rows, then its fixtures stage failed on a unit whose source
# is not UTF-8 (the inherited compiler wrapper hashes source.encode() strictly). As in v3's
# collision replacement, `revise` excludes only the unusable rows' projects and keys and
# re-runs the same salted selection into panel/v5r before any candidate or permuter outcome;
# every other identity must survive. All later stages use v5r.
# panel/v5r (kept as a record) also excluded the rejected row's binary keys; two of those are
# coarse template/layout keys shared by two unrelated functions, which were dropped too and
# broke the every-other-identity-survives rule. An encoding reject is not a duplicate, so
# only its project is excluded; the final panel is panel/v5s.
ATTEMPT1 = HERE / 'panel/v5'
OUT = HERE / 'panel/v5s'
WORK = Path('/home/grant/decomp/experiments/failure-permuter-panel-v5s')
SALT = 'gcc-failure-site-permuter-fresh-project-20261105-v5:'
V4_OUT = v4.OUT
TRAIN_DIRS = (HERE / 'train', HERE / 'train-r2')

_base_selections, _base_content = v4.panel_selections, v4.prior_content


def earlier_selections():
    return [V4_OUT / 'selection.json'] + sorted(p for d in TRAIN_DIRS for p in d.glob('b[0-9][0-9]/selection.json'))


def panel_selections():
    extra = earlier_selections()
    check(not any(OUT in p.parents or ATTEMPT1 in p.parents or (HERE / 'panel/v5r') in p.parents for p in extra),
          'v5 must not exclude itself')
    return sorted(set(_base_selections()) | set(extra))


def prior_content():
    sources, bodies, identities, receipts, traces = _base_content()
    fixtures = [V4_OUT / 'fixtures.json'] + sorted(p for d in TRAIN_DIRS for p in d.glob('b[0-9][0-9]/fixtures.json'))
    for path in fixtures:
        receipts[str(path.relative_to(env.CUR))] = old.hashed(path)
        for row in json.loads(path.read_bytes())['rows']:
            sources.add(row['source_sha256'])
            bodies.add(row['tokenized_body_sha256'])
            check(old.hashed(Path(row['object'])) == row['object_sha256'], 'Earlier fixture changed')
            for kind, value in prior.fingerprint_keys(Path(row['object']), row['function']).items():
                identities[kind].setdefault(value, set()).add(row['id'])
    return sources, bodies, identities, receipts, traces


# v4's stage functions read these module globals; point them at v5.
rc.panel_selections, rc.prior_content = panel_selections, prior_content
v4.panel_selections, v4.OUT, v4.WORK, v4.SALT = panel_selections, OUT, WORK, SALT

def revise():
    """Replace attempt-1 rows whose unit source is not UTF-8; nothing else may change."""
    first = json.loads((ATTEMPT1 / 'selection.json').read_bytes())['rows']
    bad = []
    for r in first:
        unit = json.loads(gzip.decompress((old.TRACES / (r['id'].partition(':')[0] + '.json.gz')).read_bytes()))
        try:
            unit['source'].encode('utf-8')     # the only property read: encodability
        except UnicodeEncodeError:
            bad.append(r)
    check(bad, 'Attempt 1 has no unusable rows; nothing to revise')
    inherited = rc.prior_data

    def expanded():
        projects, keys, history, aliases = inherited()
        for r in bad:   # project only: the reject is unusable text, not duplicate content
            projects.add(r['project'].casefold())
            aliases.add(rc.project_alias(r['project']))
        history['failure_permuter/v5_attempt1_encoding_rejection'] = dict(
            selection_sha256=old.hashed(ATTEMPT1 / 'selection.json'), rejected_ids=[r['id'] for r in bad])
        return projects, keys, history, aliases

    if not (OUT / 'selection.json').exists():
        rc.prior_data = expanded
        try:
            v4.select()
        finally:
            rc.prior_data = inherited
    final = json.loads((OUT / 'selection.json').read_bytes())['rows']
    for r in final:
        unit = json.loads(gzip.decompress((old.TRACES / (r['id'].partition(':')[0] + '.json.gz')).read_bytes()))
        unit['source'].encode('utf-8')         # raises if the revised panel is still unusable
    first_ids, final_ids, bad_ids = {r['id'] for r in first}, {r['id'] for r in final}, {r['id'] for r in bad}
    check(not bad_ids & final_ids, 'Rejected row still selected')
    # The inherited take() allows one function per project and no shared key across the panel,
    # so one replacement can displace others. That cascade is the selector's own deterministic
    # output for this exclusion set (no outcome is involved); it is recorded, not hidden.
    old.write(OUT / 'revision.json', dict(attempt1_selection_sha256=old.hashed(ATTEMPT1 / 'selection.json'),
        rejected=[dict(id=r['id'], function=r['function'], project=r['project'], reason='unit source not UTF-8') for r in bad],
        retained=len(first_ids & final_ids), displaced_by_cascade=sorted(first_ids - final_ids - bad_ids),
        added=sorted(final_ids - first_ids),
        cascade='one-function-per-project and no-shared-key constraints of the inherited take()',
        superseded_attempt='panel/v5r also excluded the reject\'s binary keys; kept as a record, not used',
        source_text_read='only to test UTF-8 encodability, which the fixtures stage reads anyway',
        candidate_or_permuter_outcomes_seen=0))
    print('v5s: rejected', [r['function'] for r in bad], 'retained', len(first_ids & final_ids),
          'displaced', len(first_ids - final_ids - bad_ids), flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stage', choices=('revise', 'fixtures', 'baseline', 'inputs'))
    stage = p.parse_args().stage
    revise() if stage == 'revise' else getattr(v4, stage)()
