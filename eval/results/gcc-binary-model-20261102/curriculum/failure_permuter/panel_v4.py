"""Fresh panel v4: an untouched test set for the frozen failure-site permuter.

  wsl: python panel_v4.py select|fixtures|baseline|inputs      (in that order)

A fourth layer over the existing freezes (ledger_retrain -> trace_repair -> repair_choice).
Nothing is reimplemented: each inherited stage runs with its output paths pointed at v4 and
its exclusion lists extended by every repair_choice panel (v1-v3 selections and fixtures),
which the inherited roots do not include. Held-out original C is opened only by the
inherited fixtures() stage, to build reference objects; the permuter later reads only the
release candidate C and the target bytes (inference.jsonl). v4 itself is never added to
its own exclusion set.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import fp_env as env

sys.path.insert(0, str(env.RC))
import freeze_panel as rc  # noqa: E402  (also installs v3's relocation-masked binary keys)

prior, freeze, old, check = rc.prior, rc.freeze, rc.old, rc.check
HERE = env.HERE
OUT = HERE / 'panel/v4'
WORK = Path('/home/grant/decomp/experiments/failure-permuter-panel-v4')
SALT = 'gcc-failure-site-permuter-fresh-project-20261105-v4:'
SNAPSHOT = Path('/mnt/c/Users/grant/.cache/huggingface/hub/models--HuggingFaceTB--SmolLM2-360M-Instruct/snapshots/a10cc1512eabd3dde888204e902eca88bddb4951')
REPAIR_CHOICE_PANELS = env.RC / 'panel'

_inherited_selections = rc.panel_selections
_inherited_content = rc.prior_content


def panel_selections():
    extra = sorted(REPAIR_CHOICE_PANELS.rglob('*selection.json'))
    check(extra and not any(OUT in p.parents for p in extra), 'Expected repair_choice selections only')
    return sorted(set(_inherited_selections()) | set(extra))


def prior_content():
    """Inherited duplicate reader plus every repair_choice fixture (source, body, binary keys)."""
    sources, bodies, identities, receipts, traces = _inherited_content()
    for path in sorted(REPAIR_CHOICE_PANELS.rglob('fixtures.json')):
        receipts[str(path.relative_to(env.CUR))] = old.hashed(path)
        for row in json.loads(path.read_bytes()).get('rows', []):
            if row.get('source_sha256'):
                sources.add(row['source_sha256'])
            if row.get('tokenized_body_sha256'):
                bodies.add(row['tokenized_body_sha256'])
            if not row.get('object'):
                continue
            check(old.hashed(Path(row['object'])) == row['object_sha256'], 'Prior repair_choice fixture changed')
            for kind, value in prior.fingerprint_keys(Path(row['object']), row['function']).items():
                identities[kind].setdefault(value, set()).add(row['id'])
    return sources, bodies, identities, receipts, traces


rc.panel_selections = panel_selections
rc.prior_content = prior_content


def select():
    check(not (OUT / 'selection.json').exists(), 'v4 already frozen')
    OUT.parent.mkdir(exist_ok=True)
    original = freeze.prior_data
    freeze.OUT, freeze.SALT, freeze.prior_data = OUT, SALT, rc.prior_data
    try:
        freeze.select()
    finally:
        freeze.prior_data = original
    sel = json.loads((OUT / 'selection.json').read_bytes())
    earlier = set()
    for path in panel_selections():
        obj = json.loads(path.read_bytes())
        for r in (obj.get('rows', []) if isinstance(obj, dict) else []):
            if isinstance(r, dict) and r.get('project'):
                earlier.add(rc.project_alias(r['project']))
    overlap = [r['project'] for r in sel['rows'] if rc.project_alias(r['project']) in earlier]
    check(not overlap, f'v4 shares projects with an earlier panel: {overlap}')
    old.write(OUT / 'selection-receipt.json', dict(selection_sha256=old.hashed(OUT / 'selection.json'),
        wrapper_sha256=old.hashed(Path(__file__)), salt=SALT, heldout_source_opened=False,
        heldout_compiler_outcomes_opened=False, permuter_code=json.loads((HERE / 'protocol.json').read_bytes())['code_sha256'],
        excluded_selection_files=[str(p.relative_to(env.CUR)) for p in panel_selections()],
        project_alias_overlap_with_earlier_panels=0,
        revision='v4: inherited salted dev-only selector; exclusions extended by repair_choice v1-v3'))
    print('v4 frozen', len(sel['rows']), 'projects', flush=True)


def fixtures():
    v3_ids = {r['id'] for r in json.loads((env.RC / 'panel/v3/fixtures.json').read_bytes())['rows']}
    check(not v3_ids & {r['id'] for r in json.loads((OUT / 'selection.json').read_bytes())['rows']}, 'v4 reuses a v3 identity')
    # rc.fixtures reuses rows found in rc.V2/fixtures.json; pointing it at v3 reuses nothing (checked above).
    rc.OUT, rc.WORK, rc.V2 = OUT, WORK, env.RC / 'panel/v3'
    rc.fixtures()


def baseline():
    release = prior.runtime()
    release.baseline(argparse.Namespace(snapshot=SNAPSHOT, fixtures=OUT / 'fixtures.json'), OUT / 'release', WORK / 'release')


def inputs():
    # Same setup as repair_choice/panel.configure(): trace_repair supplies `metrics`.
    prior.OUT, prior.WORK = OUT, WORK
    sys.path.insert(0, str(env.CUR / 'trace_repair'))
    prior.inputs()


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stage', choices=('select', 'fixtures', 'baseline', 'inputs'))
    globals()[p.parse_args().stage]()
