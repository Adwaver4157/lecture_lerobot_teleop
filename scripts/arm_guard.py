"""Run an official lerobot command with a guard around the SO follower.

LeRobot sends every action straight to the motors and cuts the torque when the command ends.
On a real arm that means: the follower snaps to the leader's pose at start, and drops under
its own weight at exit. This launcher wraps three methods of `SOFollower` and then runs the
unmodified command, so every official flag keeps working:

    connect      remember the pose the arm was resting in (its "home")
    send_action  gentle start: approach the first target at a limited speed, then pass
                 actions through untouched; watch the motor load and stop on a sustained overload
    disconnect   drive back to the home pose at a limited speed, then let lerobot cut the torque

Usage (normally through `pixi run teleop`, `record`, `replay`, `eval`):

    python scripts/arm_guard.py [--sync-speed 40] [--max-load 90] [--no-return-home] \
        lerobot-teleoperate --robot.type=so101_follower ...

A bimanual robot is two `SOFollower`s, so each arm is guarded on its own.
Positions and speeds are in the robot's units: degrees with `use_degrees`, otherwise percent of
the calibrated range (the default).
"""

from __future__ import annotations

import argparse
import importlib
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

MAINS: dict[str, str] = {
    "lerobot-teleoperate": "lerobot.scripts.lerobot_teleoperate",
    "lerobot-record": "lerobot.scripts.lerobot_record",
    "lerobot-replay": "lerobot.scripts.lerobot_replay",
    "lerobot-rollout": "lerobot.scripts.lerobot_rollout",
}
WRAPPED = ("connect", "send_action", "disconnect")

SYNC_SPEED = 40.0  # units/s while catching up with the first target (90 degrees take about 2 s)
HOME_SPEED = 40.0  # units/s on the way back to the start pose
MAX_LOAD = 90.0  # percent of the motor's maximum torque
LOAD_HOLD_S = 1.0  # an overload must last this long: starts and contacts cause short peaks
LOAD_EVERY = 3  # read the load on every n-th action (each read costs bus time)
HOME_DT = 0.02  # period of the homing loop [s]
HOME_SETTLE_S = 0.3  # let the motors arrive before the torque is cut
MAX_DT = 0.1  # a stalled loop must not turn into one large step


class OverloadStop(RuntimeError):
    """A motor stayed above the load limit; the command is stopped."""


def load_percent(raw: float) -> float:
    """Present_Load of a Feetech servo as percent of its maximum torque.

    The register counts 0.1 % and carries the direction in bit 10.
    """
    value = int(raw)
    return ((-value if value < 0 else value) & 0x3FF) / 10.0


@dataclass
class _State:
    home: dict[str, float] | None = None
    target: dict[str, float] | None = None  # last position commanded during the gentle start
    synced: bool = False
    last_t: float | None = None
    calls: int = 0
    over_since: float | None = None
    tripped: bool = False
    peaks: dict[str, float] = field(default_factory=dict)


@dataclass
class Guard:
    sync_speed: float = SYNC_SPEED  # 0 disables the gentle start
    home_speed: float = HOME_SPEED
    return_home: bool = True
    max_load: float = MAX_LOAD  # 0 disables the load watch
    load_hold_s: float = LOAD_HOLD_S
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep

    def state(self, arm: Any) -> _State:
        if not hasattr(arm, "_guard_state"):
            arm._guard_state = _State()
        return arm._guard_state

    def peaks(self, arm: Any) -> dict[str, float]:
        return dict(self.state(arm).peaks)

    # ------------------------------------------------------------------ connect

    def on_connect(self, arm: Any) -> None:
        state = self.state(arm)
        try:
            state.home = _positions(arm)
        except Exception as exc:  # the command itself works without a home pose
            _say(f"could not read the start pose ({exc}); the arm will not return to it on exit.")

    # ------------------------------------------------------------------ send_action

    def limit(self, arm: Any, action: dict[str, Any]) -> dict[str, Any]:
        """The action to send: speed-limited until the arm has caught up with its first target."""
        state = self.state(arm)
        now = self.clock()
        dt = min(now - state.last_t, MAX_DT) if state.last_t is not None else 1 / 30
        state.last_t = now
        if state.synced or self.sync_speed <= 0:
            return action
        if state.target is None:
            state.target = _positions(arm)
            _say(f"gentle start: approaching the first target at {self.sync_speed:g} units/s.")
        goal = {k.removesuffix(".pos"): float(v) for k, v in action.items() if k.endswith(".pos")}
        state.target, arrived = _towards(state.target, goal, self.sync_speed * dt)
        if arrived:
            state.synced = True
            _say("caught up; following at full speed.")
        return {**action, **{f"{m}.pos": v for m, v in state.target.items() if m in goal}}

    def watch(self, arm: Any) -> None:
        """Raise OverloadStop when a motor has been above the limit for `load_hold_s`."""
        state = self.state(arm)
        state.calls += 1
        if self.max_load <= 0 or state.calls % LOAD_EVERY:
            return
        try:
            loads = {m: load_percent(v) for m, v in arm.bus.sync_read("Present_Load", normalize=False).items()}
        except (ConnectionError, RuntimeError):
            return  # a missed reading is not an overload
        for motor, load in loads.items():
            state.peaks[motor] = max(load, state.peaks.get(motor, 0.0))
        over = {m: v for m, v in loads.items() if v >= self.max_load}
        if not over:
            state.over_since = None
            return
        now = self.clock()
        if state.over_since is None:
            state.over_since = now
        if now - state.over_since < self.load_hold_s:
            return
        state.tripped = True
        try:  # stop pushing: hold where the arm is now
            arm.bus.sync_write("Goal_Position", _positions(arm))
        except Exception:
            pass
        detail = ", ".join(f"{m} {v:.0f}%" for m, v in over.items())
        raise OverloadStop(
            f"motor load above {self.max_load:g}% for {self.load_hold_s:g} s ({detail}). Stopped without "
            "returning to the start pose; the torque is released next, so support the arm."
        )

    # ------------------------------------------------------------------ disconnect

    def on_disconnect(self, arm: Any) -> None:
        state = self.state(arm)
        try:
            if self.return_home and state.home and not state.tripped and arm.bus.is_connected:
                self.go_home(arm, state.home)
        except KeyboardInterrupt:
            _say("interrupted on the way back; releasing the torque here.")
        except Exception as exc:
            _say(f"could not return to the start pose ({exc}); releasing the torque here.")
        if state.peaks:
            _say("peak load: " + ", ".join(f"{m} {v:.0f}%" for m, v in state.peaks.items()))

    def go_home(self, arm: Any, home: dict[str, float]) -> None:
        target = _positions(arm)
        distance = max((abs(home[m] - target[m]) for m in home if m in target), default=0.0)
        if distance < 1.0 or self.home_speed <= 0:
            return
        _say(f"returning to the start pose ({distance / self.home_speed:.1f} s); Ctrl+C again releases the torque now.")
        arrived = False
        while not arrived:
            target, arrived = _towards(target, home, self.home_speed * HOME_DT)
            arm.bus.sync_write("Goal_Position", target)
            self.sleep(HOME_DT)
        self.sleep(HOME_SETTLE_S)


def _say(message: str) -> None:
    print(f"[arm guard] {message}", flush=True)


def _positions(arm: Any) -> dict[str, float]:
    retries = getattr(arm.config, "num_read_retries", 0)
    return {m: float(v) for m, v in arm.bus.sync_read("Present_Position", num_retry=retries).items()}


def _towards(current: dict[str, float], goal: dict[str, float], step: float) -> tuple[dict[str, float], bool]:
    """CURRENT moved at most STEP per joint towards GOAL, and whether every joint has arrived."""
    moved = dict(current)
    for motor, wanted in goal.items():
        if motor in moved:
            moved[motor] += max(-step, min(step, wanted - moved[motor]))
    return moved, all(abs(goal[m] - moved[m]) < 1e-9 for m in goal if m in moved)


def install(guard: Guard, cls: type | None = None) -> Callable[[], None]:
    """Wrap CLS (lerobot's SOFollower by default) with GUARD; returns a function that undoes it."""
    if cls is None:
        from lerobot.robots.so_follower import SOFollower as cls
    missing = [name for name in WRAPPED if not callable(getattr(cls, name, None))]
    if missing:
        raise RuntimeError(f"{cls.__name__} has no {', '.join(missing)} to guard (lerobot layout changed?)")
    originals = {name: cls.__dict__.get(name) for name in WRAPPED}
    connect, send_action, disconnect = (getattr(cls, name) for name in WRAPPED)

    def guarded_connect(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = connect(self, *args, **kwargs)
        guard.on_connect(self)
        return result

    def guarded_send_action(self: Any, action: dict[str, Any]) -> Any:
        sent = send_action(self, guard.limit(self, action))
        guard.watch(self)
        return sent

    def guarded_disconnect(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            guard.on_disconnect(self)
        finally:
            return disconnect(self, *args, **kwargs)  # noqa: B012  (the torque must be released whatever happened)

    cls.connect, cls.send_action, cls.disconnect = guarded_connect, guarded_send_action, guarded_disconnect

    def uninstall() -> None:
        for name, original in originals.items():
            if original is None:
                delattr(cls, name)
            else:
                setattr(cls, name, original)

    return uninstall


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--no-guard", action="store_true", help="Run the command without the follower guard.")
    parser.add_argument("--sync-speed", type=float, default=SYNC_SPEED, help="Gentle start speed [units/s]; 0 = off.")
    parser.add_argument("--home-speed", type=float, default=HOME_SPEED, help="Speed back to the start pose [units/s].")
    parser.add_argument("--no-return-home", action="store_true", help="Cut the torque where the arm stops.")
    parser.add_argument("--max-load", type=float, default=MAX_LOAD, help="Stop above this motor load [%%]; 0 = off.")
    parser.add_argument("--load-hold", type=float, default=LOAD_HOLD_S, help="How long the load must last [s].")


def install_from(args: argparse.Namespace) -> None:
    if args.no_guard:
        return
    install(
        Guard(
            sync_speed=args.sync_speed,
            home_speed=args.home_speed,
            return_home=not args.no_return_home,
            max_load=args.max_load,
            load_hold_s=args.load_hold,
        )
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser)
    parser.add_argument("--cpu-load", action="store_true", help="Load policy weights on the CPU first.")
    parser.add_argument("target", choices=sorted(MAINS))
    parser.add_argument("rest", nargs=argparse.REMAINDER, help="Arguments of the lerobot command.")
    args = parser.parse_args(argv)

    if args.cpu_load:
        import rollout_cpu_load  # noqa: F401  (patches policy loading on import)
    install_from(args)
    sys.argv = [args.target, *args.rest]
    importlib.import_module(MAINS[args.target]).main()


if __name__ == "__main__":
    main()
