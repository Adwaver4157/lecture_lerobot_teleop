"""Run an official lerobot command in end-effector (Cartesian) space for an SO arm.

`lerobot-teleoperate`, `lerobot-record`, `lerobot-replay` and `lerobot-rollout` all
pass actions and observations through three processor pipelines, which default to
identity (joint space). LeRobot ships the kinematic steps for SO arms, but the CLIs
have no flag to select them; the official route is a custom Python script per command.

This launcher swaps the default pipelines for the SO end-effector ones and then runs
the unmodified command, so every official flag keeps working:

    leader joints --FK--> ee pose  (the recorded action: ee.x .. ee.wz, ee.gripper_pos)
    ee pose --bounds/step limit--> --IK--> follower joints  (what the motors receive)
    follower joints --FK--> ee pose  (the recorded observation.state)

Usage (normally through `pixi run teleop --ee`, `record --ee`, `replay --ee`, `eval --ee`):

    python scripts/ee_launch.py --urdf so101_new_calib.urdf lerobot-teleoperate --robot.type=...

Single SO arm only: the IK step reads every `*.pos` of the observation as one arm.
Local inference only: a policy server checks the action names against the robot's joints.
"""

from __future__ import annotations

import argparse
import importlib
import sys
from collections.abc import Callable
from typing import Any

import arm_guard

# Joint order of the SO-100 / SO-101 bus; the kinematic steps index joints by this order.
SO_MOTORS: list[str] = ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"]

# Modules whose `make_default_*` processors each command looks up at run time.
TARGETS: dict[str, tuple[str, ...]] = {
    "lerobot-teleoperate": ("lerobot.scripts.lerobot_teleoperate",),
    "lerobot-record": ("lerobot.scripts.lerobot_record",),
    "lerobot-replay": ("lerobot.scripts.lerobot_replay",),
    "lerobot-rollout": ("lerobot.scripts.lerobot_rollout", "lerobot.rollout.context"),
}

Processors = tuple[Any, Any, Any]


def build_processors(
    urdf: str,
    frame: str = "gripper_frame_link",
    bounds_min: tuple[float, float, float] = (-1.0, -1.0, -1.0),
    bounds_max: tuple[float, float, float] = (1.0, 1.0, 1.0),
    max_ee_step_m: float = 0.10,
) -> Processors:
    """(teleop_action, robot_action, robot_observation) pipelines for one SO arm in EE space.

    Mirrors lerobot's SO end-effector examples; bounds are in metres in the robot base frame.
    """
    from lerobot.model import RobotKinematics
    from lerobot.processor import (
        RobotAction,
        RobotObservation,
        RobotProcessorPipeline,
        observation_to_transition,
        robot_action_observation_to_transition,
        transition_to_observation,
        transition_to_robot_action,
    )
    from lerobot.robots.so_follower.robot_kinematic_processor import (
        EEBoundsAndSafety,
        ForwardKinematicsJointsToEEAction,
        ForwardKinematicsJointsToEEObservation,
        InverseKinematicsEEToJoints,
    )

    def solver() -> RobotKinematics:  # one per pipeline: a solver keeps the last configuration
        return RobotKinematics(urdf_path=urdf, target_frame_name=frame, joint_names=SO_MOTORS)

    action_io = {"to_transition": robot_action_observation_to_transition, "to_output": transition_to_robot_action}
    teleop_action = RobotProcessorPipeline[tuple[RobotAction, RobotObservation], RobotAction](
        steps=[ForwardKinematicsJointsToEEAction(kinematics=solver(), motor_names=SO_MOTORS)], **action_io
    )
    robot_action = RobotProcessorPipeline[tuple[RobotAction, RobotObservation], RobotAction](
        steps=[
            EEBoundsAndSafety(
                end_effector_bounds={"min": list(bounds_min), "max": list(bounds_max)},
                max_ee_step_m=max_ee_step_m,
                # Rate-limit an over-long step instead of aborting the loop mid-motion.
                raise_on_jump=False,
            ),
            InverseKinematicsEEToJoints(
                kinematics=solver(), motor_names=SO_MOTORS, initial_guess_current_joints=True
            ),
        ],
        **action_io,
    )
    robot_observation = RobotProcessorPipeline[RobotObservation, RobotObservation](
        steps=[ForwardKinematicsJointsToEEObservation(kinematics=solver(), motor_names=SO_MOTORS)],
        to_transition=observation_to_transition,
        to_output=transition_to_observation,
    )
    return teleop_action, robot_action, robot_observation


def label_actions_as_recorded(build: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap `build_rollout_context` so the policy's action vector gets the dataset's names.

    lerobot-rollout labels each policy output with the robot's joint names, assuming the policy
    acts in joint space. An EE policy outputs the recorded action instead (`ee.x` .. `ee.gripper_pos`);
    labelled as such, the robot-action pipeline (bounds + IK) turns it into joint targets.
    """

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        ctx = build(*args, **kwargs)
        names = list((ctx.data.dataset_features.get("action") or {}).get("names") or [])
        if names:
            ctx.data.ordered_action_keys = names
        return ctx

    return wrapped


def install(target: str, factory: Callable[[], Processors]) -> list[str]:
    """Point TARGET's default-processor lookups at FACTORY; returns the names that were replaced."""
    replaced: list[str] = []
    if target == "lerobot-rollout":
        script = importlib.import_module(TARGETS[target][0])
        script.build_rollout_context = label_actions_as_recorded(script.build_rollout_context)
        replaced.append(f"{TARGETS[target][0]}.build_rollout_context")
    for module_name in TARGETS[target]:
        module = importlib.import_module(module_name)
        if hasattr(module, "make_default_processors"):
            module.make_default_processors = factory
            replaced.append(f"{module_name}.make_default_processors")
        if hasattr(module, "make_default_robot_action_processor"):
            module.make_default_robot_action_processor = lambda: factory()[1]
            replaced.append(f"{module_name}.make_default_robot_action_processor")
    if not replaced:
        raise RuntimeError(f"{target}: no default processors found to replace (lerobot layout changed?)")
    return replaced


def _triple(text: str) -> tuple[float, float, float]:
    x, y, z = (float(v) for v in text.split(","))
    return x, y, z


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--urdf", required=True, help="SO-101 URDF (downloaded by `pixi run ee-setup`).")
    parser.add_argument("--frame", default="gripper_frame_link", help="URDF frame used as the end effector.")
    parser.add_argument("--bounds-min", type=_triple, default=(-1.0, -1.0, -1.0), help="x,y,z lower bound [m].")
    parser.add_argument("--bounds-max", type=_triple, default=(1.0, 1.0, 1.0), help="x,y,z upper bound [m].")
    parser.add_argument("--max-ee-step", type=float, default=0.10, help="Max EE travel per control step [m].")
    parser.add_argument("--cpu-load", action="store_true", help="Load policy weights on the CPU first.")
    arm_guard.add_arguments(parser)  # the follower guard acts on the joint targets the IK step produces
    parser.add_argument("target", choices=sorted(TARGETS))
    parser.add_argument("rest", nargs=argparse.REMAINDER, help="Arguments of the lerobot command.")
    args = parser.parse_args(argv)

    if args.cpu_load:
        import rollout_cpu_load  # noqa: F401  (patches policy loading on import)
    arm_guard.install_from(args)

    install(
        args.target,
        lambda: build_processors(args.urdf, args.frame, args.bounds_min, args.bounds_max, args.max_ee_step),
    )
    sys.argv = [args.target, *args.rest]
    importlib.import_module(TARGETS[args.target][0]).main()


if __name__ == "__main__":
    main()
