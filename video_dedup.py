"""
video_dedup.py — find repeated videos among clips of a compilation and previous issues.

Fingerprint of one video (stored in the post's meta.json under "video_hash"):
  sha256     exact byte content of the file
  tg_doc_id  Telegram document id (kept when a post is forwarded to another channel)
  grid       64-bit dHash of one frame per second (first HASH_MAX_SEC seconds)
  scene      64-bit dHash of the first frame and of every scene change

Two clips are the same video when any of these holds:
  - sha256 or tg_doc_id is equal;
  - per-second hashes match (Hamming distance <= hamming_max) for at least grid_min
    of the frames at the best time shift, and durations differ by <= max_duration_diff_sec;
  - at least scene_min of the scene frames of the shorter clip have a match in the other.

Near-uniform frames and "boilerplate" frames (channel end cards: a frame similar to
frames of boilerplate_videos or more different clips) are ignored by the visual checks.

History of issues (STATE_DIR/join_history.json) keeps fingerprints of every clip used
in each issue, per orientation, so repeats are caught even after old posts are deleted.
"""

import hashlib
import json
import logging
import os
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import numpy as np
from pydantic import BaseModel

logger = logging.getLogger(__name__)

FINGERPRINT_VERSION = 1
FINGERPRINT_KEY = "video_hash"
HASH_MAX_SEC = 60            # only the start of long videos is hashed
SCENE_THRESHOLD = 0.3        # ffmpeg scene-change score that starts a new scene
HISTORY_KEEP_ISSUES = 20     # issues kept in the history file per orientation
_GRID_MAX_SHIFT = 3          # seconds a copy may be shifted (trimmed or extended start)
_CHUNK_ROWS = 250            # frame rows compared at once (memory bound)


class DedupConfig(BaseModel):
    """Duplicate search settings (history depth from .env, thresholds tuned on real data)."""

    history_issues: int = 4
    history_days: int = 0
    workers: int = 6
    hamming_max: int = 10
    grid_min: float = 0.5
    scene_min: float = 0.6
    max_duration_diff_sec: float = 2.0
    boilerplate_videos: int = 7

    @classmethod
    def from_env(cls) -> "DedupConfig":
        """Read DEDUP_HISTORY_ISSUES, DEDUP_HISTORY_DAYS, DEDUP_WORKERS from the environment."""
        return cls(
            history_issues=int(os.getenv("DEDUP_HISTORY_ISSUES", "4")),
            history_days=int(os.getenv("DEDUP_HISTORY_DAYS", "0")),
            workers=int(os.getenv("DEDUP_WORKERS", "6")),
        )


class VideoFingerprint(BaseModel):
    """Content fingerprint of one video file."""

    version: int = FINGERPRINT_VERSION
    video_file: str
    size: int
    sha256: str
    tg_doc_id: Optional[int] = None
    duration: float
    grid: list[str]   # hex dHash per second
    scene: list[str]  # hex dHash per scene change

    def is_current(self, video: Path) -> bool:
        """True when the fingerprint was made by this algorithm version for this very file."""
        return (
            self.version == FINGERPRINT_VERSION
            and self.video_file == video.name
            and self.size == video.stat().st_size
        )


# ---------------------------------------------------------------------------
# Fingerprint computation
# ---------------------------------------------------------------------------

def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _probe_duration(ffprobe: Path, video: Path) -> float:
    result = subprocess.run(
        [str(ffprobe), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video)],
        capture_output=True, text=True,
    )
    try:
        return float(result.stdout.strip())
    except ValueError:
        return 0.0


def _dhash_frames(ffmpeg: Path, video: Path, frame_filter: str) -> list[str]:
    """Decode selected frames as 9x8 gray images and return their 64-bit dHash as hex."""
    cmd: list[str] = [
        str(ffmpeg), "-v", "error", "-t", str(HASH_MAX_SEC), "-i", str(video), "-an",
        "-vf", f"{frame_filter},scale=9:8:flags=area,format=gray",
        "-fps_mode", "vfr", "-f", "rawvideo", "-",
    ]
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    frames = np.frombuffer(result.stdout, dtype=np.uint8)
    frames = frames[: len(frames) // 72 * 72].reshape(-1, 8, 9)
    bits = (frames[:, :, 1:] > frames[:, :, :-1]).reshape(-1, 64).astype(np.uint64)
    hashes = (bits << np.arange(64, dtype=np.uint64)).sum(axis=1, dtype=np.uint64)
    return [f"{int(h):016x}" for h in hashes]


def compute_fingerprint(
    ffmpeg: Path, ffprobe: Path, video: Path, tg_doc_id: Optional[int] = None
) -> VideoFingerprint:
    """Hash the file content and sample frames (two decoding passes of up to HASH_MAX_SEC)."""
    return VideoFingerprint(
        video_file=video.name,
        size=video.stat().st_size,
        sha256=_sha256(video),
        tg_doc_id=tg_doc_id,
        duration=round(_probe_duration(ffprobe, video), 2),
        grid=_dhash_frames(ffmpeg, video, "fps=1"),
        scene=_dhash_frames(ffmpeg, video, f"select='eq(n\\,0)+gt(scene\\,{SCENE_THRESHOLD})'"),
    )


def read_fingerprint(meta: dict, video: Path) -> Optional[VideoFingerprint]:
    """Return the stored fingerprint if it is valid for this file, else None."""
    stored: Optional[dict] = meta.get(FINGERPRINT_KEY)
    if not stored:
        return None
    try:
        fingerprint = VideoFingerprint.model_validate(stored)
    except ValueError:
        return None
    return fingerprint if fingerprint.is_current(video) else None


def update_fingerprint(
    ffmpeg: Path, ffprobe: Path, video: Path, force: bool = False
) -> tuple[VideoFingerprint, bool]:
    """
    Return the fingerprint of a post video, computing and saving it to meta.json if needed.

    The second value is True when the fingerprint was computed now.
    """
    meta_path: Path = video.parent / "meta.json"
    meta: dict = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    fingerprint: Optional[VideoFingerprint] = None if force else read_fingerprint(meta, video)
    if fingerprint:
        return fingerprint, False

    fingerprint = compute_fingerprint(ffmpeg, ffprobe, video, meta.get("tg_doc_id"))
    if meta_path.exists():
        # Re-read: another step may have changed meta.json while frames were decoded
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta[FINGERPRINT_KEY] = fingerprint.model_dump()
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return fingerprint, True


def load_fingerprints(
    videos: list[Path], ffmpeg: Path, ffprobe: Path, workers: int
) -> tuple[dict[Path, VideoFingerprint], int]:
    """
    Fingerprints for the given videos, computing missing ones in parallel.

    Returns (fingerprints, number computed now). A video whose fingerprint cannot be
    computed is logged and left out, so it is never treated as a duplicate.
    """
    def _one(video: Path) -> tuple[Path, Optional[VideoFingerprint], bool]:
        try:
            fingerprint, computed = update_fingerprint(ffmpeg, ffprobe, video)
            return video, fingerprint, computed
        except Exception as exc:
            logger.warning(f"Cannot fingerprint {video}: {exc}")
            return video, None, False

    fingerprints: dict[Path, VideoFingerprint] = {}
    computed_count: int = 0
    with ThreadPoolExecutor(max(1, workers)) as pool:
        for video, fingerprint, computed in pool.map(_one, videos):
            if fingerprint:
                fingerprints[video] = fingerprint
                computed_count += int(computed)
    return fingerprints, computed_count


# ---------------------------------------------------------------------------
# History of issues
# ---------------------------------------------------------------------------

class ClipRecord(BaseModel):
    """One clip used in an issue."""

    post: str  # <channel>/<post_id>
    fingerprint: VideoFingerprint


class IssueRecord(BaseModel):
    """One built video (issue) and its clips."""

    date: str  # YYYY-MM-DD
    run_id: str
    output: str
    clips: list[ClipRecord]


class JoinHistory(BaseModel):
    """Issues per orientation, newest last. Stored in STATE_DIR/join_history.json."""

    issues: dict[str, list[IssueRecord]] = {}

    @staticmethod
    def path(state_dir: Path) -> Path:
        return state_dir / "join_history.json"

    @classmethod
    def load(cls, state_dir: Path) -> "JoinHistory":
        """Read the history; a missing or broken file gives an empty history."""
        path: Path = cls.path(state_dir)
        if not path.exists():
            return cls()
        try:
            return cls.model_validate_json(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            logger.warning(f"Failed to read issue history ({path}): {exc} — ignoring")
            return cls()

    def recent(self, orientation: str, cfg: DedupConfig, today: date) -> list[IssueRecord]:
        """Issues to compare with: the last history_issues ones plus those within history_days."""
        issues: list[IssueRecord] = self.issues.get(orientation, [])
        keep: set[int] = set(range(max(0, len(issues) - cfg.history_issues), len(issues)))
        if cfg.history_days > 0:
            since: str = (today - timedelta(days=cfg.history_days)).isoformat()
            keep |= {i for i, issue in enumerate(issues) if issue.date >= since}
        return [issues[i] for i in sorted(keep)]

    def add(self, orientation: str, issue: IssueRecord) -> None:
        """Append an issue and drop the oldest ones beyond HISTORY_KEEP_ISSUES."""
        issues: list[IssueRecord] = self.issues.setdefault(orientation, [])
        issues.append(issue)
        del issues[:-HISTORY_KEEP_ISSUES]

    def save(self, state_dir: Path) -> Path:
        state_dir.mkdir(parents=True, exist_ok=True)
        path: Path = self.path(state_dir)
        path.write_text(self.model_dump_json(), encoding="utf-8")
        return path


# ---------------------------------------------------------------------------
# Duplicate search
# ---------------------------------------------------------------------------

class Clip(BaseModel):
    """A clip to compare: from the current selection (issue is None) or from a past issue."""

    post: str
    fingerprint: VideoFingerprint
    issue_date: Optional[str] = None
    issue_output: Optional[str] = None


class Exclusion(BaseModel):
    """A clip of the current selection that repeats another clip."""

    post: str
    video_file: str
    matched_post: str
    matched_video_file: str
    scope: str  # "selection" (repeat inside this issue) or "history" (shown in a past issue)
    issue_date: Optional[str] = None
    issue_output: Optional[str] = None
    reason: str  # sha256 | tg_doc_id | visual_grid | visual_scene
    score: float


class _Frames:
    """Frame hashes of one clip as arrays, with a mask of frames usable for matching."""

    def __init__(self, hashes: list[str]) -> None:
        self.values: np.ndarray = np.array([int(h, 16) for h in hashes], dtype=np.uint64)
        bits: np.ndarray = np.bitwise_count(self.values)
        self.valid: np.ndarray = (bits > 3) & (bits <= 60)  # near-uniform frames carry no content

    def drop(self, boilerplate: set[int]) -> None:
        if boilerplate:
            self.valid &= ~np.isin(self.values, np.array(sorted(boilerplate), dtype=np.uint64))


class DuplicateFinder:
    """Match clips of the current selection against each other and against past issues."""

    def __init__(self, cfg: DedupConfig) -> None:
        self.cfg = cfg

    def find(self, current: list[Clip], history: list[Clip]) -> tuple[list[Exclusion], int]:
        """
        Return (exclusions, number of boilerplate frame hashes ignored).

        current must be ordered by priority, best first: inside the selection the first
        clip of a repeated video is kept and the later ones are excluded.
        """
        pool: list[Clip] = current + history
        grids: list[_Frames] = [_Frames(c.fingerprint.grid) for c in pool]
        scenes: list[_Frames] = [_Frames(c.fingerprint.scene) for c in pool]

        boilerplate, shared = self._frame_statistics(grids, scenes, len(current))
        for frames in grids + scenes:
            frames.drop(boilerplate)

        candidates: set[tuple[int, int]] = {pair for pair, count in shared.items() if count >= 2}
        candidates |= self._exact_pairs(pool, len(current))

        matches: dict[int, list[tuple[int, str, float]]] = {}
        for a, b in candidates:
            found: Optional[tuple[str, float]] = self._match(pool[a], pool[b], grids, scenes, a, b)
            if found:
                matches.setdefault(a, []).append((b, *found))
                if b < len(current):
                    matches.setdefault(b, []).append((a, *found))

        return self._decide(current, pool, matches), len(boilerplate)

    def _frame_statistics(
        self, grids: list[_Frames], scenes: list[_Frames], n_current: int
    ) -> tuple[set[int], Counter]:
        """Boilerplate hashes and, per clip pair, the number of near-identical frames."""
        owners: list[int] = []
        values: list[int] = []
        for idx, (grid, scene) in enumerate(zip(grids, scenes)):
            usable = set(grid.values[grid.valid].tolist()) | set(scene.values[scene.valid].tolist())
            owners.extend([idx] * len(usable))
            values.extend(usable)
        if not values:
            return set(), Counter()
        owner_arr = np.array(owners)
        value_arr = np.array(values, dtype=np.uint64)

        boilerplate: set[int] = set()
        near_by_row: list[np.ndarray] = []
        for start in range(0, len(value_arr), _CHUNK_ROWS):
            block = value_arr[start:start + _CHUNK_ROWS]
            near = np.bitwise_count(block[:, None] ^ value_arr[None, :]) <= self.cfg.hamming_max
            for row in range(near.shape[0]):
                videos: np.ndarray = np.unique(owner_arr[near[row]])
                if len(videos) >= self.cfg.boilerplate_videos:
                    boilerplate.add(int(block[row]))
                near_by_row.append(videos)

        shared: Counter = Counter()
        for k, videos in enumerate(near_by_row):
            if int(value_arr[k]) in boilerplate:
                continue
            i = int(owner_arr[k])
            for j in videos.tolist():
                # Only pairs with a clip of the current selection matter
                if i < j and i < n_current:
                    shared[(i, j)] += 1
        return boilerplate, shared

    @staticmethod
    def _exact_pairs(pool: list[Clip], n_current: int) -> set[tuple[int, int]]:
        pairs: set[tuple[int, int]] = set()
        for field in ("sha256", "tg_doc_id"):
            groups: dict[object, list[int]] = {}
            for idx, clip in enumerate(pool):
                value = getattr(clip.fingerprint, field)
                if value:
                    groups.setdefault(value, []).append(idx)
            for members in groups.values():
                pairs |= {(a, b) for a in members for b in members if a < b and a < n_current}
        return pairs

    def _match(
        self, a: Clip, b: Clip, grids: list[_Frames], scenes: list[_Frames], ia: int, ib: int
    ) -> Optional[tuple[str, float]]:
        fa, fb = a.fingerprint, b.fingerprint
        if fa.sha256 == fb.sha256:
            return "sha256", 1.0
        if fa.tg_doc_id and fa.tg_doc_id == fb.tg_doc_id:
            return "tg_doc_id", 1.0
        if abs(fa.duration - fb.duration) <= self.cfg.max_duration_diff_sec:
            score = self._grid_score(grids[ia], grids[ib])
            if score >= self.cfg.grid_min:
                return "visual_grid", round(score, 2)
        score = self._scene_score(scenes[ia], scenes[ib])
        if score >= self.cfg.scene_min:
            return "visual_scene", round(score, 2)
        return None

    def _near(self, a: _Frames, b: _Frames) -> np.ndarray:
        near = np.bitwise_count(a.values[:, None] ^ b.values[None, :]) <= self.cfg.hamming_max
        return near & a.valid[:, None] & b.valid[None, :]

    def _grid_score(self, a: _Frames, b: _Frames) -> float:
        """Best share of matching per-second frames over time shifts of up to _GRID_MAX_SHIFT s."""
        total: int = max(int(a.valid.sum()), int(b.valid.sum()))
        if total < 3:
            return 0.0
        near = self._near(a, b)
        return max(
            int(np.diagonal(near, offset=shift).sum()) / total
            for shift in range(-_GRID_MAX_SHIFT, _GRID_MAX_SHIFT + 1)
        )

    def _scene_score(self, a: _Frames, b: _Frames) -> float:
        """Share of scene frames of the clip with fewer scenes that have a match in the other."""
        if min(int(a.valid.sum()), int(b.valid.sum())) < 2:
            return 0.0
        near = self._near(a, b)
        if a.valid.sum() <= b.valid.sum():
            return float(near.any(axis=1)[a.valid].mean())
        return float(near.any(axis=0)[b.valid].mean())

    @staticmethod
    def _decide(
        current: list[Clip], pool: list[Clip], matches: dict[int, list[tuple[int, str, float]]]
    ) -> list[Exclusion]:
        n_current: int = len(current)
        kept: set[int] = set()
        exclusions: list[Exclusion] = []
        for idx, clip in enumerate(current):
            found = matches.get(idx, [])
            # Past issues first (newest issue wins on equal score), then clips kept before
            past = sorted(
                (m for m in found if m[0] >= n_current),
                key=lambda m: (m[2], pool[m[0]].issue_date or ""), reverse=True,
            )
            earlier = sorted((m for m in found if m[0] in kept), key=lambda m: m[2], reverse=True)
            chosen = (past or earlier or [None])[0]
            if chosen is None:
                kept.add(idx)
                continue
            other: Clip = pool[chosen[0]]
            exclusions.append(Exclusion(
                post=clip.post,
                video_file=clip.fingerprint.video_file,
                matched_post=other.post,
                matched_video_file=other.fingerprint.video_file,
                scope="history" if chosen[0] >= n_current else "selection",
                issue_date=other.issue_date,
                issue_output=other.issue_output,
                reason=chosen[1],
                score=chosen[2],
            ))
        return exclusions
