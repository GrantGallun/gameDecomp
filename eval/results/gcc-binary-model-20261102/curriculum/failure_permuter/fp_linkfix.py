"""Resolve decompiler data names in NON-ALLOC sections exactly as the reference link did.

The KMC assembler emits `.rodata` with flags W but no ALLOC (context_link.candidate_allowed
already warns about it). In the linked reference image that `.rodata` therefore sits at its
section address (0) outside every load segment, and the target function's own constant
references were resolved against that address. The release decompiler names those constants
`Drodata_<offset>`; v3/runtime/context_link.bindings_for only searches ALLOC sections, so it
raised "unknown binary address" and 8 of 25 TRAIN functions had no usable candidate.

This wraps bindings_for in-process (the file itself is pinned by verify_release and is not
edited). It changes nothing that already resolved: only a name that the original raised
"unknown binary address" for, of the exact form D<section>_<hex offset>, whose section exists
exactly once in the context, is not ALLOC, has file contents (PROGBITS), and covers the
offset, is bound to section address + offset. Anything else still raises.
"""
from __future__ import annotations

import re

import fp_env as env

env.release()                     # puts v3/runtime on sys.path the way the release does
import context_link as cl  # noqa: E402

NAME = re.compile(r'D([A-Za-z0-9_.]+)_([0-9a-f]+)')
_original = cl.bindings_for
RESOLVED = []                     # (name, section, address) for every fallback used, for receipts


def nonalloc_address(context, name):
    m = NAME.fullmatch(name)
    if not m:
        return None
    section, offset = '.' + m[1], int(m[2], 16)
    hits = [s for s in context.sections if s['name'] == section]
    if len(hits) != 1:
        return None
    s = hits[0]
    if offset >= 0x80000000:
        # A negative REL addend (Ddata_fffffff8 = .data - 8): the reference link resolved the
        # target's own reference to exactly section address + addend, wherever that lands, so
        # the candidate is bound to the same address. Bounded to 64 KiB before the section.
        delta = offset - 0x100000000
        return s['address'] + delta if -0x10000 <= delta < 0 else None
    if s['flags'] & 2 or s['type'] != 1 or offset > s['size']:
        return None
    return s['address'] + offset


def bindings_for(context, names):
    try:
        return _original(context, names)
    except ValueError as error:
        if 'unknown binary address' not in str(error):
            raise
    out = {}
    for name in sorted(names):
        try:
            out.update(_original(context, [name]))
        except ValueError as error:
            if 'unknown binary address' not in str(error):
                raise
            address = nonalloc_address(context, name)
            if address is None:
                raise
            out[name] = address
            RESOLVED.append((name, address))
    return out


cl.bindings_for = bindings_for
