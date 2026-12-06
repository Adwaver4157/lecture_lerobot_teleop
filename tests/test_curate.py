"""Tests for the pure parts of scripts/curate.py (no robot, no video, no network)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import curate


def _reach(n: int, lead: int = 0, tail: int = 0) -> np.ndarray:
    """A smooth 6-joint motion of n frames with `lead`/`tail` idle frames added."""
    u = np.linspace(0, 1, n)
    move = np.stack([40 * np.sin(np.pi * u), -90 + 80 * u, 90 - 60 * u, 60 * u, -10 * u, 30 * np.sin(np.pi * u)], axis=1)
    return np.concatenate([np.repeat(move[:1], lead, axis=0), move, np.repeat(move[-1:], tail, axis=0)])


# ---------- forward kinematics ----------


def test_fk_returns_one_position_per_frame() -> None:
    eef = curate.forward_kinematics(np.zeros((4, 5)))
    assert eef.shape == (4, 3)
    assert np.allclose(eef, eef[0])


def test_fk_shoulder_pan_moves_the_hand_on_a_horizontal_circle() -> None:
    q = np.zeros((7, 5))
    q[:, 1:] = [-40.0, 50.0, 30.0, 0.0]
    q[:, 0] = np.linspace(-60, 60, 7)
    eef = curate.forward_kinematics(q)
    axis_xy = np.array(curate.SO101_CHAIN[0][0][:2])  # the pan axis is vertical through this point
    radius = np.linalg.norm(eef[:, :2] - axis_xy, axis=1)
    assert np.allclose(eef[:, 2], eef[0, 2], atol=1e-6)
    assert np.allclose(radius, radius[0], atol=1e-6)
    assert np.linalg.norm(eef[0] - eef[-1]) > 0.05


def test_fk_reach_stays_within_the_arm_length() -> None:
    rng = np.random.default_rng(0)
    eef = curate.forward_kinematics(rng.uniform(-90, 90, size=(200, 5)))
    assert np.linalg.norm(eef, axis=1).max() < 0.6  # SO-101 is well under 60 cm long


# ---------- alignment ----------


def test_dtw_of_identical_series_is_the_diagonal() -> None:
    a = _reach(30)
    cost, path = curate.dtw_path(a, a)
    assert cost == pytest.approx(0.0)
    assert path == [(i, i) for i in range(30)]


def test_frame_at_phase_absorbs_an_idle_lead_in() -> None:
    ref, late = _reach(60), _reach(60, lead=40)
    frames = curate.frame_at_phase(ref, late, 50)
    assert frames.shape == (50,)
    assert np.all(np.diff(frames) >= 0)
    aligned = curate.take(late, frames)
    assert np.abs(aligned - curate.take(ref, np.linspace(0, 59, 50))).max() < 3.0
    assert frames[10] > 40  # after the first phases the late episode is past its idle frames


def test_frame_at_phase_handles_long_series_by_subsampling() -> None:
    ref, slow = _reach(900), _reach(1500)
    frames = curate.frame_at_phase(ref, slow, 100)
    assert frames[0] == pytest.approx(0, abs=20)
    assert frames[-1] == pytest.approx(1499, abs=20)
    assert np.all(np.diff(frames) >= 0)


def test_phase_of_frames_is_monotone_from_zero_to_one() -> None:
    late = _reach(60, lead=40)
    frames = curate.frame_at_phase(_reach(60), late, 50)
    phase = curate.phase_of_frames(frames, len(late))
    assert phase.shape == (100,)
    assert phase[0] == pytest.approx(0.0)
    assert phase[-1] == pytest.approx(1.0)
    assert np.all(np.diff(phase) >= 0)
    assert phase[35] < 0.1  # still idle


def test_pick_reference_prefers_the_typical_episode() -> None:
    series = [_reach(60), _reach(62), _reach(58), _reach(60, lead=80)]
    assert curate.pick_reference(series) in (0, 1, 2)


# ---------- motion onset ----------


def test_motion_onset_is_the_first_frame_away_from_the_start_pose() -> None:
    state = _reach(60, lead=45)
    onset = curate.motion_onset(state, fps=30.0)
    assert 1.5 <= onset <= 1.8


def test_motion_onset_of_a_still_episode_is_zero() -> None:
    assert curate.motion_onset(np.zeros((50, 6)), fps=30.0) == 0.0


# ---------- payload ----------


def _episodes() -> list[curate.Episode]:
    eps = []
    for i, (n, lead) in enumerate([(60, 0), (66, 0), (60, 45), (54, 0)]):
        state = _reach(n, lead=lead)
        eps.append(curate.Episode(index=i, state=state, action=state + 1.0, video=None, video_from=0.0, video_to=len(state) / 30))
    return eps


def test_payload_has_everything_the_page_needs() -> None:
    eps = _episodes()
    p = curate.build_payload(eps, fps=30.0, repo="me/demo", camera="front", n=40)
    assert p["repo"] == "me/demo" and p["n"] == 40 and p["fps"] == 30.0
    assert [e["index"] for e in p["episodes"]] == [0, 1, 2, 3]
    assert p["episodes"][2]["seconds"] == pytest.approx(105 / 30, abs=0.06)
    assert p["episodes"][2]["onset"] == pytest.approx(1.5, abs=0.3)
    assert len(p["eef_mean"]) == 40 and len(p["eef_std"]) == 40
    for e, src in zip(p["episodes"], eps):
        assert len(e["eef"]) == 40 and len(e["tsec"]) == 40
        assert len(e["state"]) == len(src.state) == len(e["action"]) == len(e["phase"])
        assert e["dev_cm"] >= 0
    json.dumps(p)  # must be JSON serialisable


def test_a_late_start_is_not_counted_as_a_shape_deviation() -> None:
    p = curate.build_payload(_episodes(), fps=30.0, repo="me/demo", camera="front", n=40)
    devs = [e["dev_cm"] for e in p["episodes"]]
    assert devs[2] < 1.0  # same path, only 1.5 s late


def test_a_different_path_is_counted_as_a_shape_deviation() -> None:
    eps = _episodes()
    odd = eps[3].state.copy()
    odd[:, 0] += 35.0 * np.sin(np.linspace(0, np.pi, len(odd)))  # swings wide
    eps[3] = curate.Episode(index=3, state=odd, action=odd, video=None, video_from=0.0, video_to=1.0)
    p = curate.build_payload(eps, fps=30.0, repo="me/demo", camera="front", n=40)
    devs = [e["dev_cm"] for e in p["episodes"]]
    assert int(np.argmax(devs)) == 3
    assert devs[3] > 2 * max(devs[:3])


def test_payload_with_a_single_episode_does_not_crash() -> None:
    p = curate.build_payload(_episodes()[:1], fps=30.0, repo="me/demo", camera=None, n=20)
    assert p["episodes"][0]["dev_cm"] == 0.0


# ---------- delete request validation ----------


def test_validate_drop_sorts_and_deduplicates() -> None:
    assert curate.validate_drop([3, 1, 3], total=6) == [1, 3]


@pytest.mark.parametrize("bad", [[], [6], [-1], ["1"], [1.5], [True], "0", None, [0, 1, 2]])
def test_validate_drop_rejects_bad_requests(bad: object) -> None:
    with pytest.raises(ValueError):
        curate.validate_drop(bad, total=3 if bad == [0, 1, 2] else 6)


# ---------- dataset loading ----------


def _write_dataset(root: Path, lengths: list[int]) -> None:
    (root / "meta/episodes/chunk-000").mkdir(parents=True)
    (root / "data/chunk-000").mkdir(parents=True)
    rows, meta, t = [], [], 0.0
    for ep, n in enumerate(lengths):
        state = _reach(n)
        for f in range(n):
            rows.append({"observation.state": state[f].astype(np.float32), "action": (state[f] + 1).astype(np.float32),
                         "episode_index": ep, "frame_index": f, "timestamp": f / 30})
        meta.append({"episode_index": ep, "length": n, "videos/observation.images.front/chunk_index": 0,
                     "videos/observation.images.front/file_index": 0, "videos/observation.images.front/from_timestamp": t,
                     "videos/observation.images.front/to_timestamp": t + n / 30})
        t += n / 30
    pd.DataFrame(rows).to_parquet(root / "data/chunk-000/file-000.parquet")
    pd.DataFrame(meta).to_parquet(root / "meta/episodes/chunk-000/file-000.parquet")
    info = {"fps": 30, "total_episodes": len(lengths), "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
            "features": {"observation.state": {"dtype": "float32"}, "action": {"dtype": "float32"},
                         "observation.images.front": {"dtype": "video"}}}
    (root / "meta/info.json").write_text(json.dumps(info))


def test_load_episodes_reads_states_actions_and_video_ranges(tmp_path: Path) -> None:
    _write_dataset(tmp_path, [30, 45])
    fps, camera, eps = curate.load_episodes(tmp_path)
    assert fps == 30 and camera == "front"
    assert [len(e.state) for e in eps] == [30, 45]
    assert eps[1].state.shape == (45, 6) and eps[1].action.shape == (45, 6)
    assert eps[1].video == tmp_path / "videos/observation.images.front/chunk-000/file-000.mp4"
    assert eps[1].video_from == pytest.approx(1.0) and eps[1].video_to == pytest.approx(2.5)


def test_load_episodes_rejects_an_unknown_camera(tmp_path: Path) -> None:
    _write_dataset(tmp_path, [30])
    with pytest.raises(ValueError, match="front"):
        curate.load_episodes(tmp_path, camera="wrist")


def test_load_episodes_explains_a_missing_dataset(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        curate.load_episodes(tmp_path / "nope")
