"""The follower guard: gentle start, return to the start pose on exit, stop on sustained overload.

Driven against a fake arm whose servos reach every commanded position at once, with a fake
clock, so the tests check what is commanded and when; they say nothing about real motors.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import arm_guard
import pytest

JOINTS = ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"]
DT = 1 / 30


class Clock:
    def __init__(self) -> None:
        self.now = 100.0
        self.interrupt_sleep = False

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        if self.interrupt_sleep:
            raise KeyboardInterrupt
        self.now += seconds


class FakeBus:
    def __init__(self, positions: dict[str, float]) -> None:
        self.positions = dict(positions)
        self.loads = dict.fromkeys(positions, 0)  # raw register values
        self.writes: list[dict[str, float]] = []
        self.is_connected = True

    def sync_read(self, name: str, motors: Any = None, *, normalize: bool = True, num_retry: int = 0) -> dict:
        return dict(self.positions if name == "Present_Position" else self.loads)

    def sync_write(self, name: str, values: dict[str, float], **_: Any) -> None:
        assert name == "Goal_Position"
        self.writes.append(dict(values))
        self.positions.update(values)


def make_arm(guard: arm_guard.Guard, start: dict[str, float] | None = None) -> Any:
    class Arm:
        def __init__(self) -> None:
            self.bus = FakeBus(start or dict.fromkeys(JOINTS, 0.0))
            self.config = SimpleNamespace(num_read_retries=0)
            self.events: list[str] = []

        def connect(self, calibrate: bool = True) -> None:
            self.events.append("connect")

        def send_action(self, action: dict[str, float]) -> dict[str, float]:
            goal = {k.removesuffix(".pos"): v for k, v in action.items() if k.endswith(".pos")}
            self.bus.sync_write("Goal_Position", goal)
            return {f"{m}.pos": v for m, v in goal.items()}

        def disconnect(self) -> None:
            self.events.append(f"disconnect after {len(self.bus.writes)} writes")

    arm_guard.install(guard, Arm)
    return Arm()


def action(**joints: float) -> dict[str, float]:
    return {f"{m}.pos": joints.get(m, 0.0) for m in JOINTS}


def step(arm: Any, clock: Clock, **joints: float) -> dict[str, float]:
    clock.now += DT
    return arm.send_action(action(**joints))


def largest_move(writes: list[dict[str, float]], start: dict[str, float]) -> float:
    previous, largest = start, 0.0
    for write in writes:
        largest = max(largest, *(abs(write[m] - previous[m]) for m in write))
        previous = {**previous, **write}
    return largest


@pytest.fixture
def clock() -> Clock:
    return Clock()


def test_the_first_motion_towards_the_leader_is_speed_limited(clock: Clock) -> None:
    guard = arm_guard.Guard(sync_speed=30.0, clock=clock, sleep=clock.sleep)
    arm = make_arm(guard)
    arm.connect()

    sent = step(arm, clock, shoulder_lift=90.0)
    assert 0 < sent["shoulder_lift.pos"] <= 30.0 * DT + 1e-6, "the follower jumped to the leader"

    for _ in range(200):
        step(arm, clock, shoulder_lift=90.0)
    assert arm.bus.positions["shoulder_lift"] == pytest.approx(90.0)
    assert largest_move(arm.bus.writes, dict.fromkeys(JOINTS, 0.0)) <= 30.0 * DT + 1e-6


def test_once_caught_up_the_actions_pass_unchanged(clock: Clock) -> None:
    guard = arm_guard.Guard(sync_speed=30.0, clock=clock, sleep=clock.sleep)
    arm = make_arm(guard)
    arm.connect()
    for _ in range(100):
        step(arm, clock, elbow_flex=20.0)

    sent = step(arm, clock, elbow_flex=60.0)  # a fast operator: not the guard's business any more
    assert sent["elbow_flex.pos"] == 60.0


def test_no_gentle_start_when_disabled(clock: Clock) -> None:
    arm = make_arm(arm_guard.Guard(sync_speed=0.0, clock=clock, sleep=clock.sleep))
    arm.connect()
    assert step(arm, clock, shoulder_lift=90.0)["shoulder_lift.pos"] == 90.0


def test_the_arm_returns_to_its_start_pose_before_the_torque_is_cut(clock: Clock) -> None:
    start = {**dict.fromkeys(JOINTS, 0.0), "shoulder_lift": -95.0, "elbow_flex": 80.0}
    guard = arm_guard.Guard(sync_speed=0.0, home_speed=40.0, clock=clock, sleep=clock.sleep)
    arm = make_arm(guard, start)
    arm.connect()
    step(arm, clock, shoulder_lift=10.0, elbow_flex=-30.0, gripper=50.0)
    moved = dict(arm.bus.positions)
    before = len(arm.bus.writes)

    arm.disconnect()

    homing = arm.bus.writes[before:]
    assert homing, "nothing was commanded on the way out"
    assert arm.bus.positions == pytest.approx(start)
    assert largest_move(homing, moved) <= 40.0 * arm_guard.HOME_DT + 1e-6
    assert arm.events[-1] == f"disconnect after {len(arm.bus.writes)} writes", "torque was cut before the arm was home"


def test_returning_home_can_be_turned_off(clock: Clock) -> None:
    arm = make_arm(arm_guard.Guard(sync_speed=0.0, return_home=False, clock=clock, sleep=clock.sleep))
    arm.connect()
    step(arm, clock, shoulder_lift=50.0)
    arm.disconnect()
    assert len(arm.bus.writes) == 1
    assert arm.events[-1].startswith("disconnect")


def test_a_second_ctrl_c_on_the_way_home_still_disconnects(clock: Clock) -> None:
    arm = make_arm(arm_guard.Guard(sync_speed=0.0, clock=clock, sleep=clock.sleep))
    arm.connect()
    step(arm, clock, shoulder_lift=80.0)
    clock.interrupt_sleep = True
    arm.disconnect()
    assert arm.events[-1].startswith("disconnect")


def test_a_failed_read_at_connect_only_disables_the_return(clock: Clock) -> None:
    arm = make_arm(arm_guard.Guard(sync_speed=0.0, clock=clock, sleep=clock.sleep))
    arm.bus.sync_read = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("no answer"))  # type: ignore[method-assign]
    arm.connect()
    arm.disconnect()
    assert arm.events == ["connect", "disconnect after 0 writes"]


def test_load_register_is_read_as_a_percentage() -> None:
    assert arm_guard.load_percent(300) == 30.0
    assert arm_guard.load_percent(1024 + 300) == 30.0, "bit 10 is the direction"
    assert arm_guard.load_percent(-300) == 30.0, "a driver may decode the sign itself"


def test_a_sustained_overload_stops_the_command_and_skips_the_return(clock: Clock) -> None:
    guard = arm_guard.Guard(sync_speed=0.0, max_load=80.0, load_hold_s=1.0, clock=clock, sleep=clock.sleep)
    arm = make_arm(guard)
    arm.connect()
    step(arm, clock, shoulder_lift=40.0)
    arm.bus.loads["shoulder_lift"] = 1024 + 950

    with pytest.raises(arm_guard.OverloadStop, match="shoulder_lift"):
        for _ in range(60):
            step(arm, clock, shoulder_lift=40.0)
    assert clock.now - 100.0 >= 1.0, "stopped before the load had lasted"

    writes = len(arm.bus.writes)
    arm.disconnect()
    assert len(arm.bus.writes) == writes, "the arm kept pushing after an overload"
    assert arm.events[-1].startswith("disconnect")


def test_a_short_load_peak_does_not_stop_the_command(clock: Clock) -> None:
    guard = arm_guard.Guard(sync_speed=0.0, max_load=80.0, load_hold_s=1.0, clock=clock, sleep=clock.sleep)
    arm = make_arm(guard)
    arm.connect()
    for i in range(120):
        arm.bus.loads["elbow_flex"] = 950 if i % 20 < 10 else 100  # 1/3 s on, 1/3 s off
        step(arm, clock, elbow_flex=5.0)
    assert guard.peaks(arm)["elbow_flex"] == 95.0


def test_load_watch_can_be_turned_off(clock: Clock) -> None:
    arm = make_arm(arm_guard.Guard(sync_speed=0.0, max_load=0.0, clock=clock, sleep=clock.sleep))
    arm.connect()
    arm.bus.loads["shoulder_lift"] = 1000
    for _ in range(90):
        step(arm, clock, shoulder_lift=1.0)


def test_the_guard_fits_lerobots_so_follower() -> None:
    """The guard wraps three methods of the real class; a lerobot update that renames them must fail here."""
    from lerobot.robots.so_follower import SOFollower

    originals = {name: getattr(SOFollower, name) for name in arm_guard.WRAPPED}
    uninstall = arm_guard.install(arm_guard.Guard())
    try:
        assert all(getattr(SOFollower, name) is not originals[name] for name in arm_guard.WRAPPED)
    finally:
        uninstall()
    assert all(getattr(SOFollower, name) is originals[name] for name in arm_guard.WRAPPED)


def test_lerobots_own_send_action_and_disconnect_run_under_the_guard(clock: Clock) -> None:
    """The real SOFollower methods (connection checks, key names) on a fake bus."""
    from lerobot.robots.so_follower import SOFollower

    guard = arm_guard.Guard(sync_speed=30.0, clock=clock, sleep=clock.sleep)
    uninstall = arm_guard.install(guard)
    try:
        arm = object.__new__(SOFollower)
        start = {**dict.fromkeys(JOINTS, 0.0), "shoulder_lift": -90.0}
        arm.bus = FakeBus(start)
        arm.bus.disconnect = lambda disable_torque=True: arm.bus.writes.append({"torque_off": float(disable_torque)})
        arm.cameras = {}
        arm.id = "test"
        arm.config = SimpleNamespace(num_read_retries=0, max_relative_target=None, disable_torque_on_disconnect=True)
        guard.on_connect(arm)  # connect() itself needs a serial port

        sent = step(arm, clock, shoulder_lift=0.0)
        assert -90.0 < sent["shoulder_lift.pos"] <= -90.0 + 30.0 * DT + 1e-6
        for _ in range(120):
            step(arm, clock, shoulder_lift=0.0)
        assert arm.bus.positions["shoulder_lift"] == pytest.approx(0.0)

        arm.disconnect()
        assert arm.bus.writes[-1] == {"torque_off": 1.0}
        assert arm.bus.writes[-2] == pytest.approx(start), "the torque was cut away from the start pose"
    finally:
        uninstall()


def test_the_bimanual_robot_is_made_of_guarded_arms() -> None:
    import inspect

    from lerobot.robots.bi_so_follower import bi_so_follower

    assert "SOFollower(left_arm_config)" in inspect.getsource(bi_so_follower)


def test_every_guarded_command_has_a_main() -> None:
    import importlib

    for module in arm_guard.MAINS.values():
        assert callable(importlib.import_module(module).main)
