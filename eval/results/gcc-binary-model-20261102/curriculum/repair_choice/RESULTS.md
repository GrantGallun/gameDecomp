# Bounded repair choice on the 360M: results

Choosing one listed edit, instead of writing a whole function, did not produce a new
byte-exact repair at the registered top-1 decision in any arm. Supplying candidate GCC
traces did not help: on the cases where the arms' choices compiled and linked, the trace arm made more of them worse than plain did. The larger
finding is upstream of the model: the frozen 16-option pool contains an exact fix for
only **1 of 20** fresh repairable functions, so choice quality was capped near zero before
any model ran.

## Fresh panel v3 (32 new projects; 20 repairable, 19 admitted, 10 release-exact)

| Arm | top-1 exact | top-3 exact | top-5 exact | best option picked (of 20) | own linked: improved / tied / worse |
|---|---:|---:|---:|---:|---|
| untrained, plain | 0 | 0 | 0 | 6 | 1 / 13 / 6 |
| untrained, trace | 0 | 0 | 0 | 6 | 1 / 12 / 7 |
| trained, plain | 0 | 1 | 1 | 5 | 0 / 11 / 7 |
| trained, trace | 0 | 0 | 1 | 3 | 0 / 7 / 12 |
| always KEEP | 0 | 0 | 0 | 13 | 0 / 20 / 0 |
| TRAIN family order (no model) | **1** | 1 | 1 | 7 | 2 / 10 / 8 |
| all 16 options compiled (ceiling) | 1 | | | | 7 functions improvable |

Release plus best repair: 11/32 at most. Registered thresholds: at least 2 new exacts
over KEEP/release for a repair signal, and at least 2 net over plain for a trace benefit.
**Neither was met.** The single exact (`save_report`, a hard-register declaration) was
found at top-1 only by the static TRAIN family order, not by a model.

The pool was compiled offline: 320 option compiles, 5.7 s, 310 linked with differing
instructions, 9 failed to compile, 1 exact. Sources: `panel/v3/pool-grades.json`,
`panel/v3/grading-gate.json`.

## Training: both arms memorized

| | plain | trace |
|---|---:|---:|
| best calibration loss (epoch) | 2.705 (2) | 2.693 (4) |
| calibration accuracy at best checkpoint | 2/31 | 3/31 |
| calibration loss after 8 passes | 4.71 | 3.22 |
| training loss, pass 1 -> pass 8 | 2.85 -> 0.52 | 2.85 -> 1.92 |

Uniform choice on calibration is 7.3%. The selected checkpoints were then scored on all
135 fitting rows they trained on (`results/fitting-diagnostic-v3.json`):

| 135 fitting rows | plain | trace | always KEEP | uniform |
|---|---:|---:|---:|---:|
| picked an accepted-best option | 17 (12.6%) | 22 (16.3%) | 14.1% | 10.1% |
| choice worse than KEEP / tied / better | 80 / 38 / 14 | 78 / 35 / 17 | | |

Even on its own training rows, neither checkpoint learned the decision. With 135
decisions, the loss curves are what memorization without transfer looks like.

## Operational record

The trace arm first failed writing its epoch-2 checkpoint when physical C: reached zero
bytes and the WSL disk went read-only (`results/train-trace.log`). After the 16.5 GB backup
relocation, Ubuntu, Docker Desktop and the WSL VM were all found stopped; a plain start of
Ubuntu mounted its disk cleanly (ext4 mounted r/w, no errors), so no shared WSL restart was
needed. Recovery, without changing training code or data:

- the interrupted `model-v2/trace` run is preserved untouched (its epoch-1 weights file is
  partly unallocated and its `checkpoints.jsonl` is empty);
- `model-v3/plain` is a symlink to `model-v2/plain` after verifying both checkpoint
  weights, `epochs.jsonl`, `checkpoints.jsonl` and `admission.json` against `complete.json`;
- the trace arm was retrained from the pinned base and frozen recipe in `model-v3/trace`
  through `storage_guard.py` (receipt `results/trace-recovery-launch.json`): 8 passes,
  272 updates, 408 s (plain: 266 s), peak 7,696 MiB reserved; best checkpoint epoch 4,
  step 136; epoch-1 calibration loss 2.8228 vs 2.8261 in the interrupted run (GPU
  nondeterminism at the fourth decimal);
- `fstrim` released 466 GiB inside the guest but the WSL disk file is not sparse, so C:
  free space did not change (12.8 GB); checkpoints reused the disk's internal slack.

Predictions: `results/fresh-v3/*.jsonl` (four sealed arms, 19/20 admitted each) and
`results/fitting-v3/*.jsonl`. Command record: `results/predict_all.sh`. A first launch of
that script did nothing because Git Bash rewrote its `/mnt/c` path; it was rerun with
`MSYS_NO_PATHCONV=1`. No fresh outcome was read before all four seals existed.

## What follows

The bottleneck the pool ceiling exposes is proposal coverage: 19 of 20 fresh functions
had no exact fix among 16 edits chosen without looking at where the diff is. The follow-up
is `../failure_permuter/`, which aims edits at the source lines the diff implicates.
