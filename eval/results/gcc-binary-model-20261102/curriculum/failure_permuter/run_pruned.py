"""Run a permuter variant with per-function compile-directory pruning.

  wsl: python run_pruned.py MODULE --rows ... --out ... --work ... [--budget N]

MODULE (fp_search, fp4_search, fp5_search) is imported first so it installs its helpers into
fp_search; each function's compile directory is deleted after its search is logged. Every
source and outcome stays in attempts.jsonl, so nothing deleted is unrecoverable (it can be
recompiled). User-approved 2026-11-05 for these regenerable directories.
"""
import importlib
import shutil
import sys

for module in sys.argv.pop(1).split(','):      # e.g. fp_linkfix,fp4_search
    importlib.import_module(module)
import fp_search  # noqa: E402

_search = fp_search.search


def search(row, work, log, *args, **kwargs):
    try:
        return _search(row, work, log, *args, **kwargs)
    finally:
        shutil.rmtree(work, ignore_errors=True)


fp_search.search = search
fp_search.main()
