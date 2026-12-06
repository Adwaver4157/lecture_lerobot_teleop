"""Offline checks of the lerobot commands scripts/so101.py builds.

No hardware is touched: each generated command line is captured and, where it
matters, parsed back with the official lerobot config class so that a flag
lerobot would reject fails here instead of on the robot.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import so101
from conftest import BIMANUAL, SINGLE, Harness

# --------------------------------------------------------------------------- single arm (unchanged behaviour)


def test_single_teleop_keeps_the_original_flags(cli: Harness) -> None:
    cli.write(SINGLE)
    cli.invoke("teleop")
    assert cli.cmd is not None
    assert "lerobot-teleoperate" in cli.cmd
    flags = cli.flags()
    assert flags["robot.type"] == "so101_follower"
    assert flags["robot.port"] == "/dev/tty.foll"
    assert flags["robot.id"] == "my_awesome_follower_arm"
    assert flags["teleop.type"] == "so101_leader"
    assert flags["teleop.port"] == "/dev/tty.lead"
    assert flags["display_data"] == "true"
    assert "front" in flags["robot.cameras"]


def test_single_teleop_is_accepted_by_lerobot(cli: Harness, parse: Any) -> None:
    from lerobot.scripts.lerobot_teleoperate import TeleoperateConfig

    cli.write(SINGLE)
    cli.invoke("teleop", "--max-rel", "5")
    cfg = parse(TeleoperateConfig, cli.cmd)
    assert cfg.robot.port == "/dev/tty.foll"
    assert cfg.robot.max_relative_target == 5
    assert cfg.robot.cameras["front"].index_or_path == 0
    assert cfg.teleop.port == "/dev/tty.lead"


def test_unregistered_arm_points_at_set_port(cli: Harness) -> None:
    cli.write({})
    result = cli.invoke("teleop", ok=False)
    assert result.exit_code != 0
    assert "set-port" in result.output


# --------------------------------------------------------------------------- bimanual


def test_find_port_with_side_registers_a_bimanual_arm(cli: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    cli.write(SINGLE)
    monkeypatch.setattr(so101, "_detect_port", lambda label: "/dev/tty.new")
    cli.invoke("find-port", "follower", "--side", "left")
    reg = cli.read()
    assert reg["bi_follower"]["type"] == "bi_so_follower"
    assert reg["bi_follower"]["left_arm_config"]["port"] == "/dev/tty.new"
    assert reg["follower"] == SINGLE["follower"], "the single-arm registration must stay untouched"


def test_bimanual_teleop_is_accepted_by_lerobot(cli: Harness, parse: Any) -> None:
    from lerobot.scripts.lerobot_teleoperate import TeleoperateConfig

    cli.write(BIMANUAL)
    cli.invoke("teleop", "--bimanual", "--max-rel", "5")
    cfg = parse(TeleoperateConfig, cli.cmd)
    assert cfg.robot.type == "bi_so_follower"
    assert cfg.robot.id == "bimanual_follower"
    assert cfg.robot.left_arm_config.port == "/dev/tty.fl"
    assert cfg.robot.right_arm_config.port == "/dev/tty.fr"
    assert cfg.robot.left_arm_config.max_relative_target == 5
    assert cfg.robot.right_arm_config.max_relative_target == 5
    assert cfg.teleop.type == "bi_so_leader"
    assert cfg.teleop.left_arm_config.port == "/dev/tty.ll"


def test_bimanual_needs_both_sides(cli: Harness) -> None:
    reg = json.loads(json.dumps(BIMANUAL))
    del reg["bi_follower"]["right_arm_config"]
    cli.write(reg)
    result = cli.invoke("teleop", "--bimanual", ok=False)
    assert result.exit_code != 0
    assert "--side right" in result.output


def test_bimanual_cameras_go_to_the_arm_or_the_top_level(cli: Harness, parse: Any) -> None:
    from lerobot.scripts.lerobot_teleoperate import TeleoperateConfig

    cli.write(BIMANUAL)
    cli.invoke("set-camera", "wrist", "--side", "left", "--index", "2")
    cli.invoke("set-camera", "top", "--bimanual", "--index", "0")
    reg = cli.read()
    assert "wrist" in reg["bi_follower"]["left_arm_config"]["cameras"]
    assert "top" in reg["bi_follower"]["cameras"]

    cli.invoke("teleop", "--bimanual")
    cfg = parse(TeleoperateConfig, cli.cmd)
    assert cfg.robot.left_arm_config.cameras["wrist"].index_or_path == 2
    assert cfg.robot.cameras["top"].index_or_path == 0


def test_bimanual_record_is_accepted_by_lerobot(cli: Harness, parse: Any) -> None:
    from lerobot.scripts.lerobot_record import RecordConfig

    cli.write(BIMANUAL)
    cli.invoke("record", "--bimanual", "--task", "fold", "--repo-id", "bi_test", "--episodes", "2")
    cfg = parse(RecordConfig, cli.cmd)
    assert cfg.robot.type == "bi_so_follower"
    assert cfg.teleop.type == "bi_so_leader"
    assert cfg.dataset.repo_id == "tester/bi_test"
    assert cfg.dataset.num_episodes == 2


def test_resuming_a_recording_names_the_dataset_folder(cli: Harness, parse: Any) -> None:
    """lerobot 0.7 refuses to append to a dataset unless it is told the folder explicitly."""
    from lerobot.scripts.lerobot_record import RecordConfig

    cli.write(BIMANUAL)
    cli.invoke("record", "--bimanual", "--task", "fold", "--repo-id", "bi_test", "--episodes", "2", "--resume")
    cfg = parse(RecordConfig, cli.cmd)
    assert cfg.resume is True
    assert cfg.dataset.root is not None
    assert Path(cfg.dataset.root) == so101._dataset_root("tester/bi_test")

    cli.invoke("record", "--bimanual", "--task", "fold", "--repo-id", "bi_test", "--episodes", "2")
    assert not any(a.startswith("--dataset.root") for a in cli.cmd), "a new dataset goes to lerobot's default place"

    cli.invoke("record", "--bimanual", "--task", "fold", "--repo-id", "bi_test", "--resume", "--dataset.root=/elsewhere")
    assert [a for a in cli.cmd if a.startswith("--dataset.root")] == ["--dataset.root=/elsewhere"]


def test_calibrate_one_side_writes_the_file_the_bimanual_robot_reads(cli: Harness, parse: Any) -> None:
    """BiSOFollower loads `<id>_left.json` from the single-arm calibration dir."""
    from lerobot.scripts.lerobot_calibrate import CalibrateConfig

    cli.write(BIMANUAL)
    cli.invoke("calibrate", "follower", "--side", "left")
    flags = cli.flags()
    assert flags == {"robot.type": "so101_follower", "robot.port": "/dev/tty.fl", "robot.id": "bimanual_follower_left"}
    parse(CalibrateConfig, cli.cmd)

    cli.invoke("calibrate", "leader", "--side", "right")
    assert cli.flags()["teleop.id"] == "bimanual_leader_right"


def test_calibrate_bimanual_runs_both_arms(cli: Harness, parse: Any) -> None:
    from lerobot.scripts.lerobot_calibrate import CalibrateConfig

    cli.write(BIMANUAL)
    cli.invoke("calibrate", "follower", "--bimanual")
    cfg = parse(CalibrateConfig, cli.cmd)
    assert cfg.robot.type == "bi_so_follower"
    assert cfg.robot.right_arm_config.port == "/dev/tty.fr"


def test_bimanual_replay_and_eval_use_the_bimanual_follower(cli: Harness, tmp_path: Path) -> None:
    cli.write(BIMANUAL)
    cli.invoke("replay", "--bimanual", "--repo-id", "bi_test")
    assert cli.flags()["robot.type"] == "bi_so_follower"

    ckpt = tmp_path / "ckpt"
    ckpt.mkdir()
    (ckpt / "config.json").write_text("{}")
    cli.invoke("eval", "--bimanual", "--policy", str(ckpt), "--task", "fold", "--repo-id", "rollout_bi")
    flags = cli.flags()
    assert flags["robot.left_arm_config.port"] == "/dev/tty.fl"
    assert flags["policy.path"] == str(ckpt)


def test_show_lists_single_and_bimanual_arms(cli: Harness) -> None:
    cli.write({**SINGLE, **BIMANUAL})
    cli.invoke("set-camera", "wrist", "--side", "right", "--index", "3")
    out = cli.invoke("show").output
    for expected in ("/dev/tty.foll", "bi_follower", "/dev/tty.fl", "/dev/tty.fr", "camera 'front'", "camera 'wrist'"):
        assert expected in out


def test_find_port_keeps_cameras_saved_earlier(cli: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    cli.write(SINGLE)
    monkeypatch.setattr(so101, "_detect_port", lambda label: "/dev/tty.moved")
    cli.invoke("find-port", "follower")
    reg = cli.read()["follower"]
    assert reg["port"] == "/dev/tty.moved"
    assert "front" in reg["cameras"]


# --------------------------------------------------------------------------- cameras (RealSense) and free-form options


def test_realsense_camera_is_accepted_by_lerobot(cli: Harness, parse: Any) -> None:
    from lerobot.cameras.realsense.configuration_realsense import RealSenseCameraConfig
    from lerobot.scripts.lerobot_teleoperate import TeleoperateConfig

    cli.write(SINGLE)
    cli.invoke(
        "set-camera", "wrist", "--type", "intelrealsense", "--serial", "0123456789",
        "--depth", "--opt", "exposure=120", "--opt", "rotation=90",
    )  # fmt: skip
    cli.invoke("teleop")
    cam = parse(TeleoperateConfig, cli.cmd).robot.cameras["wrist"]
    assert isinstance(cam, RealSenseCameraConfig)
    assert cam.serial_number_or_name == "0123456789", "a numeric serial must stay a string"
    assert cam.use_depth is True
    assert cam.exposure == 120
    assert cam.rotation.value == 90
    assert (cam.width, cam.height, cam.fps) == (640, 480, 30)


def test_realsense_needs_a_serial(cli: Harness) -> None:
    cli.write(SINGLE)
    result = cli.invoke("set-camera", "wrist", "--type", "intelrealsense", ok=False)
    assert result.exit_code != 0
    assert "--serial" in result.output


def test_set_option_stores_any_official_field(cli: Harness, parse: Any) -> None:
    from lerobot.scripts.lerobot_teleoperate import TeleoperateConfig

    cli.write({**SINGLE, **BIMANUAL})
    cli.invoke("set-option", "follower", "position_p_coefficient=12", "use_degrees=false")
    cli.invoke("set-option", "follower", "--side", "right", "position_p_coefficient=10")
    cli.invoke("teleop")
    cfg = parse(TeleoperateConfig, cli.cmd)
    assert cfg.robot.position_p_coefficient == 12
    assert cfg.robot.use_degrees is False

    cli.invoke("teleop", "--bimanual")
    assert parse(TeleoperateConfig, cli.cmd).robot.right_arm_config.position_p_coefficient == 10

    cli.invoke("set-option", "follower", "--unset", "use_degrees")
    assert "use_degrees" not in cli.read()["follower"]


# --------------------------------------------------------------------------- policies


def test_train_act_is_unchanged(cli: Harness) -> None:
    cli.invoke("train", "--repo-id", "demo")
    flags = cli.flags()
    assert flags["policy.type"] == "act"
    assert "policy.path" not in flags


def test_train_smolvla_fine_tunes_the_official_base_model(cli: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(so101, "_missing_modules", lambda policy: [])
    cli.invoke("train", "--repo-id", "demo", "--policy", "smolvla")
    flags = cli.flags()
    assert flags["policy.path"] == "lerobot/smolvla_base"
    assert "policy.type" not in flags, "lerobot takes the type from the pretrained config"
    assert flags["job_name"] == "smolvla_demo"


@pytest.mark.parametrize(("policy", "base"), [("pi0", "lerobot/pi0_base"), ("pi05", "lerobot/pi05_base")])
def test_train_pi_loads_base_weights_into_a_config_built_from_the_dataset(
    cli: Harness, monkeypatch: pytest.MonkeyPatch, policy: str, base: str
) -> None:
    monkeypatch.setattr(so101, "_missing_modules", lambda policy: [])
    cli.invoke("train", "--repo-id", "demo", "--policy", policy)
    flags = cli.flags()
    assert flags["policy.type"] == policy
    assert flags["policy.pretrained_path"] == base
    assert "policy.path" not in flags


def test_train_from_scratch_and_custom_pretrained(cli: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(so101, "_missing_modules", lambda policy: [])
    cli.invoke("train", "--repo-id", "demo", "--policy", "smolvla", "--scratch")
    assert cli.flags()["policy.type"] == "smolvla"

    cli.invoke("train", "--repo-id", "demo", "--policy", "groot")
    assert cli.flags()["policy.type"] == "groot", "GR00T loads its base model through policy.base_model_path"

    cli.invoke("train", "--repo-id", "demo", "--policy", "diffusion", "--pretrained", "someone/dp_base")
    assert cli.flags()["policy.path"] == "someone/dp_base"


def test_train_reports_the_environment_that_has_the_policy(cli: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(so101, "_missing_modules", lambda policy: ["transformers"])
    result = cli.invoke("train", "--repo-id", "demo", "--policy", "smolvla", ok=False)
    assert result.exit_code != 0
    assert "pixi run -e vla" in result.output


def test_diffusion_dependency_is_in_the_default_environment() -> None:
    assert so101._missing_modules("diffusion") == []


# --------------------------------------------------------------------------- policy server / remote inference

SO_JOINTS = ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"]


def _fake_checkpoint(root: Path, action_names: list[str] | None, dim: int = 6) -> Path:
    """A real ACT checkpoint config (no weights): enough for lerobot to read features from."""
    from lerobot.configs.types import FeatureType, PolicyFeature
    from lerobot.policies.act.configuration_act import ACTConfig

    cfg = ACTConfig(
        input_features={
            "observation.state": PolicyFeature(type=FeatureType.STATE, shape=(dim,)),
            "observation.images.front": PolicyFeature(type=FeatureType.VISUAL, shape=(3, 480, 640)),
        },
        output_features={"action": PolicyFeature(type=FeatureType.ACTION, shape=(dim,))},
        device="cpu",
    )
    if action_names is not None:
        cfg.action_feature_names = action_names
    root.mkdir(parents=True, exist_ok=True)
    cfg._save_pretrained(root)
    return root


def test_policy_server_config_is_accepted_by_lerobot(cli: Harness, tmp_path: Path, monkeypatch: Any) -> None:
    import draccus
    from lerobot.remote_inference import ServerConfig

    monkeypatch.chdir(tmp_path)
    ckpt = _fake_checkpoint(tmp_path / "ckpt", [f"{j}.pos" for j in SO_JOINTS])
    cli.invoke("policy-server", "--policy", str(ckpt), "--deployment", "demo", "--port", "7500")
    assert cli.cmd is not None
    assert cli.cmd[0] == "lerobot-policy-server"
    config_path = cli.flags()["config_path"]

    cfg = draccus.parse(config_class=ServerConfig, config_path=config_path, args=[])
    assert cfg.deployment == "demo"
    assert cfg.zenoh.listen_endpoints == ["tcp/0.0.0.0:7500"]
    by_name = {f.name: f for f in cfg.features}
    assert by_name["observation.images.front"].shape == (480, 640, 3), "served images are HWC"
    assert by_name["observation.images.front"].kind == "rgb"
    assert by_name["observation.state"].names == tuple(f"{j}.pos" for j in SO_JOINTS)
    assert cfg.action_feature.names == tuple(f"{j}.pos" for j in SO_JOINTS)


def test_served_features_load_in_a_fresh_process(tmp_path: Path) -> None:
    """The CLI starts without any policy module imported; the checkpoint config must still load."""
    import subprocess
    import sys

    ckpt = _fake_checkpoint(tmp_path / "ckpt", None)
    code = f"import so101; print(so101._served_features({str(ckpt)!r}, 's', None, None)[1]['names'])"
    scripts = str(Path(so101.__file__).parent)
    done = subprocess.run([sys.executable, "-c", code], cwd=scripts, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr[-2000:]
    assert "shoulder_pan.pos" in done.stdout


def test_policy_server_names_the_joints_of_older_checkpoints(cli: Harness, tmp_path: Path, monkeypatch: Any) -> None:
    """Checkpoints without `action_feature_names` fall back to the SO joint order (single or bimanual)."""
    monkeypatch.chdir(tmp_path)
    ckpt = _fake_checkpoint(tmp_path / "bi", None, dim=12)
    cli.invoke("policy-server", "--policy", str(ckpt))
    cfg = json.loads(Path(cli.flags()["config_path"]).read_text())
    assert cfg["action_feature"]["names"][0] == "left_shoulder_pan.pos"
    assert cfg["action_feature"]["names"][-1] == "right_gripper.pos"


def test_server_features_match_what_the_robot_sends(cli: Harness, tmp_path: Path, monkeypatch: Any, parse: Any) -> None:
    """The server compares its schema with the robot's; build both sides and compare them here."""
    from lerobot.robots import make_robot_from_config
    from lerobot.rollout.context import (
        _aggregate_rollout_features,
        _feature_spec,
        _resolve_robot_processors,
    )
    from lerobot.scripts.lerobot_teleoperate import TeleoperateConfig
    from lerobot.utils.feature_spec import FeatureSpec

    monkeypatch.chdir(tmp_path)
    ckpt = _fake_checkpoint(tmp_path / "ckpt", [f"{j}.pos" for j in SO_JOINTS])
    cli.invoke("policy-server", "--policy", str(ckpt))
    served = json.loads(Path(cli.flags()["config_path"]).read_text())

    cli.write(SINGLE)
    cli.invoke("teleop")
    robot = make_robot_from_config(parse(TeleoperateConfig, cli.cmd).robot)  # not connected: no hardware needed
    obs_hw = {k: v for k, v in robot.observation_features.items() if isinstance(v, tuple) or v is float}
    features = _aggregate_rollout_features(
        _resolve_robot_processors(None, None, None), robot.action_features, obs_hw, use_videos=True
    )
    for spec in served["features"]:
        assert FeatureSpec(**spec) == _feature_spec(spec["name"], features[spec["name"]], spec["semantics"])
    action = served["action_feature"]
    assert FeatureSpec(**action) == _feature_spec("action", features["action"], action["semantics"])


def test_eval_against_a_server_is_accepted_by_lerobot(cli: Harness, parse: Any) -> None:
    from lerobot.inference import RemoteInferenceConfig
    from lerobot.rollout.configs import RolloutConfig

    cli.write(SINGLE)
    cli.invoke("eval", "--server", "gpu-box", "--deployment", "demo", "--task", "pick", "--repo-id", "rollout_remote")
    assert cli.cmd is not None
    assert "lerobot-rollout" in cli.cmd
    assert not any(a.startswith(("--policy", "--device")) for a in cli.cmd), "the server owns policy and device"
    cfg = parse(RolloutConfig, cli.cmd)
    assert isinstance(cfg.inference, RemoteInferenceConfig)
    assert cfg.inference.endpoint == "tcp/gpu-box:7447"
    assert cfg.inference.deployment == "demo"
    assert cfg.inference.semantics == so101.SEMANTICS_JOINTS


def test_eval_needs_a_policy_or_a_server(cli: Harness) -> None:
    cli.write(SINGLE)
    result = cli.invoke("eval", "--task", "pick", "--repo-id", "rollout_x", ok=False)
    assert result.exit_code != 0
    assert "--policy" in result.output and "--server" in result.output


def test_server_and_client_agree_on_semantics(cli: Harness, tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.chdir(tmp_path)
    ckpt = _fake_checkpoint(tmp_path / "ckpt", [f"{j}.pos" for j in SO_JOINTS])
    cli.write(SINGLE)
    cli.invoke("policy-server", "--policy", str(ckpt))
    served = json.loads(Path(cli.flags()["config_path"]).read_text())["semantics"]
    cli.invoke("eval", "--server", "h", "--task", "t", "--repo-id", "rollout_x")
    assert cli.flags()["inference.semantics"] == served


def test_ee_policies_run_locally_not_through_a_server(cli: Harness, monkeypatch: Any, tmp_path: Path) -> None:
    """lerobot's remote rollout insists that the served action names are the robot's joints."""
    monkeypatch.setattr(so101, "_urdf_path", lambda urdf=None: "/x/so101.urdf")
    cli.write(SINGLE)
    result = cli.invoke("eval", "--ee", "--server", "h", "--task", "t", "--repo-id", "rollout_x", ok=False)
    assert result.exit_code != 0
    assert "--policy" in result.output

    ckpt = tmp_path / "ckpt"
    ckpt.mkdir()
    (ckpt / "config.json").write_text("{}")
    cli.invoke("eval", "--ee", "--policy", str(ckpt), "--task", "t", "--repo-id", "rollout_x")
    assert cli.cmd is not None
    assert cli.cmd[1].endswith("ee_launch.py")
    assert "--cpu-load" in cli.cmd
    assert cli.cmd[cli.cmd.index("--cpu-load") + 1] == "lerobot-rollout"


# --------------------------------------------------------------------------- end-effector (Cartesian) mode


def test_ee_teleop_goes_through_the_launcher(cli: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(so101, "_urdf_path", lambda urdf=None: "/x/so101.urdf")
    cli.write(SINGLE)
    cli.invoke("teleop", "--ee")
    assert cli.cmd is not None
    launcher = cli.cmd.index("lerobot-teleoperate")
    assert cli.cmd[1].endswith("ee_launch.py")
    assert cli.cmd[2:launcher] == ["--urdf", "/x/so101.urdf"]
    flags = cli.flags()
    assert flags["robot.use_degrees"] == "true", "the kinematics work in degrees"
    assert flags["teleop.use_degrees"] == "true"


def test_ee_is_single_arm_only(cli: Harness) -> None:
    cli.write(BIMANUAL)
    result = cli.invoke("teleop", "--bimanual", "--ee", ok=False)
    assert result.exit_code != 0
    assert "single-arm" in result.output


def test_ee_without_the_urdf_points_at_ee_setup(cli: Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(so101, "URDF_DIR", tmp_path / "missing")
    cli.write(SINGLE)
    result = cli.invoke("teleop", "--ee", ok=False)
    assert result.exit_code != 0
    assert "ee-setup" in result.output


# --------------------------------------------------------------------------- shutdown


class _FakeProc:
    """A child that is still running when Ctrl+C arrives and exits cleanly right after."""

    def __init__(self, waits: list[object]) -> None:
        self.waits = waits
        self.signals: list[str] = []

    def wait(self, timeout: float | None = None) -> int:
        outcome = self.waits.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return int(outcome)  # type: ignore[call-overload]

    def terminate(self) -> None:
        self.signals.append("terminate")

    def kill(self) -> None:
        self.signals.append("kill")


def test_ctrl_c_still_closes_the_viewer_and_lets_lerobot_stop_the_arms(monkeypatch: pytest.MonkeyPatch) -> None:
    """Teleop ends with Ctrl+C: the viewer cleanup must run, and the child must not be killed
    while it is disconnecting the robot."""
    import typer

    proc = _FakeProc([KeyboardInterrupt(), 0])
    closed: list[set[int]] = []
    monkeypatch.setattr(so101.subprocess, "Popen", lambda cmd: proc)
    monkeypatch.setattr(so101, "_rerun_pids", lambda: set())
    monkeypatch.setattr(so101, "_kill_new_rerun", closed.append)

    with pytest.raises(typer.Exit) as exit_info:
        so101._run(["lerobot-teleoperate"], cleanup_rerun=True)
    assert exit_info.value.exit_code == 0
    assert closed == [set()], "the viewer cleanup did not run after Ctrl+C"
    assert proc.signals == [], "lerobot was interrupted while shutting down"


def test_a_command_that_ignores_ctrl_c_is_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    stuck = subprocess.TimeoutExpired("x", 1)
    proc = _FakeProc([KeyboardInterrupt(), stuck, 143])
    assert so101._wait(proc, grace_s=0.01) == 143  # type: ignore[arg-type]
    assert proc.signals == ["terminate"]


# --------------------------------------------------------------------------- training length


def test_train_defaults_to_1000_steps_with_checkpoints_at_500_and_1000(cli: Harness) -> None:
    cli.invoke("train", "--repo-id", "demo")
    flags = cli.flags()
    assert flags["steps"] == "1000"
    assert flags["save_freq"] == "500"


def test_checkpoint_interval_follows_the_requested_length(cli: Harness) -> None:
    cli.invoke("train", "--repo-id", "demo", "--steps", "20000")
    assert cli.flags()["save_freq"] == "10000"

    cli.invoke("train", "--repo-id", "demo", "--steps", "20000", "--save-freq", "2000")
    assert cli.flags()["save_freq"] == "2000"

    cli.invoke("train", "--repo-id", "demo", "--steps", "1")
    assert cli.flags()["save_freq"] == "1", "lerobot rejects an interval of 0"


def test_lerobot_spelled_length_flags_are_not_duplicated(cli: Harness) -> None:
    cli.invoke("train", "--repo-id", "demo", "--steps=300")
    assert cli.cmd is not None
    assert [a for a in cli.cmd if a.startswith("--steps")] == ["--steps=300"]
    assert cli.flags()["save_freq"] == "150"

    cli.invoke("train", "--repo-id", "demo", "--save_freq=50")
    assert [a for a in cli.cmd if a.startswith("--save_freq")] == ["--save_freq=50"]


# --------------------------------------------------------------------------- follower guard


def _launcher(cmd: list[str]) -> tuple[str, list[str], str]:
    """(launcher script, its flags, lerobot command) of a command line built by so101."""
    target = next(i for i, a in enumerate(cmd) if a.startswith("lerobot-"))
    return Path(cmd[1]).name, cmd[2:target], cmd[target]


@pytest.mark.parametrize(
    ("args", "target"),
    [
        (["teleop"], "lerobot-teleoperate"),
        (["record", "--task", "t", "--repo-id", "demo"], "lerobot-record"),
        (["replay", "--repo-id", "demo"], "lerobot-replay"),
        (["eval", "--server", "h", "--task", "t", "--repo-id", "rollout_x"], "lerobot-rollout"),
    ],
)
def test_commands_that_move_the_arm_are_guarded_by_default(cli: Harness, args: list[str], target: str) -> None:
    cli.write(SINGLE)
    cli.invoke(*args)
    assert cli.cmd is not None
    assert _launcher(cli.cmd) == ("arm_guard.py", [], target)

    cli.invoke(*args, "--no-guard")
    assert cli.cmd[0] == target, "--no-guard must run plain lerobot"


def test_guard_settings_reach_the_launcher(cli: Harness) -> None:
    cli.write(SINGLE)
    cli.invoke("teleop", "--sync-speed", "15", "--max-load", "70", "--no-return-home")
    assert cli.cmd is not None
    script, flags, _ = _launcher(cli.cmd)
    assert script == "arm_guard.py"
    assert flags == ["--sync-speed", "15", "--max-load", "70", "--no-return-home"]

    import arm_guard

    parser = __import__("argparse").ArgumentParser()
    arm_guard.add_arguments(parser)
    parsed = parser.parse_args(flags)
    assert (parsed.sync_speed, parsed.max_load, parsed.no_return_home) == (15.0, 70.0, True)


def test_local_eval_is_guarded_and_still_loads_weights_on_the_cpu(cli: Harness, tmp_path: Path) -> None:
    ckpt = tmp_path / "ckpt"
    ckpt.mkdir()
    (ckpt / "config.json").write_text("{}")
    cli.write(SINGLE)
    cli.invoke("eval", "--policy", str(ckpt), "--task", "t", "--repo-id", "rollout_x")
    assert cli.cmd is not None
    assert _launcher(cli.cmd) == ("arm_guard.py", ["--cpu-load"], "lerobot-rollout")

    cli.invoke("eval", "--policy", str(ckpt), "--task", "t", "--repo-id", "rollout_x", "--no-guard")
    assert cli.cmd[1].endswith("rollout_cpu_load.py")


def test_ee_mode_keeps_the_guard(cli: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(so101, "_urdf_path", lambda urdf=None: "/x/so101.urdf")
    cli.write(SINGLE)
    cli.invoke("teleop", "--ee", "--sync-speed", "20")
    assert cli.cmd is not None
    assert _launcher(cli.cmd) == ("ee_launch.py", ["--urdf", "/x/so101.urdf", "--sync-speed", "20"], "lerobot-teleoperate")

    cli.invoke("teleop", "--ee", "--no-guard")
    assert _launcher(cli.cmd)[1] == ["--urdf", "/x/so101.urdf", "--no-guard"]


def test_replay_can_cap_the_step(cli: Harness) -> None:
    cli.write(SINGLE)
    cli.invoke("replay", "--repo-id", "demo", "--max-rel", "5")
    assert cli.flags()["robot.max_relative_target"] == "5.0"
