"""Read a GAS ledger (gas_rt.c) and check it against the object it produced.

  read(path)              -> iterator of records (tag name first)
  replay(path)            -> {section: bytes} rebuilt from the recorded frag changes alone
  word_history(path)      -> {(section, offset): [write...]} for every 4-byte word,
                             each write with the input line, instruction, macro and
                             assembler function in force when it was seen

  wsl: python3 gas_ledger.py check <gas.bin> <object.o>
"""
from __future__ import annotations

import argparse
import collections
import gzip
import json
import struct
from pathlib import Path

LINE_KIND = {0: "insn", 1: "insn_end", 2: "directive", 3: "directive_end", 4: "append", 5: "append_end", 6: "macro", 7: "macro_end"}
# relax_stateT in gas/as.h.  tc-mips.h defines WORKING_DOT_WORD, so this build
# has no rs_broken_word and the values after rs_org shift down by one.
RS_FILL, RS_ALIGN, RS_ALIGN_CODE, RS_ORG, RS_MACHINE_DEPENDENT, RS_SPACE = 1, 2, 3, 4, 5, 6
RS_NAMES = {1: "fill", 2: "align", 3: "align_code", 4: "org", 5: "machine_dependent", 6: "space"}
GONE = {0: "frag", 1: "fix", 2: "sym"}


def read(path):
    data = Path(path).read_bytes()
    if str(path).endswith(".gz"):
        data = gzip.decompress(data)
    if data[:8] != b"GASLEDG1":
        raise ValueError("not a GAS ledger: %s" % path)
    i, n = 12, len(data)
    u32 = struct.Struct("<I").unpack_from
    u64 = struct.Struct("<Q").unpack_from

    def string(at):
        ln = u32(data, at)[0]
        return data[at + 4:at + 4 + ln].decode("latin1"), at + 4 + ln

    sizes = (1, 2, 4, 8)
    fmt = {1: "B", 2: "H", 4: "I", 8: "Q"}
    while i < n:
        t = data[i]
        i += 1
        if t == 0x01:
            yield ("pc", u32(data, i)[0])
            i += 4
        elif 0x10 <= t <= 0x17:
            size = sizes[t & 3]
            a, b = struct.unpack_from("<" + fmt[size] * 2, data, i + 4)
            yield ("cmp", u32(data, i)[0], a, b, size, bool(t & 4))
            i += 4 + 2 * size
        elif t == 0x18:
            yield ("cmpf",) + struct.unpack_from("<Iff", data, i)
            i += 12
        elif t == 0x19:
            yield ("cmpf",) + struct.unpack_from("<Idd", data, i)
            i += 20
        elif t == 0x20:
            yield ("switch",) + struct.unpack_from("<IQI", data, i)
            i += 16
        elif t == 0x30:
            yield ("enter",) + struct.unpack_from("<II", data, i)
            i += 8
        elif t == 0x31:
            yield ("exit", u32(data, i)[0])
            i += 4
        elif t == 0x6f:
            yield ("check", u32(data, i)[0])
            i += 4
        elif t == 0x80:
            frag, nxt = struct.unpack_from("<QQ", data, i)
            sec, at = string(i + 16)
            subseg, addr, fix, var, typ, subtype, off, sym, runs, total = struct.unpack_from("<IQIIIIQQII", data, at)
            at += struct.calcsize("<IQIIIIQQII")
            changes = []
            for _ in range(runs):
                start, ln = struct.unpack_from("<II", data, at)
                changes.append((start, data[at + 8:at + 8 + ln]))
                at += 8 + ln
            yield ("frag", frag, nxt, sec, subseg, addr, fix, var, typ, subtype, off, sym, total, changes)
            i = at
        elif t == 0x81:
            fix, frag, where, size, flags, addsy, subsy, off, rtype, addnum = struct.unpack_from("<QQIBBQQQIQ", data, i)
            name, at = string(i + 58)
            yield ("fix", fix, frag, where, size, flags, addsy, subsy, off, rtype, addnum, name)
            i = at
        elif t == 0x82:
            sym = u64(data, i)[0]
            name, at = string(i + 8)
            xop, xnum, xsym, frag = struct.unpack_from("<IQQQ", data, at)
            sec, at = string(at + 28)
            flags, value = struct.unpack_from("<IQ", data, at)
            yield ("sym", sym, name, xop, xnum, xsym, frag, sec, flags, value)
            i = at + 12
        elif t == 0x83:
            yield ("gone", GONE[data[i]], u64(data, i + 1)[0])
            i += 9
        elif t == 0x84:
            begin = data[i]
            name, at = string(i + 1)
            yield ("phase", name, bool(begin))
            i = at
        elif t == 0x90:
            kind = data[i]
            pline, lline = struct.unpack_from("<Ii", data, i + 1)
            text, at = string(i + 9)
            opcode, place = struct.unpack_from("<IQ", data, at)
            yield ("line", LINE_KIND[kind], pline, lline, text, opcode, place)
            i = at + 12
        elif t == 0x91:
            name, at = string(i)
            ln = u32(data, at)[0]
            yield ("input", name, data[at + 4:at + 4 + ln])
            i = at + 4 + ln
        elif t == 0x9f:
            yield ("wide", u64(data, i)[0])
            i += 8
        else:
            raise ValueError("unknown GAS ledger record 0x%02x at byte %d of %s" % (t, i - 1, path))


def line_map(path, source):
    """{line the assembler counted: (line of the .s file or None, why)}.

    The assembler parses read_asm's rewrite of the source, not the source.
    The rewrite only drops CRs and C comments and inserts "nop" lines, so
    the two align line by line; an inserted line maps to None.  Anything
    else is reported, never guessed."""
    text = next((r[2] for r in read(path) if r[0] == "input"), None)
    if text is None:
        raise ValueError("ledger has no input record: %s" % path)
    mine = text.decode("latin1").split("\n")
    orig = Path(source).read_text(encoding="latin1").replace("\r\n", "\n").split("\n")
    out, j = {}, 0
    for k, line in enumerate(mine, 1):
        if j < len(orig) and line == orig[j]:
            out[k] = (j + 1, "source")
            j += 1
        elif line.strip() == "nop" and (j >= len(orig) or orig[j].strip() != "nop"):
            out[k] = (None, "vr4300_mulmul_fix")
        else:
            out[k] = (None, "unexplained")
    return out


def final_frags(path):
    """Every frag's last recorded layout and bytes, in first-seen order, plus whether it is still live."""
    frags = {}
    for r in read(path):
        if r[0] == "frag":
            _, frag, nxt, sec, subseg, addr, fix, var, typ, subtype, off, sym, total, changes = r
            f = frags.get(frag)
            if f is None:
                f = frags[frag] = {"bytes": bytearray(), "live": True}
            b = f["bytes"]
            if len(b) < total:
                b.extend(b"\0" * (total - len(b)))
            del b[total:]
            for start, chunk in changes:
                b[start:start + len(chunk)] = chunk
            f.update(next=nxt, sec=sec, subseg=subseg, addr=addr, fix=fix, var=var, type=typ, offset=off, live=True)
        elif r[0] == "gone" and r[1] == "frag" and r[2] in frags:
            frags[r[2]]["live"] = False
    return frags


RS_FILL = None  # set by section_image from the frag types seen; see note there


def replay(path):
    """{section: bytes}: each live frag's fixed part at its address, then its fill
    pattern (the variable part) repeated fr_offset times, as write.c writes it."""
    out = {}
    for f in final_frags(path).values():
        if not f["live"] or not f["sec"]:
            continue
        img = out.setdefault(f["sec"], bytearray())
        fixed = bytes(f["bytes"][:f["fix"]])
        tail = bytes(f["bytes"][f["fix"]:f["fix"] + f["var"]]) * max(0, f["offset"] if f["offset"] < (1 << 40) else 0)
        end = f["addr"] + len(fixed) + len(tail)
        if len(img) < end:
            img.extend(b"\0" * (end - len(img)))
        img[f["addr"]:end] = fixed + tail
    return {k: bytes(v) for k, v in out.items()}


SHT = {1: "progbits", 7: "note", 0x70000006: "mips_reginfo"}


def object_sections(obj):
    """{section: bytes} for every section whose bytes are content (not symbols,
    strings or relocations, which BFD writes from symbols and fixups), read
    straight from the ELF32 big-endian section headers."""
    d = Path(obj).read_bytes()
    if d[:4] != b"\x7fELF" or d[4] != 1 or d[5] != 2:
        raise ValueError("not a 32-bit big-endian ELF: %s" % obj)
    shoff, = struct.unpack_from(">I", d, 0x20)
    entsize, shnum, shstrndx = struct.unpack_from(">HHH", d, 0x2e)
    heads = [struct.unpack_from(">IIIIII", d, shoff + k * entsize) for k in range(shnum)]
    strtab = heads[shstrndx]
    names = d[strtab[4]:strtab[4] + strtab[5]]
    out = {}
    for name, typ, flags, addr, off, size in heads:
        if typ in SHT:
            out[names[name:names.index(b"\0", name)].decode("latin1")] = d[off:off + size]
    return out


def check(path, obj):
    """Compare the replayed section images with the object's own sections.  A
    content section with no frags at all is counted as written elsewhere
    (BFD's back end), not as agreement."""
    mine, real = replay(path), object_sections(obj)
    rep = {"sections": 0, "equal": 0, "bytes": 0, "not_from_frags": [], "differ": []}
    for name, data in real.items():
        if name not in mine:
            rep["not_from_frags"].append({"section": name, "bytes": len(data)})
            continue
        rep["sections"] += 1
        rep["bytes"] += len(data)
        got = mine.get(name, b"")
        if got[:len(data)] == data and not any(got[len(data):]):
            rep["equal"] += 1
        else:
            first = next((k for k in range(min(len(got), len(data))) if got[k] != data[k]), min(len(got), len(data)))
            rep["differ"].append({"section": name, "object_bytes": len(data), "replayed_bytes": len(got), "first_difference": first})
    return rep


def word_history(path):
    """{(section, final offset of the word): [writes]}.  A write is one recorded
    change to any of the word's four bytes, with what was being assembled: the
    input line, the instruction being appended, the macro, the assembler call
    stack (addresses; Symbols resolves them), and for writes while the object
    is written, the fixup at that place and the line that created it."""
    lines, appends, macros, stack = [], [], [], []
    by_frag = collections.defaultdict(list)
    fix_at = {}                     # (frag, where) -> line that created the fixup
    made_at = {}                    # frag -> line when it got a variable tail (.align, .space, fill)
    cur_bytes = {}                  # frag -> its bytes as of the current record
    check_by, check_stack, phase, seq = None, [], None, 0
    for r in read(path):
        seq += 1
        t = r[0]
        if t == "enter":
            stack.append(r[1])
        elif t == "exit":
            while stack and stack[-1] != r[1]:
                stack.pop()
            if stack:
                stack.pop()
        elif t == "fix":
            fix_at.setdefault((r[2], r[3]), {"line": dict(lines[-1]) if lines else None, "symbol": r[11], "r_type": r[9],
                                             "size": r[4]})
        elif t == "line":
            kind = r[1]
            if kind == "insn" or kind == "directive":
                lines.append({"kind": kind, "line": r[2], "text": r[4]})
            elif kind in ("insn_end", "directive_end") and lines:
                lines.pop()
            elif kind == "append":
                appends.append({"mnemonic": r[4], "opcode": r[5], "in_place": r[6] != 0})
            elif kind == "append_end" and appends:
                appends.pop()
            elif kind == "macro":
                macros.append(r[4])
            elif kind == "macro_end" and macros:
                macros.pop()
        elif t == "check":
            check_by, check_stack = r[1], list(stack[-6:])
        elif t == "phase":
            phase = r[1] if r[2] else None
        elif t == "frag":
            if r[8] in (RS_ALIGN, RS_ALIGN_CODE, RS_FILL, RS_SPACE) and r[7] and r[1] not in made_at:
                made_at[r[1]] = {"line": dict(lines[-1]) if lines else None, "type": RS_NAMES.get(r[8], r[8])}
            # Keep each frag's bytes current, so every write knows the full value
            # of each word it touched before and after (word = 4 bytes from the
            # frag start; text frags start word-aligned).
            cur = cur_bytes.setdefault(r[1], bytearray())
            total = r[12]
            if len(cur) < total:
                cur.extend(b"\0" * (total - len(cur)))
            del cur[total:]
            for start, chunk in r[13]:
                before = {k: bytes(cur[k:k + 4]).hex() for k in range(start - start % 4, start + len(chunk), 4)}
                cur[start:start + len(chunk)] = chunk
                after = {k: bytes(cur[k:k + 4]).hex() for k in before}
                by_frag[r[1]].append({"seq": seq, "start": start, "end": start + len(chunk), "by": check_by,
                                      "stack": check_stack, "bytes": chunk.hex(), "before": before, "after": after,
                                      "line": dict(lines[-1]) if lines else None, "append": dict(appends[-1]) if appends else None,
                                      "macro": macros[-1] if macros else None, "writing": phase is not None})
    frags = final_frags(path)
    out = {}
    for frag, f in frags.items():
        if not f["live"] or not f["sec"]:
            continue
        writes = by_frag.get(frag, [])
        for k in range(0, f["fix"] - f["fix"] % 4, 4):
            hits = []
            for w in writes:
                if w["start"] < k + 4 and w["end"] > k:
                    h = {x: y for x, y in w.items() if x not in ("before", "after")}
                    h["before_word"], h["after_word"] = w["before"].get(k), w["after"].get(k)
                    hits.append(h)
            for w in hits:
                if w["writing"]:
                    for where in range(k, k + 4):
                        if (frag, where) in fix_at:
                            w["fixup"] = fix_at[(frag, where)]
                            break
            out[(f["sec"], f["addr"] + k)] = {"word": bytes(f["bytes"][k:k + 4]).hex(), "writes": hits}
        # The variable tail as written: the fill pattern fr_offset times (alignment padding).
        pattern = bytes(f["bytes"][f["fix"]:f["fix"] + f["var"]])
        if pattern and 0 < f["offset"] < (1 << 24):
            tail = pattern * f["offset"]
            start = f["addr"] + f["fix"]
            for k in range((-start) % 4, len(tail) - 3, 4):
                out[(f["sec"], start + k)] = {"word": tail[k:k + 4].hex(), "writes": [], "fill": made_at.get(frag)}
    # Copies: in one check, word S became value v while word W stopped being v.
    # S's content was moved from W (a delay-slot swap); its origin is the
    # write that first gave W that value.
    changed_at = collections.defaultdict(list)
    for key, g in out.items():
        for w in g["writes"]:
            if w["before_word"] != w["after_word"]:
                changed_at[w["seq"]].append((key, w))
    for key, g in out.items():
        content = [w for w in g["writes"] if not w["writing"] and w["after_word"] and int(w["after_word"], 16)]
        if not content:
            continue
        last = content[-1]
        for other, w in changed_at[last["seq"]]:
            if other == key or not w["before_word"] or w["before_word"] != last["after_word"]:
                continue
            origin = next((x for x in out[other]["writes"] if x["after_word"] == last["after_word"] and x["seq"] < last["seq"]), None)
            if origin is not None:
                g["copied_from"] = {"section": other[0], "offset": other[1], "line": origin["line"], "seq": origin["seq"]}
                break
    return out


def decisions(path, symbols, section, offset, last=20):
    """Every recorded write to the word at (section, final offset), each with the
    input line, the assembler call stack and the comparisons the assembler
    evaluated just before it (source line in gas/bfd, function, both values)."""
    frag_k = None
    for frag, f in final_frags(path).items():
        if f["live"] and f["sec"] == section and f["addr"] <= offset < f["addr"] + f["fix"]:
            frag_k = (frag, offset - f["addr"])
    if frag_k is None:
        return []
    window, stack, lines, events = [], [], [], []
    check_by, check_stack, pending = None, [], []
    for r in read(path):
        t = r[0]
        if t in ("cmp", "switch"):
            window.append(r)
            if len(window) > 4 * last:
                del window[: len(window) - 2 * last]
        elif t == "enter":
            stack.append(r[1])
        elif t == "exit":
            while stack and stack[-1] != r[1]:
                stack.pop()
            if stack:
                stack.pop()
        elif t == "line" and r[1] in ("insn", "directive"):
            lines.append((r[2], r[4]))
        elif t == "line" and r[1] in ("insn_end", "directive_end") and lines:
            lines.pop()
        elif t == "check":
            check_by, check_stack, pending, window = r[1], list(stack[-8:]), window, []
        elif t == "frag" and r[1] == frag_k[0]:
            k = frag_k[1]
            for start, chunk in r[13]:
                if start < k + 4 and start + len(chunk) > k:
                    pcs = [x[1] for x in pending[-last:]]
                    where = symbols.resolve(pcs)
                    events.append({"line": lines[-1] if lines else None, "observed_at_exit_of": symbols.function(check_by) if check_by else None,
                                   "stack": [symbols.function(a) for a in check_stack],
                                   "bytes": {"start": start, "data": chunk.hex()},
                                   "comparisons_before": [{"where": where[x[1]], "fn": symbols.function(x[1]),
                                                           **({"a": x[2], "b": x[3]} if x[0] == "cmp" else {"switch": x[2]})}
                                                          for x in pending[-last:]]})
                    break
    return events


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["check", "decisions"])
    ap.add_argument("ledger", type=Path)
    ap.add_argument("obj", type=Path, nargs="?")
    ap.add_argument("--as", dest="as_bin", type=Path, help="the ledger assembler, for symbols")
    ap.add_argument("--section", default=".text")
    ap.add_argument("--offset", type=lambda v: int(v, 0), default=0)
    ap.add_argument("--last", type=int, default=20)
    a = ap.parse_args()
    if a.cmd == "check":
        print(json.dumps(check(a.ledger, a.obj), indent=1))
    else:
        import ledger
        print(json.dumps(decisions(a.ledger, ledger.Symbols(a.as_bin), a.section, a.offset, a.last), indent=1))


if __name__ == "__main__":
    main()
