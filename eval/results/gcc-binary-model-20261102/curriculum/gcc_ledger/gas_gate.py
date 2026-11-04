"""Gate: an assembler built from source must produce exactly what the stock KMC `as` does.

For each harvested unit, assemble its u.s two ways, as the pipeline does:
  real     - the driver's own assembler arguments (trace.assembler_args)
  listing  - the noreorder copy with -O0 --vr4300mul-off -a (trace.py / harvest.py)
with the stock `as` and the candidate, and compare the whole object (every
section, symbol and relocation) and the listing text byte for byte.  With
--ledger the candidate also runs with GAS_LEDGER set: recording must not
change a byte either.

  wsl: python3 gas_gate.py --as ~/decomp/experiments/gas-plain-v1/bin/as --units ~/decomp/experiments/gcc-ledger-harvest-v8r
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent.parent / "gcc-understanding-20261030"))
import trace  # noqa: E402

import gate  # noqa: E402

STOCK = Path.home() / "decomp/tools-src/gcc-glass/bin/as"


def assemble(asm, args, src, work, tag, env, listing):
    obj = work / f"{tag}.o"
    p = subprocess.run(["setarch", "-R", str(asm), *args, "-o", str(obj), str(src)], cwd=work, env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)
    out = {"rc": p.returncode, "obj": hashlib.sha256(obj.read_bytes()).hexdigest() if obj.exists() else None,
           "stderr": hashlib.sha256(p.stderr).hexdigest()}
    if listing:
        out["listing"] = hashlib.sha256(p.stdout).hexdigest()
    return out


def one(job):
    unit, cand, ledger = job
    given = trace.assembler_args(gate.FLAGS)
    lst = [x for x in given if not x.startswith("-O")] + ["-O0", "--vr4300mul-off", "-a"]
    with tempfile.TemporaryDirectory(prefix="gg", dir=gate.WORK / "work") as t:
        t = Path(t)
        s = (unit / "u.s").read_text(encoding="utf-8", errors="replace")
        (t / "u.s").write_text(s, encoding="utf-8")
        (t / "n.s").write_text(re.sub(r"(?m)^\t\.set\treorder$", "\t.set\tnoreorder", "\t.set\tnoreorder\n" + s), encoding="utf-8")
        base = {k: v for k, v in os.environ.items() if k != "GAS_LEDGER"}
        cenv = {**base, "GAS_LEDGER": str(t / "gas.bin")} if ledger else base
        row = {"unit": unit.name}
        for mode, src, args, listing in (("real", t / "u.s", given, False), ("listing", t / "n.s", lst, True)):
            a = assemble(STOCK, args, src, t, "stock_" + mode, base, listing)
            b = assemble(cand, args, src, t, "cand_" + mode, cenv, listing)
            row[mode] = "identical" if a == b else {"stock": a, "candidate": b}
        if ledger:
            row["ledger_bytes"] = (t / "gas.bin").stat().st_size if (t / "gas.bin").exists() else -1
        row["verdict"] = "identical" if row["real"] == row["listing"] == "identical" else "DIFFERS"
        return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--as", dest="cand", type=Path, required=True)
    ap.add_argument("--units", type=Path, required=True)
    ap.add_argument("--ledger", action="store_true")
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--out", type=Path, default=None)
    a = ap.parse_args()
    (gate.WORK / "work").mkdir(parents=True, exist_ok=True)
    units = sorted(d for d in a.units.iterdir() if (d / "u.s").exists())
    rows = []
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        for r in ex.map(one, [(u, a.cand, a.ledger) for u in units]):
            rows.append(r)
            if r["verdict"] != "identical":
                print(json.dumps(r)[:600], flush=True)
    counts = {}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    receipt = {"stock": str(STOCK), "stock_sha256": hashlib.sha256(STOCK.read_bytes()).hexdigest(), "candidate": str(a.cand),
               "candidate_sha256": hashlib.sha256(a.cand.read_bytes()).hexdigest(), "ledger": a.ledger, "units": len(rows),
               "counts": counts, "rows": rows}
    out = a.out or HERE / ("gas-gate-ledger-receipt.json" if a.ledger else "gas-gate-plain-receipt.json")
    out.write_text(json.dumps(receipt, indent=1) + "\n", encoding="utf-8")
    print(counts)


if __name__ == "__main__":
    main()
