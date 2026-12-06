# Running MolmoAct2 (SO-100/101) on a real arm

🇯🇵 日本語版: [molmoact2_so101_ja.md](./molmoact2_so101_ja.md)

How to run the pretrained VLA "MolmoAct2" on an SO-101 as-is (zero-shot), without collecting your own data.
The checkpoint is [`lerobot/MolmoAct2-SO100_101-LeRobot`](https://huggingface.co/lerobot/MolmoAct2-SO100_101-LeRobot).

> **Verification status (2026-11-28)**: building the environment, importing the policy, and argument parsing of the
> `eval` command were checked on macOS. Loading the model and moving a real arm need an NVIDIA GPU and hardware, and are
> **not verified yet**. Have a staff member do the first run.

## 0. What you need

| Item | Requirement | Source |
|---|---|---|
| PC | Linux + NVIDIA GPU | The LeRobot docs state an NVIDIA GPU is required |
| GPU memory | under 16 GB with `bfloat16`, about 24–26 GB with `float32` | Model card of the original checkpoint |
| Disk | at least 50 GB free | Two sets of weights (21.8 GB each) are downloaded |
| Cameras | 2 (different viewpoints, e.g. top and side) | The checkpoint expects two images |
| Arm | follower only (no leader) | The policy drives the follower directly |

Two downloads are needed because, in addition to the LeRobot-format weights, the implementation also fetches the whole
original `allenai/MolmoAct2-SO100_101` repository.

## 1. Prepare the arm

Follow README §5 through port registration, motor check and calibration.

```bash
pixi run set-port follower
pixi run check follower
pixi run calibrate follower
```

**Calibrate carefully.** This model uses absolute joint angles (degrees) as input and output. Any error in the first
calibration step ("move every joint to the middle of its range") shifts the commands by the same amount.
See the official [calibration video](https://huggingface.co/docs/lerobot/main/en/so101#calibration-video) for what the middle pose looks like.
The table in README §5.3 gives the pose joint by joint, including the `wrist_roll` orientation, which a side view cannot show.

## 2. Install the MolmoAct2 environment

MolmoAct2 lives in a separate environment, `molmoact2`. The default hands-on environment is unchanged.

```bash
pixi install -e molmoact2
pixi run -e molmoact2 python -c "import torch; print(torch.cuda.is_available())"   # must print True
```

Run every command below as `pixi run -e molmoact2 ...`.

## 3. Download the weights in advance (about 44 GB)

Do this beforehand; it takes a long time on a shared network.

```bash
pixi run -e molmoact2 hf download lerobot/MolmoAct2-SO100_101-LeRobot
pixi run -e molmoact2 hf download allenai/MolmoAct2-SO100_101
```

## 4. Register two cameras

The checkpoint expects cameras named `cam0` and `cam1`. According to the model card, their order does not matter.

```bash
pixi run find-cameras opencv          # look up the indices
pixi run set-camera cam0 --index 0
pixi run set-camera cam1 --index 2
pixi run arms                         # check what is registered
```

If your cameras are already registered under other names such as `front`, you can keep them and remap at run time
(append this to the command in step 5):

```bash
--rename_map='{"observation.images.front": "observation.images.cam0", "observation.images.wrist": "observation.images.cam1"}'
```

If the names do not match, startup stops with `Visual feature mismatch between policy and robot hardware.`

## 5. Run on the arm

```bash
pixi run -e molmoact2 eval \
  --policy lerobot/MolmoAct2-SO100_101-LeRobot \
  --task "pick up the red cube" \
  --repo-id rollout_molmoact2 \
  --episodes 3 \
  --max-rel 5 \
  --policy.dtype=bfloat16
```

- `--task`: the instruction, in English. Describe the motion you want concretely.
- `--repo-id`: name of the dataset that records the run; it must start with `rollout_`.
- `--max-rel 5`: cap on how far a joint may move per step, in degrees. Always use it at first.
- `--policy.dtype=bfloat16`: lowers GPU memory. You can drop it on a GPU with 24 GB or more (`float32`).
- The inference device is picked automatically (`cuda` when a GPU is present). Force it with `--device cuda`.
- To change the episode length, add e.g. `--dataset.episode_time_s=30`.

Loading the weights takes a while on the first run. According to the model card, the first few inference calls are slow
because of warm-up.

## 6. Safety

- For the first run, clear the area around the arm and keep one hand on the power switch or the Esc key.
- Remove `--max-rel 5` only after you have confirmed that the motion is reasonable.
- **If the shoulder or elbow moves in the opposite direction, stop immediately.** This checkpoint was trained with an
  older joint convention, and the LeRobot version includes a correction for the sign and the 90-degree offset
  (`joint_signs` / `joint_offsets`). Opposite motion means the correction is not applied or the calibration is off.

## 7. Troubleshooting

| Symptom | What to check |
|---|---|
| `Visual feature mismatch ...` | Cameras are named `cam0` / `cam1`, or `--rename_map` is given |
| Error about missing `transformers` | `-e molmoact2` was left out |
| CUDA out of memory | Add `--policy.dtype=bfloat16`; check that no other process is using the GPU |
| Very slow or frozen motion | The log shows `device=cpu` (force `--device cuda`) |
| Motion unrelated to the task | Make the instruction more specific, use top and side views, simplify lighting and background |

Zero-shot success depends heavily on the environment. To make it reliable in your own setup, collect demonstrations of
the same task and fine-tune. That procedure is not verified in this repository; see the
[LeRobot MolmoAct2 documentation](https://huggingface.co/docs/lerobot/main/en/molmoact2). Training needs far more GPU
memory than inference.

## References

- [LeRobot: MolmoAct2 Policy](https://huggingface.co/docs/lerobot/main/en/molmoact2) (installation, hardware deployment with `lerobot-rollout`, joint correction)
- [allenai/MolmoAct2-SO100_101](https://huggingface.co/allenai/MolmoAct2-SO100_101) (original model card: GPU memory, camera order, safety notes)
- [MolmoAct2 blog post](https://allenai.org/blog/molmoact2)
