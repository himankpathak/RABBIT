"""Optional grain hint from native-resolution pairs of luma frames."""

import logging
import statistics
import subprocess
from pathlib import Path

from . import media
from .history import event

WIDTH, HEIGHT = 320, 192
BLOCK = 8


def score_pair(data, cfg):
    """Median frame difference in flat, stable blocks. None means insufficient evidence."""
    size = WIDTH * HEIGHT
    if len(data) != size * 2:
        return None
    scores = []
    for y in range(0, HEIGHT, BLOCK):
        for x in range(0, WIDTH, BLOCK):
            start = y * WIDTH + x
            blocks = [
                b"".join(data[i : i + BLOCK] for i in range(offset, offset + BLOCK * WIDTH, WIDTH))
                for offset in (start, start + size)
            ]
            a, b = blocks
            means = [sum(block) / len(block) for block in blocks]
            if not 16 < means[0] < 239 or abs(means[1] - means[0]) > cfg["max_drift"]:
                continue
            if any(max(block) - min(block) > cfg["max_range"] for block in blocks):
                continue
            scores.append(sum(abs(i - j) for i, j in zip(a, b)) / len(a))
    if len(scores) < cfg["min_blocks"]:
        return None
    return round(statistics.median(scores), 3)


def suggest(path, info, config, temp, metrics):
    """A hint only. Motion, camera noise and compression can look like film grain."""
    cfg = config["grain_detection"]
    seconds = media.duration(info)
    scores = []
    target = Path(temp) / "pair.gray"
    for fraction in cfg["positions"]:
        try:
            media.run(
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-ss",
                str(seconds * fraction),
                "-i",
                path,
                "-map",
                "0:v:0",
                "-frames:v",
                "2",
                "-vf",
                f"crop={WIDTH}:{HEIGHT},format=gray",
                "-f",
                "rawvideo",
                "-y",
                target,
                timeout=config["media"]["probe_timeout"],
            )
            scores.append(score_pair(target.read_bytes(), cfg))
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            event("grain_probe_failed", "Grain check unavailable: %s", exc, level=logging.WARNING)
            scores.append(None)
    hits = sum(s is not None and s >= cfg["threshold"] for s in scores)
    if hits >= cfg["min_hits"]:
        suggestion = "grain"
    elif sum(s is not None and s < cfg["threshold"] for s in scores) >= cfg["min_hits"]:
        suggestion = "live"
    else:
        suggestion = "unknown"
    metrics["grain_scores"] = scores
    event(
        "grain_hint",
        "Grain scores %s, suggestion %s (%s)",
        scores,
        suggestion,
        cfg["mode"],
        scores=scores,
        suggestion=suggestion,
        mode=cfg["mode"],
    )
    return suggestion
