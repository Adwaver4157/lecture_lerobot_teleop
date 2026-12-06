"""Compare the episodes of a local LeRobot dataset side by side and drop the bad ones.

`pixi run curate --repo-id NAME` serves one local page (standard library HTTP server, bound to
127.0.0.1) that shows, for every episode of the dataset:

* the hand (EEF) path in 3D with the mean path and its spread across episodes,
* the raw joint angles over real time, never stretched,
* how far each episode's path is from the others, and when it started moving,
* camera thumbnails that follow the time slider.

Episodes differ in length and timing, so paths are compared at the same *stage of the motion*
(dynamic time warping against one typical episode) while the joint plots stay on real seconds.
Deleting calls the same `lerobot-edit-dataset` operation as `pixi run drop`.

Joint values are read as degrees, which is what this repository records (lerobot's SO follower
default). The hand position comes from the SO-101 kinematic chain below, so it is good for
comparing episodes with each other; treat the absolute centimetres as approximate.
"""

from __future__ import annotations

import json
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import numpy as np

PAGE = Path(__file__).resolve().parent / "curate.html"
JOINT_NAMES = ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"]

# Kinematic chain base -> gripper frame as (origin xyz [m], origin rpy [rad], joint axis or None if fixed).
# Values copied from so101_new_calib.urdf in TheRobotStudio/SO-ARM100 (Apache-2.0).
SO101_CHAIN: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float] | None]] = [
    ((0.0388353, -8.97657e-09, 0.0624), (3.14159, 4.18253e-17, -3.14159), (0, 0, 1)),  # shoulder_pan
    ((-0.0303992, -0.0182778, -0.0542), (-1.5708, -1.5708, 0.0), (0, 0, 1)),  # shoulder_lift
    ((-0.11257, -0.028, 1.73763e-16), (-3.63608e-16, 8.74301e-16, 1.5708), (0, 0, 1)),  # elbow_flex
    ((-0.1349, 0.0052, 3.62355e-17), (4.02456e-15, 8.67362e-16, -1.5708), (0, 0, 1)),  # wrist_flex
    ((5.55112e-17, -0.0611, 0.0181), (1.5708, 0.0486795, 3.14159), (0, 0, 1)),  # wrist_roll
    ((-0.0079, -0.000218121, -0.0981274), (0.0, 3.14159, 0.0), None),  # gripper frame (fixed)
]

DTW_MAX_FRAMES = 150  # series are subsampled to this many frames before warping
FULL_MEDOID_MAX_EPISODES = 12  # above this, the reference is the median-length episode
THUMB_FPS = 5.0
THUMB_MAX = 150


@dataclass
class Episode:
    index: int
    state: np.ndarray  # (T, D) degrees
    action: np.ndarray  # (T, D) degrees
    video: Path | None
    video_from: float
    video_to: float


# ---------- kinematics ----------


def _rpy(r: float, p: float, y: float) -> np.ndarray:
    cr, sr, cp, sp, cy, sy = np.cos(r), np.sin(r), np.cos(p), np.sin(p), np.cos(y), np.sin(y)
    return np.array(
        [[cy * cp, cy * sp * sr - sy * cr, cy * sp * cr + sy * sr], [sy * cp, sy * sp * sr + cy * cr, sy * sp * cr - cy * sr], [-sp, cp * sr, cp * cr]]
    )


def _transform(xyz: tuple[float, float, float], rot: np.ndarray) -> np.ndarray:
    t = np.eye(4)
    t[:3, :3] = rot
    t[:3, 3] = xyz
    return t


def forward_kinematics(q_deg: np.ndarray) -> np.ndarray:
    """Joint angles (T, 5) in degrees -> gripper frame position (T, 3) in metres, base frame."""
    q = np.deg2rad(np.asarray(q_deg, dtype=float))
    out = np.empty((len(q), 3))
    origins = [_transform(xyz, _rpy(*rpy)) for xyz, rpy, _ in SO101_CHAIN]
    for i, row in enumerate(q):
        t = np.eye(4)
        k = 0
        for origin, (_, _, axis) in zip(origins, SO101_CHAIN):
            t = t @ origin
            if axis is None:
                continue
            x, y, z = axis
            c, s = np.cos(row[k]), np.sin(row[k])
            kx = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
            t = t @ _transform((0.0, 0.0, 0.0), np.eye(3) + s * kx + (1 - c) * kx @ kx)  # Rodrigues
            k += 1
        out[i] = t[:3, 3]
    return out


# ---------- alignment ----------


def dtw_path(a: np.ndarray, b: np.ndarray) -> tuple[float, list[tuple[int, int]]]:
    """Dynamic time warping between (Ta, D) and (Tb, D). Returns (total cost, path of (ia, ib))."""
    ta, tb = len(a), len(b)
    cost = np.linalg.norm(a[:, None, :] - b[None, :, :], axis=2)
    acc = np.full((ta + 1, tb + 1), np.inf)
    acc[0, 0] = 0.0
    for i in range(1, ta + 1):
        for j in range(1, tb + 1):
            acc[i, j] = cost[i - 1, j - 1] + min(acc[i - 1, j], acc[i, j - 1], acc[i - 1, j - 1])
    i, j = ta, tb
    path: list[tuple[int, int]] = []
    while i > 0 and j > 0:
        path.append((i - 1, j - 1))
        step = int(np.argmin([acc[i - 1, j - 1], acc[i - 1, j], acc[i, j - 1]]))
        i, j = (i - 1, j - 1) if step == 0 else (i - 1, j) if step == 1 else (i, j - 1)
    return float(acc[ta, tb]), path[::-1]


def _subsample(length: int, limit: int = DTW_MAX_FRAMES) -> np.ndarray:
    return np.unique(np.linspace(0, length - 1, min(length, limit)).round().astype(int))


def frame_at_phase(ref: np.ndarray, ep: np.ndarray, n: int) -> np.ndarray:
    """For n evenly spaced stages of the reference motion, the (fractional) frame of `ep` at that stage."""
    ir, ie = _subsample(len(ref)), _subsample(len(ep))
    _, path = dtw_path(ref[ir], ep[ie])
    sums, counts = np.zeros(len(ir)), np.zeros(len(ir))
    for a, b in path:
        sums[a] += ie[b]
        counts[a] += 1
    per_ref = sums / counts
    per_ref[0], per_ref[-1] = 0.0, len(ep) - 1.0  # both ends are the same stage by definition
    per_ref = np.maximum.accumulate(per_ref)
    return np.interp(np.linspace(0, len(ref) - 1, n), ir, per_ref)


def phase_of_frames(frames: np.ndarray, length: int) -> np.ndarray:
    """Inverse of `frame_at_phase`: the stage of the motion (0..1) at every frame of the episode."""
    return np.interp(np.arange(length), frames, np.linspace(0.0, 1.0, len(frames)))


def take(values: np.ndarray, frames: np.ndarray) -> np.ndarray:
    """Sample (T, D) values at fractional frame indices."""
    idx = np.arange(len(values))
    return np.stack([np.interp(frames, idx, values[:, c]) for c in range(values.shape[1])], axis=1)


def pick_reference(series: list[np.ndarray]) -> int:
    """The episode every other one is warped to: the most typical one."""
    if len(series) <= 2:
        return 0
    if len(series) > FULL_MEDOID_MAX_EPISODES:
        lengths = [len(s) for s in series]
        return int(np.argsort(lengths)[len(lengths) // 2])
    small = [s[_subsample(len(s), 80)] for s in series]
    total = np.zeros(len(small))
    for i in range(len(small)):
        for j in range(i + 1, len(small)):
            c, path = dtw_path(small[i], small[j])
            total[i] += c / len(path)
            total[j] += c / len(path)
    return int(np.argmin(total))


def motion_onset(state: np.ndarray, fps: float, threshold_deg: float = 3.0) -> float:
    """Seconds until any joint has left the start pose by more than `threshold_deg`; 0 if it never does."""
    moved = np.nonzero(np.abs(state - state[0]).max(axis=1) > threshold_deg)[0]
    return float(moved[0] / fps) if len(moved) else 0.0


# ---------- payload for the page ----------


def _round(a: np.ndarray, digits: int) -> list[Any]:
    return np.round(a, digits).tolist()


def build_payload(
    episodes: list[Episode], fps: float, repo: str, camera: str | None, n: int = 100, joint_names: list[str] | None = None
) -> dict[str, Any]:
    if not episodes:
        raise ValueError("The dataset has no episodes.")
    if episodes[0].state.shape[1] < 5:
        raise ValueError(f"Expected SO-100/SO-101 joint states (>= 5 joints), got {episodes[0].state.shape[1]}.")
    scale = np.concatenate([e.state for e in episodes]).std(axis=0) + 1e-6
    scaled = [e.state / scale for e in episodes]
    ref = pick_reference(scaled)
    frames = [frame_at_phase(scaled[ref], s, n) for s in scaled]
    eef = np.stack([take(forward_kinematics(e.state[:, :5]), f) for e, f in zip(episodes, frames)])  # (E, n, 3)
    out = []
    for i, (e, f) in enumerate(zip(episodes, frames)):
        if len(episodes) > 1:
            others = np.delete(eef, i, axis=0).mean(axis=0)  # leave-one-out, so an outlier does not hide itself
            dev_cm = float(np.linalg.norm(eef[i] - others, axis=1).mean() * 100)
        else:
            dev_cm = 0.0
        out.append(
            {
                "index": e.index,
                "length": len(e.state),
                "seconds": round(len(e.state) / fps, 2),
                "onset": round(motion_onset(e.state, fps), 2),
                "dev_cm": round(dev_cm, 2),
                "eef": _round(eef[i], 4),
                "tsec": _round(f / fps, 3),
                "state": _round(e.state, 1),
                "action": _round(e.action, 1),
                "phase": _round(phase_of_frames(f, len(e.state)), 3),
                "thumbs": 0,
            }
        )
    names = (joint_names or JOINT_NAMES)[: episodes[0].state.shape[1]]
    return {
        "repo": repo,
        "camera": camera,
        "fps": fps,
        "n": n,
        "ref": ref,
        "joint_names": [x.removesuffix(".pos") for x in names],
        "eef_mean": _round(eef.mean(axis=0), 4),
        "eef_std": _round(eef.std(axis=0), 4),
        "episodes": out,
    }


def validate_drop(indices: object, total: int) -> list[int]:
    """Check a delete request from the page; returns the sorted unique episode indices."""
    if not isinstance(indices, list) or not indices:
        raise ValueError("Pick at least one episode to delete.")
    if any(type(i) is not int for i in indices):
        raise ValueError("Episode indices must be integers.")
    picked = sorted(set(indices))
    if picked[0] < 0 or picked[-1] >= total:
        raise ValueError(f"Episode indices must be between 0 and {total - 1}.")
    if len(picked) >= total:
        raise ValueError("Refusing to delete every episode; use `record --overwrite` to start over.")
    return picked


# ---------- dataset on disk ----------


def load_episodes(root: Path, camera: str | None = None) -> tuple[float, str | None, list[Episode]]:
    """Read a LeRobotDataset v3 folder. Returns (fps, camera name or None, episodes)."""
    import pandas as pd

    info_path = root / "meta/info.json"
    if not info_path.is_file():
        raise FileNotFoundError(f"No dataset at {root} (missing meta/info.json). Record one first, or check --repo-id.")
    info = json.loads(info_path.read_text())
    cameras = [k.removeprefix("observation.images.") for k, v in info["features"].items() if v.get("dtype") == "video"]
    if camera is None:
        camera = cameras[0] if cameras else None
    elif camera not in cameras:
        raise ValueError(f"Camera '{camera}' is not in this dataset. Available: {', '.join(cameras) or '(none)'}")
    data = pd.concat(pd.read_parquet(p) for p in sorted(root.glob("data/*/*.parquet")))
    meta = pd.concat(pd.read_parquet(p) for p in sorted(root.glob("meta/episodes/*/*.parquet"))).set_index("episode_index")
    episodes = []
    for ep in sorted(meta.index):
        rows = data[data["episode_index"] == ep].sort_values("frame_index")
        video, t0, t1 = None, 0.0, 0.0
        if camera is not None:
            key = f"observation.images.{camera}"
            m = meta.loc[ep]
            video = root / info["video_path"].format(
                video_key=key, chunk_index=int(m[f"videos/{key}/chunk_index"]), file_index=int(m[f"videos/{key}/file_index"])
            )
            t0, t1 = float(m[f"videos/{key}/from_timestamp"]), float(m[f"videos/{key}/to_timestamp"])
        episodes.append(
            Episode(
                index=int(ep),
                state=np.stack(rows["observation.state"].to_numpy()).astype(float),
                action=np.stack(rows["action"].to_numpy()).astype(float),
                video=video,
                video_from=t0,
                video_to=t1,
            )
        )
    return float(info["fps"]), camera, episodes


def joint_names_of(root: Path) -> list[str] | None:
    names = json.loads((root / "meta/info.json").read_text())["features"].get("observation.state", {}).get("names")
    return list(names) if isinstance(names, list) and all(isinstance(x, str) for x in names) else None


def extract_thumbs(ep: Episode, out_dir: Path, ffmpeg: str) -> int:
    """Write small JPEGs of one episode (ffmpeg decodes the AV1 video, so any browser can show them)."""
    if ep.video is None or not ep.video.is_file():
        return 0
    out_dir.mkdir(parents=True, exist_ok=True)
    duration = ep.video_to - ep.video_from
    count = int(min(THUMB_MAX, max(2, round(duration * THUMB_FPS))))
    cmd = [ffmpeg, "-loglevel", "error", "-y", "-ss", f"{ep.video_from:.3f}", "-t", f"{duration:.3f}", "-i", str(ep.video)]
    cmd += ["-vf", f"fps={count / duration:.5f},scale=480:-2", "-frames:v", str(count), "-q:v", "4", str(out_dir / "%03d.jpg")]
    subprocess.run(cmd, check=True)
    return len(list(out_dir.glob("*.jpg")))


def delete_episodes(repo: str, indices: list[int]) -> None:
    """Same operation as `pixi run drop`: in place, lerobot keeps the previous version in `<dataset>_old`."""
    cmd = ["lerobot-edit-dataset", f"--repo_id={repo}", "--operation.type=delete_episodes"]
    cmd.append(f"--operation.episode_indices=[{', '.join(map(str, indices))}]")
    subprocess.run(cmd, check=True)


# ---------- server ----------


class Session:
    """Everything the page reads; rebuilt after each delete."""

    def __init__(self, root: Path, repo: str, camera: str | None) -> None:
        self.root, self.repo, self.camera = root, repo, camera
        self.lock = threading.Lock()
        self.thumbs: Path | None = None
        self.payload: dict[str, Any] = {}
        self.reload()

    def cleanup(self) -> None:
        if self.thumbs is not None:
            shutil.rmtree(self.thumbs, ignore_errors=True)
            self.thumbs = None

    def reload(self) -> None:
        fps, camera, episodes = load_episodes(self.root, self.camera)
        payload = build_payload(episodes, fps, self.repo, camera, joint_names=joint_names_of(self.root))
        self.cleanup()
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg and camera:
            thumbs = self.thumbs = Path(tempfile.mkdtemp(prefix="lerobot-curate-"))
            with ThreadPoolExecutor(max_workers=4) as pool:
                counts = list(pool.map(lambda e: extract_thumbs(e, thumbs / str(e.index), ffmpeg), episodes))
            for entry, count in zip(payload["episodes"], counts):
                entry["thumbs"] = count
        payload["backup"] = str(self.root.with_name(self.root.name + "_old"))
        self.payload = payload

    def drop(self, indices: object) -> list[int]:
        with self.lock:
            picked = validate_drop(indices, len(self.payload["episodes"]))
            delete_episodes(self.repo, picked)
            self.reload()
            return picked


def make_handler(session: Session) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _local(self) -> bool:
            port = self.server.server_port
            return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def _send(self, status: int, body: bytes, mime: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj: dict[str, Any]) -> None:
            self._send(status, json.dumps(obj).encode(), "application/json")

        def do_GET(self) -> None:
            if not self._local():
                return self.send_error(403)
            if self.path == "/":
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if self.path == "/data.json":
                return self._json(200, session.payload)
            m = re.fullmatch(r"/frames/(\d{1,6})/(\d{3})\.jpg(\?.*)?", self.path)
            if m and session.thumbs is not None:
                f = session.thumbs / m[1] / f"{m[2]}.jpg"
                if f.is_file():
                    return self._send(200, f.read_bytes(), "image/jpeg")
            self.send_error(404)

        def do_POST(self) -> None:
            port = self.server.server_port
            same_origin = self.headers.get("Origin") in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")
            if not self._local() or not same_origin or self.headers.get("Content-Type") != "application/json":
                return self.send_error(403)
            if self.path != "/drop":
                return self.send_error(404)
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 65536)))
                picked = session.drop(body.get("episodes") if isinstance(body, dict) else None)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except (subprocess.CalledProcessError, OSError) as e:
                return self._json(500, {"error": f"lerobot-edit-dataset failed: {e}"})
            self._json(200, {"dropped": picked, "backup": session.payload["backup"]})

        def log_message(self, *args: object) -> None:  # keep the terminal quiet
            pass

    return Handler


def serve(root: Path, repo: str, camera: str | None = None, port: int = 0, open_browser: bool = True) -> None:
    print(f"Reading {repo} and extracting thumbnails...")
    session = Session(root, repo, camera)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(session))
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Curating {repo} ({len(session.payload['episodes'])} episodes) at {url}  — press Ctrl+C to stop")
    if open_browser:
        webbrowser.open(url)

    def _stop(*_: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _stop)  # `kill` cleans up the thumbnails just like Ctrl+C
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        session.cleanup()
