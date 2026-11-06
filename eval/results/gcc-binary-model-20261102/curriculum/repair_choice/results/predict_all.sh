#!/bin/bash
# Seal the four fresh-panel arms, then the two trained arms on the fitting diagnostic.
set -euo pipefail
cd /mnt/c/Code/gameDecomp/eval/results/gcc-binary-model-20261102/curriculum/repair_choice
PY=~/decomp/train-venv/bin/python
RUN=/home/grant/decomp/experiments/repair-choice-model-v3
export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
OUT=results/fresh-v3
FIT=results/fitting-v3
for arm in plain trace; do
  echo "== base $arm"; $PY predict.py $arm panel/v3/paired-inputs.jsonl $OUT/base-$arm.jsonl --run $RUN --base
done
for arm in plain trace; do
  echo "== trained $arm"; $PY predict.py $arm panel/v3/paired-inputs.jsonl $OUT/trained-$arm.jsonl --run $RUN
done
for arm in plain trace; do
  echo "== fitting trained $arm"; $PY predict.py $arm data/fitting-diagnostic-paired.jsonl $FIT/trained-$arm.jsonl --run $RUN
done
echo ALLDONE
