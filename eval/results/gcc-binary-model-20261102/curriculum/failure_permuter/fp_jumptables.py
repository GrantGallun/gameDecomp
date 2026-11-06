"""Link candidates whose only data is jump tables, placing each table where the TARGET dispatches.

A C `switch` compiled by GCC 2.7.2 emits its jump table into the candidate's own `.rodata`;
v3/runtime/context_link refuses any candidate that creates data, so no switch could ever be
graded. This wraps Linker.check in-process (the file is pinned by verify_release) and acts only
when the original refused for data:

  accept     the candidate's extra data is exactly one `.rodata`, every word of it an R_MIPS_32
             entry into the candidate function (trailing zero padding allowed); everything else
             candidate_allowed checks is checked the same way
  place      each `jr` dispatch in the TARGET's linked bytes is decoded (lui / addiu / addu / lw
             feeding the jr) to the table address it reads; candidate tables (runs of R_MIPS_32
             entries) are paired in order and must agree on ONE placement of the candidate
             `.rodata`; that section is linked there, the function at the target address as before
  compare    the function bytes as before, AND the placed table words against the reference
             image's words at the same addresses: identical dispatch code with a different
             case -> label mapping is not a match. `exact_with_tables` wraps the permuter's Case
             so such a candidate is never reported exact.
"""
from __future__ import annotations

from pathlib import Path
import struct

import fp_linkfix  # noqa: F401  (release path setup + non-ALLOC data names)
import context_link as cl

_check = cl.Linker.check
DATA_REFUSALS = ('creates data', 'nonallocated data', 'introduced candidate data')


def sext16(x):
    return (x & 0xffff) - 0x10000 if x & 0x8000 else x & 0xffff


def dispatch_tables(code):
    """Absolute table addresses read by each non-$ra `jr` in linked code."""
    w = [int.from_bytes(code[i:i + 4], 'big') for i in range(0, len(code), 4)]
    out = []
    for k, x in enumerate(w):
        if x & 0xfc1fffff != 8 or (x >> 21) & 31 == 31:
            continue
        rx = (x >> 21) & 31
        for j in range(k - 1, max(-1, k - 9), -1):
            y = w[j]
            if y >> 26 == 35 and (y >> 16) & 31 == rx:              # lw rx, off(rb)
                rb, total, hi = (y >> 21) & 31, sext16(y), None
                for i in range(j - 1, max(-1, j - 10), -1):
                    z = w[i]
                    op, rs, rt, rd = z >> 26, (z >> 21) & 31, (z >> 16) & 31, (z >> 11) & 31
                    if op == 15 and rt == rb:                       # lui rb, hi
                        hi = z & 0xffff
                        break
                    if op == 9 and rt == rb and rs == rb:           # addiu rb, rb, lo
                        total += sext16(z)
                    elif op == 0 and z & 63 == 33 and rd == rb and rb in (rs, rt):
                        continue                                    # addu rb, rb, index
                    elif rt == rb or (op == 0 and rd == rb):
                        break                                       # rb redefined otherwise
                if hi is not None:
                    out.append(((hi << 16) + total) & 0xffffffff)
                break
    return out


def _candidate_tables(cand, function):
    """(rodata section, [table start offsets]) when the candidate's only data is jump tables."""
    target = cand.function(function)
    text = cand.sections[target['section']]
    extra = [s for s in cand.sections if s['size'] and s['type'] in (1, 8) and s['index'] != target['section']
             and s['name'] not in cl.METADATA | {'.comment'}]
    if len(extra) != 1 or extra[0]['name'] != '.rodata':
        return None
    rodata = extra[0]
    entries = {}
    for rel in cand.sections:
        if rel['type'] == 9 and rel['info'] == rodata['index']:
            for at in range(rel['offset'], rel['offset'] + rel['size'], 8):
                offset, info = struct.unpack_from('>II', cand.blob, at)
                sym = cand.symbols[info >> 8]
                if info & 0xff != 2 or sym['section'] != target['section']:       # R_MIPS_32 into .text
                    return None
                value = struct.unpack_from('>I', cand.blob, rodata['offset'] + offset)[0] + sym['value']
                if not target['value'] <= value < target['value'] + target['size']:
                    return None
                entries[offset] = value
    data = cand.blob[rodata['offset']:rodata['offset'] + rodata['size']]
    last = max(entries) + 4 if entries else 0
    if not entries or any(o not in entries for o in range(0, last, 4)) or any(data[last:]):
        return None
    starts = [o for o in sorted(entries) if o - 4 not in entries]
    return rodata, starts, sorted(entries)


def _reference_words(reference, address, n):
    for s in reference.sections:
        if s['type'] == 1 and s['address'] <= address and address + 4 * n <= s['address'] + s['size']:
            at = s['offset'] + address - s['address']
            return reference.blob[at:at + 4 * n]
    return None


def check(self, image, candidate, function, output):
    row = _check(self, image, candidate, function, output)
    if row.get('status') != 'refused' or not any(r in row.get('error', '') for r in DATA_REFUSALS):
        return row
    output = Path(output)
    try:
        reference, cand = cl.Elf(Path(image).read_bytes()), cl.Elf(Path(candidate).read_bytes())
        found = _candidate_tables(cand, function)
        if found is None:
            return row
        rodata, starts, entry_offsets = found
        refs = sorted(dispatch_tables(reference.code(function)))
        if len(refs) != len(starts) or len({r - s for r, s in zip(refs, starts)}) != 1:
            row['jump_tables'] = dict(refused='candidate and target tables do not pair', target=refs, candidate=starts)
            return row
        placed = refs[0] - starts[0]
        target, proposed = reference.function(function), cand.function(function)
        bindings = cl.bindings_for(reference, cand.undefined())
        section = cand.sections[proposed['section']]['name']
        result = self.link(candidate, cl.script({section: target['value'] - proposed['value'], '.rodata': placed}, bindings),
                           output / 'candidate.elf')
        row = dict(row, status='started', error=None, bindings=bindings, link=result)
        if not result['linked']:
            row['status'] = 'candidate_link_failed'
            return row
        linked = cl.Elf((output / 'candidate.elf').read_bytes())
        if any(not s['flags'] & 4 and s['name'] != '.rodata' for s in linked.allocated()):
            raise ValueError('Linker introduced data beyond the jump tables')
        # only the table entries are compared: padding may overlay unrelated reference data
        mine = [_reference_words(linked, placed + o, 1) for o in entry_offsets]
        theirs = [_reference_words(reference, placed + o, 1) for o in entry_offsets]
        row['comparison'] = cl.compare_function(reference, linked, function)
        row['jump_tables'] = dict(placed_at=placed, target_tables=refs, candidate_offsets=starts, words=len(entry_offsets),
                                  equal=None not in mine and mine == theirs)
        row['context_function_exact'] = row['comparison']['equal']
        row['status'] = 'context_function_exact' if row['context_function_exact'] else 'instructions_differ'
    except Exception as exc:
        row.update(status='refused', error=f'{type(exc).__name__}: {exc}')
    finally:
        cl.write_json(output / 'receipt.json', row)
    return row


cl.Linker.check = check


def exact_with_tables():
    """Make fp_search.Case report exact only when any placed jump tables match too."""
    import fp_search
    original = fp_search.Case.evaluate

    def evaluate(self, source, label):
        out = original(self, source, label)
        if out.get('exact'):
            receipt = self.ck.work / label / 'check/receipt.json'
            import json
            r = json.loads(receipt.read_bytes()) if receipt.exists() else {}
            if 'jump_tables' in r and not r['jump_tables'].get('equal'):
                out['exact'] = False
                out['jump_table_mismatch'] = True
        return out

    fp_search.Case.evaluate = evaluate


exact_with_tables()
