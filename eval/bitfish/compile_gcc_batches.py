"""Prepare and compile Batches 3, 4, 5 (3 x 600 = 1,800 strictly disjoint real C repos) with KMC GCC 2.7.2."""
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import time

REPOS_DIR = Path.home() / "decomp/gcc-corpus/repos"
MANIFEST = Path.home() / "decomp/gcc-corpus/manifest.jsonl"
CORPUS_DIR = Path.home() / "decomp/raw-binary-corpus"
USED_FILE = CORPUS_DIR / "used_repos.txt"

BLOCK_SUBSTRS = (
    "quake", "chipmunk", "zlib", "openlibm", "cjson", "tiny-aes", "tinyaes",
    "microui", "sbk", "snowboard", "n64", "decomp", "sm64", "oot", "zelda",
    "mario", "banjo", "dkr", "goldeneye", "papermario", "kirby", "starfox",
    "kissat",
)

def load_used() -> set[str]:
    used: set[str] = set()
    if USED_FILE.is_file():
        used.update(x.strip() for x in USED_FILE.read_text(encoding="utf8").splitlines() if x.strip())
    for d in ("/tmp/gcc_corpus_batch1", "/tmp/gcc_corpus_batch2"):
        p = Path(d)
        if p.is_dir():
            used.update(x.name for x in p.iterdir())
    # Also scan existing batch JSONLs in case /tmp was cleared
    for jp in CORPUS_DIR.glob("kmc_o2_gccbatch*.jsonl"):
        for line in jp.read_text(encoding="utf8", errors="replace").splitlines():
            try:
                used.add(json.loads(line).get("project", ""))
            except Exception:
                pass
    return used

def main() -> None:
    batch_nums = [int(x) for x in sys.argv[1:]] if len(sys.argv) > 1 else [3, 4, 5]
    per_batch = 600
    used = load_used()
    print(f"Already used/seen {len(used)} repos. Building batches {batch_nums} ({per_batch} repos each)...", flush=True)

    cands = []
    for line in MANIFEST.read_text(encoding="utf8", errors="replace").splitlines():
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("verdict") != "kept" or r.get("sealed"):
            continue
        cf = int(r.get("c_files") or 0)
        if not (4 <= cf <= 100):
            continue
        slug = str(r["repo"]).replace("/", "__")
        if slug in used or any(b in slug.lower() for b in BLOCK_SUBSTRS):
            continue
        rp = REPOS_DIR / slug
        if rp.is_dir():
            cands.append((int(r.get("stars") or 0), cf, slug, rp))

    rng = random.Random(20261221 + batch_nums[0])
    cands.sort(key=lambda x: -x[0])
    # Draw from all eligible kept repos (shuffled for domain diversity)
    pool = list(cands)
    rng.shuffle(pool)
    print(f"Eligible fresh repos available: {len(cands)} (drawing from top {len(pool)} shuffled)", flush=True)

    cursor = 0
    for bn in batch_nums:
        t0 = time.time()
        chosen = pool[cursor : cursor + per_batch]
        cursor += len(chosen)
        if not chosen:
            print(f"No more repos left for batch {bn}!", flush=True)
            break
        bdir = Path(f"/tmp/gcc_corpus_batch{bn}")
        if bdir.exists():
            for p in bdir.iterdir():
                p.unlink()
        else:
            bdir.mkdir(parents=True)
        for _st, _cf, slug, rp in chosen:
            os.symlink(rp, bdir / slug)
            used.add(slug)
        USED_FILE.write_text("\n".join(sorted(used)) + "\n", encoding="utf8")

        out_jsonl = CORPUS_DIR / f"kmc_o2_gccbatch{bn}.jsonl"
        print(f"\n=== BATCH {bn}: compiling {len(chosen)} repos -> {out_jsonl.name} ===", flush=True)
        cmd = [
            "/home/grant/decomp/train-venv/bin/python", "-u", "-m", "tools.raw_binary_units",
            "--roots", str(bdir),
            "--out", str(out_jsonl),
            "--recipes", "kmc-O2",
            "--max-context-bytes", "6000",
            "--max-fn-bytes", "3500",
            "--max-per-project", "200",
            "--jobs", "4",
        ]
        res = subprocess.run(cmd, cwd="/mnt/c/Code/gameDecomp")
        n_lines = sum(1 for _ in out_jsonl.open("rb")) if out_jsonl.is_file() else 0
        print(f"=== BATCH {bn} DONE: exit={res.returncode}, rows={n_lines}, elapsed={time.time()-t0:.1f}s ===", flush=True)

if __name__ == "__main__":
    main()
