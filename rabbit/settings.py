"""Shared settings for the RABBIT worker and dashboard."""

import logging
import math
import os
import stat
import tempfile
import tomllib
from pathlib import Path

DEFAULTS = Path(__file__).resolve().parents[1] / "config.toml"
LOCAL = "config.local.toml"
EXAMPLE = DEFAULTS.with_name("config.local.example.toml")


def _merge(base, overrides, section=""):
    """Merge tables recursively. Lists are replaced as a unit."""
    for name, value in overrides.items():
        key = f"{section}.{name}" if section else name
        if key == "dashboard.overview_history_size":
            continue  # Older overrides may still set the removed Recent jobs list size.
        if name in base:
            expected = type(base[name])
        elif section == "watch.folders":
            expected = str  # Folder names are user-defined.
        elif key == "encode.keyint" or (
            section.startswith("profiles.") and name in ("preset", "tune")
        ):
            expected = int
        else:
            raise ValueError(f"Unknown setting in config.local.toml: {key}")

        if type(value) is not expected and not (
            expected is float and type(value) is int
        ):
            raise ValueError(
                f"Invalid setting in config.local.toml: {key} expects {expected.__name__}"
            )
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{key} must be a finite number")
        if isinstance(value, str) and "\0" in value:
            raise ValueError(f"{key} cannot contain a null character")
        if expected is dict:
            _merge(base[name], value, key)
        else:
            base[name] = value


def read_local(state):
    """Prefer persistent overrides. Older installations mounted the file beside config.toml."""
    for path in (state / LOCAL, DEFAULTS.with_name(LOCAL)):
        try:
            if path.is_symlink():
                raise ValueError(f"Expected a regular file at {path}")
            return path.read_bytes()
        except FileNotFoundError:
            continue
    return None


def create_example(state):
    if (state / LOCAL).exists() or DEFAULTS.with_name(LOCAL).exists():
        return
    sample = EXAMPLE.read_bytes()
    try:
        with (state / LOCAL).open("xb") as stream:
            stream.write(sample)
    except FileExistsError:
        pass


def parse_local(data):
    try:
        return tomllib.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Invalid {LOCAL}: {exc}") from exc


def _retention_alias(config):
    watch = config.get("watch")
    if not isinstance(watch, dict) or "log_retention_days" not in watch:
        return config
    if "retention_days" in watch:
        raise ValueError("Use only watch.retention_days and remove log_retention_days")
    watch = watch.copy()
    watch["retention_days"] = watch.pop("log_retention_days")
    return {**config, "watch": watch}


def load(path=None, *, overrides=None):
    """An explicit --config selects a standalone file, isolated from local overrides."""
    with (path or DEFAULTS).open("rb") as stream:
        config = _retention_alias(tomllib.load(stream))
    if path is None:
        state = Path(os.getenv("STATE_DIR", config["watch"]["state_dir"]))
        if overrides is None:
            data = read_local(state)
            overrides = parse_local(data) if data is not None else {}
        _merge(config, _retention_alias(overrides))
        # Keep older baseline-only overrides valid when inheriting the default retry list.
        if "bitrate_vmaf_targets" not in overrides.get("encode", {}):
            encode = config["encode"]
            encode["bitrate_vmaf_targets"] = [
                score
                for score in encode.get("bitrate_vmaf_targets", [])
                if score < encode["baseline_vmaf"]
            ]

    watch = config["watch"]
    watch.setdefault("log_dir", "logs")
    watch.setdefault("retention_days", 90)
    if "LOG_RETENTION_DAYS" in os.environ and "RETENTION_DAYS" not in os.environ:
        watch["retention_days"] = int(os.environ["LOG_RETENTION_DAYS"])
    watch.setdefault("error_dir", "/errors")
    for key, value in watch.items():
        if key.upper() in os.environ and type(value) in (int, str):
            watch[key] = type(value)(os.environ[key.upper()])
    # A separate output mount takes precedence over the library's output folder.
    if watch["output_dir"] == "/output" and not Path("/output").exists():
        watch["output_dir"] = str(Path(watch["watch_dir"]) / "output")
    return config


def validate(config):
    """Use the same checks at worker startup and before accepting an upload."""
    w, e = config["watch"], config["encode"]
    if not isinstance(e.setdefault("downscale_4k_to_1080p", False), bool):
        raise TypeError("downscale_4k_to_1080p must be true or false")
    if e["pixel_format"] not in ("yuv420p", "yuv420p10le"):
        raise ValueError(
            "encode.pixel_format must be yuv420p (8-bit) or yuv420p10le (10-bit)"
        )
    if not isinstance(w.setdefault("recursive", False), bool):
        raise TypeError("watch.recursive must be true or false")
    for folder, name in w.get("folders", {}).items():
        if (
            not folder
            or "\0" in folder
            or folder.startswith(".")
            or "/" in folder
            or "\\" in folder
            or name not in config["profiles"]
        ):
            raise ValueError("Invalid profile folder mapping")
    if "keyint" in e and (type(e["keyint"]) is not int or e["keyint"] < 1):
        raise ValueError("keyint must be a positive frame count or omitted")
    detection = config.get("grain_detection", {})
    mode = detection.get("mode", "off")
    if mode not in ("off", "suggest", "auto"):
        raise ValueError("Unknown grain detection mode")
    if mode != "off":
        positions = detection["positions"]
        if (
            not 1 <= detection["min_hits"] <= len(positions)
            or not all(type(f) in (float, int) and 0 < f < 1 for f in positions)
            or len(set(positions)) != len(positions)
            or detection["min_blocks"] < 1
            or detection["threshold"] <= 0
            or (mode == "auto" and "grain" not in config["profiles"])
        ):
            raise ValueError("Invalid grain detection settings")
    if e["profile"] not in config["profiles"] or e["quality"] not in (
        "unknown",
        "clean",
        "degraded",
    ):
        raise ValueError("Invalid profile or quality")
    if (
        w["settle_time"] < 0
        or min(w["poll_interval"], w["max_attempts"], w["retry_seconds"]) <= 0
    ):
        raise ValueError("Invalid watch settings")
    if not 0 <= e["min_savings"] <= 100 or not 0 < e["baseline_vmaf"] <= 100:
        raise ValueError("Invalid savings or VMAF threshold")
    limit = e.get("max_video_kbps", 0)
    if type(limit) is not int or not 0 <= limit <= 100_000:
        raise ValueError("max_video_kbps must be an integer from 0 to 100000")
    for key in ("min_input_video_kbps", "max_average_video_kbps"):
        rate = e.get(key, 0)
        if type(rate) is not int or rate < 0:
            raise ValueError(f"{key} must be a nonnegative integer")
    previous = e["baseline_vmaf"]
    for target in e.get("bitrate_vmaf_targets", []):
        if type(target) not in (int, float) or not 0 < target < previous:
            raise ValueError(
                "bitrate_vmaf_targets must decrease from baseline_vmaf and stay above 0"
            )
        previous = target
    if e["min_samples"] < 1 or e["max_encoded_percent"] <= 0:
        raise ValueError("min_samples and max_encoded_percent must be positive")
    if type(w["retention_days"]) is not int or not 1 <= w["retention_days"] <= 36500:
        raise ValueError("retention_days must be between 1 and 36500")
    if w["log_level"].upper() not in logging.getLevelNamesMapping():
        raise ValueError("Invalid log_level")
    for key, values in (
        ("extensions", w["extensions"]),
        ("codecs", e["codecs"]),
        ("remove_tags", config["media"]["remove_tags"]),
    ):
        if not all(isinstance(v, str) and v and "\0" not in v for v in values):
            raise ValueError(f"{key} must contain nonempty strings")
    if not all(
        isinstance(row, list)
        and len(row) == 2
        and all(type(n) in (int, float) and 0 <= n <= 100 for n in row)
        for row in e["candidates"]
    ):
        raise ValueError("Each candidate needs a savings percentage and a VMAF score")
    for profile in config["profiles"].values():
        for codec in ("h264", "hevc"):
            row = profile[codec]
            if len(row) != 5 or not all(
                type(n) in (float, int) and math.isfinite(n) for n in row
            ):
                raise ValueError(f"Expected five numbers in the {codec} profile limits")


def checked_local(data, current):
    """Build a complete snapshot without moving any open databases or mounts."""
    if not data.strip():
        raise ValueError("Choose a nonempty TOML file.")
    overrides = parse_local(data)
    candidate = load(overrides=overrides)
    for key in ("watch_dir", "output_dir", "error_dir", "state_dir", "log_dir"):
        desired = overrides.get("watch", {}).get(key, candidate["watch"][key])
        if (
            desired != current["watch"][key]
            or candidate["watch"][key] != current["watch"][key]
        ):
            raise ValueError(f"Change {key} on the server, outside the dashboard.")
    validate(candidate)
    return candidate


class LocalChanges:
    """Only parse the persistent TOML when a save or an external edit changes it."""

    revision = None

    def read(self, state, current):
        path = state / LOCAL
        try:
            info = path.lstat()
            revision = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
            if self.revision == revision:
                return None
            if not stat.S_ISREG(info.st_mode):
                self.revision = revision
                raise ValueError(f"Expected a regular file at {path}")
            data = path.read_bytes()
            self.revision = revision
            candidate = checked_local(data, current)
            if candidate != current:
                return candidate
        except FileNotFoundError:
            self.revision = None
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
            logging.getLogger(__name__).warning(
                "Keeping previous settings. Cannot reload %s: %s", LOCAL, exc
            )
        return None


def save_local(state, data, current):
    candidate = checked_local(data, current)
    previous = read_local(state)
    if previous is not None and previous != data:
        atomic_write(state / (LOCAL + ".bak"), previous)
    atomic_write(state / LOCAL, data)
    return candidate


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as stream:
        stream.write(data)
        stream.close()
        os.replace(stream.name, path)
