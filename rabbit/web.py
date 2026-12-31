"""Private LAN dashboard served by Granian."""

import hashlib
import hmac
import json
import os
import random
import secrets
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Flask, abort, g, redirect, render_template, request, session, url_for

from . import library, media, monitor, settings, timeline
from .history import benchmark_summary, duration, size

app = Flask(__name__)
# RABBIT runs a single web worker. Restarting it expires all sign-ins.
app.config.update(
    MAX_CONTENT_LENGTH=16384,
    SECRET_KEY=secrets.token_bytes(32),
    SESSION_COOKIE_NAME="rabbit_session",
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)
config = settings.load()
watch = config["watch"]
STATE = Path(watch["state_dir"]).resolve()
LOGS = STATE / watch["log_dir"]
DASH = STATE / "dashboard"
USERNAME = os.getenv("WEB_USERNAME") or "admin"
if ":" in USERNAME or not USERNAME.strip():
    raise ValueError("WEB_USERNAME must contain a name without a colon.")
PASSWORD = os.getenv("WEB_PASSWORD", "").encode()
try:
    TIMEZONE = ZoneInfo(os.getenv("TZ") or "UTC")
except (ValueError, ZoneInfoNotFoundError) as exc:
    raise ValueError("Set TZ to an IANA time zone such as Europe/Paris or UTC.") from exc
_cache = {}
_lock = threading.Lock()
_settings_lock = threading.Lock()
_changes = settings.LocalChanges()


@app.before_request
def require_login():
    if request.endpoint == "static":
        return
    if not PASSWORD:
        abort(503, "Set WEB_PASSWORD before starting the dashboard.")
    if request.endpoint == "login" or session.get("user") == USERNAME:
        return
    if request.endpoint == "home":
        return redirect(url_for("login", next=request.path))
    abort(401)


@app.before_request
def request_settings():
    global config
    if request.endpoint in ("login", "logout", "static"):
        return
    with _settings_lock:
        if "RABBIT_DEMO_DIR" not in os.environ:
            config = _changes.read(STATE, config) or config
        g.settings = config
    dashboard = g.settings["dashboard"]
    g.refresh = max(1, dashboard["refresh_seconds"])
    g.page_size = max(1, min(100, dashboard.get("page_size", 10)))


def valid_form():
    token = session.get("csrf")
    return token and hmac.compare_digest(token.encode(), request.form.get("csrf", "").encode())


@app.route("/login", methods=["GET", "POST"])
def login():
    target = request.args.get("next")
    if target not in ("/", "/queue", "/history", "/logs"):
        target = "/"
    if session.get("user") == USERNAME:
        return redirect(target, 303)
    error = None
    if request.method == "POST":
        if not valid_form():
            error = "This form expired. Please sign in again."
        elif request.form.get("username") == USERNAME and hmac.compare_digest(
            request.form.get("password", "").encode(), PASSWORD
        ):
            session.clear()
            session.update(user=USERNAME, csrf=secrets.token_urlsafe())
            return redirect(target, 303)
        else:
            error = "Incorrect username or password."
    session.setdefault("csrf", secrets.token_urlsafe())
    return render_template("login.html", error=error), 401 if error else 200


@app.post("/logout")
def logout():
    if not valid_form():
        abort(403)
    session.clear()
    return redirect(url_for("login"), 303)


@app.after_request
def private(response):
    response.headers.update(
        {
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        }
    )
    return response


@app.template_filter("localtime")
def localtime(value, fmt="%Y-%m-%d · %H:%M %Z"):
    """Convert stored UTC timestamps only for display, including older log entries."""
    if not isinstance(value, str):
        return "N/A"
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return "N/A"
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(TIMEZONE).strftime(fmt)


app.add_template_filter(duration)
app.add_template_filter(size)
app.add_template_filter(timeline.profile_name)
app.add_template_filter(timeline.log_message)


@app.template_filter("media_path")
def media_path(path):
    return library.display_path(path, g.settings["watch"])


@app.template_filter("filename")
def filename(path):
    return Path(path).name


def records(path):
    with path.open("rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError, UnicodeError:
                continue  # A concurrent append may still be in progress.
            if isinstance(row, dict) and not row.get("dry_run"):
                yield row


def history_revision(jobs):
    # Clear only the history that was present when the user opened the confirmation.
    return hashlib.sha256(json.dumps([j["trace_id"] for j in jobs]).encode()).hexdigest()


def logged_jobs(paths):
    """Cache terminal events only. Re-read a day when its log changes."""
    for old in _cache.keys() - set(paths):
        del _cache[old]
    jobs = []
    for path in paths:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        if path not in _cache or _cache[path][0] != stamp:
            rows = []
            for row in records(path):
                state = row.get("event")
                if state not in ("done", "review", "failed", "interrupted") or not row.get(
                    "trace_id"
                ):
                    continue
                row["label"] = (
                    ("Encoded" if row.get("action") == "encode" else "Passthrough")
                    if state == "done"
                    else state.title()
                )
                rows.append(row)
            _cache[path] = stamp, rows
        jobs.extend(reversed(_cache[path][1]))
    return jobs


def deleted_traces():
    try:
        return set(json.loads((DASH / "history-deletions.json").read_bytes()))
    except FileNotFoundError:
        return set()


def summaries(paths):
    with _lock:
        deleted = deleted_traces()
        return [job for job in logged_jobs(paths) if job["trace_id"] not in deleted]


def remove_history(paths, kind, key):
    # Keep the worker log and the completed-file registry intact.
    with _lock:
        jobs = logged_jobs(paths)
        deleted = deleted_traces()
        visible = [job for job in jobs if job["trace_id"] not in deleted]
        if kind == "all":
            if not visible or history_revision(visible) != key:
                raise ValueError("History changed. Refresh and try again.")
            deleted.update(job["trace_id"] for job in visible)
        elif any(job["trace_id"] == key for job in visible):
            deleted.add(key)
        else:
            raise ValueError("This entry has already left history.")
        deleted.intersection_update(job["trace_id"] for job in jobs)
        DASH.mkdir(exist_ok=True)
        settings.atomic_write(DASH / "history-deletions.json", json.dumps(sorted(deleted)).encode())


def events(paths, trace=None):
    rows = deque()
    for path in paths:
        day = deque(maxlen=None if trace else 200)
        for row in records(path):
            if trace is None or row.get("trace_id") == trace:
                day.append(row)
        rows.extendleft(reversed(day))
        if (not trace and len(rows) >= 200) or (
            trace and any(r.get("event") in ("detected", "retry") for r in day)
        ):
            break
    return list(rows) if trace else list(rows)[-200:]


def pagination(total, *, size, page=None):
    pages = max(1, (total + size - 1) // size)
    if page is None:
        page = pages if request.args.get("page") == "last" else request.args.get("page", 1, type=int)
    page = max(1, min(pages, page))
    offset = (page - 1) * size
    return {
        "page": page,
        "pages": pages,
        "total": total,
        "offset": offset,
        "first": offset + 1 if total else 0,
        "last": min(offset + size, total),
    }


def queue_page(view, online, current):
    size = g.page_size
    if view == "overview":
        size = max(1, min(20, g.settings["dashboard"].get("overview_queue_size", 5)))
    page = 1 if view == "overview" else None
    database = DASH / "queue.sqlite3"
    if not online or not database.exists():
        return [], pagination(0, size=size), None, current
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        control = (
            monitor.control_state(db)
            if db.execute("SELECT 1 FROM pragma_table_info('control') WHERE name='hold'").fetchone()
            else None
        )
        available = " FROM queue WHERE running=0 AND position>=0"
        total = db.execute("SELECT count(*)" + available).fetchone()[0]
        pager = pagination(total, size=size, page=page)
        rows = db.execute(
            "SELECT *" + available + " ORDER BY position LIMIT ? OFFSET ?", (size, pager["offset"])
        ).fetchall()
        rows = [
            dict(row, profile=library.default_profile(g.settings, row["name"]))
            if row["added"] else row
            for row in rows
        ]
        if control:
            trace = db.execute("SELECT active FROM control").fetchone()[0]
            if not trace or control in ("idle", "paused"):
                current = None
            elif not current or current.get("trace_id") != trace:
                # A claim can reach SQLite before the worker publishes its first heartbeat.
                running = db.execute("SELECT id, name FROM queue WHERE running=1").fetchone()
                current = {
                    "trace_id": trace,
                    "job_id": running["id"],
                    "source": f"/library/{running['name']}",
                    "stage": "starting",
                }
        return rows, pager, control, current


def log_paths():
    return sorted(LOGS.glob("encoder-????-??-??.jsonl"), reverse=True)


def live_data(view):
    try:
        status = json.loads((DASH / "status.json").read_text())
    except FileNotFoundError, ValueError:
        status = {}
    online = time.time() - status.get("updated", 0) < max(15, status.get("interval", g.refresh) * 4)
    current = status.get("current") if online else None
    paths = log_paths() if view != "queue" else []
    jobs = summaries(paths) if view not in ("logs", "queue") else []
    return online, current, jobs, paths


def history_page(jobs, current, selected, masked):
    if current and any(job["trace_id"] == current["trace_id"] for job in jobs):
        current = None
    query = request.args.get("q", "").strip().casefold()
    outcome = request.args.get("outcome")

    def display_name(job):
        if masked:
            return video_label(job.get("job_id") or job["trace_id"])
        return f"{media_path(job['source'])} {media_path(job.get('destination')) or ''}"

    if query or outcome:
        jobs = [
            job
            for job in jobs
            if (not outcome or job["label"] == outcome)
            and (not query or query in display_name(job).casefold())
        ]
        if current and (outcome or query not in display_name(current).casefold()):
            current = None
    page = None
    if selected:
        for index, job in enumerate(jobs):
            if job["trace_id"] == selected:
                page = index // g.page_size + 1
                break
    pager = pagination(len(jobs), size=g.page_size, page=page)
    jobs = jobs[pager["offset"] : pager["last"]]
    if page is None:
        prefer_live = not selected and pager["page"] == 1
        if current and (prefer_live or selected == current["trace_id"] or not jobs):
            selected = current["trace_id"]
        else:
            selected = jobs[0]["trace_id"] if jobs else None
    return jobs, pager, current, selected


def history_bitrates(job):
    """Fill gaps in older logs using media duration and the retained non-video size."""
    seconds = job.get("video_seconds") or job.get("duration_seconds")
    retained = job.get("estimated_retained_bytes")
    if not seconds or seconds <= 0 or retained is None or retained < 0:
        return job

    job = job.copy()
    for side, field in (("input", "video_kbps"), ("output", "output_video_kbps")):
        if side == "output" and job.get("action") != "encode":
            continue
        total = job.get(f"{side}_bytes")
        estimate = f"estimated_{side}_video_kbps"
        if total and total > retained and not job.get(field) and not job.get(estimate):
            job[estimate] = media.video_kbps(total - retained, seconds)
    return job


def video_label(job_id):
    """Build a repeatable fictional filename without using any part of the real path."""
    rng = random.Random(job_id)
    subject = rng.choice(
        (
            "Otters",
            "Puffins",
            "Foxes",
            "Rabbits",
            "Herons",
            "Seals",
            "Cats",
            "Dogs",
            "Kingfishers",
            "Sandpipers",
            "Pelicans",
            "Penguins",
            "Eagles",
            "Turtles",
        )
    )
    scene = rng.choice(
        (
            "at Low Tide",
            "in the Mist",
            "by the Lighthouse",
            "After Dark",
            "at Sunrise",
            "in the Rain",
            "on the Shore",
            "at Dusk",
            "in the Wild",
            "by the Bay",
        )
    )
    city = rng.choice(
        (
            "Lisbon",
            "Kyoto",
            "Naples",
            "Sydney",
            "Oslo",
            "Porto",
            "Hanoi",
            "Seoul",
            "Dublin",
            "Taipei",
            "Vancouver",
            "Marrakesh",
            "Istanbul",
            "Melbourne",
        )
    )
    series = rng.choice(("Night Markets", "City Walks", "Street Food", "Postcards", "Local Trains"))
    time_of_day = rng.choice(("at Dawn", "by Night", "in Spring", "in Winter", "After Dark"))
    title = rng.choice(
        (
            f"{subject} {scene} ({rng.randint(1995, 2025)})",
            f"{series} S{rng.randint(1, 6):02}E{rng.randint(1, 16):02} - {city}",
            f"{city} {time_of_day} ({rng.randint(1995, 2025)})",
        )
    )
    return title + rng.choice((".mkv", ".mp4", ".mov"))


def masked_job(job):
    label = video_label(job.get("job_id") or job["trace_id"])
    return dict(job, source=label, destination=None, reason=None, error=None)


def masked_event(row, job_ids):
    # Free text, commands, exceptions and nested fields can all contain private paths.
    safe = {k: row[k] for k in ("timestamp", "level", "event", "stage") if k in row}
    for field in (
        "seconds",
        "user_seconds",
        "system_seconds",
        "wall_seconds",
        "peak_rss_bytes",
        "elapsed_seconds",
        "input_bytes",
        "output_bytes",
        "saved_bytes",
        "video_kbps",
        "predicted_video_kbps",
        "output_video_kbps",
        "max_video_kbps",
        "max_average_video_kbps",
        "crf",
        "sample_vmaf",
        "target_vmaf",
        "predicted_bytes",
        "median_vmaf",
        "savings_percent",
        "min_savings",
        "max_encoded_percent",
        "sample_index",
        "sample_count",
        "quiet_seconds",
        "attempt",
        "returncode",
    ):
        if type(row.get(field)) in (int, float):
            safe[field] = row[field]
    if row.get("event") == "sample" and isinstance(row.get("sample"), dict):
        sample = row["sample"]
        safe["sample"] = {
            key: sample[key]
            for key in ("crf", "vmaf", "predicted_encode_size", "predicted_encode_percent")
            if type(sample.get(key)) in (int, float)
        }
        if sample.get("from_cache") is True:
            safe["sample"]["from_cache"] = True
    title = row.get("event", "log").replace("_", " ").capitalize()
    parts = [title]
    trace = row.get("trace_id")
    if key := row.get("job_id") or job_ids.get(trace) or trace:
        parts.insert(0, video_label(key))
    if row.get("stage"):
        parts.append("Passthrough" if row["stage"] == "copy" else row["stage"].replace("_", " "))
    if "crf" in safe:
        parts.append(f"CRF {safe['crf']}")
    if "sample_index" in safe and "sample_count" in safe:
        parts.append(f"Sample {safe['sample_index']}/{safe['sample_count']}")
    if "sample_vmaf" in safe:
        parts.append(f"VMAF {safe['sample_vmaf']:.2f}")
    if "quiet_seconds" in safe:
        parts.append(f"No update for {duration(safe['quiet_seconds'])}")
    if summary := benchmark_summary(safe):
        parts.append(summary)
    safe["message"] = " · ".join(parts)
    return safe


@app.get("/logs")
@app.get("/history")
@app.get("/queue")
@app.get("/")
def home():
    return render_template(
        "index.html",
        refresh=g.refresh,
        default_output=library.default_output(g.settings["watch"]),
        demo="RABBIT_DEMO_DIR" in os.environ,
        profiles=g.settings["profiles"],
    )


@app.route("/settings", methods=["GET", "POST"])
def local_settings():
    global config
    if request.headers.get("X-Encoder-Mode") != "live" or "RABBIT_DEMO_DIR" in os.environ:
        abort(403)
    try:
        with _settings_lock:
            data = settings.read_local(STATE)
            if data is None:
                data = settings.EXAMPLE.read_bytes()
            revision = hashlib.sha256(data).hexdigest()
            if request.method == "POST":
                if request.mimetype != "application/toml":
                    abort(415)
                if not request.if_match.contains(revision):
                    return {"error": "Settings changed. Reopen the editor before saving."}, 409
                data = request.get_data()
                config = settings.save_local(STATE, data, config)
                revision = hashlib.sha256(data).hexdigest()
                app.logger.info("Saved %s", settings.LOCAL)
            return {"text": data.decode("utf-8-sig"), "revision": revision}
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        return {"error": str(exc)}, 400
    except OSError:
        app.logger.exception("Cannot access settings in the state directory")
        return {"error": "Check the container's permissions on the state folder."}, 503


@app.get("/panel")
def panel():
    view = request.args.get("view", "overview")
    if view not in ("overview", "queue", "history", "logs", "detail"):
        abort(404)
    selected = request.args.get("job")
    masked = request.args.get("live") != "1"
    online, current, jobs, paths = live_data(view)
    queue = pager = control = None
    revision = history_revision(jobs) if view == "history" and jobs and not masked else None
    if view in ("overview", "queue"):
        queue, pager, control, current = queue_page(view, online, current)
        recent = max(1, min(20, g.settings["dashboard"].get("overview_history_size", 3)))
        jobs = jobs[:recent]
    elif view == "history":
        jobs, pager, current, selected = history_page(jobs, current, selected, masked)
    active_trace = current.get("trace_id") if current else None
    inspecting_live = bool(selected and active_trace == selected)
    job = next((r for r in jobs if r["trace_id"] == selected), None)
    rows, steps = [], []
    if view == "logs":
        rows = events(paths)
    elif view in ("history", "detail", "queue") and (job or inspecting_live):
        rows = events(log_paths() if view == "queue" else paths, selected)
        if job:
            job = history_bitrates(job)
        steps = timeline.build(rows, job or current, masked)
    stages = {}
    benchmarks = {}
    for row in rows:
        if row.get("event") == "command_exit" and row.get("stage"):
            key = "passthrough" if row["stage"] == "copy" else row["stage"]
            stages[key] = stages.get(key, 0) + row.get("seconds", 0)
            if summary := benchmark_summary(row):
                benchmarks[key] = summary
    truncated = len(rows) > 200
    rows = rows[-200:]
    if masked:
        if current:
            current = masked_job(current)
        if queue:
            queue = [dict(q, name=video_label(q["id"]), destination=None) for q in queue]
        if view in ("overview", "history"):
            jobs = [masked_job(j) for j in jobs]
        if job:
            job = masked_job(job)
        # Detection events can precede assignment of a permanent job ID.
        job_ids = {
            r["trace_id"]: r["job_id"] for r in rows if r.get("trace_id") and r.get("job_id")
        }
        rows = [masked_event(row, job_ids) for row in rows]
    search = current.get("search") if current and current.get("stage") == "search" else None
    if search:
        # A new target starts without an estimate, even if the previous target had one.
        current = dict(current, predicted_bytes=None, predicted_video_kbps=None)
        if search.get("video_bytes") and current.get("video_seconds"):
            current["predicted_video_kbps"] = media.video_kbps(
                search["video_bytes"], current["video_seconds"]
            )
            if current.get("estimated_retained_bytes") is not None:
                current["predicted_bytes"] = search["video_bytes"] + current["estimated_retained_bytes"]
    elapsed = percent = eta = search_age = None
    if current and "started" in current:
        now = current.get("suspended_at", time.time())
        paused = current.get("paused_seconds", 0)
        elapsed = now - current["started"] - paused
        if search:
            search_age = monitor.search_age(search, paused, now)
    if current and current.get("duration_seconds") and (
        current.get("stage") in ("encode", "copy") or current.get("checking_decode")
    ):
        total = current["duration_seconds"]
        done = current.get("out_seconds", 0)
        percent = min(100, int(100 * done / total))
        try:
            eta = (total - done) / float(current["speed"].rstrip("x"))
        except KeyError, ValueError, AttributeError, ZeroDivisionError:
            pass
    return render_template(
        "panel.html",
        view=view,
        refresh=g.refresh,
        default_output=library.default_output(g.settings["watch"]),
        demo="RABBIT_DEMO_DIR" in os.environ,
        timezone=TIMEZONE.key,
        masked=masked,
        online=online,
        current=current,
        queue=queue,
        jobs=jobs,
        pager=pager,
        control=control,
        active_trace=active_trace,
        inspecting_live=inspecting_live,
        history_revision=revision,
        job=job,
        rows=rows,
        truncated=truncated,
        steps=steps,
        stages=stages,
        benchmarks=benchmarks,
        percent=percent,
        eta=eta,
        elapsed=elapsed,
        search=search,
        search_age=search_age,
    )


@app.post("/control")
def queue_control():
    if request.headers.get("X-Encoder-Mode") != "live" or not request.is_json:
        abort(403)
    data = request.get_json()
    if not isinstance(data, dict) or not isinstance(data.get("trace", ""), str):
        abort(400)
    action = data.get("action")
    try:
        result = monitor.request_control(DASH / "queue.sqlite3", action, data.get("trace"))
    except ValueError as exc:
        return str(exc), 409
    except sqlite3.Error:
        app.logger.exception("Queue control failed")
        return "Cannot reach the worker queue.", 503
    app.logger.info("Queue action %s, state %s", action, result)
    return {"state": result}


@app.post("/library")
def import_folder():
    data = queue_request()
    if "RABBIT_DEMO_DIR" in os.environ and (
        data.get("action") != "browse_output" or STATE != Path(os.environ["RABBIT_DEMO_DIR"])
    ):
        abort(403)
    try:
        result = library.plan(g.settings, STATE, data)
        if data["action"] == "add":
            app.logger.info("Queued %d files from %r", result["count"], data["folder"])
        return result
    except ValueError as exc:
        return {"error": str(exc)}, 409
    except OSError, sqlite3.Error:
        app.logger.exception("Cannot scan library or access queue")
        return {"error": "Check the library mount, folder permissions and worker status."}, 503


def queue_request():
    if request.headers.get("X-Encoder-Mode") != "live" or not request.is_json:
        abort(403)
    # File and queue selections can exceed the 16 KiB settings upload limit.
    request.max_content_length = 1024 * 1024
    data = request.get_json()
    if not isinstance(data, dict):
        abort(400)
    return data


def queue_ref(item):
    if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
        abort(400)
    if type(item.get("added")) not in (int, float) or not 0 <= item["added"] < 1e12:
        abort(400)
    return item["id"], item["added"]


def queue_selection(items):
    if not isinstance(items, list) or not items:
        abort(400)
    jobs = {queue_ref(item) for item in items}
    if len(jobs) != len(items):
        abort(400)
    return jobs


@app.post("/queue/requeue")
def requeue():
    data = queue_request()
    if not all(isinstance(data.get(k), str) for k in ("id", "path", "profile")):
        abort(400)
    try:
        job = next((j for j in summaries(log_paths()) if j["trace_id"] == data["id"]), None)
        if not job or not job.get("source"):
            return "This history entry is no longer available.", 409
        library.requeue(g.settings, STATE, job, data["path"], data["profile"])
    except ValueError as exc:
        return str(exc), 409
    except OSError, sqlite3.Error:
        app.logger.exception("Cannot requeue a file from History")
        return "Check the mounted folders and worker queue.", 409
    app.logger.info("Requeued history entry %s", data["id"])
    return "", 204


@app.post("/queue/move")
def move():
    data = queue_request()
    jobs = queue_selection(data.get("jobs"))
    action = data.get("action")
    anchor = None
    if action in ("before", "after"):
        anchor = queue_ref(data.get("anchor"))
        if anchor in jobs:
            abort(400)
    elif action not in ("top", "bottom", "up", "down") or "anchor" in data:
        abort(400)
    try:
        index = monitor.move_queued(DASH / "queue.sqlite3", jobs, action, anchor)
    except ValueError as exc:
        return str(exc), 409
    except sqlite3.Error:
        app.logger.exception("Cannot reorder the queue")
        return "Cannot reach the worker queue.", 503
    app.logger.info("Queue move %s for %d jobs", action, len(jobs))
    return {"page": index // g.page_size + 1}


@app.post("/remove")
def remove():
    data = queue_request()
    kind, key = data.get("kind"), data.get("id")
    try:
        if kind == "queue":
            jobs = queue_selection(data.get("jobs", [data]))
            monitor.remove_queued(DASH / "queue.sqlite3", jobs)
            key = len(jobs)
        elif kind in ("history", "all") and isinstance(key, str) and key:
            paths = log_paths()
            remove_history(paths, kind, key)
        else:
            abort(400)
    except ValueError as exc:
        return str(exc), 409
    except OSError, sqlite3.Error:
        app.logger.exception("Cannot remove dashboard entry")
        return "Cannot update the dashboard. Check the state directory.", 503
    app.logger.info("Dashboard removal %s %s", kind, key)
    return "", 204


@app.post("/destination")
def destination():
    if request.headers.get("X-Encoder-Mode") != "live" or not request.is_json:
        abort(403)
    data = request.get_json()
    if not isinstance(data, dict) or not all(
        isinstance(data.get(k), str) for k in ("id", "path", "previous")
    ):
        abort(400)
    profile = data.get("profile", "")
    previous_profile = data.get("previousProfile", "")
    if not isinstance(profile, str) or not isinstance(previous_profile, str):
        abort(400)
    if profile and profile not in g.settings["profiles"]:
        abort(400)
    previous_base = data.get("previousBase")
    if previous_base is not None and not isinstance(previous_base, str):
        abort(400)
    try:
        path, base = data["path"], None
        if path.startswith("/") or previous_base is not None:
            if not path.startswith(("/library/", "/output/")):
                raise ValueError("Choose a destination inside a mounted folder.")
            base, path = library.Library(g.settings["watch"]).destination(path)
        monitor.edit(
            DASH / "queue.sqlite3",
            data["id"],
            path,
            data["previous"],
            base=base,
            previous_base=previous_base,
            default=library.default_output(g.settings["watch"]),
            profile=profile,
            previous_profile=previous_profile,
        )
    except ValueError as exc:
        return str(exc), 409
    except OSError, sqlite3.Error:
        app.logger.exception("Cannot update the output path")
        return "Check the mounted folders and permissions.", 409
    app.logger.info("Edited queued job %s, profile %s", data["id"], profile or "default")
    return "", 204


def serve(target, address, *, factory=False):
    from granian import Granian
    from granian.constants import Interfaces

    Granian(
        target,
        interface=Interfaces.WSGI,
        websockets=False,
        address=address,
        port=8080,
        blocking_threads=4,
        factory=factory,
    ).serve()


if __name__ == "__main__":
    if not PASSWORD:
        raise SystemExit("Set WEB_PASSWORD before starting the dashboard.")
    serve("rabbit.web:app", "0.0.0.0")
