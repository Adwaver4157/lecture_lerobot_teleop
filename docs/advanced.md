# More features: RealSense, Diffusion / VLA policies, end-effector space, policy server

🇯🇵 日本語版: [advanced_ja.md](./advanced_ja.md)

LeRobot features beyond the basic flow of [README.md](../README.md), through the same `pixi run ...` commands.
Bimanual arms have their own page: [bimanual.md](./bimanual.md).

| Section | Feature | Environment | Verification status (2026-12-06, macOS) |
|---|---|---|---|
| 1 | RealSense cameras | default | Arguments parsed by the official parser; the camera-discovery command starts. **No physical camera tested** |
| 2 | Diffusion Policy | default | Trained 2 steps on a local dataset and saved a checkpoint |
| 2 | SmolVLA / π0 / π0.5 / GR00T | `-e vla` | Training command passes LeRobot's own config validation. **Model loading and training not run** (needs a GPU) |
| 3 | End-effector space (`--ee`) | default | FK/IK round trip and the recorded data layout checked numerically. **Not run on a robot** (teleop, record, replay or eval) |
| 4 | Policy server | default | Server started on real ACT and Diffusion checkpoints and admitted a robot-side session. **Inference loop on a robot not run** |

Every command here only builds arguments for an official LeRobot command.
The `$ lerobot-...` line printed at start is the command that runs; it can be pasted into a shell as is.
Flags appended to a command are forwarded to LeRobot unchanged.

## 1. RealSense cameras

Find the serial number, then register the camera.

```bash
pixi run find-cameras realsense          # lists connected RealSense cameras and their serial numbers
pixi run set-camera wrist --type intelrealsense --serial 0123456789
pixi run teleop                          # attached automatically from now on, like an OpenCV camera
```

- Resolution and rate: `--width 640 --height 480 --fps 30` (the defaults). A combination the camera does not offer fails at connect time.
- Add `--depth` to stream depth as well.
- Any other official option is saved with `--opt name=value` (repeatable):

  ```bash
  pixi run set-camera wrist --type intelrealsense --serial 0123456789 \
      --opt rotation=90 --opt exposure=120 --opt white_balance=4600
  ```

  The names are the fields of LeRobot's `RealSenseCameraConfig` (`rotation`, `exposure`, `gain`, `white_balance`, `warmup_s`, `color_mode`, ...).
  `--opt` works for OpenCV cameras too.
- Remove it with `pixi run set-camera wrist --remove`.

On macOS plug the RealSense straight into a USB 3 port with a USB 3 cable; over USB 2 or a hub it may be detected and still fail to open higher-resolution streams.
If `find-cameras realsense` fails with a permission error on macOS, it may need `sudo` (a librealsense limitation).

## 2. Diffusion Policy and VLAs (SmolVLA / π0 / π0.5 / GR00T)

Training only changes `--policy`. Evaluation is the same `pixi run eval --policy <checkpoint> ...` as for ACT.

| Policy | Training command | Starts from | Rough requirement |
|---|---|---|---|
| Diffusion Policy | `pixi run train --repo-id X --policy diffusion` | random weights | a GPU comparable to ACT's |
| SmolVLA | `pixi run -e vla train --repo-id X --policy smolvla` | `lerobot/smolvla_base` | about 8 GB of GPU memory and up |
| π0 | `pixi run -e vla train --repo-id X --policy pi0` | `lerobot/pi0_base` | a large GPU (24 GB or more recommended) |
| π0.5 | `pixi run -e vla train --repo-id X --policy pi05` | `lerobot/pi05_base` | same |
| GR00T N1.7 | `pixi run -e vla train --repo-id X --policy groot` | `nvidia/GR00T-N1.7-3B` (fetched automatically) | NVIDIA GPU required |

The GPU-memory figures are general guidance, not measured in this repository.

- **Why `-e vla`**: VLAs need `transformers` and friends, which the default environment leaves out to keep the lecture setup light.
  Running `--policy smolvla` in the default environment stops with a pointer to `pixi run -e vla ...`. The first `pixi run -e vla ...` installs the extra environment.
- **Starting point**: SmolVLA, π0 and π0.5 are fine-tuned from their official base model by default. Use `--pretrained <Hub id or checkpoint>` for another one, or `--scratch` for random weights.
- **Evaluation**: evaluate a VLA in the same environment (`pixi run -e vla eval ...`). If the computer wired to the arm has no GPU, use the policy server of section 4.
- Memory-saving settings from the official π0 docs can simply be appended:

  ```bash
  pixi run -e vla train --repo-id X --policy pi05 --batch-size 8 --steps 3000 \
      --policy.dtype=bfloat16 --policy.gradient_checkpointing=true
  ```

- The SmolVLA base model expects camera names such as `camera1`. If yours differ, pass a mapping, e.g.
  `--rename_map='{"observation.images.front": "observation.images.camera1"}'`.
- Some base models require accepting terms on Hugging Face (for example PaliGemma, used by π0). Accept them with the account you logged in with (`pixi run hf-login`).

## 3. End-effector space: `--ee`

Record, train and run policies on the gripper's position and orientation instead of joint angles. Single arm only.

```bash
pixi run ee-setup                 # once: fetch the SO-101 URDF from LeRobot's official bucket
pixi run teleop --ee              # leader → end-effector pose → inverse kinematics → follower
pixi run record --ee --task "Grab the cube" --repo-id ee-test --episodes 5
pixi run replay --ee --repo-id ee-test --episode 0
pixi run train  --repo-id ee-test
pixi run eval   --ee --policy outputs/train/act_ee-test/checkpoints/last/pretrained_model \
                --task "Grab the cube" --repo-id rollout_ee-test
```

**What happens**

```
leader joints ──FK──> end-effector pose (the recorded action)
end-effector pose ──bounds / step limit──> ──IK──> follower joints (sent to the motors)
follower joints ──FK──> end-effector pose (the recorded observation.state)
```

- `action` and `observation.state` are 7-dimensional: `ee.x, ee.y, ee.z` (metres, robot base frame), `ee.wx, ee.wy, ee.wz` (rotation vector), `ee.gripper_pos`.
- **A dataset recorded with `--ee` must be replayed and evaluated with `--ee`.** Without it the pose values cannot be used as joint commands and the robot will not move correctly.
  Joint-space and `--ee` datasets cannot be mixed.
- Training only reads the dataset, so `train` takes no `--ee`.
- An `--ee` policy runs on the computer wired to the arm (`eval --ee --policy ...`). It cannot be combined with the policy server of section 4,
  because LeRobot's remote rollout requires the served action names to be the robot's joints.
- LeRobot's commands have no flag for end-effector space; the official route is a Python script per use case.
  Here `scripts/ee_launch.py` replaces the commands' default (identity) processing with LeRobot's SO kinematic steps and then starts the unmodified command,
  so every official flag such as `--dataset.*` still works.

**Safety**

- The SO-101 has 5 degrees of freedom, so orientation is only partly reproduced (position wins). A pose slightly different from the leader's is expected.
- A command that would move the gripper more than 10 cm in one step is limited to 10 cm with a warning. Use `--max-rel 5` as well on the first run.
- To restrict the workspace, call the launcher directly (metres):

  ```bash
  pixi run python scripts/ee_launch.py --urdf ~/.cache/huggingface/lerobot/robot-urdfs/so101/so101_new_calib.urdf \
      --bounds-min 0.05,-0.25,0.02 --bounds-max 0.40,0.25,0.35 --max-ee-step 0.05 \
      lerobot-teleoperate --robot.type=so101_follower --robot.port=... --teleop.type=so101_leader --teleop.port=...
  ```

- The `... collides with ...` lines at start-up are information from the kinematics library (placo) while loading the URDF, not errors.

## 4. Policy server: infer on a GPU machine, drive the robot from this one

Run a policy on a real arm even when the computer wired to it (say, a Mac) has no GPU: the policy stays on the machine that trained it.
This uses LeRobot's `lerobot-policy-server` and `lerobot-rollout --inference.type=remote`.

**GPU machine** (where the checkpoint is)

```bash
pixi run policy-server --policy outputs/train/act_record-test/checkpoints/last/pretrained_model
# for a VLA:  pixi run -e vla policy-server --policy <checkpoint>
```

It is listening once it prints `Policy server ready: ... awaiting one client`.

**Robot machine** (wired to the arm and cameras)

```bash
pixi run eval --server gpu-box.local --task "Grab the cube" --repo-id rollout_remote --max-rel 5
```

`--server` takes a host name or IP (`host:7500` if you changed the port). Do not pass `--policy` or `--device`: the server owns both.

**Good to know**

- LeRobot's policy server wants the whole observation/action layout (camera names, resolutions, joint names) declared at start-up.
  `pixi run policy-server` reads it from the checkpoint and writes it to `outputs/policy_server/<name>.json` before starting.
- Server and robot must agree on three things; otherwise the connection is refused with the reason.

  | Item | Server | Robot |
  |---|---|---|
  | Name | `--deployment` (default `so101`) | `--deployment` (default `so101`) |
  | Camera names and resolution | those of the training data | those registered with `set-camera` |
  | Control rate | `--fps` (default 30) | `--fps` (default 30) |

- One server serves one robot at a time.
- Joint-space policies only: an `--ee` policy cannot be served (section 3).
- The traffic is neither encrypted nor authenticated. **Use it only on a network you trust**, such as a lab LAN. The robot machine must reach TCP port 7447 of the GPU machine (`--port` changes it).
  If it cannot connect directly, forward the port over SSH:

  ```bash
  ssh -N -L 7447:localhost:7447 gpu-box        # keep running on the robot machine
  pixi run eval --server localhost --task ... --repo-id rollout_remote
  ```

- Camera frames are sent uncompressed by default. On a slow link add `--inference.encoding=jpeg` to cut bandwidth, at some cost in image quality.
- Bimanual: use `pixi run eval --bimanual --server ...` on the robot; on the server a 12-dimensional checkpoint gets the left/right joint names automatically.

## 5. Saving official options: `set-option`

Any field of LeRobot's robot or teleoperator config can be saved; it is then passed on every command as `--robot.<name>` / `--teleop.<name>`.

```bash
pixi run set-option follower max_relative_target=5 position_p_coefficient=12
pixi run set-option leader use_degrees=true
pixi run set-option follower --unset max_relative_target
pixi run arms                                  # show what is saved
```

`pixi run lerobot-teleoperate --robot.type=so101_follower --help` lists the names.
`.so101_arms.json` has the same shape as LeRobot's config (field names are the flag names), so editing it by hand is fine too.
