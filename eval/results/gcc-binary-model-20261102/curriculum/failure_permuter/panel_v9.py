"""Fresh panel v9: the confirmation of v8's adoption (v4 at 1,000 compiles vs v1).

  wsl: python panel_v9.py select|fixtures|baseline|inputs

panel_v8's exclusions (every earlier panel and all TRAIN batches) plus v8 itself, a new salt,
and the same selection-time skip of non-UTF-8 units.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import fp_env as env
import panel_v8 as v8

v7, v6, v4, rc, prior, old, check = v8.v7, v8.v6, v8.v4, v8.rc, v8.prior, v8.old, v8.check
HERE = env.HERE
OUT = HERE / 'panel/v9'
WORK = Path('/home/grant/decomp/experiments/failure-permuter-panel-v9')
SALT = 'gcc-failure-site-permuter-fresh-project-20261105-v9:'
V8 = HERE / 'panel/v8'

_v8_content = v8.prior_content


def panel_selections():
    out = sorted(set(v8._v7_selections_unchecked()) | {v8.V7 / 'selection.json', V8 / 'selection.json'})
    check(not any(OUT in p.parents for p in out), 'v9 must not exclude itself')
    return out


def prior_content():
    sources, bodies, identities, receipts, traces = _v8_content()
    path = V8 / 'fixtures.json'
    receipts[str(path.relative_to(env.CUR))] = old.hashed(path)
    for row in json.loads(path.read_bytes())['rows']:
        sources.add(row['source_sha256'])
        bodies.add(row['tokenized_body_sha256'])
        check(old.hashed(Path(row['object'])) == row['object_sha256'], 'Earlier fixture changed')
        for kind, value in prior.fingerprint_keys(Path(row['object']), row['function']).items():
            identities[kind].setdefault(value, set()).add(row['id'])
    return sources, bodies, identities, receipts, traces


v6.OUT = v7.OUT = v8.OUT = OUT
rc.panel_selections, rc.prior_content = panel_selections, prior_content
v4.panel_selections, v4.OUT, v4.WORK, v4.SALT = panel_selections, OUT, WORK, SALT


def relaxed_take(rows, salt, quotas, keys, size=32):
    """The inherited take(), then fill: every stratum gets as many of its quota as still
    exist (same salted order, one function per project, no shared key), and the remaining
    slots go to the next candidates of any stratum in the same salted order."""
    ordered = sorted(rows, key=lambda r: old.sha((salt + r['id']).encode()))
    selected, projects, aliases, used = [], set(), set(), set()

    def add(r):
        selected.append(r)
        projects.add(r['project'].casefold())
        aliases.add(rc.project_alias(r['project']))
        used.update(r[k] for k in keys)

    def ok(r):
        return (r['project'].casefold() not in projects and rc.project_alias(r['project']) not in aliases
                and not used & {r[k] for k in keys} and r not in selected)

    for group, quota in quotas.items():
        for r in ordered:
            if not quota:
                break
            if r['stratum'] == group and ok(r):
                add(r)
                quota -= 1
    for r in ordered:
        if len(selected) >= size:
            break
        if ok(r):
            add(r)
    return selected


def select():
    """User decision 2026-11-05: relax the stratum quotas on the remaining dev pool.

    Eligibility mirrors ledger_retrain/freeze_panel.select line for line (dev-only repos, every
    exclusion, 8-192 words, no prior content key, classifiable), plus v6's UTF-8 skip, but screens
    the whole remaining pool: the inherited loop stops as soon as 32 functions fit, which here
    would happen on small functions before the rare large ones are reached.
    """
    sys.path.insert(0, str(env.EXP / 'v3/runtime/frame_store_snapshot'))
    from lift import Unlift
    from collections import Counter
    freeze, previous = v4.freeze, v4.freeze.previous
    check(not (OUT / 'selection.json').exists(), 'v9 already frozen')
    projects, keys, history, aliases = rc.prior_data()
    index = list(old.jsonl(old.INDEX))
    groups = {}
    for r in index:
        if r.get('repo') and r.get('use') in ('train', 'dev', 'test', 'sealed'):
            groups.setdefault(r['repo'].casefold(), set()).add(r['use'])
    pool = old.split.metadata_pools(index, 1_000_000)['dev']
    eligible = [r for r in pool if r['repo'].casefold() not in projects and groups.get(r['repo'].casefold()) == {'dev'}
                and r['repo'].casefold().split('/')[-1] not in aliases and 'snowboardkid' not in r['repo'].casefold()]
    candidates, rejected = [], Counter()
    for r in sorted(eligible, key=lambda r: old.sha((SALT + r['key']).encode())):
        trace = old.TRACES / (r['key'] + '.json.gz')
        if trace.stat().st_size > 3_000_000:
            rejected['unit_size'] += 1
            continue
        blob = trace.read_bytes()
        unit, functions = v6.project_trace(blob)
        check(r['id'] == unit, 'Trace identity changed')
        for facts in functions:
            words = facts['words']
            if not 8 <= len(words) <= 192:
                rejected['function_size'] += 1
                continue
            fk = {**old.keys(facts), 'word_key': freeze.word_key(words)}
            if keys.intersection(fk.values()):
                rejected['prior_content'] += 1
                continue
            try:
                group = previous.stratum(facts)
            except (Unlift, ValueError, AssertionError, KeyError, IndexError, NotImplementedError):
                rejected['unsupported_classification'] += 1
                continue
            candidates.append(dict(id=r['key'] + ':' + facts['function'], project=r['repo'], function=facts['function'],
                                   words=len(words), unit=unit, stratum=group, trace_sha256=old.sha(blob), **fk))
    take_keys = (*previous.KEYS, 'word_key') if 'word_key' not in previous.KEYS else previous.KEYS
    selected = relaxed_take(candidates, SALT, previous.QUOTAS, take_keys)
    check(len(selected) == 32 and len({rc.project_alias(r['project']) for r in selected}) == 32, 'Relaxed cohort incomplete')
    OUT.mkdir(exist_ok=True)
    achieved = Counter(r['stratum'] for r in selected)
    old.write(OUT / 'selection.json', dict(rows=selected, schema='ledger-retrain-dev-v1', training_forbidden=True, salt=SALT,
        quotas=dict(achieved), original_quotas=previous.QUOTAS, relaxation='user decision 2026-11-05: quotas relaxed; fill rule in panel_v9.relaxed_take',
        index_sha256=old.hashed(old.INDEX), source_sha256=old.hashed(Path(__file__)), prior=history,
        excluded_prior_projects=len(projects), excluded_content_keys=len(keys), dev_units_eligible=len(eligible),
        inspected=len(eligible), candidate_functions=len(candidates), rejected=rejected, utf8_skipped=v6.SKIPPED['units_not_utf8']))
    old.write(OUT / 'selection-receipt.json', dict(selection_sha256=old.hashed(OUT / 'selection.json'),
        wrapper_sha256=old.hashed(Path(__file__)), salt=SALT, heldout_source_opened=False, heldout_compiler_outcomes_opened=False,
        excluded_selection_files=[str(p.relative_to(env.CUR)) for p in panel_selections()], quotas_relaxed=True))
    print('v9 frozen', len(selected), 'projects; strata', dict(achieved), 'from', len(candidates), 'candidates', flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stage', choices=('select', 'fixtures', 'baseline', 'inputs'))
    stage = p.parse_args().stage
    select() if stage == 'select' else getattr(v4, stage)()
