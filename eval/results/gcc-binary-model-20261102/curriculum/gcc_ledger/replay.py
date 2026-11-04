"""Replay check: the ledger's state records must rebuild every RTL dump GCC printed.

Starting from nothing, apply each recorded insn change and chain order in
stream order.  When toplev.c begins the dump_time block that prints a pass's
RTL, the replayed chain must equal what that dump contains: the same objects
in the same order, each with the same content.  Any difference means a change
happened that the ledger did not see (or saw wrongly).  This is what makes
"we recorded everything" a measured claim rather than a hope.

Comparison levels, all reported:
  order  - the uids of every object (insns, notes, labels, barriers) in order
  body   - each real insn's code and pattern
  full   - every printed field except the prev/next links, which the ledger
           rebuilds from the order instead of storing

  wsl: python3 replay.py <ledger.bin> <dump dir> --toplev <ledger build toplev.c>
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent.parent / "gcc-understanding-20261030"))
import rtl  # noqa: E402

import ledger  # noqa: E402

SUFFIX = {"rtl_dump_file": "rtl", "jump_opt_dump_file": "jump", "cse_dump_file": "cse", "loop_dump_file": "loop",
          "cse2_dump_file": "cse2", "flow_dump_file": "flow", "combine_dump_file": "combine",
          "sched_dump_file": "sched", "local_reg_dump_file": "lreg", "global_reg_dump_file": "greg",
          "sched2_dump_file": "sched2", "jump2_opt_dump_file": "jump2", "dbr_sched_dump_file": "dbr",
          "stack_reg_dump_file": "stack"}
OBJECTS = ("insn", "jump_insn", "call_insn", "note", "code_label", "barrier")


def dump_lines(toplev):
    """{toplev.c line of a dump_time TIMEVAR: dump suffix} for the blocks that print RTL."""
    # split("\n"), not splitlines(): GCC's sources contain form feeds, which
    # splitlines() treats as line breaks, shifting every line number.
    lines = Path(toplev).read_text(encoding="latin1").split("\n")
    out = {}
    for k, s in enumerate(lines):
        if "TIMEVAR (dump_time," not in s:
            continue
        for j in range(k, min(k + 20, len(lines))):
            m = re.search(r"print_rtl \((\w+_dump_file)", lines[j])
            if m:
                out[k + 1] = SUFFIX[m.group(1)]
                break
            if "});" in lines[j]:
                break
    return out


def form_key(form, level):
    if level == "body":
        return (rtl.code_of(form[0]), rtl.flat(form[4]) if len(form) > 4 else "")
    return rtl.flat([rtl.code_of(form[0]), form[1]] + form[4:])


def parse_text(text):
    value, _ = rtl.parse(text)
    return value


def snapshots(path, at):
    """{(function, dump): [(uid, text)...]} at the start of each RTL-printing dump block."""
    snaps, func, texts, order = {}, None, {}, []
    for r in ledger.read(path):
        t = r[0]
        if t == "func":
            func, texts, order = r[1], {}, []
        elif t == "insn":
            if r[2] != 2:
                texts[r[1]] = r[3]
        elif t == "order":
            order = r[1]
        elif t == "phase" and r[3] and r[1] == "dump_time" and r[2] in at and func:
            snaps[(func, at[r[2]])] = [(u, texts.get(u)) for u in order]
    return snaps


def compare(snaps, dumpdir, base="u.c"):
    report = {"dumps": 0, "order_equal": 0, "body_equal": 0, "full_equal": 0, "objects": 0,
              "body_mismatch": 0, "full_mismatch": 0, "missing_dump": 0, "first_failures": []}
    for (func, suffix), chain in sorted(snaps.items()):
        f = Path(dumpdir) / ("%s.%s" % (base, suffix))
        if not f.exists():
            report["missing_dump"] += 1
            continue
        funcs = rtl.split_functions(f.read_text(encoding="utf-8", errors="replace"))
        if func not in funcs:
            report["missing_dump"] += 1
            continue
        printed = [v for c, v in rtl.items(funcs[func]) if c in OBJECTS]
        report["dumps"] += 1
        uids = [int(v[1]) for v in printed]
        mine = [u for u, _ in chain]
        ok_order = uids == mine
        report["order_equal"] += ok_order
        bad_body = bad_full = 0
        mine_forms = {u: parse_text(t) for u, t in chain if t}
        for v in printed:
            u = int(v[1])
            report["objects"] += 1
            m = mine_forms.get(u)
            if m is None or form_key(m, "body") != form_key(v, "body"):
                bad_body += 1
                if len(report["first_failures"]) < 12:
                    report["first_failures"].append({"function": func, "dump": suffix, "uid": u, "level": "body",
                                                     "dump_text": rtl.flat(v)[:300], "ledger_text": rtl.flat(m)[:300] if m else None})
            elif form_key(m, "full") != form_key(v, "full"):
                bad_full += 1
                if len(report["first_failures"]) < 12:
                    report["first_failures"].append({"function": func, "dump": suffix, "uid": u, "level": "full",
                                                     "dump_text": rtl.flat(v)[:300], "ledger_text": rtl.flat(m)[:300]})
        report["body_mismatch"] += bad_body
        report["full_mismatch"] += bad_full
        report["body_equal"] += ok_order and not bad_body
        report["full_equal"] += ok_order and not bad_body and not bad_full
        if not ok_order and len(report["first_failures"]) < 12:
            report["first_failures"].append({"function": func, "dump": suffix, "level": "order",
                                             "dump_uids": uids[:60], "ledger_uids": mine[:60]})
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ledger", type=Path)
    ap.add_argument("dumps", type=Path)
    ap.add_argument("--toplev", type=Path, required=True)
    ap.add_argument("--base", default="u.c")
    a = ap.parse_args()
    at = dump_lines(a.toplev)
    print(json.dumps(compare(snapshots(a.ledger, at), a.dumps, a.base), indent=1))


if __name__ == "__main__":
    main()
