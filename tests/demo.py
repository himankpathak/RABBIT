"""Run a large isolated dashboard with uv run -m tests.demo. Login is demo / demo."""

import json
import os
import random
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from rabbit import library, media, monitor, web, worker

TITLES = (
    "Wild Coast",
    "Tiny Crab, Big Dreams",
    "Lanterns Over Kyoto",
    "Hidden Rivers",
    "A Walk Through São Paulo",
    "From the Glaciers to the Sea – A Journey Through the Patagonian Ice Fields",
    "Night Trains",
    "The Sleepy Corgi",
    "Tide Pools",
    "Alpine Rescue",
    "Orchard",
    "Bears & Bees",
    "The Last Ferry",
    "Café du Matin",
    "森林の朝",
    "Rooftop Cats",
    "Underwater Cities",
    "Blue Hour",
    "The Long Winter",
    "Rainforest at Dawn",
)
OUTCOMES = (
    "Encoded",
    "Passthrough",
    "Review",
    "Interrupted",
    "Failed",
    "Encoded",
    "Passthrough",
    "Encoded",
    "Encoded",
    "Encoded",
    "Encoded",
    "Passthrough",
    "Encoded",
    "Encoded",
    "Review",
    "Encoded",
    "Encoded",
    "Encoded",
    "Encoded",
    "Encoded",
)


def dataset():
    rng = random.Random(73)
    active = {
        "source": "Night Sky over Iceland.mkv",
        "trace_id": "preview",
        "stage": "encode",
        "source_codec": "h264",
        "height": 1080,
        "sample_vmaf": 97.31,
        "encode_bit_depth": 10,
        "crf": 33.25,
        "profile": "live",
        "preset": 4,
        "duration_seconds": 180,
        "speed": "1.0x",
        "encode_fps": "24.0",
        "input_bytes": 312000000,
        "predicted_bytes": 156000000,
        "video_kbps": 13600,
        "predicted_video_kbps": 6667,
    }
    queue, jobs, events = [], [], []

    def record(job, when, event, message, **fields):
        events.append(dict(job, event=event, message=message, timestamp=when.isoformat(), **fields))

    end = datetime.now(UTC) - timedelta(hours=3)
    for i in range(250):
        series = TITLES[i % len(TITLES)]
        episode = f"S01E{i // len(TITLES) + 1:02}"
        name = f"{series} {episode}"
        profile = ("live", "grain", "anime", "live")[i % 4]
        source = name + rng.choice((".mkv", ".mp4", ".mov"))
        dest = f"{series}/{name}.mp4"
        size = rng.randint(120, 18500) * 1_000_000
        if i >= 200:
            queue.append(
                {
                    "id": f"queue-{i - 200}",
                    "name": f"Series/{series}/{source}",
                    "destination": dest,
                    "profile": profile,
                    "bytes": size,
                }
            )
            continue

        trace = f"demo-{episode}-{i}"
        label = OUTCOMES[(i + i // 20) % 20]
        encoded = label == "Encoded"
        passthrough = label == "Passthrough"
        reason = {
            "Encoded": "Sample quality passed and estimated savings exceeded 20%.",
            "Passthrough": "The video was already in AV1.",
            "Review": "HDR input needs review. The original stays in the library.",
            "Interrupted": "Stopped and requeued during the CRF search.",
            "Failed": "FFprobe could not read the container after three attempts.",
        }[label]
        if encoded:
            parts = [
                ("probe", 2),
                ("search", rng.randint(30, 600)),
                ("encode", rng.randint(600, 16200)),
                ("validation", rng.randint(10, 240)),
            ]
            output = int(size * rng.uniform(0.28, 0.79))
        elif passthrough:
            parts = [
                ("probe", 1),
                ("copy", rng.randint(5, 170)),
                ("validation", rng.randint(5, 120)),
            ]
            output = size - rng.randint(-10000, 850000)
        elif label == "Interrupted":
            parts = [("probe", 2), ("search", rng.randint(30, 300))]
            output = None
        else:
            parts = [("probe", rng.randint(1, 12))]
            output = None
        seconds = sum(t for _, t in parts)
        start = end - timedelta(seconds=seconds)
        common = {
            "source": f"/library/Series/{series}/{source}",
            "trace_id": trace,
            "profile": profile,
            "input_bytes": size,
        }
        result = {
            **common,
            "timestamp": end.isoformat(),
            "destination": f"/output/{dest}",
            "action": "encode" if encoded else "copy" if passthrough else None,
            "source_codec": rng.choice(("h264", "hevc"))
            if encoded
            else "av1"
            if passthrough
            else "hevc",
            "crf": rng.randint(100, 155) / 4 if encoded else None,
            "sample_vmaf": round(rng.uniform(97, 99), 2) if encoded else None,
            "output_bytes": output,
            "saved_bytes": size - output if output else None,
            "elapsed_seconds": seconds,
            "reason": reason,
            "message": f"{label} · {source}",
            "event": "done" if output else label.lower(),
        }
        if output:
            # Model a 192 kbps audio track. Encoding time is separate from video duration.
            duration = round(size * 8 / (1000 * (8192 + i % 7 * 700)))
            retained = duration * 192_000 // 8
            result.update(
                duration_seconds=duration,
                video_kbps=media.video_kbps(size - retained, duration),
                estimated_retained_bytes=retained,
            )
            if encoded:
                result.update(
                    output_video_kbps=media.video_kbps(output - retained, duration),
                    predicted_video_kbps=media.video_kbps(int(output * 0.98) - retained, duration),
                )
        jobs.append({**result, "label": label})
        at = start
        record(common, at, "detected", f"Detected {source}")
        record(common, at, "started", f"Processing {source}")
        for stage, length in parts:
            if stage == "search":
                record(
                    common,
                    at,
                    "profile",
                    f"Profile {profile}",
                    preset=4,
                    tune=6 if profile == "grain" else 0,
                )
                record(common, at, "search", "Searching VMAF 97", target_vmaf=97)
            elif stage == "encode":
                crf, score = result["crf"], result["sample_vmaf"]
                for value, mean in ((crf + 3, 95.8), (crf, score)):
                    record(
                        common, at, "sample", f"CRF {value}", sample={"crf": value, "vmaf": mean}
                    )
                record(
                    common,
                    at,
                    "decision",
                    f"Encode at CRF {crf}",
                    action="encode",
                    crf=crf,
                    target_vmaf=97,
                    sample_vmaf=score,
                    predicted_bytes=int(output * 0.98),
                    predicted_encode_seconds=length * 0.97,
                    encode_bit_depth=10,
                )
            elif stage == "copy":
                record(common, at, "decision", reason, action="copy", reason=reason)
            at += timedelta(seconds=length)
            stage_name = "Passthrough" if stage == "copy" else stage
            benchmark = {}
            usage = {"encode": (6.4, 2340), "copy": (0.7, 48), "validation": (3.2, 310)}
            if stage in usage:
                cores, ram = usage[stage]
                benchmark = dict(
                    user_seconds=length * (cores - 0.1),
                    system_seconds=length * 0.1,
                    wall_seconds=length,
                    peak_rss_bytes=ram * 1_000_000,
                )
            record(
                common,
                at,
                "command_exit",
                f"{source} · {stage_name} · {web.duration(length)}",
                stage=stage,
                seconds=length,
                **benchmark,
            )
        if output:
            if encoded:
                record(
                    common,
                    at,
                    "bitrate_check",
                    "Checked AV1 video bitrate",
                    predicted_video_kbps=result["predicted_video_kbps"],
                    output_video_kbps=result["output_video_kbps"],
                )
            record(common, at, "published", f"Published {dest}", decode_checked=True)
        events.append(result)
        end = start - timedelta(minutes=rng.randint(5, 120))
    events.append(
        {
            "trace_id": active["trace_id"],
            "job_id": "current",
            "event": "started",
            "timestamp": datetime.now(UTC).isoformat(),
            "message": f"Encoding {active['source']}",
        }
    )
    return active, queue, jobs, sorted(events, key=lambda e: e["timestamp"])


def seed(state, db):
    active, queue, _, events = dataset()
    if os.getenv("RABBIT_DEMO_DIR") == str(state):
        # Give history entries inert source files for the real retry checks.
        with closing(sqlite3.connect(state / "jobs.sqlite3")) as jobs:
            worker.init_database(jobs)
        for row in events:
            if row["event"] in ("done", "review", "failed", "interrupted"):
                source = state / row["source"].lstrip("/")
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text("Demo placeholder")
                row.update(
                    source=str(source),
                    job_id=library.job_id(source, worker.stamp(source), state / "output"),
                )
    monitor.sync(
        db,
        [
            (q["id"], q["name"], q["profile"], q["bytes"], q["destination"], i)
            for i, q in enumerate(queue)
        ],
    )
    logs = state / "logs"
    logs.mkdir(exist_ok=True)
    for row in events:
        with (logs / f"encoder-{row['timestamp'][:10]}.jsonl").open("a") as stream:
            print(json.dumps(row), file=stream)
    return active


def simulate(active, state):
    db = sqlite3.connect(state / "dashboard" / "queue.sqlite3")
    with db:
        db.execute("UPDATE queue SET position=position+1")
        db.execute(
            "INSERT INTO queue (id,name,profile,bytes,destination,position) VALUES(?,?,?,?,?,0)",
            ("current", "Films/" + active["source"], "live", active["input_bytes"], "Iceland.mp4"),
        )
    elapsed = 30
    while True:
        row = db.execute(
            "SELECT id,name,profile,bytes FROM queue ORDER BY position LIMIT 1"
        ).fetchone()
        if not row:
            time.sleep(1)
            continue
        key, name, profile, size = row
        claimed = monitor.claim(db, key, trace=active["trace_id"])
        if claimed is None:
            time.sleep(1)
            continue
        destination, override = claimed
        base = db.execute("SELECT output_base FROM queue WHERE id=?", (key,)).fetchone()[0]
        profile = override or profile
        preset = web.config["profiles"][profile].get("preset", web.config["encode"]["preset"])
        active.update(
            source=f"/library/{name}",
            destination=f"{base or '/output'}/{destination}",
            profile=profile,
            preset=preset,
            input_bytes=size,
            job_id=key,
        )
        started = time.time() - elapsed
        metrics = {}
        with monitor.running(active, metrics, db):
            while True:
                if monitor.stop_requested():
                    break
                elapsed = time.time() - started - metrics.get("paused_seconds", 0)
                if elapsed >= active["duration_seconds"]:
                    # Cycle finished samples so the demo always has a full queue.
                    with db:
                        db.execute(
                            "UPDATE queue SET position=(SELECT max(position)+1 FROM queue) WHERE id=?",
                            (key,),
                        )
                    break
                monitor.update(started=started, out_seconds=elapsed)
                time.sleep(0.5)
        monitor.release(db, key, keep=True)
        active["trace_id"] = uuid.uuid4().hex
        elapsed = 0


def create_app():
    """Initialize the disposable dashboard inside Granian's WSGI process."""
    state = Path(os.environ["RABBIT_DEMO_DIR"])
    web.STATE = state
    web.config["watch"].update(
        watch_dir=str(state / "library"),
        output_dir=str(state / "output"),
        error_dir=str(state / "errors"),
        state_dir=str(state / "dashboard"),
    )
    web.DASH = state / "dashboard"
    web.LOGS = state / "logs"
    web.app.config["SESSION_COOKIE_NAME"] = "rabbit_demo_session"
    web.USERNAME = "demo"
    web.PASSWORD = b"demo"
    return web.app


def main():
    with tempfile.TemporaryDirectory(prefix="rabbit-demo-") as folder:
        os.environ["RABBIT_DEMO_DIR"] = folder
        state = Path(folder)
        for name in ("library/Series", "library/Films", "library/Encoded", "output/TV"):
            (state / name).mkdir(parents=True)
        db, stop = monitor.start(state, lambda: 1)
        active = seed(state, db)
        db.close()
        threading.Thread(target=simulate, args=(active, state), daemon=True).start()
        try:
            web.serve("tests.demo:create_app", "127.0.0.1", factory=True)
        finally:
            stop.set()


if __name__ == "__main__":
    main()
