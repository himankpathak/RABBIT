"""Local FFmpeg operations and conservative MP4 validation."""

import json
import logging
import math
import os
import re
import selectors
import signal
import subprocess
import tempfile
import threading
from contextlib import contextmanager, suppress
from fractions import Fraction
from typing import NamedTuple

from . import monitor
from .history import command_message, event

log = logging.getLogger(__name__)

# FFmpeg writes -benchmark at info level. Keep progress on stdout and diagnostics on stderr.
FFMPEG_PROGRESS = (
    "ffmpeg", "-nostdin", "-hide_banner", "-v", "level+info", "-benchmark",
    "-xerror", "-nostats", "-progress", "pipe:1",
)


class Review(Exception):
    """Manual input required. Never silently drop tracks."""


def ffmpeg_benchmark(stderr):
    fields = {}
    times = re.search(
        r"^\[info\] bench: utime=(\d+\.\d+)s stime=(\d+\.\d+)s rtime=(\d+\.\d+)s$",
        stderr, re.MULTILINE,
    )
    if times:
        fields.update(
            user_seconds=float(times[1]),
            system_seconds=float(times[2]),
            wall_seconds=float(times[3]),
        )
    peak = re.search(r"^\[info\] bench: maxrss=(\d+)(?:KiB|kB)$", stderr, re.MULTILINE)
    if peak and (kib := int(peak[1])):
        fields["peak_rss_bytes"] = kib * 1024
    return fields


def run_mux(args):
    # Drain FFmpeg's machine-readable progress as it arrives. A separate file
    # for diagnostics avoids blocking on a full stderr pipe.
    monitor.update(out_seconds=0, encode_fps=None, speed=None)
    with (
        tempfile.TemporaryFile() as errors,
        tool_process(args, stderr=errors) as proc,
    ):
        values = {}
        for line in stdout_lines(proc):
            key, _, value = line.decode(errors="replace").strip().partition("=")
            values[key] = value
            if key == "progress":
                try:
                    seconds = int(values["out_time_us"]) / 1e6
                    monitor.update(
                        out_seconds=max(0, seconds),
                        encode_fps=values.get("fps"),
                        speed=values.get("speed"),
                    )
                except ValueError, KeyError:
                    pass
                values.clear()
        code = proc.wait()
        errors.seek(0)
        # Exclude input metadata from diagnostics and encoder option error checks.
        stderr = b"".join(
            line for line in errors
            if not line.startswith(b"[info] ") or line.startswith(b"[info] bench:")
        )
        return subprocess.CompletedProcess(args, code, "", stderr.decode(errors="replace"))


@contextmanager
def tool_process(args, *, group=False, stderr=subprocess.PIPE):
    """Keep ab-av1 and its FFmpeg children together when stopping a search."""
    monitor.check_interrupted()

    def shutdown(signum, frame):
        raise SystemExit(128 + signum)

    with subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=stderr, process_group=0 if group else None
    ) as proc:
        # A separate process group no longer receives the launcher's worker SIGTERM.
        forward = group and threading.current_thread() is threading.main_thread()
        if forward:
            previous = signal.signal(signal.SIGTERM, shutdown)
        try:
            yield proc
        except BaseException:
            if group:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
            raise
        finally:
            if forward:
                signal.signal(signal.SIGTERM, previous)


def read_pipes(proc, *, timeout=None, progress=None, group=False):
    """Check for Pause and Stop even while a tool is silent."""
    with selectors.DefaultSelector() as selector:
        for name in ("stdout", "stderr"):
            if pipe := getattr(proc, name):
                selector.register(pipe, selectors.EVENT_READ, name)
        started = last_output = last_check = monitor.active_clock()
        while True:
            if selector.get_map():
                ready = selector.select(timeout=0.5)
            else:
                try:
                    proc.wait(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    ready = []
            now = monitor.active_clock()
            if timeout is not None and now - started >= timeout:
                raise subprocess.TimeoutExpired(proc.args, timeout)
            if now - last_check >= 0.5:
                monitor.check_interrupted(proc, group=group)
                last_check = now
            if ready:
                last_output = now
            elif progress and now - last_output >= 30:
                progress(None, "")
                last_output = now
            for key, _ in ready:
                name = key.data
                chunk = key.fileobj.read1(65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                yield name, chunk


def stdout_lines(proc):
    tail = b""
    for _, chunk in read_pipes(proc):
        lines = (tail + chunk).split(b"\n")
        tail = lines.pop()
        yield from lines
    if tail:
        yield tail


def stream_command(args, progress, timeout=None):
    group = progress is not None and os.name == "posix"
    with tool_process(args, group=group) as proc:
        output = {"stdout": bytearray(), "stderr": bytearray()}
        tails = {"stdout": b"", "stderr": b""}
        for name, chunk in read_pipes(proc, progress=progress, timeout=timeout, group=group):
            output[name].extend(chunk)
            if progress:
                lines = (tails[name] + chunk).split(b"\n")
                tails[name] = lines.pop() if chunk else b""
                for line in lines:
                    if line:
                        progress(name, line.decode(errors="replace").strip())
        return subprocess.CompletedProcess(
            args, proc.returncode, *(data.decode(errors="replace") for data in output.values())
        )


def execute(args, timeout=None, *, progress=None):
    started = monitor.active_clock()
    event("command", "Starting %s", args[0], command=args, timeout_seconds=timeout)
    benchmark = {}
    if "-progress" in args:
        result = run_mux(args)
        if not result.returncode:
            benchmark = ffmpeg_benchmark(result.stderr)
    else:
        result = stream_command(args, progress, timeout)
    monitor.check_interrupted()
    event(
        "command_exit",
        command_message(args[0], result.returncode, benchmark),
        tool=args[0],
        exit_code=result.returncode,
        seconds=round(monitor.active_clock() - started, 3),
        stderr=result.stderr if result.returncode or log.isEnabledFor(logging.DEBUG) else None,
        **benchmark,
    )
    return result


def run(*args, timeout=None):
    result = execute(args, timeout)
    if result.returncode or "Error parsing option" in result.stderr:
        raise RuntimeError(f"{args[0]} failed ({result.returncode}) {result.stderr[-1500:]}")
    return result.stdout


def check_tools(enabled, pixel_format="yuv420p10le"):
    versions = {tool: run(tool, "-version").splitlines()[0] for tool in ("ffprobe", "ffmpeg")}
    if enabled:
        versions["ab-av1"] = run("ab-av1", "--version").strip()
        # Both forks are named libsvtav1 in FFmpeg. Verify actual tune support
        # before accepting jobs so a wrong build cannot quarantine the inbox.
        for tune, label in [(0, "VQ"), (6, "Film Grain")]:
            test = execute(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=size=320x192:rate=24",
                    "-frames:v",
                    "1",
                    "-c:v",
                    "libsvtav1",
                    "-preset",
                    "2",
                    "-pix_fmt",
                    pixel_format,
                    "-svtav1-params",
                    f"tune={tune}",
                    "-f",
                    "null",
                    "-",
                ],
                timeout=30,
            )
            version = next(
                (
                    line.split("Encoder Lib", 1)[1].strip()
                    for line in test.stderr.splitlines()
                    if "SVT-AV1-HDR Encoder Lib" in line
                ),
                None,
            )
            if not version or test.returncode or f"/ {label} /" not in test.stderr:
                raise RuntimeError(
                    f"FFmpeg with SVT-AV1-HDR {label} required. Rebuild the image. {test.stderr[-500:]}"
                )
            versions["svt-av1-hdr"] = version
    event("versions", "%s", " | ".join(versions.values()), versions=versions)
    if enabled:
        for option, feature in [("-encoders", "libsvtav1"), ("-filters", "libvmaf")]:
            if feature not in run("ffmpeg", "-hide_banner", option):
                raise RuntimeError(f"FFmpeg requires {feature}")
        if "--stdout-format" not in run("ab-av1", "crf-search", "--help"):
            raise RuntimeError("Install ab-av1 0.12.0 with JSON support")
    return versions


def probe(path, cfg):
    return json.loads(
        run(
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-show_chapters",
            "-of",
            "json",
            path,
            timeout=cfg["probe_timeout"],
        )
    )


def duration(info):
    seconds = float(info["format"].get("duration", 0))
    if not math.isfinite(seconds) or seconds <= 0:
        raise Review("Missing usable duration")
    return seconds


def main_video(info):
    videos = [s for s in info["streams"] if s["codec_type"] == "video"]
    if len(videos) != 1 or videos[0].get("disposition", {}).get("attached_pic"):
        raise Review("Expected one video without cover art")
    v = videos[0]
    if (
        v.get("color_transfer") in ("smpte2084", "arib-std-b67")
        or v.get("color_primaries") == "bt2020"
        or v.get("color_space") in ("bt2020nc", "bt2020c")
        or any(
            k in str(v.get("side_data_list", [])).lower()
            for k in ("dovi", "mastering display", "content light", "hdr")
        )
    ):
        raise Review("HDR or wide gamut requires review")
    for s in info["streams"]:
        if s["codec_type"] in ("video", "audio"):
            continue
        if s.get("codec_name") == "mov_text":
            continue
        if s.get("codec_tag_string") == "text" and info.get("chapters"):
            continue  # MP4 chapter data is recreated by the muxer
        raise Review(f"Check MP4 compatibility of {s.get('codec_name', s['codec_type'])}")
    return v


def fps(v):
    try:
        return float(Fraction(v.get("avg_frame_rate", "0/1")))
    except ValueError, ZeroDivisionError:
        return 0


def stream_rate(stream, *, allow_tags=True):
    # BPS tags can describe the original stream after a transcode.
    tags = stream.get("tags", {}) if allow_tags else {}
    for value in (stream.get("bit_rate"), tags.get("BPS"), tags.get("BPS-eng")):
        if str(value).isdigit() and int(value) > 0:
            return int(value)
    return None


def video_kbps(video_bytes, seconds):
    """Decimal kilobits per second for the primary video track alone."""
    return video_bytes * 8 / (1000 * seconds)


def packet_bytes(path):
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "V:0",
        "-show_packets",
        "-show_entries",
        "packet=size",
        "-of",
        "default=nw=1:nk=1",
        path,
    ]
    event("command", "Scanning video packets", command=cmd)
    with (
        tempfile.TemporaryFile() as errors,
        tool_process(cmd, stderr=errors) as proc,
    ):
        size = sum(int(line) for line in stdout_lines(proc) if line.strip().isdigit())
        if proc.wait() or not size:
            errors.seek(0)
            raise RuntimeError(
                f"Could not measure video packets ({proc.returncode}): {errors.read().decode(errors='replace')}"
            )
        return size


def video_seconds(video, info):
    try:
        seconds = float(video.get("duration") or 0)
    except ValueError:
        return duration(info)
    return seconds if math.isfinite(seconds) and seconds > 0 else duration(info)


def budget(path, info, v, cfg):
    """Return video kbps and bytes to retain, excluding the main video."""
    total = int(info["format"]["size"])
    seconds = video_seconds(v, info)
    rate = stream_rate(v)
    if not rate and cfg["packet_scan"]:
        size = packet_bytes(path)
        rate = size * 8 / seconds
    if rate and 0 < rate * seconds / 8 <= total:
        return rate / 1000, total - rate * seconds / 8
    others = [s for s in info["streams"] if s != v]
    known = sum(
        (stream_rate(s) or 0) * float(s.get("duration") or duration(info)) / 8 for s in others
    )
    reserve = known + total * cfg["overhead_percent"] / 100
    if any(not stream_rate(s) for s in others):
        reserve = max(reserve, total * cfg["unknown_track_reserve_percent"] / 100)
        log.warning("Unknown track sizes, assuming %.1f%% retained", reserve * 100 / total)
    return None, reserve


class Scale(NamedTuple):
    width: int
    height: int

    @property
    def filter(self):
        return f"scale={self.width}:{self.height}:flags=lanczos"


def plan_scale(video, encode):
    """Fit UHD, DCI and cropped 4K within Full HD using even 4:2:0 dimensions."""
    if not encode.get("downscale_4k_to_1080p", False):
        return None
    width, height = video["width"], video["height"]
    short, long = sorted((width, height))
    if not 3840 <= long <= 4096 or short > 2160:
        return None
    # FFmpeg applies display rotation before user filters. The scale filter
    # adjusts sample aspect ratio to preserve the display ratio after rounding.
    rotation = next(
        (data["rotation"] for data in video.get("side_data_list", []) if "rotation" in data),
        0,
    )
    if rotation % 90:
        raise Review("Non-right-angle rotation requires manual scaling")
    portrait = (height > width) != bool(rotation % 180)
    short_out = 2 * round(short * 960 / long)
    if short_out < 2:
        raise Review("Invalid 4K aspect ratio")
    return Scale(short_out, 1920) if portrait else Scale(1920, short_out)


def keyframes(info, e):
    """Mirror ab-av1 0.12.0's automatic keyint and scd when encoding directly."""
    if "keyint" in e:
        return e["keyint"]
    if duration(info) >= 180:
        video = main_video(info)
        rate = fps(video)
        if rate <= 0:
            rate = fps({"avg_frame_rate": video.get("r_frame_rate", "0/1")})
        if rate > 0:
            return int(rate * 10 + 0.5)
    return None


def svt_params(encode):
    """Use identical rate control and tune for the samples and the full encode."""
    params = [f"tune={encode['tune']}"]
    if limit := encode.get("max_video_kbps"):
        params.append(f"mbr={limit}")
    return params


def mux(src, dst, info, config, crf, *, scale=None):
    e, m = config["encode"], config["media"]
    args = [
        *FFMPEG_PROGRESS,
        "-n",
        "-i",
        src,
        "-map",
        "0",
        "-c",
        "copy",
        "-map_chapters",
        "0",
    ]
    if crf is not None:
        if scale:
            args += ["-filter:v:0", scale.filter]
        interval = keyframes(info, e)
        if interval is not None:
            args += ["-g", str(interval)]
        params = [f"scd={int(interval is not None)}", f"crf={crf}", *svt_params(e)]
        args += [
            "-c:v:0",
            "libsvtav1",
            "-preset",
            str(e["preset"]),
            "-pix_fmt",
            e["pixel_format"],
            "-svtav1-params",
            ":".join(params),
        ]
    for key in m["remove_tags"]:
        for scope in ["", ":s"] + [f":c:{i}" for i in range(len(info["chapters"]))]:
            # Empty title removes the QuickTime chapter track but leaves its reference.
            blank = " " if key == "title" and scope.startswith(":c:") else ""
            args += ["-metadata" + scope, key + "=" + blank]
    try:
        run(*args, "-movflags", "+faststart", dst)
    except RuntimeError as exc:
        if "not currently supported in container" in str(
            exc
        ) or "Could not find tag for codec" in str(exc):
            raise Review(f"MP4 incompatible track: {exc}") from exc
        raise


def validate(path, original, cfg, encoded, *, expected_pixel_format=None, scale=None):
    out = probe(path, cfg)
    if abs(duration(out) - duration(original)) > cfg["duration_tolerance_seconds"]:
        raise Review("Output duration changed")
    if len(out["chapters"]) != len(original["chapters"]):
        raise Review("Chapter count changed")
    for scope in [out["format"], *out["streams"], *out["chapters"]]:
        for key, value in scope.get("tags", {}).items():
            if key.lower() in cfg["remove_tags"] and str(value).strip():
                raise Review(f"Unwanted metadata remains: {key}")
    for kind in ("video", "audio", "subtitle"):
        before, after = [
            [s for s in p["streams"] if s["codec_type"] == kind] for p in (original, out)
        ]
        if len(before) != len(after):
            raise Review(f"{kind} track count changed")
        for src, dst in zip(before, after):
            expected = "av1" if encoded and kind == "video" else src["codec_name"]
            if dst["codec_name"] != expected:
                raise Review(f"Expected {expected} output")
            if (
                encoded
                and kind == "video"
                and expected_pixel_format
                and dst.get("pix_fmt") != expected_pixel_format
            ):
                raise Review(f"Expected {expected_pixel_format} output, got {dst.get('pix_fmt')}")
            if kind == "video":
                expected_size = scale if encoded and scale else (src["width"], src["height"])
                actual_size = (dst["width"], dst["height"])
                if actual_size != expected_size:
                    raise Review(f"Expected video dimensions {expected_size}, got {actual_size}")
            for key in ("channels", "sample_rate"):
                if src.get(key) != dst.get(key):
                    raise Review(f"{key} changed")
            lang = src.get("tags", {}).get("language")
            if lang and lang != "und" and lang != dst.get("tags", {}).get("language"):
                raise Review("Track language changed")
            if (
                "duration" in src
                and "duration" in dst
                and (
                    abs(float(src["duration"]) - float(dst["duration"]))
                    > cfg["duration_tolerance_seconds"]
                )
            ):
                raise Review(f"{kind} duration changed")
    if cfg["verify_decode"]:
        monitor.update(checking_decode=True, out_seconds=0, speed=None, encode_fps=None)
        run(
            *FFMPEG_PROGRESS,
            "-i",
            path,
            "-map",
            "0:v",
            "-map",
            "0:a?",
            "-f",
            "null",
            "-",
        )
        monitor.update(checking_decode=False, speed=None, encode_fps=None)
    return out
