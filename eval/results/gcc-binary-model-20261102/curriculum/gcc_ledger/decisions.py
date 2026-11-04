"""Decisions: why an insn looks the way it does, from the ledger.

For one function and insn uid, every recorded change to that insn (its birth
into the pass pipeline, each pattern or metadata change, its removal) with:
  - the pass, and the GCC call stack when the change was observed
  - the comparisons cc1 evaluated in the window before it (GCC source line,
    function, both operand values), newest last
  - the insn's text after the change

  wsl: python3 decisions.py <ledger.bin[.gz]> --cc1 <ledger cc1> --function sum --uid 32 [--last 30]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import ledger


def trail(path, symbols, function, uid, last=30):
    events, window, stack, phases = [], [], [], []
    in_fn, check_by, check_stack = False, None, None
    for r in ledger.read(path):
        t = r[0]
        if t == "func":
            in_fn = r[1] == function
            window = []
        elif t == "filescope":
            in_fn = False
        if not in_fn:
            continue
        if t == "enter":
            stack.append(r[1])
        elif t == "exit":
            while stack and stack[-1] != r[1]:
                stack.pop()
            if stack:
                stack.pop()
        elif t == "phase":
            if r[3]:
                phases.append(r[1])
            elif phases:
                phases.pop()
        elif t in ("cmp", "switch"):
            window.append(r)
            if len(window) > 4 * last:
                del window[: len(window) - 2 * last]
        elif t == "check":
            check_by, check_stack = r[1], list(stack)
            pending = window
            window = []
        elif t == "insn" and r[1] == uid:
            pcs = [x[1] for x in pending[-last:]]
            where = symbols.resolve(pcs)
            comps = []
            for x in pending[-last:]:
                c = {"where": where[x[1]], "fn": symbols.function(x[1])}
                if x[0] == "cmp":
                    c.update(a=x[2], b=x[3], bytes=x[4], const=x[5])
                else:
                    c.update(switch=x[2])
                comps.append(c)
            events.append({"phase": phases[-1] if phases else "parse",
                           "kind": {0: "appears", 1: "pattern changed", 2: "leaves the chain", 3: "notes/links/code changed"}[r[2]],
                           "observed_at_exit_of": symbols.function(check_by) if check_by else "rest_of_compilation",
                           "stack": [symbols.function(a) for a in check_stack[-8:]],
                           "comparisons_before": comps, "text": r[3]})
    return events


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ledger", type=Path)
    ap.add_argument("--cc1", type=Path, required=True)
    ap.add_argument("--function", required=True)
    ap.add_argument("--uid", type=int, required=True)
    ap.add_argument("--last", type=int, default=30)
    a = ap.parse_args()
    print(json.dumps(trail(a.ledger, ledger.Symbols(a.cc1), a.function, a.uid, a.last), indent=1))


if __name__ == "__main__":
    main()
