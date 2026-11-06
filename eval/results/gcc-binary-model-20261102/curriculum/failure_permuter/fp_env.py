"""The exact runtime, toolchain, metrics and trace code the repair-choice grader used.

Nothing here is reimplemented: compile/link/grade is opstack's release runtime (loaded the
way repair_choice/grade_panel.py loads it), word alignment is trace_repair/metrics.py, the
frozen 16-option grammar is repair_choice/edits.py, and word -> uid -> source line is
gcc-understanding-20261030/trace.py.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
CUR = HERE.parent
EXP = CUR.parent
RESULTS = EXP.parent
RC = CUR / 'repair_choice'
GLASS_DIR = RESULTS / 'gcc-understanding-20261030'

_loaded = {}


def module(name, path):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, path)
        value = importlib.util.module_from_spec(spec)
        sys.modules[name] = value
        spec.loader.exec_module(value)
    return sys.modules[name]


def sha(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def text_sha(text: str) -> str:
    return sha(text.encode('utf8'))


def release():
    """opstack release runtime: Checker, Elf, full_grade, toolchain (grade_panel's loading order)."""
    if 'release' not in _loaded:
        sys.path.insert(0, str(RC))
        import freeze_panel  # noqa: F401  loads the frozen prior selectors exactly as grade_panel does
        from panel import configure
        rel = configure().runtime()
        rel.verify_release()
        _loaded['release'] = rel
    return _loaded['release']


def metrics():
    return module('fp_trace_repair_metrics', CUR / 'trace_repair/metrics.py')


def frozen_edits():
    return module('fp_frozen_edits', RC / 'edits.py')


def trace():
    """gcc-understanding trace.py (imports its sibling rtl.py by name)."""
    if str(GLASS_DIR) not in sys.path:
        sys.path.insert(0, str(GLASS_DIR))
    return module('fp_glass_trace', GLASS_DIR / 'trace.py')


def toolchain_pin():
    return json.loads((EXP / 'generation/toolchain.json').read_bytes())
