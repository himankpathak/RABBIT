"""UTC daily logs. Keep console output readable and file events searchable."""

import json
import logging
import sys
import traceback
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

_job = ContextVar("job", default=None)


def duration(seconds):
    seconds = max(0, int(seconds or 0))
    hours, minutes = divmod(seconds // 60, 60)
    if hours:
        return f"{hours}h {minutes:02}m"
    return f"{minutes}m {seconds % 60:02}s" if minutes else f"{seconds}s"


def size(n):
    if n is None:
        return "N/A"
    for scale, unit, digits in ((1e12, "TB", 2), (1e9, "GB", 2), (1e6, "MB", 1), (1e3, "KB", 1)):
        if abs(n) >= scale:
            return f"{n / scale:.{digits}f} {unit}"
    return f"{n} B"


@contextmanager
def job_context(**fields):
    token = _job.set(fields)
    try:
        yield fields
    finally:
        _job.reset(token)


def set_profile(name):
    job = _job.get()
    if job is not None:
        job["profile"] = name


def stage(name):
    job = _job.get()
    if job is not None:
        job["stage"] = name


def event(name, message, *args, level=logging.INFO, exc_info=False, **fields):
    logging.getLogger("encoder").log(
        level, message, *args, exc_info=exc_info, extra={"event": name, "fields": fields}
    )


class DailyLog(logging.Handler):
    def __init__(self, directory, days, dry_run):
        super().__init__()
        if not 1 <= days <= 36500:
            raise ValueError("retention_days must be between 1 and 36500")
        self.directory = directory
        self.days = days
        self.run_id = uuid.uuid4().hex
        self.dry_run = dry_run
        self.last_cleanup = None
        directory.mkdir(parents=True, exist_ok=True)
        # Detect permission problems before starting a potentially long encode.
        with self.path(datetime.now(UTC).date()).open("ab"):
            pass

    def path(self, day):
        return self.directory / f"encoder-{day.isoformat()}.jsonl"

    def prune(self, today):
        cutoff = today - timedelta(days=self.days - 1)
        for path in self.directory.glob("encoder-????-??-??.jsonl"):
            try:
                day = date.fromisoformat(path.stem.removeprefix("encoder-"))
            except ValueError:
                continue
            if day < cutoff and path == self.path(day) and path.is_file():
                path.unlink(missing_ok=True)

    def emit(self, record):
        try:
            now = datetime.fromtimestamp(record.created, UTC)
            entry = {
                "timestamp": now.isoformat(timespec="milliseconds"),
                "run_id": self.run_id,
                "dry_run": self.dry_run,
                "level": record.levelname,
                "component": record.name,
                "event": getattr(record, "event", "log"),
                "message": record.getMessage(),
                **(_job.get() or {}),
                **getattr(record, "fields", {}),
            }
            if record.exc_info:
                entry["traceback"] = "".join(traceback.format_exception(*record.exc_info))
            # One append per event so a concurrent dry run never renames a live log.
            line = json.dumps(entry, default=str, ensure_ascii=False) + "\n"
            with self.path(now.date()).open("ab") as stream:
                stream.write(line.encode("utf-8", errors="backslashreplace"))
            if self.last_cleanup != now.date():
                self.last_cleanup = now.date()
                self.prune(now.date())
        except (OSError, ValueError, TypeError) as exc:
            # An unavailable log disk must not invalidate an already published file.
            print(f"Cannot update encoder log in {self.directory}: {exc}", file=sys.stderr)


def configure(watch, state, dry_run):
    directory = (state / Path(watch["log_dir"])).resolve()
    daily = DailyLog(directory, watch["retention_days"], dry_run)
    console = logging.StreamHandler()
    console.setLevel(watch["log_level"].upper())
    if console.level > logging.DEBUG:
        console.addFilter(
            lambda record: getattr(record, "event", "") not in {"command", "command_exit"}
        )
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(
        level=min(logging.INFO, console.level), handlers=[console, daily], force=True
    )
    return directory
