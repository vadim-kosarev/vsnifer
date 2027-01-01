"""
Shared logging setup for all scripts.

Every script writes two UTF-8 files to logs/, both with size-based rotation:
  <script>.log           - text for reading
  <script>.events.jsonl  - one JSON object per line for analysis

All records carry a run id. It is taken from RUN_ID (set once by cron-weekly.cmd,
so one id covers the whole weekly job) or generated at start.
"""

import json
import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOGS_DIR: Path = Path("logs")
ROTATION_RETRY_SEC: float = 60.0

RUN_ID: str = os.getenv("RUN_ID", "").strip() or datetime.now().strftime("%Y%m%d-%H%M%S")

logger: logging.Logger = logging.getLogger(__name__)
_events: logging.Logger = logging.getLogger("vsnifer.events")
_events.propagate = False
_script_name: str = ""


class SafeRotatingFileHandler(RotatingFileHandler):
    """
    RotatingFileHandler that postpones rotation while another process holds the file.

    Windows cannot rename an open file. The base class would then shift the backups
    again on every record and lose them, so the rename is tried first.
    """

    _next_attempt: float = 0.0

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        return time.monotonic() >= self._next_attempt and bool(super().shouldRollover(record))

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None
        probe: str = f"{self.baseFilename}.rotating"
        try:
            os.rename(self.baseFilename, probe)
            os.rename(probe, self.baseFilename)
        except OSError:
            self._next_attempt = time.monotonic() + ROTATION_RETRY_SEC
            self.stream = self._open()
            return
        super().doRollover()


def build_file_handler(path: Path) -> SafeRotatingFileHandler:
    """Create a UTF-8 rotating handler (LOG_MAX_MB, LOG_BACKUP_COUNT from .env)."""
    path.parent.mkdir(exist_ok=True)
    return SafeRotatingFileHandler(
        path,
        maxBytes=int(float(os.getenv("LOG_MAX_MB", "10")) * 1024 * 1024),
        backupCount=int(os.getenv("LOG_BACKUP_COUNT", "5")),
        encoding="utf-8",
    )


def setup_logging(script_name: str) -> None:
    """Configure text and event logs. Call once, after load_dotenv()."""
    global _script_name
    _script_name = script_name
    level: int = getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format=f"%(asctime)s - [{RUN_ID.replace('%', '%%')}] - %(name)s - %(levelname)s - %(message)s",
        handlers=[build_file_handler(LOGS_DIR / f"{script_name}.log"), logging.StreamHandler()],
    )
    # Announces every file start; our own line reports the result
    logging.getLogger("telethon.client.downloads").setLevel(max(level, logging.WARNING))

    if not _events.handlers:
        _events.addHandler(build_file_handler(LOGS_DIR / f"{script_name}.events.jsonl"))
        _events.setLevel(logging.INFO)


def log_event(event: str, **fields: object) -> None:
    """Append one event to the JSONL log."""
    record: dict[str, object] = {
        "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "run_id": RUN_ID,
        "script": _script_name,
        "event": event,
        **fields,
    }
    _events.info("%s", json.dumps(record, ensure_ascii=False, default=str))


@contextmanager
def logged_run(command: str) -> Iterator[None]:
    """Log the start, end, status and duration of a command. Works as a decorator too."""
    started: float = time.monotonic()
    status: str = "ok"
    logger.info(f"Run started: {command}")
    log_event("run_started", command=command)
    try:
        yield
    except SystemExit as exc:
        if exc.code not in (None, 0):
            status = "failed"
        raise
    except BaseException as exc:
        status = "failed" if isinstance(exc, Exception) else "interrupted"
        raise
    finally:
        duration: float = time.monotonic() - started
        logger.info(f"Run finished: {command}, status={status}, {duration:.0f} s")
        log_event("run_finished", command=command, status=status, duration_sec=round(duration, 1))
