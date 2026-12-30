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


def benchmark_summary(row):
    parts = []
    wall = row.get("wall_seconds")
    if wall and "user_seconds" in row and "system_seconds" in row:
        cores = (row["user_seconds"] + row["system_seconds"]) / wall
        parts.append(f"Avg CPU {cores:.2f} cores")
    if row.get("peak_rss_bytes"):
        parts.append(f"Peak RAM {size(row['peak_rss_bytes'])}")
    return " · ".join(parts)


def trial_text(row, chosen=None):
    """Use numeric diagnostics only. Older jobs may only have the raw sample."""
    sample = row.get("sample")
    if not isinstance(sample, dict) or not isinstance(sample.get("crf"), (float, int)):
        return None
    crf = sample["crf"]
    fields = [f"CRF {crf}"]
    mean, target = sample.get("vmaf"), row.get("target_vmaf")
    if isinstance(mean, (float, int)):
        fields.append(f"Mean VMAF {mean:.2f}" if target else f"VMAF {mean:.2f}")
    median = row.get("median_vmaf")
    if median is not None:
        fields.append(f"Median {median:.2f}")
    elif "median_vmaf" in row:
        fields.append("Median unavailable")
    rate, limit = row.get("predicted_video_kbps"), row.get("max_average_video_kbps")
    if rate is not None:
        fields.append(f"≈ {rate:,.0f} kbps video")
    if row.get("predicted_bytes") is not None:
        fields.append(f"{size(row['predicted_bytes'])} estimated total")
    elif isinstance(sample.get("predicted_encode_size"), (float, int)):
        fields.append(f"{size(sample['predicted_encode_size'])} estimated video")
    savings, minimum = row.get("savings_percent"), row.get("min_savings")
    if savings is not None:
        fields.append(f"{abs(savings):.1f}% {'smaller' if savings >= 0 else 'larger'}")
    if sample.get("from_cache"):
        fields.append("(cached)" if target else "cached")

    missed = []
    if target and mean is not None and mean < target:
        missed.append(f"Below VMAF {target:g}")
    percent, maximum = sample.get("predicted_encode_percent"), row.get("max_encoded_percent")
    if maximum and percent is not None and percent > maximum:
        missed.append(f"Sample {percent:.2f}% exceeds {maximum:g}%")
    if minimum is not None and savings is not None and savings < minimum:
        missed.append(f"Below {minimum:g}% savings")
    if limit and rate is not None and rate > limit:
        missed.append(f"Over {limit:,} kbps")
    if not missed and target and isinstance(chosen, (int, float)):
        fields.append("Chosen by ab-av1" if chosen == crf else f"ab-av1 chose CRF {chosen}")
    return " · ".join(fields + missed)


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


def command_message(tool, code, benchmark):
    summary = benchmark_summary(benchmark)
    if not summary:
        return f"{tool} exited with code {code}"
    name = (_job.get() or {}).get("stage", "run")
    label = "passthrough" if name == "copy" else name
    return f"FFmpeg {label} finished · {summary}"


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
            or "wall_seconds" in record.fields
        )
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(
        level=min(logging.INFO, console.level), handlers=[console, daily], force=True
    )
    return directory
