"""ffmpeg_tools.py — locate ffmpeg / ffprobe binaries (FFMPEG_HOME from .env, then PATH)."""

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


def _find_binary(name: str) -> Path:
    """Return FFMPEG_HOME/bin/<name>.exe or FFMPEG_HOME/<name>.exe, else <name> from PATH."""
    ffmpeg_home: str = os.getenv("FFMPEG_HOME", "")
    logger.debug(f"FFMPEG_HOME env: '{ffmpeg_home}'")
    if ffmpeg_home:
        for subdir in ("bin", ""):
            candidate: Path = Path(ffmpeg_home) / subdir / f"{name}.exe"
            logger.debug(f"Checking {name} candidate: {candidate}")
            if candidate.exists():
                return candidate
    logger.debug(f"Falling back to {name} from PATH")
    return Path(name)


def find_ffmpeg() -> Path:
    """Locate the ffmpeg binary."""
    return _find_binary("ffmpeg")


def find_ffprobe() -> Path:
    """Locate the ffprobe binary (same directory as ffmpeg)."""
    return _find_binary("ffprobe")
