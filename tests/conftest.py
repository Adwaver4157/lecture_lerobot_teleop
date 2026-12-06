"""Shared fixtures: import scripts/so101.py and run its commands without hardware.

Every test drives the real typer app against a temporary arm registry and captures
the lerobot command it would launch instead of executing it.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import so101  # noqa: E402

SINGLE: dict[str, Any] = {
    "leader": {"port": "/dev/tty.lead", "id": "my_awesome_leader_arm", "type": "so101_leader"},
    "follower": {
        "port": "/dev/tty.foll",
        "id": "my_awesome_follower_arm",
        "type": "so101_follower",
        "cameras": {"front": {"type": "opencv", "index_or_path": 0, "width": 640, "height": 480, "fps": 30}},
    },
}

BIMANUAL: dict[str, Any] = {
    "bi_leader": {
        "type": "bi_so_leader",
        "id": "bimanual_leader",
        "left_arm_config": {"port": "/dev/tty.ll"},
        "right_arm_config": {"port": "/dev/tty.lr"},
    },
    "bi_follower": {
        "type": "bi_so_follower",
        "id": "bimanual_follower",
        "left_arm_config": {"port": "/dev/tty.fl"},
        "right_arm_config": {"port": "/dev/tty.fr"},
    },
}


class Harness:
    """Invoke so101 commands; `cmd` is the command line the last invocation tried to run."""

    def __init__(self, registry_path: Path) -> None:
        self.path = registry_path
        self.cmd: list[str] | None = None
        self.runner = CliRunner()

    def write(self, registry: dict[str, Any]) -> None:
        self.path.write_text(json.dumps(registry))

    def read(self) -> dict[str, Any]:
        return json.loads(self.path.read_text())

    def invoke(self, *args: str, ok: bool = True) -> Any:
        self.cmd = None
        result = self.runner.invoke(so101.app, list(args))
        if ok:
            assert result.exit_code == 0, result.output + repr(result.exception)
        return result

    def flags(self) -> dict[str, str]:
        """`--key=value` arguments of the captured command, as a dict."""
        assert self.cmd is not None, "no command was launched"
        return dict(a[2:].split("=", 1) for a in self.cmd if a.startswith("--") and "=" in a)


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Harness:
    harness = Harness(tmp_path / "arms.json")

    def fake_run(cmd: list[str], cleanup_rerun: bool = False) -> None:
        harness.cmd = cmd
        raise typer.Exit(0)

    monkeypatch.setattr(so101, "CONFIG_PATH", harness.path)
    monkeypatch.setattr(so101, "_run", fake_run)
    monkeypatch.setattr(so101, "_hf_user", lambda: "tester")
    monkeypatch.setattr(so101, "_auto_device", lambda: "cpu")
    monkeypatch.setattr(so101, "_safe_video_backend", lambda: None)
    return harness


@pytest.fixture
def parse(monkeypatch: pytest.MonkeyPatch) -> Callable[[type, list[str]], Any]:
    """Parse a captured command with the official lerobot config class (as the real CLI would)."""
    import draccus

    def _parse(config_class: type, cmd: list[str]) -> Any:
        # Flags before the lerobot command belong to a launcher of this repo, not to lerobot.
        start = next((i for i, a in enumerate(cmd) if a.startswith("lerobot-")), 0)
        args = [a for a in cmd[start:] if a.startswith("--")]
        monkeypatch.setattr(sys, "argv", ["prog", *args])
        return draccus.parse(config_class=config_class, args=args)

    return _parse
