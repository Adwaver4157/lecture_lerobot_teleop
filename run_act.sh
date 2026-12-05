#!/bin/bash
set -eu
cd "$(dirname "$0")"
repo="${ACT_REPO_ID:-Adwaver4157/record-test}"
HF_HUB_OFFLINE=1 OMP_NUM_THREADS=6 pixi run train --repo-id "$repo" --steps "${1:-100}" --device "${2:-cpu}" --batch-size 8 --num_workers=0 --dataset.root="${ACT_DATA_ROOT:-$HOME/.cache/huggingface/lerobot/$repo}" --dataset.video_backend=pyav --output-dir "outputs/train/act_$(date +%Y%m%d-%H%M%S)_$$"
