"""Convenience CLI for the SO-101 leader/follower arms.

Register each arm once by role (leader / follower) and the port + id are saved to
`.so101_arms.json`, so later commands never need `--port` / `--id` again:

    pixi run set-port leader      # unplug-detect & save the leader's serial port
    pixi run set-port follower    # same for the follower
    pixi run check follower       # per-motor diagnostic on the saved port
    pixi run calibrate leader     # lerobot-calibrate with the saved settings
    pixi run teleop               # lerobot-teleoperate with both saved arms

A bimanual pair is registered per side and driven with `--bimanual`:

    pixi run set-port follower --side left     # likewise right, and the two leaders
    pixi run teleop --bimanual

The registry mirrors lerobot's own config: every saved field is rendered as the
`--robot.<field>` / `--teleop.<field>` flag of the same name, so any official option
can be stored with `set-option` / `set-camera --opt` instead of being typed each time.
Extra flags after a command are forwarded to the underlying lerobot command, e.g.
`pixi run teleop --robot.cameras='{...}' --display-data=true`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from enum import Enum
from pathlib import Path

import serial.tools.list_ports
import typer

from lerobot.motors import Motor, MotorNormMode
from lerobot.motors.feetech import FeetechMotorsBus
from lerobot.utils.constants import HF_LEROBOT_ROBOT_URDFS, ROBOT_URDFS_BUCKET_ID

CONFIG_PATH = Path(__file__).resolve().parent.parent / ".so101_arms.json"

# SO-101 leader and follower share the same bus layout (IDs 1-6, all sts3215).
MOTOR_IDS: dict[str, int] = {
    "shoulder_pan": 1,
    "shoulder_lift": 2,
    "elbow_flex": 3,
    "wrist_flex": 4,
    "wrist_roll": 5,
    "gripper": 6,
}
HALF_TURN = 2047  # int((4096 - 1) / 2) for a 12-bit sts3215 encoder
MAX_OFFSET = 2047  # 11-bit sign-magnitude limit of the Homing_Offset register


class Role(str, Enum):
    leader = "leader"
    follower = "follower"


class Side(str, Enum):
    left = "left"
    right = "right"


# Per-role defaults: lerobot CLI flag prefix, device type, and a default id whose
# calibration is reused across runs. The `bi_*` values are the bimanual counterparts;
# a bimanual pair is stored under the registry key `bi_<role>`.
ROLE_META: dict[str, dict[str, str]] = {
    "leader": {
        "prefix": "teleop",
        "type": "so101_leader",
        "id": "my_awesome_leader_arm",
        "bi_type": "bi_so_leader",
        "bi_id": "bimanual_leader",
    },
    "follower": {
        "prefix": "robot",
        "type": "so101_follower",
        "id": "my_awesome_follower_arm",
        "bi_type": "bi_so_follower",
        "bi_id": "bimanual_follower",
    },
}

# End-effector mode: the SO-101 URDF (+ meshes) from lerobot's official bucket, see `ee-setup`.
URDF_DIR = HF_LEROBOT_ROBOT_URDFS / "so101"
URDF_NAME = "so101_new_calib.urdf"

# Remote inference: the server and the robot must name the same convention for what the
# numbers mean. Joint space only: a server checks the action names against the robot's joints.
SEMANTICS_JOINTS = "so_follower.joint_position_degrees"
POLICY_SERVER_PORT = 7447  # lerobot's default (`--inference.endpoint=tcp/127.0.0.1:7447`)

# Default training length: short enough for a hands-on session. lerobot's own default (100000)
# does not finish on a laptop; pass --steps for a real run.
TRAIN_STEPS = 1000

# How each policy is fine-tuned from its official base model: "path" loads config + weights
# (`--policy.path`); "pretrained_path" builds the config from the dataset and loads only the
# weights (`--policy.type` + `--policy.pretrained_path`). GR00T is absent on purpose: it
# fetches its base model itself (`policy.base_model_path`).
POLICY_BASES: dict[str, tuple[str, str]] = {
    "smolvla": ("path", "lerobot/smolvla_base"),
    "pi0": ("pretrained_path", "lerobot/pi0_base"),
    "pi05": ("pretrained_path", "lerobot/pi05_base"),
}
# Importable modules a policy needs beyond the base install.
POLICY_MODULES: dict[str, list[str]] = {
    "diffusion": ["diffusers"],
    "smolvla": ["transformers", "num2words", "accelerate"],
    "pi0": ["transformers", "scipy", "sentencepiece"],
    "pi05": ["transformers", "scipy", "sentencepiece"],
    "pi0_fast": ["transformers", "scipy", "sentencepiece"],
    "groot": ["transformers", "peft", "diffusers", "timm"],
}
SO_JOINTS: list[str] = [f"{name}.pos" for name in MOTOR_IDS]

app = typer.Typer(add_completion=False, help="Register SO-101 arms by role and drive them without typing ports.")


def _load() -> dict:
    if CONFIG_PATH.exists():
        return json.loads(CONFIG_PATH.read_text())
    return {}


def _save(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n")


def _ports() -> set[str]:
    return {p.device for p in serial.tools.list_ports.comports()}


def _require(cfg: dict, role: str) -> dict:
    if role not in cfg:
        raise typer.BadParameter(
            f"'{role}' is not registered yet. Run: pixi run set-port {role}"
        )
    return cfg[role]


def _bi_key(role: str) -> str:
    return f"bi_{role}"


def _arm_keys(info: dict) -> list[str]:
    """Per-arm sub-configs of a bimanual entry (`left_arm_config`, `right_arm_config`); none for a single arm."""
    return [k for k in info if k.endswith("_arm_config")]


def _unregistered(role: str, side: Side) -> typer.BadParameter:
    return typer.BadParameter(
        f"bimanual {role} ({side.value}) is not registered yet. Run: pixi run set-port {role} --side {side.value}"
    )


def _entry(cfg: dict, role: str, bimanual: bool = False) -> dict:
    """The registry entry a command drives: the single arm, or the bimanual pair (both sides required)."""
    if not bimanual:
        return _require(cfg, role)
    info = cfg.get(_bi_key(role), {})
    for side in Side:
        if not info.get(f"{side.value}_arm_config", {}).get("port"):
            raise _unregistered(role, side)
    return info


def _arm(cfg: dict, role: str, side: Side | None) -> dict:
    """One physical arm as a single-arm entry (type / port / id).

    For a side of a bimanual pair the id is `<pair id>_<side>`: lerobot's bimanual classes build
    their two arms with exactly that id and the single-arm calibration directory, so calibrating
    one side as a single arm writes the file the pair later loads.
    """
    if side is None:
        return _require(cfg, role)
    info = cfg.get(_bi_key(role), {})
    arm = info.get(f"{side.value}_arm_config", {})
    if not arm.get("port"):
        raise _unregistered(role, side)
    return {"type": ROLE_META[role]["type"], "port": arm["port"], "id": f"{info['id']}_{side.value}"}


def _holder(cfg: dict, role: str, side: Side | None, bimanual: bool) -> tuple[dict, str]:
    """Where an option or camera is stored, with a label for messages: the single arm, the
    bimanual pair (`--bimanual`), or one arm of the pair (`--side`)."""
    if side is not None:
        _arm(cfg, role, side)  # raises unless that side is registered
        return cfg[_bi_key(role)][f"{side.value}_arm_config"], f"bimanual {role} ({side.value})"
    if bimanual:
        if _bi_key(role) not in cfg:
            raise _unregistered(role, Side.left)
        return cfg[_bi_key(role)], f"bimanual {role}"
    return _require(cfg, role), role


def _parse_value(text: str) -> object:
    """`5` -> 5, `true` -> True, `{"a": 1}` -> dict; anything that is not JSON stays a string."""
    try:
        return json.loads(text)
    except ValueError:
        return text


def _parse_pairs(pairs: list[str] | None) -> dict[str, object]:
    out: dict[str, object] = {}
    for pair in pairs or []:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise typer.BadParameter(f"expected KEY=VALUE, got '{pair}'")
        out[key] = _parse_value(value)
    return out


_YAML_WORDS = {"true", "false", "null", "yes", "no", "on", "off"}


def _yaml(value: object) -> str:
    """Inline YAML as draccus reads it on the command line (`{a: 1, b: [x, y]}`)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k}: {_yaml(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_yaml(v) for v in value) + "]"
    if isinstance(value, str):
        # Quote whatever YAML would not read back as this same string: a serial number such as
        # "0123456789" must not become an int, a path or a name with spaces must stay whole.
        plain = re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value) and value.lower() not in _YAML_WORDS
        return value if plain else json.dumps(value)
    return str(value)


def _scalar(value: object) -> str:
    """A flag value: strings as they are (`--robot.port=/dev/tty...`), structures as inline YAML."""
    return value if isinstance(value, str) else _yaml(value)


def _device_flags(prefix: str, info: dict) -> list[str]:
    """Render a registry entry as lerobot flags, one per saved field; `*_arm_config` entries nest.

    Cameras are left to `_camera_flags`, so that `--no-cameras` can drop them.
    """
    flags = [f"--{prefix}.type={info['type']}"] if "type" in info else []
    for key, value in info.items():
        if key in ("type", "cameras"):
            continue
        if key.endswith("_arm_config"):
            flags += _device_flags(f"{prefix}.{key}", value)
        else:
            flags.append(f"--{prefix}.{key}={_scalar(value)}")
    return flags


def _cameras_arg(cams: dict) -> str:
    """Render a saved cameras dict into lerobot's draccus CLI form."""
    return "{ " + ", ".join(f"{name}: {_yaml(c)}" for name, c in cams.items()) + "}"


def _camera_flags(prefix: str, info: dict, extra: list[str]) -> list[str]:
    """`--robot.cameras` (and per-arm `--robot.<side>_arm_config.cameras`) unless the user passed their own."""
    flags = []
    for path, holder in [("", info), *((f"{k}.", info[k]) for k in _arm_keys(info))]:
        flag = f"--{prefix}.{path}cameras"
        if holder.get("cameras") and not any(a.startswith(flag) for a in extra):
            flags.append(f"{flag}={_cameras_arg(holder['cameras'])}")
    return flags


PASSTHROUGH = {"allow_extra_args": True, "ignore_unknown_options": True}


def _add_cameras_display(cmd: list[str], foll: dict, extra: list[str], cameras: bool, display: bool) -> None:
    """Append the follower's cameras and `--display_data` unless the user passed their own."""
    user_disp = any(a.startswith(("--display_data", "--display-data")) for a in extra)
    if cameras:
        cmd += _camera_flags("robot", foll, extra)
    if display and not user_disp:
        cmd.append("--display_data=true")


def _add_max_rel(cmd: list[str], foll: dict, extra: list[str], max_rel: float | None) -> None:
    """Cap how far the follower may move per control step (degrees), for a gentler, safer motion."""
    if max_rel is None:
        return
    for path in [f"{k}." for k in _arm_keys(foll)] or [""]:
        flag = f"--robot.{path}max_relative_target"
        if not any(a.startswith(flag) for a in extra):
            cmd.append(f"{flag}={max_rel}")


def _urdf_path(urdf: str | None = None) -> str:
    path = Path(urdf) if urdf else URDF_DIR / URDF_NAME
    if not path.is_file():
        raise typer.BadParameter(f"URDF not found at {path}. Download it once with: pixi run ee-setup")
    return str(path)


def _guard_args(guard: bool, sync_speed: float, return_home: bool, max_load: float) -> list[str] | None:
    """Flags for the follower guard (scripts/arm_guard.py); None runs the command without it."""
    if not guard:
        return None
    from arm_guard import MAX_LOAD, SYNC_SPEED

    args: list[str] = []
    if sync_speed != SYNC_SPEED:
        args += ["--sync-speed", f"{sync_speed:g}"]
    if max_load != MAX_LOAD:
        args += ["--max-load", f"{max_load:g}"]
    if not return_home:
        args.append("--no-return-home")
    return args


def _launch(
    target: str,
    ee: bool,
    urdf: str | None,
    bimanual: bool,
    cpu_load: bool = False,
    guard: list[str] | None = None,
) -> list[str]:
    """The command to start: the lerobot CLI itself, or a launcher of this repo wrapping it.

    The launchers start the unmodified lerobot command after plugging in the follower guard
    (GUARD: its flags, None = off), the end-effector pipelines (EE) or the CPU-first weight loading.
    """
    scripts = Path(__file__).parent
    cpu = ["--cpu-load"] if cpu_load else []
    if ee:
        if bimanual:
            raise typer.BadParameter("--ee is single-arm only: lerobot's SO kinematic steps handle one arm.")
        guard_flags = ["--no-guard"] if guard is None else guard
        return [sys.executable, str(scripts / "ee_launch.py"), "--urdf", _urdf_path(urdf), *guard_flags, *cpu, target]
    if guard is not None:
        return [sys.executable, str(scripts / "arm_guard.py"), *guard, *cpu, target]
    if cpu_load:
        return [sys.executable, str(scripts / "rollout_cpu_load.py")]
    return [target]


def _ee_flags(ee: bool, extra: list[str], **devices: dict) -> list[str]:
    """The kinematics take joint angles in degrees: pin `use_degrees` on every device in EE mode."""
    flags = []
    for prefix, info in devices.items() if ee else ():
        if info.get("use_degrees") is False:
            raise typer.BadParameter(f"--ee needs degrees, but use_degrees=false is saved for the {info.get('type')}.")
        flag = f"--{prefix}.use_degrees"
        if "use_degrees" not in info and not any(a.startswith(flag) for a in extra):
            flags.append(f"{flag}=true")
    return flags


def _missing_modules(policy: str) -> list[str]:
    """Modules POLICY needs that this environment lacks (empty for the policies of the base install)."""
    from importlib.util import find_spec

    return [m for m in POLICY_MODULES.get(policy, []) if find_spec(m) is None]


def _hf_user() -> str | None:
    """Hugging Face username via the saved token (huggingface_hub API); None if not logged in."""
    try:
        from huggingface_hub import whoami

        return whoami().get("name")
    except Exception:
        return None


def _resolve_repo(repo_id: str, for_creation: bool = False) -> str:
    """Turn a bare `name` into `user/name`; pass `user/name` through unchanged.

    Namespace lookup order: explicit (has '/') > HF login > existing local dataset
    under $HF_LEROBOT_HOME (any namespace). When creating a new dataset without an
    HF login, fall back to the 'local' namespace; when *consuming* one, error out
    instead — a guessed namespace would send lerobot to the Hub and 401/404 there.
    """
    if "/" in repo_id:
        return repo_id
    user = _hf_user()
    if user:
        return f"{user}/{repo_id}"
    if for_creation:
        typer.secho(f"(not logged in to HF — creating dataset under local/{repo_id})", fg="yellow")
        return f"local/{repo_id}"
    try:
        from lerobot.utils.constants import HF_LEROBOT_HOME

        candidates = sorted(
            p
            for p in Path(HF_LEROBOT_HOME).glob(f"*/{repo_id}")
            # Skip junk dirs: a HF namespace is alphanumeric with -_. and no spaces.
            if p.is_dir() and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", p.parent.name)
        )
    except Exception:
        candidates = []
    if len(candidates) == 1:
        ns = candidates[0].parent.name
        typer.secho(f"(not logged in to HF — using local dataset {ns}/{repo_id})", fg="yellow")
        return f"{ns}/{repo_id}"
    if len(candidates) > 1:
        names = ", ".join(f"{c.parent.name}/{repo_id}" for c in candidates)
        raise typer.BadParameter(f"Multiple local datasets named '{repo_id}' ({names}). Pass the full 'user/name'.")
    raise typer.BadParameter(
        f"Can't resolve '{repo_id}': not logged in to Hugging Face and no local dataset named "
        f"'{repo_id}' under ~/.cache/huggingface/lerobot. Either pass the full id (e.g. "
        f"<user>/{repo_id}), run `pixi run hf-login`, or copy the dataset to "
        f"~/.cache/huggingface/lerobot/<user>/{repo_id} first (rsync)."
    )


def _resolve_policy(policy: str) -> str:
    """Resolve a policy reference to what lerobot loads: a checkpoint's `pretrained_model` dir or a Hub id."""
    p = Path(policy)
    if p.exists():
        # A checkpoint dir holds the loadable policy under `pretrained_model/` (alongside `training_state/`).
        if p.is_dir() and (p / "pretrained_model").is_dir() and not (p / "config.json").exists():
            return str(p / "pretrained_model")
        return policy
    # Not a local path → lerobot would treat it as a Hub repo id, which must be exactly 'namespace/name'.
    if policy.count("/") != 1:
        raise typer.BadParameter(
            f"Policy '{policy}' is not a local path and is not a valid Hub repo id ('user/name'). "
            f"Check for typos; a local checkpoint looks like "
            f"outputs/train/<job>/checkpoints/last/pretrained_model"
        )
    return policy


def _dataset_root(repo_id: str) -> Path:
    """Local directory where lerobot stores a dataset: $HF_LEROBOT_HOME/<repo_id>."""
    from lerobot.utils.constants import HF_LEROBOT_HOME

    return Path(HF_LEROBOT_HOME) / repo_id


def _maybe_overwrite(repo: str, overwrite: bool) -> None:
    """Delete an existing local dataset dir so lerobot-record can recreate it."""
    if not overwrite:
        return
    root = _dataset_root(repo)
    if root.exists():
        typer.secho(f"--overwrite: removing existing dataset at {root}", fg="yellow")
        shutil.rmtree(root)


def _safe_video_backend() -> str | None:
    """Return 'pyav' when torchcodec is installed but cannot actually load its native libs
    (e.g. old system libstdc++ on the host clashing with the env's ffmpeg); None = use lerobot default.

    lerobot's own default only checks that torchcodec is *installed*, so a broken load
    crashes mid-training in a dataloader worker. pyav ships its own ffmpeg and always works.
    """
    try:
        from torchcodec.decoders import VideoDecoder  # noqa: F401

        return None
    except Exception:
        typer.secho("(torchcodec can't load on this machine — using video_backend=pyav)", fg="yellow")
        return "pyav"


def _auto_device() -> str:
    """Pick the best available torch device: cuda > mps > cpu."""
    try:
        import torch

        if torch.cuda.is_available():
            return "cuda"
        if torch.backends.mps.is_available():
            return "mps"
    except Exception:
        pass
    return "cpu"


def _detect_port(label: str) -> str:
    """Find the serial port of the LABEL board by having the user unplug it."""
    before = _ports()
    if not before:
        typer.secho("No serial ports found at all — is anything connected?", fg="red")
        raise typer.Exit(1)

    typer.echo(f"Currently connected ports: {sorted(before)}")
    typer.echo(f"Unplug the USB cable of the {label} board, then press Enter...")
    input()

    removed: set[str] = set()
    for _ in range(20):  # poll up to ~5 s for the OS to drop the device
        removed = before - _ports()
        if removed:
            break
        time.sleep(0.25)

    if len(removed) == 0:
        typer.secho("No port disappeared. Did you unplug the right board?", fg="red")
        raise typer.Exit(1)
    if len(removed) > 1:
        typer.secho(f"Multiple ports disappeared ({sorted(removed)}). Unplug only the {label}.", fg="red")
        raise typer.Exit(1)

    port = removed.pop()
    typer.echo(f"Reconnect the {label} cable now, then press Enter...")
    input()
    return port


SIDE_OPTION = typer.Option(None, "--side", help="left / right: this arm of a bimanual pair.")
BIMANUAL_OPTION = typer.Option(False, "--bimanual", help="Use the bimanual pair registered with --side.")
EE_OPTION = typer.Option(False, "--ee", help="End-effector (Cartesian) space instead of joints; single arm. Needs `ee-setup` once.")
URDF_OPTION = typer.Option(None, "--urdf", help="URDF for --ee (default: the SO-101 one from `ee-setup`).")
# Follower guard (scripts/arm_guard.py), on by default for every command that moves the arm.
GUARD_OPTION = typer.Option(True, "--guard/--no-guard", help="Guard the follower: gentle start, return to the start pose on exit, stop on overload. --no-guard runs plain lerobot.")
SYNC_SPEED_OPTION = typer.Option(40.0, "--sync-speed", help="Gentle start: speed at which the follower approaches its first target (robot units per second, about degrees/s). 0 = jump as lerobot does.")
RETURN_HOME_OPTION = typer.Option(True, "--return-home/--no-return-home", help="On exit, drive back to the pose the arm started in before the torque is released.")
MAX_LOAD_OPTION = typer.Option(90.0, "--max-load", help="Stop when a motor stays above this load for 1 s (percent of its maximum torque). 0 = never stop.")


@app.command("find-port")
def find_port(
    role: Role,
    side: Side = SIDE_OPTION,
    id: str = typer.Option(None, help="Calibration id to store (defaults to a per-role name)."),
    type: str = typer.Option(None, help="lerobot device type (defaults to so101_* / bi_so_* with --side)."),
) -> None:
    """Detect the serial port of the ROLE board by unplugging it, then save it."""
    meta = ROLE_META[role.value]
    label = f"{side.value} {role.value}" if side else role.value
    port = _detect_port(label)

    cfg = _load()
    key = _bi_key(role.value) if side else role.value
    prev = cfg.get(key, {})
    if side:
        # Same layout as lerobot's bimanual config: ports live in `<side>_arm_config`.
        entry = {
            "type": type or prev.get("type") or meta["bi_type"],
            "id": id or prev.get("id") or meta["bi_id"],
            **{k: v for k, v in prev.items() if k not in ("type", "id")},
        }
        entry[f"{side.value}_arm_config"] = {**prev.get(f"{side.value}_arm_config", {}), "port": port}
    else:
        entry = {
            **prev,  # keep cameras and options saved earlier
            "port": port,
            "id": id or prev.get("id") or meta["id"],
            "type": type or prev.get("type") or meta["type"],
        }
    cfg[key] = entry
    _save(cfg)
    typer.secho(f"Saved {label}: {entry}  ->  {CONFIG_PATH.name}", fg="green")


def _describe(info: dict, indent: str) -> None:
    """Print the options and cameras saved on one entry (or on one arm of a pair)."""
    options = {k: v for k, v in info.items() if k not in ("type", "id", "port", "cameras") and not k.endswith("_arm_config")}
    if options:
        typer.echo(f"{indent}options: " + "  ".join(f"{k}={_scalar(v)}" for k, v in options.items()))
    for name, c in info.get("cameras", {}).items():
        typer.echo(f"{indent}camera '{name}': {_yaml(c)}")


@app.command()
def show() -> None:
    """Print the registered arms, options and cameras."""
    cfg = _load()
    if not cfg:
        typer.echo("No arms registered yet. Run: pixi run set-port leader / follower")
        return
    for key, info in cfg.items():
        port = f"port={info['port']}  " if "port" in info else ""
        typer.echo(f"{key:11s} {port}id={info.get('id')}  type={info.get('type')}")
        _describe(info, " " * 12)
        for arm_key in _arm_keys(info):
            typer.echo(f"{'':12s}{arm_key.removesuffix('_arm_config'):5s} port={info[arm_key].get('port')}")
            _describe(info[arm_key], " " * 18)


@app.command("set-camera")
def set_camera(
    name: str = typer.Argument(..., help="Camera name shown in the viewer, e.g. 'front' or 'wrist'."),
    type: str = typer.Option("opencv", "--type", help="lerobot camera type: opencv, intelrealsense, zmq, ..."),
    index: str = typer.Option("0", help="OpenCV camera index (or device path) from `pixi run find-cameras`."),
    serial: str = typer.Option(None, "--serial", help="RealSense serial number or name from `pixi run find-cameras realsense`."),
    width: int = typer.Option(640, help="Requested frame width."),
    height: int = typer.Option(480, help="Requested frame height."),
    fps: int = typer.Option(30, help="Requested frames per second."),
    fourcc: str = typer.Option(
        None, help="Pixel format, e.g. 'MJPG'. Fixes 'failed to set fps' at higher resolutions on some USB webcams."
    ),
    depth: bool = typer.Option(False, "--depth", help="RealSense: also stream depth (use_depth)."),
    opt: list[str] = typer.Option(None, "--opt", help="Any other field of the camera config as KEY=VALUE, e.g. rotation=90 or exposure=120. Repeatable."),
    side: Side = SIDE_OPTION,
    bimanual: bool = typer.Option(False, "--bimanual", help="Attach to the bimanual follower, not to one arm (no left_/right_ prefix)."),
    remove: bool = typer.Option(False, "--remove", help="Remove this camera instead of adding it."),
) -> None:
    """Attach (or remove) a camera on the follower; `teleop` shows it automatically.

    With --side the camera belongs to that arm of the bimanual follower and lerobot names it
    `left_<name>` / `right_<name>`; with --bimanual it is shared and keeps its name.
    """
    cfg = _load()
    holder, label = _holder(cfg, "follower", side, bimanual)  # cameras live on the follower robot
    cams = holder.get("cameras", {})
    if remove:
        cams.pop(name, None)
    else:
        cam: dict[str, object] = {"type": type}
        if type == "opencv":
            cam["index_or_path"] = int(index) if index.isdigit() else index
        elif type == "intelrealsense":
            if not serial:
                raise typer.BadParameter("--type intelrealsense needs --serial (see: pixi run find-cameras realsense)")
            cam["serial_number_or_name"] = serial
        cam |= {"width": width, "height": height, "fps": fps}
        if fourcc:
            cam["fourcc"] = fourcc
        if depth:
            if type != "intelrealsense":
                raise typer.BadParameter("--depth is a RealSense option (--type intelrealsense).")
            cam["use_depth"] = True
        cam |= _parse_pairs(opt)
        cams[name] = cam
    holder["cameras"] = cams
    _save(cfg)
    typer.secho(f"{label} cameras: {holder['cameras'] or '(none)'}", fg="green")


@app.command("set-option")
def set_option(
    role: Role,
    pairs: list[str] = typer.Argument(None, help="KEY=VALUE fields of the lerobot config, e.g. max_relative_target=5."),
    side: Side = SIDE_OPTION,
    bimanual: bool = BIMANUAL_OPTION,
    unset: list[str] = typer.Option(None, "--unset", help="Remove a saved field. Repeatable."),
) -> None:
    """Save any field of ROLE's lerobot config; it is then passed on every command.

    The names are lerobot's own (`lerobot-teleoperate --help` lists them), e.g.
    `set-option follower position_p_coefficient=12` becomes `--robot.position_p_coefficient=12`.
    """
    cfg = _load()
    holder, label = _holder(cfg, role.value, side, bimanual)
    holder |= _parse_pairs(pairs)
    for key in unset or []:
        holder.pop(key, None)
    _save(cfg)
    typer.secho(f"{label}: {holder}", fg="green")


@app.command()
def check(role: Role, side: Side = SIDE_OPTION) -> None:
    """Per-motor diagnostic (raw position, homing offset, reachability) on the saved port."""
    info = _arm(_load(), role.value, side)
    motors = {n: Motor(i, "sts3215", MotorNormMode.RANGE_M100_100) for n, i in MOTOR_IDS.items()}
    bus = FeetechMotorsBus(port=info["port"], motors=motors)
    bus.connect(handshake=False)  # don't abort if a motor is missing; report per-motor below
    try:
        typer.echo(f"{info['id']} @ {info['port']}")
        typer.echo(f"{'motor':14s} {'id':>2s} {'raw_pos':>8s} {'homing_off':>11s} {'true_pos':>9s} {'calib_off':>10s}")
        bad: list[str] = []
        missing: list[str] = []
        stale: list[str] = []
        for name in motors:
            try:
                pos = bus.read("Present_Position", name, normalize=False, num_retry=2)
                off = bus.read("Homing_Offset", name, normalize=False, num_retry=2)
            except Exception:
                typer.secho(f"{name:14s} {motors[name].id:>2d} {'NO RESPONSE':>45s}", fg="red")
                missing.append(name)
                continue
            actual = pos + off
            needed = actual - HALF_TURN
            out = abs(needed) > MAX_OFFSET
            flag = "  <-- OUT OF RANGE" if out else ""
            typer.echo(f"{name:14s} {motors[name].id:>2d} {pos:>8d} {off:>11d} {actual:>9d} {needed:>10d}{flag}")
            if out:
                bad.append(name)
            if off != 0:
                stale.append(name)
    finally:
        bus.disconnect()

    typer.echo("")
    if missing:
        typer.secho(f"Not responding: {', '.join(missing)} — check the daisy-chain cable/power to those", fg="red")
        typer.secho("motors and verify the port. No response alone does not justify changing IDs.", fg="red")
    if stale:
        typer.echo(f"Stale Homing_Offset (≠0) on: {', '.join(stale)} — leftover from a previous calibration;")
        typer.echo("lerobot-calibrate resets these before reading, so it is normally fine.")
    if bad:
        typer.secho(f"Out-of-range joints: {', '.join(bad)} — move them toward centre (true_pos≈2047),", fg="yellow")
        typer.secho("then re-run calibration. If a joint can't reach centre, its horn is mounted off-centre.", fg="yellow")
    if not missing and not bad:
        typer.secho("All motors responded and are within range; calibration should succeed.", fg="green")


@app.command("setup-motors", context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def setup_motors(
    ctx: typer.Context,
    role: Role,
    side: Side = SIDE_OPTION,
    motor: str = typer.Option(
        None,
        "--motor",
        help="Assign only these motor(s) by name or id, e.g. 'shoulder_lift', '2', or '2,4'. "
        "Omit to set all six (the standard lerobot flow).",
    ),
) -> None:
    """Assign Feetech motor IDs for ROLE using the saved port.

    Without --motor: runs the standard lerobot-setup-motors (all six, one at a time).
    With --motor: re-assigns just the given motor(s) — connect ONLY that motor to the bus
    when prompted (same per-motor primitive the full flow uses, exposed for fixing one joint).
    """
    info = _arm(_load(), role.value, side)
    if motor is not None and not motor.strip():
        raise typer.BadParameter("--motor must specify a target.")
    scope = motor or "ALL"
    target = f"{side.value} {role.value}" if side else role.value
    phrase = f"WRITE {target} {scope}"
    typer.secho(f"Motor ID write / ID書き込み: {target} | {info['port']} | {scope}", fg="yellow")
    typer.echo("Configured arm? Press Enter to cancel. 設定済みなら Enter で中止。")
    if typer.prompt(f"Type '{phrase}' to proceed", default="", show_default=False) != phrase:
        raise typer.Abort()
    if not motor:
        p = ROLE_META[role.value]["prefix"]
        cmd = [
            "lerobot-setup-motors",
            f"--{p}.type={info['type']}",
            f"--{p}.port={info['port']}",
            *ctx.args,
        ]
        _run(cmd)

    # Single/selected-motor path via the bus primitive.
    from lerobot.motors import Motor, MotorNormMode
    from lerobot.motors.feetech import FeetechMotorsBus

    id_to_name = {i: n for n, i in MOTOR_IDS.items()}
    names = []
    for tok in motor.split(","):
        tok = tok.strip()
        if tok.isdigit():
            mid = int(tok)
            if mid not in id_to_name:
                raise typer.BadParameter(f"id {mid} is not 1-6 (motors: {MOTOR_IDS})")
            names.append(id_to_name[mid])
        elif tok in MOTOR_IDS:
            names.append(tok)
        else:
            raise typer.BadParameter(f"unknown motor '{tok}'. Use a name {list(MOTOR_IDS)} or id 1-6.")

    motors = {n: Motor(i, "sts3215", MotorNormMode.RANGE_M100_100) for n, i in MOTOR_IDS.items()}
    bus = FeetechMotorsBus(port=info["port"], motors=motors)
    try:
        for name in names:
            typer.secho(
                f"Connect the controller board to the '{name}' (id {MOTOR_IDS[name]}) motor ONLY, then press Enter...",
                fg="yellow",
            )
            input()
            bus.setup_motor(name)
            typer.secho(f"'{name}' id set to {MOTOR_IDS[name]}", fg="green")
    finally:
        # Only one motor is physically on the bus, so the default disconnect (which
        # disables torque on ALL six mapped motors) would fail on the absent ids.
        if bus.is_connected:
            bus.disconnect(disable_torque=False)
    raise typer.Exit(0)


# What each end of the gripper is called on each arm, for the wrist_roll line of the guide.
# (top EN, bottom EN, top JA, bottom JA, top label, bottom label); labels go in the boxes of the figure.
_WRIST_ROLL_PARTS: dict[str, tuple[str, str, str, str, str, str]] = {
    "follower": ("moving jaw", "fixed jaw", "動く爪", "固定の爪", "MOVING", "FIXED"),
    "leader": ("trigger (moving part)", "handle", "トリガー（動く側）", "ハンドル", "TRIGGER", "HANDLE"),
}


def _middle_pose_guide(role: str) -> str:
    """Per-joint description of the pose lerobot-calibrate asks for in its first step.

    lerobot prints a side-view diagram, which cannot show the roll of the wrist. wrist_roll is a
    full-turn motor, so its zero comes from this pose alone: the range sweep does not correct it.
    """
    top_en, bottom_en, top_ja, bottom_ja, top_label, bottom_label = _WRIST_ROLL_PARTS[role]
    top, bottom = f"{top_label:^9}", f"{bottom_label:^9}"
    return f"""
Step 1 pose, joint by joint / 手順 1 の姿勢（関節ごと）
  1 shoulder_pan   arm points straight forward          / アームを正面（左右の中央）に向ける
  2 shoulder_lift  upper arm stands vertical            / 上腕を垂直に立てる
  3 elbow_flex     forearm is horizontal, pointing fwd  / 前腕を水平にして前へ向ける
  4 wrist_flex     gripper in line with the forearm     / グリッパーを前腕と一直線にする
  5 wrist_roll     {top_en} on TOP, {bottom_en} straight BELOW it
                   / {top_ja}が真上、{bottom_ja}が真下
  6 gripper        half open                            / 半開き

wrist_roll, seen from the gripper tip looking back at the arm / 先端側から腕を見た図:

        OK                 NG (rolled 90°)           NG (upside down)
    ┌─────────┐          ┌─────────┬─────────┐         ┌─────────┐
    │{top}│          │{top}│{bottom}│         │{bottom}│
    ├─────────┤          └─────────┴─────────┘         ├─────────┤
    │{bottom}│                                        │{top}│
    └─────────┘                                        └─────────┘

wrist_roll's zero is taken from this pose only (step 2 does not fix it), so get it level here.
wrist_roll の原点はこの姿勢だけで決まります（手順 2 では補正されません）。ここで水平・垂直を合わせてください。
"""


@app.command(context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def calibrate(ctx: typer.Context, role: Role, side: Side = SIDE_OPTION, bimanual: bool = BIMANUAL_OPTION) -> None:
    """Run lerobot-calibrate for ROLE using the saved port/id. Extra flags are forwarded.

    Bimanual: `--side left` / `--side right` calibrates one arm of the pair (the pair then loads
    that file); `--bimanual` runs lerobot's own two-arm flow, left then right.
    """
    cfg = _load()
    if side and bimanual:
        raise typer.BadParameter("pass either --side (one arm) or --bimanual (both arms), not both.")
    info = _entry(cfg, role.value, bimanual=True) if bimanual else _arm(cfg, role.value, side)
    cmd = ["lerobot-calibrate", *_device_flags(ROLE_META[role.value]["prefix"], info), *ctx.args]
    typer.echo(_middle_pose_guide(role.value))
    _run(cmd)


def _rerun_pids() -> set[int]:
    """PIDs of running Rerun viewer processes."""
    try:
        import psutil
    except Exception:
        return set()
    pids = set()
    for p in psutil.process_iter(["name"]):
        try:
            if "rerun" in (p.info["name"] or "").lower():
                pids.add(p.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return pids


def _kill_new_rerun(before: set[int]) -> None:
    """Close Rerun viewers that appeared since `before` (lerobot's `rr.spawn` leaves them running)."""
    try:
        import psutil
    except Exception:
        return
    victims = []
    for p in psutil.process_iter(["name"]):
        try:
            if p.pid not in before and "rerun" in (p.info["name"] or "").lower():
                victims.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    if not victims:
        return
    for p in victims:
        try:
            p.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    _, alive = psutil.wait_procs(victims, timeout=3)
    for p in alive:
        try:
            p.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    typer.secho(f"(closed {len(victims)} leftover Rerun viewer process(es))", fg="yellow")


def _run(cmd: list[str], cleanup_rerun: bool = False) -> None:
    typer.secho("$ " + shlex.join(cmd), fg="blue")  # quoted, so the line can be pasted into a shell
    before = _rerun_pids() if cleanup_rerun else set()
    if cmd[0] == "lerobot-train":
        from train_monitor import launch
        raise typer.Exit(launch(cmd))
    if before:
        typer.secho(
            f"(a Rerun viewer is already open (pid {', '.join(map(str, sorted(before)))}); this run reuses it "
            "and will leave it open. Close that window first to have the viewer closed on exit.)",
            fg="yellow",
        )
    proc = subprocess.Popen(cmd)
    try:
        rc = _wait(proc)
    finally:
        # Also on Ctrl+C, which is how a teleop session normally ends.
        if cleanup_rerun:
            _kill_new_rerun(before)
    raise typer.Exit(rc)


def _wait(proc: subprocess.Popen, grace_s: float = 15.0) -> int:
    """Wait for the lerobot command; on Ctrl+C give it time to stop the arms itself.

    Ctrl+C reaches the child as well, and lerobot answers it by disconnecting the robot (which
    releases the motors cleanly). `subprocess.run` would kill the child a quarter of a second
    later, so wait for it here and only force it if it does not exit.
    """
    try:
        return proc.wait()
    except KeyboardInterrupt:
        try:
            return proc.wait(timeout=grace_s)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):  # stuck, or a second Ctrl+C
            proc.terminate()
            try:
                return proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                return proc.wait()


@app.command(context_settings=PASSTHROUGH)
def teleop(
    ctx: typer.Context,
    bimanual: bool = BIMANUAL_OPTION,
    ee: bool = EE_OPTION,
    urdf: str = URDF_OPTION,
    max_rel: float = typer.Option(None, "--max-rel", help="Safety cap: max degrees a follower joint may move per control step (e.g. 5). Makes the initial sync ramp up gently instead of snapping."),
    display: bool = typer.Option(True, "--display/--no-display", help="Show camera & joint data in the Rerun viewer."),
    keep_viewer: bool = typer.Option(False, "--keep-viewer", help="Leave the Rerun viewer open after exit (default: close the viewer this run spawned)."),
    cameras: bool = typer.Option(True, "--cameras/--no-cameras", help="Attach the follower's registered cameras."),
    guard: bool = GUARD_OPTION,
    sync_speed: float = SYNC_SPEED_OPTION,
    return_home: bool = RETURN_HOME_OPTION,
    max_load: float = MAX_LOAD_OPTION,
) -> None:
    """Run lerobot-teleoperate using both saved arms (+ registered cameras). Extra flags are forwarded."""
    cfg = _load()
    lead = _entry(cfg, "leader", bimanual)
    foll = _entry(cfg, "follower", bimanual)
    extra = list(ctx.args)
    cmd = [
        *_launch("lerobot-teleoperate", ee, urdf, bimanual, guard=_guard_args(guard, sync_speed, return_home, max_load)),
        *_device_flags("robot", foll),
        *_device_flags("teleop", lead),
        *_ee_flags(ee, extra, robot=foll, teleop=lead),
    ]
    _add_cameras_display(cmd, foll, extra, cameras, display)
    _add_max_rel(cmd, foll, extra, max_rel)
    _run(cmd + extra, cleanup_rerun=display and not keep_viewer)


@app.command(context_settings=PASSTHROUGH)
def record(
    ctx: typer.Context,
    task: str = typer.Option(..., "--task", help="Natural-language task description stored with the dataset."),
    repo_id: str = typer.Option(..., "--repo-id", help="Dataset id: a bare 'name' (prefixed with your HF user) or 'user/name'."),
    episodes: int = typer.Option(5, "--episodes", help="Number of episodes to record."),
    episode_time: float = typer.Option(None, "--episode-time", help="Seconds per episode before it auto-stops (lerobot default 60). Right-arrow ends one early."),
    reset_time: float = typer.Option(None, "--reset-time", help="Seconds to reset the scene between episodes (lerobot default 60)."),
    fps: int = typer.Option(30, "--fps"),
    push: bool = typer.Option(False, "--push/--no-push", help="Upload the dataset to the Hugging Face Hub (needs `hf auth login`)."),
    overwrite: bool = typer.Option(False, "--overwrite", help="Delete an existing local dataset with this id before recording (lerobot won't overwrite on its own)."),
    resume: bool = typer.Option(False, "--resume", help="Append to an existing dataset; --episodes then means N *additional* episodes (e.g. after `drop`)."),
    bimanual: bool = BIMANUAL_OPTION,
    ee: bool = EE_OPTION,
    urdf: str = URDF_OPTION,
    max_rel: float = typer.Option(None, "--max-rel", help="Safety cap: max degrees a follower joint may move per control step (e.g. 5)."),
    display: bool = typer.Option(True, "--display/--no-display"),
    keep_viewer: bool = typer.Option(False, "--keep-viewer", help="Leave the Rerun viewer open after exit (default: close it)."),
    cameras: bool = typer.Option(True, "--cameras/--no-cameras"),
    guard: bool = GUARD_OPTION,
    sync_speed: float = SYNC_SPEED_OPTION,
    return_home: bool = RETURN_HOME_OPTION,
    max_load: float = MAX_LOAD_OPTION,
) -> None:
    """Record a teleoperated dataset (lerobot-record) using both saved arms + cameras. Extra flags forwarded.

    Recording starts automatically; control it from the (focused) terminal with the arrow keys:
    Right=stop the current episode and continue, Left=re-record it, Esc=stop the whole session.

    With --ee the dataset stores end-effector poses (action and observation.state are ee.x .. ee.wz,
    ee.gripper_pos); replay / eval such a dataset with --ee as well.
    """
    if overwrite and resume:
        raise typer.BadParameter("--overwrite and --resume are mutually exclusive.")
    cfg = _load()
    lead = _entry(cfg, "leader", bimanual)
    foll = _entry(cfg, "follower", bimanual)
    extra = list(ctx.args)
    head = _launch("lerobot-record", ee, urdf, bimanual, guard=_guard_args(guard, sync_speed, return_home, max_load))
    repo = _resolve_repo(repo_id, for_creation=not resume)
    _maybe_overwrite(repo, overwrite)
    cmd = [
        *head,
        *_device_flags("robot", foll),
        *_device_flags("teleop", lead),
        *_ee_flags(ee, extra, robot=foll, teleop=lead),
        f"--dataset.repo_id={repo}",
        f"--dataset.num_episodes={episodes}",
        f"--dataset.single_task={task}",
        f"--dataset.fps={fps}",
        f"--dataset.push_to_hub={'true' if push else 'false'}",
        # lerobot >=0.6 appends a date-time tag to repo_id on creation; keep the name as typed so
        # viz / drop / upload / train can find the dataset by the same --repo-id.
        "--dataset.no_stamp=true",
    ]
    if resume:
        cmd.append("--resume=true")
        # lerobot >=0.7 only appends to a dataset whose folder is named explicitly.
        if not any(a.startswith("--dataset.root") for a in extra):
            cmd.append(f"--dataset.root={_dataset_root(repo)}")
    if episode_time is not None:
        cmd.append(f"--dataset.episode_time_s={episode_time}")
    if reset_time is not None:
        cmd.append(f"--dataset.reset_time_s={reset_time}")
    _add_cameras_display(cmd, foll, extra, cameras, display)
    _add_max_rel(cmd, foll, extra, max_rel)
    _run(cmd + extra, cleanup_rerun=display and not keep_viewer)


@app.command(context_settings=PASSTHROUGH)
def train(
    ctx: typer.Context,
    repo_id: str = typer.Option(None, "--repo-id", help="Dataset id ('name' → prefixed with your HF user). Required unless --resume."),
    policy: str = typer.Option("act", "--policy", help="Policy type: act, diffusion, smolvla, pi0, pi05, groot, ... (any lerobot --policy.type)."),
    pretrained: str = typer.Option(None, "--pretrained", help="Fine-tune from this checkpoint / Hub model (--policy.path). smolvla, pi0 and pi05 default to their official base model."),
    scratch: bool = typer.Option(False, "--scratch", help="Train from random weights even when the policy has an official base model."),
    device: str = typer.Option(None, "--device", help="cuda / mps / cpu (auto-detected if omitted)."),
    job_name: str = typer.Option(None, "--job-name", help="Defaults to <policy>_<dataset>."),
    output_dir: str = typer.Option(None, "--output-dir", help="Defaults to outputs/train/<job-name>."),
    steps: int = typer.Option(TRAIN_STEPS, "--steps", help="Total number of training steps."),
    batch_size: int = typer.Option(None, "--batch-size", help="Training batch size."),
    save_freq: int = typer.Option(None, "--save-freq", help="Save a checkpoint every N steps (default: half of --steps, i.e. at the midpoint and at the end)."),
    trackio: bool = typer.Option(False, "--trackio/--no-trackio", help="Log metrics with trackio (lerobot >=0.6 replaced Weights & Biases with it)."),
    push_repo_id: str = typer.Option(None, "--push-repo-id", help="Hub repo to push the trained policy (omit to keep it local)."),
    resume: str = typer.Option(None, "--resume", help="Resume from a checkpoint dir or its train_config.json."),
) -> None:
    """Train a policy (lerobot-train). Extra flags are forwarded.

    smolvla / pi0 / pi05 are fine-tuned from their official base model unless --scratch or
    --pretrained says otherwise; they and groot need the VLA environment (`pixi run -e vla train ...`).
    """
    if resume:
        cfg_path = resume if resume.endswith(".json") else str(Path(resume) / "pretrained_model" / "train_config.json")
        _run(["lerobot-train", f"--config_path={cfg_path}", "--resume=true", *ctx.args])
    if not repo_id:
        raise typer.BadParameter("--repo-id is required (unless you pass --resume).")
    if pretrained and scratch:
        raise typer.BadParameter("--pretrained and --scratch are mutually exclusive.")
    missing = _missing_modules(policy)
    if missing:
        raise typer.BadParameter(
            f"policy '{policy}' needs {', '.join(missing)}, which this environment does not have. "
            f"Run it in the VLA environment: pixi run -e vla train --policy {policy} ..."
        )
    style, base = POLICY_BASES.get(policy, ("path", None))
    if pretrained:
        style, base = "path", pretrained
    if scratch or base is None:
        policy_flags = [f"--policy.type={policy}"]
    elif style == "path":  # the type comes from the pretrained config
        policy_flags = [f"--policy.path={base}"]
    else:
        policy_flags = [f"--policy.type={policy}", f"--policy.pretrained_path={base}"]
    repo = _resolve_repo(repo_id)
    job = job_name or f"{policy}_{repo.split('/')[-1]}"
    cmd = [
        "lerobot-train",
        f"--dataset.repo_id={repo}",
        *policy_flags,
        f"--output_dir={output_dir or f'outputs/train/{job}'}",
        f"--job_name={job}",
        f"--policy.device={device or _auto_device()}",
        f"--trackio.enable={'true' if trackio else 'false'}",
    ]
    # Flags typed in lerobot's own spelling after the command win over the wrapper's defaults.
    raw_steps = next((a.split("=", 1)[1] for a in ctx.args if a.startswith("--steps=")), None)
    if raw_steps is None:
        cmd.append(f"--steps={steps}")
    if save_freq is None and not any(a.startswith("--save_freq") for a in ctx.args):
        # Two checkpoints per run: lerobot's 20000 would never trigger in a short run,
        # and a small fixed interval would fill the disk in a long one.
        save_freq = max(1, int(raw_steps or steps) // 2)
    if batch_size is not None:
        cmd.append(f"--batch_size={batch_size}")
    if save_freq is not None:
        cmd.append(f"--save_freq={save_freq}")
    if not any(a.startswith("--dataset.video_backend") for a in ctx.args):
        backend = _safe_video_backend()
        if backend:
            cmd.append(f"--dataset.video_backend={backend}")
    cmd.append(
        f"--policy.repo_id={_resolve_repo(push_repo_id, for_creation=True)}"
        if push_repo_id
        else "--policy.push_to_hub=false"
    )
    _run(cmd + list(ctx.args))


@app.command("eval", context_settings=PASSTHROUGH)
def evaluate(
    ctx: typer.Context,
    policy: str = typer.Option(None, "--policy", help="Trained policy: a local checkpoint dir or a Hub repo id. Omit with --server."),
    task: str = typer.Option(..., "--task", help="Natural-language task description."),
    repo_id: str = typer.Option(..., "--repo-id", help="Rollout dataset id; the name must start with 'rollout_' (e.g. 'rollout_test'). 'name' → prefixed with HF user."),
    episodes: int = typer.Option(10, "--episodes"),
    fps: int = typer.Option(30, "--fps"),
    push: bool = typer.Option(False, "--push/--no-push"),
    overwrite: bool = typer.Option(False, "--overwrite", help="Delete an existing local eval dataset with this id first."),
    server: str = typer.Option(None, "--server", help="Run the policy on a `policy-server` instead of this machine: HOST or HOST:PORT (or a full zenoh endpoint such as tcp/host:7447)."),
    deployment: str = typer.Option("so101", "--deployment", help="Deployment name given to `policy-server` (with --server)."),
    semantics: str = typer.Option(None, "--semantics", help="Convention name shared with the server; only needed if `policy-server` was started with a custom one."),
    bimanual: bool = BIMANUAL_OPTION,
    ee: bool = EE_OPTION,
    urdf: str = URDF_OPTION,
    max_rel: float = typer.Option(None, "--max-rel", help="Safety cap: max degrees the follower may move per step (e.g. 5). Recommended for autonomous eval to limit sudden motion."),
    device: str = typer.Option(None, "--device", help="Inference device: cuda / mps / cpu (auto-detected if omitted)."),
    display: bool = typer.Option(True, "--display/--no-display"),
    keep_viewer: bool = typer.Option(False, "--keep-viewer", help="Leave the Rerun viewer open after exit (default: close it)."),
    cameras: bool = typer.Option(True, "--cameras/--no-cameras"),
    guard: bool = GUARD_OPTION,
    sync_speed: float = SYNC_SPEED_OPTION,
    return_home: bool = RETURN_HOME_OPTION,
    max_load: float = MAX_LOAD_OPTION,
) -> None:
    """Run a trained policy on the follower and record eval episodes (lerobot-rollout, episodic strategy).

    The policy runs here (--policy), or on another machine started with `pixi run policy-server`
    (--server HOST): this machine then only reads cameras and drives the arm.
    """
    if not repo_id.split("/", 1)[-1].startswith("rollout_"):
        raise typer.BadParameter(
            "lerobot-rollout only accepts dataset names starting with 'rollout_' "
            f"(e.g. --repo-id rollout_{repo_id.split('/', 1)[-1]})."
        )
    if bool(policy) == bool(server):
        raise typer.BadParameter("pass exactly one of --policy (run it here) or --server (run it on a policy-server).")
    cfg = _load()
    foll = _entry(cfg, "follower", bimanual)  # the policy drives the follower; no leader needed
    extra = list(ctx.args)
    guard_args = _guard_args(guard, sync_speed, return_home, max_load)
    if server:
        if ee:
            raise typer.BadParameter(
                "--ee cannot be combined with --server: lerobot's remote rollout requires the served "
                "action names to be the robot's joints. Run an EE policy locally with --policy."
            )
        # The server owns the policy and its device; lerobot rejects --policy / --device here.
        host = server if ":" in server else f"{server}:{POLICY_SERVER_PORT}"
        head = _launch("lerobot-rollout", False, None, bimanual, guard=guard_args)
        policy_flags = [
            "--inference.type=remote",
            f"--inference.endpoint={server if '/' in server else f'tcp/{host}'}",
            f"--inference.deployment={deployment}",
            f"--inference.semantics={semantics or SEMANTICS_JOINTS}",
        ]
    else:
        # = lerobot-rollout, but loads weights on CPU first so large policies (MolmoAct2) fit a 16 GB GPU.
        head = _launch("lerobot-rollout", ee, urdf, bimanual, cpu_load=True, guard=guard_args)
        policy_flags = [f"--policy.path={_resolve_policy(policy)}"]
    repo = _resolve_repo(repo_id, for_creation=True)
    _maybe_overwrite(repo, overwrite)
    # lerobot >=0.6: lerobot-record is collection-only; policies are deployed with lerobot-rollout.
    cmd = [
        *head,
        "--strategy.type=episodic",
        *_device_flags("robot", foll),
        *_ee_flags(ee, extra, robot=foll),
        *policy_flags,
        f"--dataset.repo_id={repo}",
        f"--dataset.num_episodes={episodes}",
        f"--dataset.single_task={task}",
        f"--fps={fps}",  # control-loop rate; must match the dataset fps
        f"--dataset.fps={fps}",
        f"--dataset.push_to_hub={'true' if push else 'false'}",
        "--dataset.no_stamp=true",  # keep the name as typed (see `record`), so --overwrite works
    ]
    # Without this, lerobot-rollout runs on the device saved in the checkpoint config;
    # Hub checkpoints such as MolmoAct2 save "cpu", which is always "available".
    if not server and not any(a.startswith(("--device", "--policy.device")) for a in extra):
        dev = device or _auto_device()
        cmd += [f"--device={dev}", f"--policy.device={dev}"]
    _add_cameras_display(cmd, foll, extra, cameras, display)
    _add_max_rel(cmd, foll, extra, max_rel)
    _run(cmd + extra, cleanup_rerun=display and not keep_viewer)


def _component_names(dim: int, what: str) -> list[str]:
    """Names of an SO state/action vector, for checkpoints that did not save them."""
    by_dim = {
        len(SO_JOINTS): SO_JOINTS,
        2 * len(SO_JOINTS): [f"{side.value}_{j}" for side in Side for j in SO_JOINTS],
    }
    if dim not in by_dim:
        raise typer.BadParameter(
            f"can't name the {dim} components of the {what}: not an SO arm layout "
            f"({', '.join(map(str, by_dim))}). Pass them with --{what}-names a,b,c"
        )
    return by_dim[dim]


def _served_features(policy_path: str, semantics: str, action_names: str | None, state_names: str | None) -> tuple[list[dict], dict]:
    """The observation / action schema `lerobot-policy-server` must be told, read from the checkpoint.

    The robot side sends camera frames as HWC uint8 and the state / action as named float32
    vectors; the server refuses a session whose schema differs from the one declared here.
    """
    import lerobot.policies  # noqa: F401  (registers the policy types `from_pretrained` looks up)
    from lerobot.configs import PreTrainedConfig
    from lerobot.configs.types import FeatureType
    from lerobot.utils.constants import ACTION, OBS_STATE

    cfg = PreTrainedConfig.from_pretrained(policy_path)
    dim = cfg.output_features[ACTION].shape[0]
    actions = (
        action_names.split(",") if action_names
        else list(getattr(cfg, "action_feature_names", None) or _component_names(dim, "action"))
    )  # fmt: skip
    features = []
    for name, ft in cfg.input_features.items():
        spec: dict = {"name": name, "semantics": semantics}
        if ft.type is FeatureType.VISUAL:
            channels, height, width = ft.shape
            spec |= {"shape": [height, width, channels], "dtype": "uint8", "kind": "rgb", "names": []}
        elif name == OBS_STATE:
            n = ft.shape[0]
            # An SO arm reports the same joints it is commanded, in the same order.
            states = state_names.split(",") if state_names else (actions if n == dim else _component_names(n, "state"))
            spec |= {"shape": [n], "dtype": "float32", "kind": "tensor", "names": states}
        else:
            spec |= {"shape": list(ft.shape), "dtype": "float32", "kind": "tensor", "names": []}
        features.append(spec)
    action = {"name": ACTION, "shape": [dim], "dtype": "float32", "kind": "tensor", "names": actions, "semantics": semantics}
    return features, action


@app.command("policy-server", context_settings=PASSTHROUGH)
def policy_server(
    ctx: typer.Context,
    policy: str = typer.Option(..., "--policy", help="Trained policy to serve: a local checkpoint dir or a Hub repo id."),
    deployment: str = typer.Option("so101", "--deployment", help="Name the robot side asks for (`eval --server HOST --deployment NAME`)."),
    port: int = typer.Option(POLICY_SERVER_PORT, "--port", help="TCP port to listen on (all interfaces)."),
    device: str = typer.Option(None, "--device", help="cuda / mps / cpu (auto-detected if omitted)."),
    fps: float = typer.Option(30.0, "--fps", help="Rate of the actions the policy was trained on (the dataset fps)."),
    semantics: str = typer.Option(None, "--semantics", help="Convention name the robot side must repeat (defaults to the wrapper's)."),
    robot_type: str = typer.Option(None, "--robot-type", help="Robot type passed to the policy (default: so_follower, or bi_so_follower for 12 joints)."),
    action_names: str = typer.Option(None, "--action-names", help="Comma-separated action component names, if the checkpoint has none and is not an SO layout."),
    state_names: str = typer.Option(None, "--state-names", help="Comma-separated state component names, if they differ from the action's."),
) -> None:
    """Serve a trained policy to a robot on another machine (lerobot-policy-server). Extra flags forwarded.

    Run this on the GPU machine and `pixi run eval --server <this host> ...` on the machine wired
    to the arm. lerobot wants the full observation/action schema spelled out; it is read from the
    checkpoint here and written to outputs/policy_server/<deployment>.json.
    """
    path = _resolve_policy(policy)
    semantics = semantics or SEMANTICS_JOINTS
    features, action = _served_features(path, semantics, action_names, state_names)
    config = {
        "deployment": deployment,
        "model": {"repo_or_path": path, "device": device or _auto_device()},
        "execution": {"action_fps": fps},
        "zenoh": {"mode": "peer", "listen_endpoints": [f"tcp/0.0.0.0:{port}"]},
        "semantics": semantics,
        "robot_type": robot_type or ("bi_so_follower" if action["shape"] == [2 * len(SO_JOINTS)] else "so_follower"),
        "features": features,
        "action_feature": action,
    }
    config_path = Path("outputs") / "policy_server" / f"{deployment}.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(config, indent=2) + "\n")
    typer.secho(f"Serving '{deployment}' on tcp port {port}; on the robot machine run:", fg="green")
    typer.secho(f"  pixi run eval --server <this-host>:{port} --deployment {deployment} --task ... --repo-id rollout_...", fg="green")
    _run(["lerobot-policy-server", f"--config_path={config_path}", *ctx.args])


@app.command("ee-setup")
def ee_setup() -> None:
    """Download the SO-101 URDF and meshes that --ee needs, from lerobot's official bucket (once)."""
    from huggingface_hub import download_bucket_files

    urdf = URDF_DIR / URDF_NAME
    remote = URDF_DIR.name
    if not urdf.is_file():
        URDF_DIR.mkdir(parents=True, exist_ok=True)
        typer.secho(f"Downloading {ROBOT_URDFS_BUCKET_ID}/{remote}/{URDF_NAME} ...", fg="blue")
        download_bucket_files(ROBOT_URDFS_BUCKET_ID, [(f"{remote}/{URDF_NAME}", urdf)], raise_on_missing_files=True, token=False)
    # The kinematics library loads every mesh the URDF references, so they must sit next to it.
    meshes = sorted(set(re.findall(r'filename="([^"]+)"', urdf.read_text())))
    todo = [(f"{remote}/{m}", URDF_DIR / m) for m in meshes if not (URDF_DIR / m).is_file()]
    for _, local in todo:
        local.parent.mkdir(parents=True, exist_ok=True)
    if todo:
        typer.secho(f"Downloading {len(todo)} mesh file(s) ...", fg="blue")
        download_bucket_files(ROBOT_URDFS_BUCKET_ID, todo, raise_on_missing_files=True, token=False)

    import numpy as np
    from lerobot.model import RobotKinematics

    kinematics = RobotKinematics(str(urdf), "gripper_frame_link", list(MOTOR_IDS))
    x, y, z = kinematics.forward_kinematics(np.zeros(len(MOTOR_IDS)))[:3, 3]
    typer.secho(f"URDF ready at {urdf}", fg="green")
    typer.echo(f"Gripper frame with all joints at 0°: x={x:.3f} y={y:.3f} z={z:.3f} m (robot base frame)")


@app.command(context_settings=PASSTHROUGH)
def replay(
    ctx: typer.Context,
    repo_id: str = typer.Option(..., "--repo-id", help="Dataset id ('name' → prefixed with your HF user)."),
    episode: int = typer.Option(0, "--episode", help="Episode index to replay on the follower."),
    bimanual: bool = BIMANUAL_OPTION,
    ee: bool = EE_OPTION,
    urdf: str = URDF_OPTION,
    max_rel: float = typer.Option(None, "--max-rel", help="Safety cap: max degrees a follower joint may move per control step (e.g. 5)."),
    guard: bool = GUARD_OPTION,
    sync_speed: float = SYNC_SPEED_OPTION,
    return_home: bool = RETURN_HOME_OPTION,
    max_load: float = MAX_LOAD_OPTION,
) -> None:
    """Replay one recorded episode on the follower (lerobot-replay). Extra flags are forwarded."""
    cfg = _load()
    foll = _entry(cfg, "follower", bimanual)  # replay drives the follower; no leader/cameras needed
    extra = list(ctx.args)
    cmd = [
        *_launch("lerobot-replay", ee, urdf, bimanual, guard=_guard_args(guard, sync_speed, return_home, max_load)),
        *_device_flags("robot", foll),
        *_ee_flags(ee, extra, robot=foll),
        f"--dataset.repo_id={_resolve_repo(repo_id)}",
        f"--dataset.episode={episode}",
    ]
    _add_max_rel(cmd, foll, extra, max_rel)
    _run(cmd + extra)


@app.command(context_settings=PASSTHROUGH)
def viz(
    ctx: typer.Context,
    repo_id: str = typer.Option(..., "--repo-id", help="Dataset id ('name' → prefixed with your HF user)."),
    episode: int = typer.Option(0, "--episode", help="Episode index to visualize."),
) -> None:
    """Visualize a recorded episode (frames, states, actions) in a Rerun viewer (lerobot-dataset-viz)."""
    cmd = ["lerobot-dataset-viz", "--repo-id", _resolve_repo(repo_id), "--episode-index", str(episode)]
    _run(cmd + list(ctx.args))


@app.command("stop-viewer")
def stop_viewer() -> None:
    """Close every running Rerun viewer (ones left behind by teleop / record / eval / viz)."""
    if not _rerun_pids():
        typer.echo("No Rerun viewer is running.")
        return
    _kill_new_rerun(set())


@app.command()
def curate(
    repo_id: str = typer.Option(..., "--repo-id", help="Dataset id ('name' → prefixed with your HF user)."),
    camera: str = typer.Option(None, "--camera", help="Camera to show (default: the first one in the dataset)."),
    port: int = typer.Option(0, "--port", help="Local port for the page (default: any free port)."),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the page in the default browser."),
) -> None:
    """Compare all episodes of a local dataset in the browser and delete the bad ones.

    Shows the hand path of every episode against the mean path, the raw joint angles over real
    time and the camera view. Deleting runs the same operation as `drop` (backup in <dataset>_old).
    """
    import curate as curate_ui

    repo = _resolve_repo(repo_id)
    try:
        curate_ui.serve(_dataset_root(repo), repo, camera=camera, port=port, open_browser=open_browser)
    except (FileNotFoundError, ValueError) as e:
        raise typer.BadParameter(str(e))


@app.command(context_settings=PASSTHROUGH)
def drop(
    ctx: typer.Context,
    repo_id: str = typer.Option(..., "--repo-id", help="Dataset id ('name' → prefixed with your HF user)."),
    episodes: str = typer.Option(..., "--episodes", help="Comma-separated episode indices to delete, e.g. 0,2,5"),
) -> None:
    """Delete bad episodes from a local dataset in place (lerobot-edit-dataset; a backup is created).

    Remaining episodes are re-indexed from 0, so re-check indices with `viz` before dropping again.
    Re-record the dropped count afterwards with: record --resume --episodes N.
    """
    repo = _resolve_repo(repo_id)
    try:
        idx = sorted({int(e) for e in episodes.split(",")})
    except ValueError:
        raise typer.BadParameter(f"--episodes must be comma-separated integers, got '{episodes}'")
    cmd = [
        "lerobot-edit-dataset",
        f"--repo_id={repo}",
        "--operation.type=delete_episodes",
        f"--operation.episode_indices=[{', '.join(map(str, idx))}]",
    ]
    _run(cmd + list(ctx.args))


@app.command("policy-test")
def policy_test(
    policy: str = typer.Option(..., "--policy", help="Trained policy: a checkpoint dir or a Hub repo id."),
    repo_id: str = typer.Option(..., "--repo-id", help="Dataset whose recorded frames are used as observations."),
    device: str = typer.Option(None, "--device", help="cuda / mps / cpu (auto-detected if omitted)."),
    steps: int = typer.Option(20, "--steps", help="Number of inference steps to run."),
    episode: int = typer.Option(0, "--episode", help="Episode to take frames from."),
) -> None:
    """Offline inference smoke test: run the trained policy on recorded dataset frames — no robot needed.

    Exercises the same pipeline as `eval` (policy load, pre/post-processors, video decode,
    predict_action) and reports latency plus deviation from the recorded actions.
    """
    import numpy as np
    import torch

    from lerobot.configs.policies import PreTrainedConfig
    from lerobot.datasets.lerobot_dataset import LeRobotDataset
    from lerobot.policies.factory import make_policy, make_pre_post_processors
    from lerobot.common.control_utils import predict_action
    from lerobot.utils.device_utils import get_safe_torch_device

    dev = device or _auto_device()
    pol_path = _resolve_policy(policy)
    repo = _resolve_repo(repo_id)

    typer.secho(f"Loading dataset {repo} (downloads from the Hub if not cached locally)...", fg="blue")
    dataset = LeRobotDataset(repo, video_backend=_safe_video_backend())
    ep_from = dataset.meta.episodes[episode]["dataset_from_index"]
    ep_to = dataset.meta.episodes[episode]["dataset_to_index"]

    typer.secho(f"Loading policy from {pol_path} on {dev}...", fg="blue")
    cfg = PreTrainedConfig.from_pretrained(pol_path)
    cfg.pretrained_path = pol_path
    cfg.device = dev
    pol = make_policy(cfg, ds_meta=dataset.meta)
    pre, post = make_pre_post_processors(
        policy_cfg=cfg,
        pretrained_path=pol_path,
        dataset_stats=dataset.meta.stats,
        preprocessor_overrides={"device_processor": {"device": dev}},
    )
    for p in (pol, pre, post):
        if hasattr(p, "reset"):
            p.reset()

    torch_device = get_safe_torch_device(dev)
    diffs, times = [], []
    for i in range(steps):
        frame = dataset[ep_from + i % max(ep_to - ep_from, 1)]
        # Rebuild the dataset-format observation that record_loop feeds to predict_action.
        obs = {}
        for key in dataset.meta.features:
            if not key.startswith("observation."):
                continue
            t = frame[key]
            if "image" in key:  # (C,H,W) float [0,1] -> (H,W,C) uint8, as a camera would produce
                obs[key] = (t.permute(1, 2, 0) * 255).to(torch.uint8).numpy()
            else:
                obs[key] = t.numpy().astype(np.float32)
        t0 = time.perf_counter()
        action = predict_action(
            observation=obs,
            policy=pol,
            device=torch_device,
            preprocessor=pre,
            postprocessor=post,
            use_amp=pol.config.use_amp,
            task=dataset.meta.tasks.index[0] if len(dataset.meta.tasks) else "",
            robot_type=dataset.meta.robot_type,
        )
        times.append(time.perf_counter() - t0)
        action = action.cpu().numpy() if hasattr(action, "cpu") else np.asarray(action)
        diffs.append(np.abs(action - frame["action"].numpy()).mean())

    typer.secho(
        f"OK: {steps} inference steps on {dev} | "
        f"first {times[0] * 1e3:.0f} ms, avg {np.mean(times[1:]) * 1e3 if len(times) > 1 else times[0] * 1e3:.1f} ms "
        f"(~{1.0 / np.mean(times[1:]) if len(times) > 1 else 1.0 / times[0]:.0f} Hz) | "
        f"mean |action - recorded| = {np.mean(diffs):.2f} deg",
        fg="green",
    )


@app.command()
def upload(
    repo_id: str = typer.Option(..., "--repo-id", help="Local dataset id to upload ('name' → prefixed with your HF user)."),
    private: bool = typer.Option(False, "--private", help="Create the Hub dataset as private."),
    tags: str = typer.Option(None, "--tags", help="Comma-separated tags for the dataset card."),
) -> None:
    """Upload an already-recorded local dataset to the Hugging Face Hub (needs `pixi run hf-login`)."""
    repo = _resolve_repo(repo_id)
    root = _dataset_root(repo)
    if not root.exists():
        raise typer.BadParameter(f"No local dataset at {root}. Record it first (without --push), or check --repo-id.")
    from lerobot.datasets.lerobot_dataset import LeRobotDataset

    typer.secho(f"Uploading {repo} from {root} ...", fg="blue")
    try:
        ds = LeRobotDataset(repo, root=root)
        ds.push_to_hub(private=private, tags=[t.strip() for t in tags.split(",")] if tags else None)
    except Exception as exc:  # surface a clean hint instead of a raw traceback
        raise typer.BadParameter(f"Upload failed ({type(exc).__name__}: {exc}). Are you logged in? Run: pixi run hf-login")
    typer.secho(f"Uploaded → https://huggingface.co/datasets/{repo}", fg="green")


if __name__ == "__main__":
    app()
