"""TRAIN-scale permuter data: release-decompiler misses on train-only corpus projects.

  wsl: python train_panel.py select --batches 12
       python train_panel.py fixtures | baseline | inputs      (each stage loops over batches)

These rows exist to TRAIN the permuter's ordering (and later a ranker). No number from them
is ever reported as capability.

Selection: dataset.jsonl rows with use == 'train' from repositories used only for train
(the corpus guards: dedupe, copyleft/decomp taint, repo split), never the target game, one
function per repository, 8-192 words, salted order. Excluded: every project and binary key
any earlier panel excludes, all repair_choice panels and fresh panel v4. Batches of 32 so
the inherited fixture/baseline/input stages run unchanged; at fixture time batch k is also
screened (literal source, tokenized body, exact and relocation-masked binary) against v4
and batches < k.
"""
from __future__ import annotations

import argparse
from collections import Counter
import gzip
import json
from pathlib import Path
import sys

import fp_env as env
import panel_v4 as v4

rc, prior, freeze, old, check = v4.rc, v4.prior, v4.freeze, v4.old, v4.check
previous = freeze.previous
HERE = env.HERE
# Round 2: round 1 (`train/`) stopped at batch b03 on a non-UTF-8 unit and is kept as a record;
# round 2 adds the source_not_utf8 rejection and is the only TRAIN set used.
OUT = HERE / 'train-r2'
WORK = Path('/home/grant/decomp/experiments/failure-permuter-train-r2')
SALT = 'gcc-failure-site-permuter-train-scale-20261105-v1:'


def batches():
    return sorted(p for p in OUT.glob('b[0-9][0-9]') if (p / 'selection.json').exists())


def select(n_batches):
    sys.path.insert(0, str(env.EXP / 'v3/runtime/frame_store_snapshot'))
    from lift import Unlift
    check(not OUT.exists(), 'TRAIN batches already frozen')
    projects, keys, history, aliases = rc.prior_data()       # v4's patch adds repair_choice panels
    v4rows = json.loads((v4.OUT / 'selection.json').read_bytes())['rows']
    for r in v4rows:
        projects.add(r['project'].casefold())
        aliases.add(rc.project_alias(r['project']))
        keys.update(r[k] for k in (*previous.KEYS, 'word_key') if k in r)
    index = list(old.jsonl(old.INDEX))
    groups = {}
    for r in index:
        if r.get('repo') and r.get('use') in ('train', 'dev', 'test', 'sealed'):
            groups.setdefault(r['repo'].casefold(), set()).add(r['use'])
    pool = old.split.metadata_pools(index, 1_000_000)['train']
    eligible = [r for r in pool if groups.get(r['repo'].casefold()) == {'train'}
                and r['repo'].casefold() not in projects and rc.project_alias(r['repo']) not in aliases
                and 'snowboardkid' not in r['repo'].casefold()]
    ordered = sorted(eligible, key=lambda r: old.sha((SALT + r['key']).encode()))
    need, selected, used_projects, used_aliases, used_keys, rejected, inspected = 32 * n_batches, [], set(), set(), set(), Counter(), 0
    for r in ordered:
        if len(selected) >= need:
            break
        repo = r['repo'].casefold()
        if repo in used_projects or rc.project_alias(r['repo']) in used_aliases:
            continue
        trace = old.TRACES / (r['key'] + '.json.gz')
        if not trace.exists() or trace.stat().st_size > 3_000_000:
            rejected['unit_missing_or_size'] += 1
            continue
        inspected += 1
        blob = trace.read_bytes()
        unit, functions = old.project_trace(blob)
        check(r['id'] == unit, 'Trace identity changed')
        # The inherited compiler wrapper hashes source.encode() strictly; a unit whose text
        # carries surrogate-escaped (non-UTF-8) bytes cannot pass it, so it is skipped here.
        try:
            json.loads(gzip.decompress(blob))['source'].encode('utf-8')
        except UnicodeEncodeError:
            rejected['source_not_utf8'] += 1
            continue
        cands = []
        for facts in functions:
            words = facts['words']
            if not 8 <= len(words) <= 192:
                rejected['function_size'] += 1
                continue
            fk = {**old.keys(facts), 'word_key': freeze.word_key(words)}
            if keys.intersection(fk.values()) or used_keys.intersection(fk.values()):
                rejected['prior_or_duplicate_content'] += 1
                continue
            try:
                group = previous.stratum(facts)
            except (Unlift, ValueError, AssertionError, KeyError, IndexError, NotImplementedError):
                rejected['unsupported_classification'] += 1
                continue
            cands.append(dict(id=r['key'] + ':' + facts['function'], project=r['repo'], function=facts['function'],
                              words=len(words), unit=unit, stratum=group, trace_sha256=old.sha(blob), **fk))
        if not cands:
            continue
        pick = min(cands, key=lambda c: old.sha((SALT + c['id']).encode()))
        selected.append(pick)
        used_projects.add(repo)
        used_aliases.add(rc.project_alias(pick['project']))
        used_keys.update(v for k, v in pick.items() if k in (*previous.KEYS, 'word_key', 'masked_trimmed_key'))
    check(len(selected) == need, f'Only {len(selected)} TRAIN functions found')
    OUT.mkdir()
    for b in range(n_batches):
        d = OUT / f'b{b:02d}'
        d.mkdir()
        rows = selected[32 * b:32 * (b + 1)]
        old.write(d / 'selection.json', dict(rows=rows, schema='failure-permuter-train-scale-v1', training_only=True,
            salt=SALT, batch=b, index_sha256=old.hashed(old.INDEX), source_sha256=old.hashed(Path(__file__)),
            prior=history, excluded_prior_projects=len(projects), excluded_content_keys=len(keys),
            train_units_eligible=len(eligible), inspected=inspected, rejected=rejected,
            strata=Counter(r['stratum'] for r in rows)))
        old.write(d / 'selection-receipt.json', dict(selection_sha256=old.hashed(d / 'selection.json'),
            wrapper_sha256=old.hashed(Path(__file__)), salt=SALT, training_only=True))
    print('TRAIN batches', n_batches, 'functions', len(selected), 'inspected units', inspected, dict(rejected), flush=True)


def _screen_against(batch):
    """Exclusion lists for one batch: v4's, plus fresh v4 and every earlier batch."""
    earlier = [b for b in batches() if b.name < batch.name]
    base_sel, base_content = v4.panel_selections, v4.prior_content

    def selections():
        return sorted(set(base_sel()) | {v4.OUT / 'selection.json'} | {b / 'selection.json' for b in earlier})

    def content():
        sources, bodies, identities, receipts, traces = base_content()
        for path in [v4.OUT / 'fixtures.json'] + [b / 'fixtures.json' for b in earlier if (b / 'fixtures.json').exists()]:
            receipts[str(path.relative_to(env.CUR))] = old.hashed(path)
            for row in json.loads(path.read_bytes())['rows']:
                sources.add(row['source_sha256'])
                bodies.add(row['tokenized_body_sha256'])
                check(old.hashed(Path(row['object'])) == row['object_sha256'], 'Earlier fixture changed')
                for kind, value in prior.fingerprint_keys(Path(row['object']), row['function']).items():
                    identities[kind].setdefault(value, set()).add(row['id'])
        return sources, bodies, identities, receipts, traces

    rc.panel_selections, rc.prior_content = selections, content


def ready():
    """Batches whose fixtures were built; a failed batch is recorded and left out."""
    return [b for b in batches() if (b / 'fixtures.json').exists()]


def fixtures():
    for b in batches():
        if (b / 'fixtures.json').exists() or (b / 'fixtures-failed.json').exists():
            continue
        _screen_against(b)
        rc.OUT, rc.WORK, rc.V2 = b, WORK / b.name, env.RC / 'panel/v3'
        try:
            rc.fixtures()
        except KeyError as error:
            # Inherited repair_choice/freeze_panel.fixtures reads seen[kind] before creating it
            # when a batch's FIRST row collides on that key kind (short-circuit `or`). The
            # collision was detected; only the bookkeeping fails. The batch is left out.
            old.write(b / 'fixtures-failed.json', dict(error=f'KeyError: {error}', batch=b.name,
                reason='inherited fixtures() bug on a first-row binary collision; batch excluded from TRAIN data'))
            print(b.name, 'failed (recorded):', error, flush=True)
            continue
        f = json.loads((b / 'fixtures.json').read_bytes())
        print(b.name, f['statuses'], flush=True)


def baseline():
    release = prior.runtime()
    for b in ready():
        if (b / 'release/baseline.json').exists():
            continue
        release.baseline(argparse.Namespace(snapshot=v4.SNAPSHOT, fixtures=b / 'fixtures.json'), b / 'release', WORK / b.name / 'release')


def inputs():
    sys.path.insert(0, str(env.CUR / 'trace_repair'))
    total = Counter()
    for b in ready():
        if not (b / 'cohort.json').exists():
            prior.OUT, prior.WORK = b, WORK / b.name
            prior.inputs()
        total.update(json.loads((b / 'cohort.json').read_bytes())['statuses'])
    rows = [x for b in ready() for x in (b / 'inference.jsonl').read_bytes().splitlines()]
    (OUT / 'inference-all.jsonl').write_bytes(b''.join(x + b'\n' for x in rows))
    print('TRAIN cohort', dict(total), 'repairable rows', len(rows), flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stage', choices=('select', 'fixtures', 'baseline', 'inputs'))
    p.add_argument('--batches', type=int, default=12)
    a = p.parse_args()
    select(a.batches) if a.stage == 'select' else globals()[a.stage]()
