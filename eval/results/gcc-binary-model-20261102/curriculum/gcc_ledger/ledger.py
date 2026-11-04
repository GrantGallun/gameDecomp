"""Read a GCC ledger: the binary stream ledger_rt.c writes (format in FORMAT.md).

  read(path)          -> iterator of records, each a tuple whose first item is the tag name
  Symbols(cc1)        -> address -> GCC function, and pc -> GCC source file:line
  summary(path)       -> record counts and bytes by kind and by phase

  wsl: python3 ledger.py summary <ledger.bin> [--cc1 <cc1>]
"""
from __future__ import annotations

import argparse
import bisect
import collections
import gzip
import json
import struct
import subprocess
from pathlib import Path

FIRST_PSEUDO_REGISTER = 68
CMP_SIZES = (1, 2, 4, 8)
CMP_FMT = {1: "B", 2: "H", 4: "I", 8: "Q"}


def read(path):
    """Yield records in stream order.

    ("pc", pc) ("cmp", pc, a, b, size, const) ("cmpf", pc, a, b) ("switch", pc, value, table)
    ("enter", fn, site) ("exit", fn) ("phase", name, line, begin) ("func", name, line) ("filescope",)
    ("check", fn) ("insn", uid, kind, text) ("order", [uid...]) ("renumber", [(pseudo, old, new)...])
    ("live", bytes) ("frame", size) ("trunc", fn, count)
    insn kind: 0 new, 1 pattern changed, 2 left the chain, 3 notes/links/code changed.
    """
    data = Path(path).read_bytes()
    if str(path).endswith(".gz"):
        data = gzip.decompress(data)
    if data[:8] not in (b"GCCLEDG1", b"GCCLEDG2"):
        raise ValueError("not a GCC ledger: %s" % path)
    i, n = 8, len(data)
    u32 = struct.Struct("<I").unpack_from
    nregs = FIRST_PSEUDO_REGISTER
    if data[:8] == b"GCCLEDG2":
        version, nregs = struct.unpack_from("<II", data, 8)
        yield ("header", version, nregs)
        i = 16

    def string(at):
        ln = u32(data, at)[0]
        return data[at + 4:at + 4 + ln].decode("latin1"), at + 4 + ln

    while i < n:
        t = data[i]
        i += 1
        if t == 0x01:
            yield ("pc", u32(data, i)[0])
            i += 4
        elif 0x10 <= t <= 0x17:
            size = CMP_SIZES[t & 3]
            pc = u32(data, i)[0]
            a, b = struct.unpack_from("<" + CMP_FMT[size] * 2, data, i + 4)
            yield ("cmp", pc, a, b, size, bool(t & 4))
            i += 4 + 2 * size
        elif t == 0x18:
            pc, a, b = struct.unpack_from("<Iff", data, i)
            yield ("cmpf", pc, a, b)
            i += 12
        elif t == 0x19:
            pc, a, b = struct.unpack_from("<Idd", data, i)
            yield ("cmpf", pc, a, b)
            i += 20
        elif t == 0x20:
            pc, v, table = struct.unpack_from("<IQI", data, i)
            yield ("switch", pc, v, table)
            i += 16
        elif t == 0x30:
            fn, site = struct.unpack_from("<II", data, i)
            yield ("enter", fn, site)
            i += 8
        elif t == 0x31:
            yield ("exit", u32(data, i)[0])
            i += 4
        elif t in (0x40, 0x41):
            ln = u32(data, i)[0]
            name = data[i + 4:i + 4 + ln].decode("latin1")
            line = u32(data, i + 4 + ln)[0]
            yield ("phase", name, line, t == 0x40)
            i += 8 + ln
        elif t == 0x50:
            ln = u32(data, i)[0]
            name = data[i + 4:i + 4 + ln].decode("latin1")
            line = u32(data, i + 4 + ln)[0]
            yield ("func", name, line)
            i += 8 + ln
        elif t == 0x51:
            yield ("filescope",)
        elif t == 0x6f:
            yield ("check", u32(data, i)[0])
            i += 4
        elif t == 0x60:
            uid = u32(data, i)[0]
            kind = data[i + 4]
            ln = u32(data, i + 5)[0]
            yield ("insn", uid, kind, data[i + 9:i + 9 + ln].decode("latin1"))
            i += 9 + ln
        elif t == 0x61:
            c = u32(data, i)[0]
            yield ("order", list(struct.unpack_from("<%dI" % c, data, i + 4)))
            i += 4 + 4 * c
        elif t == 0x62:
            c = u32(data, i)[0]
            v = struct.unpack_from("<%di" % (3 * c), data, i + 4)
            yield ("renumber", [tuple(v[k:k + 3]) for k in range(0, 3 * c, 3)])
            i += 4 + 12 * c
        elif t == 0x63:
            yield ("live", data[i:i + nregs])
            i += nregs
        elif t == 0x70:
            index, code, end, line, value = struct.unpack_from("<IIIII", data, i)
            yield ("token", index, code, end, line, value, bool(data[i + 20]))
            i += 21
        elif t == 0x71:
            ptr, code = struct.unpack_from("<II", data, i)
            flags = data[i + 8]
            site, src, tokens = struct.unpack_from("<III", data, i + 9)
            yield ("node", ptr, code, flags, site, src, tokens)
            i += 21
        elif t == 0x72:
            kind = data[i]
            ptr, code, src = struct.unpack_from("<IiI", data, i + 1)
            nops = data[i + 13]
            ops = list(struct.unpack_from("<%dI" % nops, data, i + 14))
            desc, at = string(i + 14 + 4 * nops)
            rtx, at = string(at)
            yield ("expand", kind, ptr, code, src, ops, desc, rtx)
            i = at
        elif t == 0x73:
            kind = data[i]
            ptr = u32(data, i + 1)[0]
            result, at = string(i + 5)
            yield ("expanded", kind, ptr, result)
            i = at
        elif t == 0x74:
            uid, code = struct.unpack_from("<II", data, i)
            yield ("birth", uid, code)
            i += 8
        elif t == 0x75:
            what = data[i]
            uid, off = struct.unpack_from("<II", data, i + 1)
            text, at = string(i + 9)
            yield ("asm", what, uid, off, text)
            i = at
        elif t == 0x64:
            yield ("frame", struct.unpack_from("<i", data, i)[0])
            i += 4
        elif t == 0x7f:
            fn, c = struct.unpack_from("<II", data, i)
            yield ("trunc", fn, c)
            i += 8
        else:
            raise ValueError("unknown record 0x%02x at byte %d of %s" % (t, i - 1, path))


class Symbols:
    """GCC's own functions and source lines, from the ledger cc1's symbols and DWARF."""

    def __init__(self, cc1):
        self.cc1 = str(cc1)
        out = subprocess.run(["nm", "-n", "--defined-only", self.cc1], capture_output=True, text=True, check=True).stdout
        self.addrs, self.names = [], []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[1] in "tTwW":
                self.addrs.append(int(parts[0], 16))
                self.names.append(parts[2])
        self.lines = {}

    def function(self, addr):
        k = bisect.bisect_right(self.addrs, addr) - 1
        return self.names[k] if k >= 0 else "?"

    def resolve(self, pcs):
        """{pc: "file:line"} for return addresses (the call is the instruction before)."""
        todo = sorted({p for p in pcs if p not in self.lines})
        for k in range(0, len(todo), 5000):
            chunk = todo[k:k + 5000]
            out = subprocess.run(["addr2line", "-e", self.cc1], input="\n".join("%x" % (p - 1) for p in chunk),
                                 capture_output=True, text=True, check=True).stdout.splitlines()
            for p, where in zip(chunk, out):
                self.lines[p] = where.rsplit("/", 1)[-1].split(" ")[0]
        return {p: self.lines[p] for p in pcs}


SIZES = {"pc": 5, "enter": 9, "exit": 5, "switch": 17, "check": 5, "frame": 5, "trunc": 9, "filescope": 1,
         "token": 22, "node": 22, "birth": 9, "header": 8}


def size_of(r):
    t = r[0]
    if t in SIZES:
        return SIZES[t]
    if t == "cmp":
        return 5 + 2 * r[4]
    if t == "cmpf":
        return 13 if isinstance(r[2], float) else 21
    if t in ("phase", "func"):
        return 9 + len(r[1])
    if t == "insn":
        return 10 + len(r[3])
    if t == "order":
        return 5 + 4 * len(r[1])
    if t == "renumber":
        return 5 + 12 * len(r[1])
    if t == "live":
        return 1 + len(r[1])
    if t == "expand":
        return 23 + 4 * len(r[5]) + len(r[6]) + len(r[7])
    if t == "expanded":
        return 10 + len(r[3])
    if t == "asm":
        return 14 + len(r[4])
    return 0


def summary(path):
    kinds = collections.Counter()
    nbytes = collections.Counter()
    by_phase = collections.Counter()
    phase = "parse/expand"
    funcs = []
    for r in read(path):
        kinds[r[0]] += 1
        nbytes[r[0]] += size_of(r)
        if r[0] == "phase" and r[3]:
            phase = r[1]
        elif r[0] == "phase":
            phase = "rest_of_compilation" if r[1] != "parse_time" else "parse/expand"
        elif r[0] == "func":
            funcs.append(r[1])
        by_phase[phase] += 1
    return {"records": dict(kinds), "bytes": dict(nbytes), "by_phase": dict(by_phase.most_common()), "functions": funcs}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["summary"])
    ap.add_argument("ledger", type=Path)
    a = ap.parse_args()
    print(json.dumps(summary(a.ledger), indent=1))


if __name__ == "__main__":
    main()
