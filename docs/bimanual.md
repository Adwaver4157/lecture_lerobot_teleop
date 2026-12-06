# Bimanual SO-101

🇯🇵 日本語版: [bimanual_ja.md](./bimanual_ja.md)

How to drive two leaders and two followers with the same `pixi run ...` commands as a single arm.
It uses LeRobot's own bimanual robot `bi_so_follower` and bimanual teleoperator `bi_so_leader`.
Go through the single-arm flow first ([README.md](../README.md), sections 5–6).

> **Verification status (2026-12-06)**: every command line this repository builds is parsed with LeRobot 0.7.0's official parser (`pixi run test`).
> Running four physical arms is **not verified**. For the first run add `--max-rel 5` and keep a hand on the power switch.

## 0. What you need

| Item | Count | Notes |
|---|---|---|
| SO-101 leader | 2 | assembled, motor IDs set |
| SO-101 follower | 2 | same |
| USB ports | 4 or more | one per arm, plus one per camera |
| Power supplies | 4 | one per arm |

Each arm sits on its own bus (USB), so all four keep the single-arm motor IDs 1–6.

## 1. The idea: register left and right next to the single arm

A single arm is registered as `leader` / `follower`. A bimanual pair is registered with the same commands plus `--side left` / `--side right`.
Both live in `.so101_arms.json`, under different keys (`bi_leader` / `bi_follower`), so **the single-arm registration is kept** and you can switch between the two setups on the same desk.

Commands that drive the pair take `--bimanual`. Without it they drive the single arm as before.

**Which side is left**: the arm on your left when you stand behind the robot (the operator's side). Use the same convention for leaders and followers.

## 2. Register the ports (four times)

As for a single arm: unplug the arm you are asked for, press Enter, plug it back in, press Enter.

```bash
pixi run set-port follower --side left
pixi run set-port follower --side right
pixi run set-port leader   --side left
pixi run set-port leader   --side right
pixi run arms        # all four should show a port
```

Example output of `pixi run arms`:

```
bi_follower id=bimanual_follower  type=bi_so_follower
            left  port=/dev/tty.usbmodemA1
            right port=/dev/tty.usbmodemA2
bi_leader   id=bimanual_leader  type=bi_so_leader
            left  port=/dev/tty.usbmodemB1
            right port=/dev/tty.usbmodemB2
```

## 3. Check that the motors answer

```bash
pixi run check follower --side left
pixi run check follower --side right
pixi run check leader   --side left
pixi run check leader   --side right
```

Continue once all six motors of each arm answer. If motor IDs still have to be written, `setup-motors` takes `--side` too, e.g.
`pixi run setup-motors follower --side left` ([motor_setup.md](./motor_setup.md)).

## 4. Calibrate (four times)

One arm at a time, same procedure as a single arm (middle pose, then sweep every joint).

```bash
pixi run calibrate follower --side left
pixi run calibrate follower --side right
pixi run calibrate leader   --side left
pixi run calibrate leader   --side right
```

- The result is saved as `bimanual_follower_left.json` and so on: the pair's id plus `_left` / `_right`. That is the file name LeRobot's bimanual classes load.
- **An arm calibrated as a single arm still needs its own file for the pair** (the id differs). Calibrate again, or, for the same physical arm, copy the file:

  ```bash
  cd ~/.cache/huggingface/lerobot/calibration
  cp robots/so_follower/my_awesome_follower_arm.json     robots/so_follower/bimanual_follower_left.json
  cp teleoperators/so_leader/my_awesome_leader_arm.json  teleoperators/so_leader/bimanual_leader_left.json
  ```

- `pixi run calibrate follower --bimanual` runs LeRobot's own two-arm flow, left then right (same files).

## 5. Teleoperate

```bash
pixi run teleop --bimanual --max-rel 5
```

- `--max-rel 5` limits each joint to 5 degrees per control step, on both arms. Drop it once the motion looks right.
- **Check the left/right mapping first.** Move only the left leader a little: the left follower should move. If the right one moves, one registration is swapped; redo the matching `set-port ... --side ...`.
- Stop with `Ctrl+C`, as with a single arm.

## 6. Cameras

A camera can belong to the pair or to one arm.

```bash
# shared overview camera (keeps its name, `top`)
pixi run set-camera top --bimanual --index 0

# camera mounted on one arm (named `left_wrist` / `right_wrist` in the dataset)
pixi run set-camera wrist --side left  --index 1
pixi run set-camera wrist --side right --index 2
```

LeRobot prefixes per-arm cameras with `left_` / `right_`, so giving both the same name (`wrist`) keeps the dataset symmetric.
For a RealSense add `--type intelrealsense --serial <number>` ([advanced.md](./advanced.md), section 1). Remove a camera with the same arguments plus `--remove`.

Three or more cameras on one USB hub can exceed its bandwidth (dropped fps, cameras failing to open).
Spread them over the computer's own ports, or try `--width 320 --height 240` or `--fourcc MJPG`.

## 7. Record, train, evaluate

Add `--bimanual` to record, replay and eval; everything else is as for a single arm.

```bash
pixi run record --bimanual --task "Fold the towel" --repo-id bi-test --episodes 5
pixi run replay --bimanual --repo-id bi-test --episode 0
pixi run train  --repo-id bi-test                       # training only reads the dataset: no --bimanual
pixi run eval   --bimanual --policy outputs/train/act_bi-test/checkpoints/last/pretrained_model \
                --task "Fold the towel" --repo-id rollout_bi-test --max-rel 5
```

- State and action are 12-dimensional (`left_shoulder_pan.pos` … `right_gripper.pos`).
- A single-arm dataset (6 dimensions) and a bimanual one (12) cannot be mixed in one policy.
- Running the policy on a GPU machine while this computer drives the arms (policy server) works with `--bimanual` too ([advanced.md](./advanced.md), section 4).

## 8. Saving official options

Any field of LeRobot's bimanual config can be saved with `set-option` and is then passed on every command.

```bash
pixi run set-option follower --side left  max_relative_target=5     # → --robot.left_arm_config.max_relative_target=5
pixi run set-option follower --side right position_p_coefficient=12
pixi run set-option follower --side left  --unset max_relative_target
```

The names are LeRobot's own (`pixi run lerobot-teleoperate --robot.type=bi_so_follower --help` lists them).
One-off flags can still be appended to any command; they are forwarded to LeRobot unchanged.

## Limits and common problems

| Symptom / limit | What to do |
|---|---|
| `bimanual follower (right) is not registered yet` | run `set-port follower --side right` for that arm |
| The left leader moves the right follower | a registration is swapped; redo the matching `set-port ... --side ...` |
| `--ee` (end-effector space) with `--bimanual` is rejected | LeRobot's SO kinematic steps handle one arm; not supported |
| Asked to calibrate at start-up | `bimanual_*_left/right.json` is missing (section 4) |
| One arm is slow or stops | check its power and USB, then `pixi run check follower --side ...` |
