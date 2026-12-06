"""End-effector launcher: the pipelines it installs and where it installs them.

The kinematic tests need the SO-101 URDF from lerobot's official bucket
(`pixi run ee-setup`); they are skipped when it has not been downloaded.
"""

from __future__ import annotations

from pathlib import Path

import ee_launch
import numpy as np
import pytest
import so101

EE_KEYS = [f"ee.{k}" for k in ("x", "y", "z", "wx", "wy", "wz", "gripper_pos")]
JOINTS = {f"{m}.pos": v for m, v in zip(ee_launch.SO_MOTORS, [10.0, -30.0, 40.0, 20.0, 5.0, 50.0], strict=True)}


@pytest.fixture(scope="module")
def urdf() -> str:
    path = Path(so101.URDF_DIR) / so101.URDF_NAME
    if not path.is_file():
        pytest.skip("SO-101 URDF not downloaded (run: pixi run ee-setup)")
    return str(path)


def test_leader_joints_become_an_ee_pose_and_come_back_as_joints(urdf: str) -> None:
    teleop_action, robot_action, _ = ee_launch.build_processors(urdf)
    ee = teleop_action((dict(JOINTS), dict(JOINTS)))
    assert sorted(ee) == sorted(EE_KEYS)
    assert ee["ee.gripper_pos"] == 50.0

    joints = robot_action((dict(ee), dict(JOINTS)))
    assert sorted(joints) == sorted(JOINTS)
    np.testing.assert_allclose([joints[k] for k in JOINTS], list(JOINTS.values()), atol=1.0)


def test_follower_observation_is_reported_as_an_ee_pose_and_keeps_cameras(urdf: str) -> None:
    _, _, robot_observation = ee_launch.build_processors(urdf)
    image = np.zeros((4, 4, 3), dtype=np.uint8)
    obs = robot_observation({**JOINTS, "front": image})
    assert sorted(k for k in obs if k != "front") == sorted(EE_KEYS)
    assert obs["front"] is image


def test_a_far_target_is_rate_limited_instead_of_raising(urdf: str) -> None:
    teleop_action, robot_action, _ = ee_launch.build_processors(urdf, max_ee_step_m=0.01)
    here = teleop_action((dict(JOINTS), dict(JOINTS)))
    robot_action((dict(here), dict(JOINTS)))  # first call sets the reference position
    far = {**here, "ee.x": here["ee.x"] + 0.2}
    joints = robot_action((far, dict(JOINTS)))  # must not raise
    moved = teleop_action((dict(joints), dict(JOINTS)))
    assert abs(moved["ee.x"] - here["ee.x"]) < 0.05


def test_recorded_dataset_schema_is_ee_space(urdf: str) -> None:
    """lerobot-record derives the dataset features from these pipelines."""
    from lerobot.datasets.pipeline_features import (
        aggregate_pipeline_dataset_features,
        create_initial_features,
    )

    teleop_action, _, robot_observation = ee_launch.build_processors(urdf)
    hw = dict.fromkeys(JOINTS, float)
    action = aggregate_pipeline_dataset_features(
        pipeline=teleop_action, initial_features=create_initial_features(action=dict(hw)), use_videos=True
    )
    observation = aggregate_pipeline_dataset_features(
        pipeline=robot_observation,
        initial_features=create_initial_features(observation={**hw, "front": (480, 640, 3)}),
        use_videos=True,
    )
    assert action["action"]["names"] == EE_KEYS
    assert observation["observation.state"]["names"] == EE_KEYS
    assert observation["observation.images.front"]["shape"] == (480, 640, 3)


def test_rollout_dispatches_the_policy_output_under_the_recorded_action_names(urdf: str) -> None:
    """lerobot-rollout zips the policy's action vector with `ordered_action_keys` and hands the
    dict to the robot-action pipeline; in EE space those keys must be the dataset's, not the joints'."""
    from lerobot.rollout.context import (
        DatasetContext,
        _aggregate_rollout_features,
        _resolve_robot_processors,
    )

    teleop_action, robot_action, robot_observation = ee_launch.build_processors(urdf)
    processors = _resolve_robot_processors(teleop_action, robot_action, robot_observation)
    hw = dict.fromkeys(JOINTS, float)
    features = _aggregate_rollout_features(processors, dict(hw), dict(hw), use_videos=True)

    class Context:  # what lerobot builds: joint names as dispatch keys
        data = DatasetContext(dataset=None, dataset_features=features, ordered_action_keys=list(JOINTS))

    ctx = ee_launch.label_actions_as_recorded(lambda: Context())()
    assert ctx.data.ordered_action_keys == EE_KEYS

    policy_output = [teleop_action((dict(JOINTS), dict(JOINTS)))[k] for k in EE_KEYS]  # a 7-vector, as an EE policy emits
    action_dict = dict(zip(ctx.data.ordered_action_keys, policy_output, strict=True))  # = send_next_action
    joints = robot_action((action_dict, dict(JOINTS)))
    np.testing.assert_allclose([joints[k] for k in JOINTS], list(JOINTS.values()), atol=1.0)


def test_joint_space_rollout_keeps_its_dispatch_keys() -> None:
    from lerobot.rollout.context import DatasetContext

    class Context:
        data = DatasetContext(dataset=None, dataset_features={"action": {"names": list(JOINTS)}}, ordered_action_keys=list(JOINTS))

    assert ee_launch.label_actions_as_recorded(lambda: Context())().data.ordered_action_keys == list(JOINTS)


@pytest.mark.parametrize("target", sorted(ee_launch.TARGETS))
def test_every_command_has_a_default_processor_to_replace(target: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Guards against a lerobot upgrade moving the lookups the launcher relies on."""
    import importlib

    for module_name in ee_launch.TARGETS[target]:
        module = importlib.import_module(module_name)
        for name in ("make_default_processors", "make_default_robot_action_processor", "build_rollout_context"):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, getattr(module, name))  # restored after the test
    sentinel = ("teleop", "action", "observation")
    replaced = ee_launch.install(target, lambda: sentinel)
    assert replaced
    if target == "lerobot-rollout":
        from lerobot.rollout import context
        from lerobot.scripts import lerobot_rollout

        assert context._resolve_robot_processors(None, None, None).robot_action_processor == "action"
        assert lerobot_rollout.build_rollout_context is not context.build_rollout_context
    if target == "lerobot-replay":
        from lerobot.scripts import lerobot_replay

        assert lerobot_replay.make_default_robot_action_processor() == "action"


def test_reporting_the_observation_leaves_the_raw_joints_for_the_ik_step(urdf: str) -> None:
    """lerobot-record converts the observation first and then hands the same raw dict to the action
    pipeline, whose IK step needs the joint angles: the conversion must not consume them."""
    _, _, robot_observation = ee_launch.build_processors(urdf)
    raw = dict(JOINTS)
    robot_observation(raw)
    assert raw == JOINTS
