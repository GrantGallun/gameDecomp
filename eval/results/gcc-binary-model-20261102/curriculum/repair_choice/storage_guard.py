"""Recovery launcher: preserve frozen training code and add backing-disk checks."""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import shutil

FLOOR = 4 * 2**30


def check_space(paths=('/', '/mnt/c'), floor_bytes=FLOOR, usage=shutil.disk_usage):
    available = {}
    for path in paths:
        available[path] = usage(path).free
        if available[path] < floor_bytes:
            raise RuntimeError(f'Disk reserve at {path}: {available[path]} bytes < {floor_bytes}')
    return available


def run(arm, inputs, run_root, receipt):
    from common import HERE, sha, write_json
    free = check_space()
    import model
    import train
    original_guard = model.guard
    original_save = train._save_checkpoint

    def guarded_resources():
        check_space()
        original_guard()

    def guarded_save(*args, **kwargs):
        check_space()
        return original_save(*args, **kwargs)

    write_json(receipt, dict(
        schema='repair-choice-storage-recovery-v1',
        utc=datetime.now(timezone.utc).isoformat(),
        arm=arm, inputs=str(inputs), inputs_sha256=sha(inputs), run=str(run_root),
        launcher_sha256=sha(Path(__file__)), train_sha256=sha(HERE/'train.py'),
        model_sha256=sha(HERE/'model.py'), protocol_sha256=sha(HERE/'protocol.json'),
        starting_free_bytes=free, reserve_bytes=FLOOR,
        scope='Additional fail-closed checks before resource guards and checkpoint writes. '
              'Training math, initialization, examples, schedule and saved-checkpoint selection unchanged.'))
    model.guard = guarded_resources
    train._save_checkpoint = guarded_save
    try:
        train.fit(arm, inputs, run_root)
    except Exception as error:
        write_json(receipt.with_suffix('.failure.json'), dict(
            error_type=type(error).__name__, error=str(error),
            utc=datetime.now(timezone.utc).isoformat()))
        raise
    finally:
        model.guard = original_guard
        train._save_checkpoint = original_save


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('arm', choices=('plain', 'trace'))
    parser.add_argument('inputs', type=Path)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    args = parser.parse_args()
    run(args.arm, args.inputs, args.run, args.receipt)
