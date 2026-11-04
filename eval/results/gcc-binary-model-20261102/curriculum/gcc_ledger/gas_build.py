"""Build the KMC assembler (GNU as 2.6, mips-kmc-elf) from source, plain or with the ledger.

Source: decompals/mips-binutils-2.6 at tag v0.3, commit 54514ded (2024-01-21), the
release the stock `as` in gcc-glass/bin came from. It is cloned once into
~/decomp/tools-src/kmc-binutils-2.6/src and never built in place: each build
copies it to a fresh --work folder. Configure and make follow the project's own
CI recipe (.github/workflows/build.yml).

  wsl: python3 gas_build.py --mode plain  --work ~/decomp/experiments/gas-plain-v1
       python3 gas_build.py --mode ledger --work ~/decomp/experiments/gas-ledger-v1

Writes <work>/bin/as and gas-build-<mode>-receipt.json beside this file.
"""
import argparse
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = Path.home() / "decomp/tools-src/kmc-binutils-2.6/src"
COMMIT = "54514ded39ceb32165a125ddba04ca5b551773a2"
IMAGE = "gas-ledger-builder:22.04"
CI_CFLAGS = "-static -fno-stack-protector -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=0"
CONFIGURE = ("./configure --target=mips-kmc-elf --prefix=/opt/cross --disable-gprof --disable-gdb --disable-werror "
             "--host=i386-pc-linux --build=i386-pc-linux")


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["plain", "ledger"], required=True)
    ap.add_argument("--work", type=Path, required=True)
    a = ap.parse_args()
    head = subprocess.check_output(["git", "-C", str(SRC), "rev-parse", "HEAD"], text=True).strip()
    assert head == COMMIT, "binutils source is not the pinned commit: " + head
    dirty = subprocess.check_output(["git", "-C", str(SRC), "status", "--porcelain"], text=True).strip()
    assert not dirty, "binutils source tree was modified"
    a.work.mkdir(parents=True, exist_ok=False)
    src = a.work / "src"
    shutil.copytree(SRC, src, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    cflags = CI_CFLAGS + " -g"
    extra = ""
    if a.mode == "ledger":
        import gas_patch
        gas_patch.patch(src)
        shutil.copy(HERE / "gas_rt.c", src / "gas" / "gas_rt.c")
        shutil.copy(HERE / "glcc", src / "glcc")
        (src / "glcc").chmod(0o755)
        # gas, bfd and opcodes are instrumented (bfd writes the ELF: section
        # order, relocations, symbols); libiberty stays plain.  gas_patch puts
        # gas_rt.o into as.new's objects; glcc leaves gas_rt.c uninstrumented.
        extra = "CC=/work/glcc"
    target = "as.new" if a.mode == "ledger" else ""
    script = (
        f"{CONFIGURE} > configure.log 2>&1 && "
        f'make -C bfd CFLAGS="{cflags}" {extra} && make -C opcodes CFLAGS="{cflags}" {extra} && '
        f'make -C libiberty CFLAGS="{cflags}" && make -C gas {target} CFLAGS="{cflags}" {extra}'
    )
    cmd = ["docker", "run", "--rm", "--user", "1000:1000", "--mount", f"type=bind,source={src},target=/work",
           "--workdir", "/work", IMAGE, "bash", "-ec", script]
    with (a.work / "build.log").open("w") as log:
        subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=3600)
    bindir = a.work / "bin"
    bindir.mkdir()
    shutil.copy2(src / "gas" / "as.new", bindir / "as")
    info = {"mode": a.mode, "source": "decompals/mips-binutils-2.6", "tag": "v0.3", "commit": head, "work": str(a.work),
            "image": subprocess.check_output(["docker", "image", "inspect", IMAGE, "--format", "{{.Id}}"], text=True).strip(),
            "script": script, "as": sha(bindir / "as"), "build_log": sha(a.work / "build.log"),
            "sources": {"gas_build.py": sha(Path(__file__))}}
    if a.mode == "ledger":
        info["sources"].update({"gas_rt.c": sha(HERE / "gas_rt.c"), "gas_patch.py": sha(HERE / "gas_patch.py"), "glcc": sha(HERE / "glcc")})
    (HERE / f"gas-build-{a.mode}-receipt.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(info["as"])


if __name__ == "__main__":
    main()
