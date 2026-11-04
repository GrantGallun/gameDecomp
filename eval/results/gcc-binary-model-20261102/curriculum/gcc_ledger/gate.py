"""Gate: the ledger cc1 must produce exactly what the stock cc1 produces.

Each unit is compiled three ways with the KMC -O2 recipe and -da -dp:
stock cc1, ledger cc1 with recording off, ledger cc1 recording everything
(GCC_LEDGER_STATE=1).  The assembly, every pass dump and the object must be
byte-identical across all three.  Units that the stock compiler rejects are
counted, not hidden.

  wsl: python3 gate.py --bin ~/decomp/experiments/gcc-ledger-v4/bin --limit 40
"""
import argparse
import concurrent.futures
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path("/mnt/c/Code/gameDecomp")
sys.path.insert(0, str(REPO))
import tools.compiler_recipes as cr  # noqa: E402

STOCK = Path.home() / "decomp/tools-src/gcc-glass/bin"
GENERAL = Path.home() / "decomp/experiments/edit-capability-20261002/public/general-units-v2.jsonl"
FLAGS = cr.RECIPES["kmc-O2"]["flags"]
WORK = Path.home() / "decomp/experiments/gcc-ledger-gate"


def units(limit, stride):
    out = []
    with open(GENERAL, encoding="utf-8") as f:
        for k, line in enumerate(f):
            if k % stride:
                continue
            r = json.loads(line)
            if r.get("split") != "train":
                continue
            out.append((r["id"], r["context"] + "\n" + r["original_fn"]))
            if len(out) >= limit:
                break
    return out


def build(bindir, d, text, env_extra):
    d.mkdir()
    (d / "u.c").write_text(text, encoding="utf-8", errors="surrogateescape")
    env = {**os.environ, "COMPILER_PATH": str(bindir), **env_extra}
    env.pop("GCC_LEDGER", None) if "GCC_LEDGER" not in env_extra else None
    t = time.time()
    p = subprocess.run([str(bindir / "gcc"), *FLAGS, "-da", "-dp", "-S", "u.c", "-o", "u.s"], cwd=d, env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=1800)
    secs = time.time() - t
    q = subprocess.run([str(bindir / "gcc"), *FLAGS, "-c", "u.c", "-o", "u.o"], cwd=d,
                       env={k: v for k, v in env.items() if k not in ("GCC_LEDGER", "GCC_LEDGER_STATE")},
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=1800)
    files = {}
    for f in sorted(d.iterdir()):
        if f.name.startswith("u.") and f.name not in ("u.c",) and f.is_file():
            files[f.name] = hashlib.sha256(f.read_bytes()).hexdigest()
    return {"rc": p.returncode, "rc_obj": q.returncode, "files": files, "secs": secs}


def one(job):
    uid, text, bins = job
    with tempfile.TemporaryDirectory(prefix="g", dir=WORK / "work") as tmp:
        tmp = Path(tmp)
        stock = build(STOCK, tmp / "stock", text, {})
        if stock["rc"] or stock["rc_obj"]:
            return {"id": uid, "verdict": "stock rejects"}
        off = build(bins, tmp / "off", text, {})
        led = tmp / "ledger.bin"
        on = build(bins, tmp / "on", text, {"GCC_LEDGER": str(led), "GCC_LEDGER_STATE": "1"})
        size = led.stat().st_size if led.exists() else -1
        verdict = "identical" if stock["files"] == off["files"] == on["files"] and off["rc"] == on["rc"] == 0 else "DIFFERS"
        row = {"id": uid, "verdict": verdict, "ledger_bytes": size, "secs_stock": round(stock["secs"], 3),
               "secs_on": round(on["secs"], 3), "files": len(stock["files"])}
        if verdict != "identical":
            row["diff"] = {k: [stock["files"].get(k), off["files"].get(k), on["files"].get(k)]
                           for k in set(stock["files"]) | set(off["files"]) | set(on["files"])
                           if not (stock["files"].get(k) == off["files"].get(k) == on["files"].get(k))}
            row["rc"] = [off["rc"], on["rc"]]
        return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", type=Path, required=True)
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--stride", type=int, default=97)
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--out", type=Path, default=HERE / "gate-receipt.json")
    a = ap.parse_args()
    (WORK / "work").mkdir(parents=True, exist_ok=True)
    jobs = [(u, t, a.bin) for u, t in units(a.limit, a.stride)]
    rows = []
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        for r in ex.map(one, jobs):
            rows.append(r)
            print(r["verdict"], r["id"][:70], r.get("ledger_bytes", ""), r.get("secs_on", ""), flush=True)
    counts = {}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    receipt = {"bin": str(a.bin), "cc1": hashlib.sha256((a.bin / "cc1").read_bytes()).hexdigest(),
               "flags": FLAGS, "units": len(rows), "counts": counts, "rows": rows}
    a.out.write_text(json.dumps(receipt, indent=1) + "\n", encoding="utf-8")
    print(counts)


if __name__ == "__main__":
    main()
