"""Harvest: compile units with the ledger cc1 and keep everything, checked.

Per unit (one directory each under --out):
  u.c, u.i, u.s, u.c.<pass> dumps   the source, what cc1 read, what it wrote, its 13 dumps
  l.bin.gz                          the ledger (every block, comparison, call, state change, token,
                                    tree node, expansion, birth and output range)
  words.json                        each function's machine words paired with assembly lines
  replay.json                       the ledger rebuilds every dump (replay.py)
  chains.json, rows.jsonl.gz        per-word chains and their coverage (chains.py)
A unit counts only if the ledger build's object equals the stock compiler's
object (.text) and replay is exact; anything else is recorded with why.

  wsl: python3 harvest.py --bin ~/decomp/experiments/gcc-ledger-v6/bin --limit 50 --out ~/decomp/experiments/gcc-ledger-harvest
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
UNDERSTANDING = HERE.parent.parent.parent / "gcc-understanding-20261030"
sys.path.insert(0, str(UNDERSTANDING))
import rtl  # noqa: E402
import trace  # noqa: E402

import chains  # noqa: E402
import gas_ledger  # noqa: E402
import gate  # noqa: E402
import replay  # noqa: E402

STOCK = Path.home() / "decomp/tools-src/gcc-glass/bin"
FLAGS = gate.FLAGS


def run(cmd, cwd, env=None):
    return subprocess.run(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=1800)


def one(job):
    key, text, bindir, out = job[:4]
    gas_bin = job[4] if len(job) > 4 else None
    d = out / key
    if (d / "done.json").exists():
        return json.loads((d / "done.json").read_text())
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    result = {"key": key}
    try:
        (d / "u.c").write_text(text, encoding="utf-8", errors="surrogateescape")
        env = {**os.environ, "COMPILER_PATH": str(bindir), "GCC_LEDGER": str(d / "l.bin"), "GCC_LEDGER_STATE": "1"}
        # setarch -R: without address randomisation the ledger is byte-identical
        # run to run.  With it, GCC's pointer-keyed hash tables take different
        # paths (the output does not change, the recorded control flow does).
        p = run(["setarch", "-R", str(bindir / "gcc"), *FLAGS, "-da", "-dp", "-save-temps", "-S", "u.c", "-o", "u.s"], d, env)
        if p.returncode:
            result["verdict"] = "ledger compile failed"
            result["stderr"] = p.stderr[-300:]
            return finish(d, result)
        senv = {**os.environ, "COMPILER_PATH": str(STOCK)}
        p = run([str(STOCK / "gcc"), *FLAGS, "-c", "u.c", "-o", "plain.o"], d, senv)
        if p.returncode:
            result["verdict"] = "stock compile failed"
            return finish(d, result)
        given = trace.assembler_args(FLAGS)
        run([str(STOCK / "as"), *given, "-o", "u.o", "u.s"], d, senv)
        real = trace.text_bytes(d / "u.o", d)
        if real != trace.text_bytes(d / "plain.o", d):
            result["verdict"] = "ledger object differs from stock"
            return finish(d, result)
        assembly = (d / "u.s").read_text(encoding="utf-8", errors="replace")
        (d / "n.s").write_text(re.sub(r"(?m)^\t\.set\treorder$", "\t.set\tnoreorder", "\t.set\tnoreorder\n" + assembly), encoding="utf-8")
        with open(d / "n.lst", "w", encoding="utf-8") as lst:
            subprocess.run([str(STOCK / "as"), *[x for x in given if not x.startswith("-O")], "-O0", "--vr4300mul-off", "-a", "-o", "n.o", "n.s"],
                           cwd=d, stdout=lst, stderr=subprocess.PIPE, text=True, timeout=600)
        words, failed = rtl.asm_words(trace.shifted(d / "n.lst"), assembly, trace.function_words(d / "u.o", real),
                                      trace.function_words(d / "n.o", trace.text_bytes(d / "n.o", d)))
        (d / "words.json").write_text(json.dumps(words), encoding="utf-8")
        result["unpaired_functions"] = failed
        rep = replay.compare(replay.snapshots(d / "l.bin", replay.dump_lines(bindir.parent / "src/toplev.c")), d)
        (d / "replay.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
        result["replay"] = {k: rep[k] for k in ("dumps", "order_equal", "body_equal", "full_equal", "objects", "missing_dump")}
        gas_path = None
        if gas_bin:
            # The assembler's own ledger: same input, same arguments; its object
            # must equal the stock assembler's whole object, and its recorded
            # frag changes must rebuild every content section.
            genv = {**senv, "GAS_LEDGER": str(d / "gas.bin")}
            p = run(["setarch", "-R", str(gas_bin), *given, "-o", "g.o", "u.s"], d, genv)
            if p.returncode or (d / "g.o").read_bytes() != (d / "u.o").read_bytes():
                result["verdict"] = "ledger assembler object differs from stock"
                return finish(d, result)
            grep = gas_ledger.check(d / "gas.bin", d / "u.o")
            (d / "gas_replay.json").write_text(json.dumps(grep, indent=1), encoding="utf-8")
            result["gas_replay"] = {k: grep[k] for k in ("sections", "equal", "bytes")}
            result["gas_replay"]["not_from_frags"] = len(grep["not_from_frags"])
            if grep["differ"] or grep["not_from_frags"]:
                result["verdict"] = "assembler replay inexact"
                return finish(d, result)
            gas_path = d / "gas.bin"
        cov, rows, funcs = chains.analyse(d, bindir / "cc1", bindir.parent / "src", gas_path, gas_bin)
        (d / "chains.json").write_text(json.dumps({"coverage": cov, "functions": funcs}, indent=1), encoding="utf-8")
        with gzip.open(d / "rows.jsonl.gz", "wt", encoding="utf-8") as g:
            for r in rows:
                g.write(json.dumps(r) + "\n")
        result["coverage"] = cov
        result["ledger_bytes"] = (d / "l.bin").stat().st_size
        result["ledger_sha256"] = hashlib.sha256((d / "l.bin").read_bytes()).hexdigest()
        with open(d / "l.bin", "rb") as src, gzip.open(d / "l.bin.gz", "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst)
        (d / "l.bin").unlink()
        if gas_path:
            result["gas_ledger_bytes"] = gas_path.stat().st_size
            result["gas_ledger_sha256"] = hashlib.sha256(gas_path.read_bytes()).hexdigest()
            with open(gas_path, "rb") as src, gzip.open(d / "gas.bin.gz", "wb", compresslevel=6) as dst:
                shutil.copyfileobj(src, dst)
            gas_path.unlink()
            (d / "g.o").unlink()
        for f in ("n.s", "n.lst", "n.o", "plain.o"):
            (d / f).unlink(missing_ok=True)
        ok = rep["dumps"] > 0 and rep["full_equal"] == rep["dumps"] and not rep["missing_dump"]
        result["verdict"] = "ok" if ok else "replay inexact"
    except Exception as e:  # recorded, never hidden
        result["verdict"] = "error"
        result["error"] = "".join(traceback.format_exception_only(type(e), e))[-500:]
    return finish(d, result)


def reanalyse(job):
    """Recompute chains for a finished unit from its stored ledgers (no compile)."""
    d, bindir, gas_bin = job
    result = json.loads((d / "done.json").read_text())
    if result.get("verdict") != "ok":
        return result
    gas_path = d / "gas.bin.gz" if (d / "gas.bin.gz").exists() else None
    cov, rows, funcs = chains.analyse(d, bindir / "cc1", bindir.parent / "src", gas_path, gas_bin if gas_path else None)
    (d / "chains.json").write_text(json.dumps({"coverage": cov, "functions": funcs}, indent=1), encoding="utf-8")
    with gzip.open(d / "rows.jsonl.gz", "wt", encoding="utf-8") as g:
        for r in rows:
            g.write(json.dumps(r) + "\n")
    result["coverage"] = cov
    return finish(d, result)


def finish(d, result):
    (d / "done.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--limit", type=int, default=50)
    ap.add_argument("--stride", type=int, default=41)
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--gas", type=Path, default=None, help="the ledger assembler (as) to record with")
    ap.add_argument("--reanalyse", action="store_true", help="recompute chains of finished units from their stored ledgers")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    if a.reanalyse:
        jobs = [(d, a.bin, a.gas) for d in sorted(a.out.iterdir()) if (d / "done.json").exists()]
        work = reanalyse
    else:
        jobs = [(hashlib.sha256(u.encode()).hexdigest()[:16], t, a.bin, a.out, a.gas) for u, t in gate.units(a.limit, a.stride)]
        work = one
    results = []
    with concurrent.futures.ProcessPoolExecutor(a.jobs) as ex:
        for r in ex.map(work, jobs):
            results.append(r)
            print(r["key"], r["verdict"], json.dumps(r.get("replay", {})), flush=True)
    total = {}
    for r in results:
        total[r["verdict"]] = total.get(r["verdict"], 0) + 1
    cov = {}
    for r in results:
        if r["verdict"] == "ok":
            for k, v in r["coverage"].items():
                cov[k] = cov.get(k, 0) + v
    gas_rep = {k: sum(r.get("gas_replay", {}).get(k, 0) for r in results) for k in ("sections", "equal", "bytes", "not_from_frags")}
    summary = {"bin": str(a.bin), "gas": str(a.gas) if a.gas else None, "units": len(results), "verdicts": total, "coverage": cov,
               "gas_replay": gas_rep,
               "replay": {k: sum(r.get("replay", {}).get(k, 0) for r in results) for k in ("dumps", "order_equal", "body_equal", "full_equal", "objects")}}
    (a.out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
