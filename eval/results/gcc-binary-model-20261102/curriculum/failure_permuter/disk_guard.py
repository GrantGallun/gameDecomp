"""Run a command, and kill its whole process group if the Windows C: drive gets low.

  wsl: python disk_guard.py --floor-gib 5 --record results/NAME.guard.json -- CMD ARGS...

Why: the WSL disk file lives on C: and grows as the guest writes. On 2026-11-05 six parallel
1,000-compile searches drove C: to 0 bytes and WSL stopped with I/O errors. Inside the guest
the disk still looks half empty, so the guest's own free space is no warning; /mnt/c is.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time

GIB = 2 ** 30


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--floor-gib', type=float, default=5.0)
    p.add_argument('--every', type=float, default=5.0)
    p.add_argument('--record', required=True)
    p.add_argument('cmd', nargs=argparse.REMAINDER)
    a = p.parse_args()
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == '--' else a.cmd
    start = shutil.disk_usage('/mnt/c').free
    if start < a.floor_gib * GIB:
        raise SystemExit(f'C: already below floor: {start / GIB:.2f} GiB')
    child = subprocess.Popen(cmd, start_new_session=True)
    low, tripped = start, False
    while child.poll() is None:
        free = shutil.disk_usage('/mnt/c').free
        low = min(low, free)
        if free < a.floor_gib * GIB:
            tripped = True
            os.killpg(child.pid, signal.SIGTERM)
            time.sleep(5)
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
            break
        time.sleep(a.every)
    code = child.wait()
    with open(a.record, 'w', encoding='utf-8') as f:
        json.dump(dict(cmd=cmd, exit=code, tripped=tripped, floor_gib=a.floor_gib, start_free_gib=round(start / GIB, 2),
                       lowest_free_gib=round(low / GIB, 2), end_free_gib=round(shutil.disk_usage('/mnt/c').free / GIB, 2)), f, indent=1)
    sys.exit(97 if tripped else code)


if __name__ == '__main__':
    main()
