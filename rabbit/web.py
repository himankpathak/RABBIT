"""Private LAN dashboard served by Granian."""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import secrets
import signal
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from starlette.middleware.sessions import SessionMiddleware

from . import library, media, monitor, settings, timeline
from .history import benchmark_summary, duration, size

log = logging.getLogger(__name__)
ROOT = Path(__file__).parent
templates = Jinja2Templates(directory=ROOT / "templates")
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


async def require_login(request: Request):
    if not PASSWORD:
        raise HTTPException(503, "Set WEB_PASSWORD before starting the dashboard.")
    if request.scope["endpoint"] is login or request.session.get("user") == USERNAME:
        return
    if request.scope["endpoint"] is home:
        raise HTTPException(302, headers={"Location": "/login?next=" + request.url.path})
    raise HTTPException(401)


routes = APIRouter(dependencies=[Depends(require_login)])


def current_settings():
    global config
    with _settings_lock:
        if "RABBIT_DEMO_DIR" not in os.environ:
            config = _changes.read(STATE, config) or config
        return config


def request_settings(request: Request):
    request.state.settings = current_settings()
    options = request.state.settings["dashboard"]
    request.state.page_size = max(1, min(100, options["page_size"]))


dashboard = APIRouter(dependencies=[Depends(request_settings)])


async def read_body(request: Request, limit=16384):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413)
        body.extend(chunk)
    return bytes(body)


def content_type(request):
    return request.headers.get("content-type", "").partition(";")[0].strip().lower()


async def form_fields(request: Request):
    if request.method != "POST" or content_type(request) != "application/x-www-form-urlencoded":
        return {}
    body = await read_body(request)
    return {key: values[0] for key, values in parse_qs(body.decode(errors="replace")).items()}


def valid_form(request, form):
    token = request.session.get("csrf")
    return token and hmac.compare_digest(token.encode(), form.get("csrf", "").encode())


@routes.get("/login")
@routes.post("/login")
def login(request: Request, form: Annotated[dict, Depends(form_fields)]):
    session = request.session
    target = request.query_params.get("next")
    if target not in ("/", "/queue", "/history", "/logs"):
        target = "/"
    if session.get("user") == USERNAME:
        return RedirectResponse(target, 303)
    error = None
    if request.method == "POST":
        if not valid_form(request, form):
            error = "This form expired. Please sign in again."
        elif form.get("username") == USERNAME and hmac.compare_digest(
            form.get("password", "").encode(), PASSWORD
        ):
            session.clear()
            session.update(user=USERNAME, csrf=secrets.token_urlsafe())
            return RedirectResponse(target, 303)
        else:
            error = "Incorrect username or password."
    session.setdefault("csrf", secrets.token_urlsafe())
    return templates.TemplateResponse(
        request,
        "login.html",
        {"error": error, "username": form.get("username", "")},
        status_code=401 if error else 200,
    )


@routes.post("/logout")
def logout(request: Request, form: Annotated[dict, Depends(form_fields)]):
    if not valid_form(request, form):
        raise HTTPException(403)
    request.session.clear()
    return RedirectResponse("/login", 303)


async def private(request, call_next):
    response = await call_next(request)
    response.headers.update(
        {
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        }
    )
    return response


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


@pass_context
def media_path(context, path):
    return library.display_path(path, context["request"].state.settings["watch"])


templates.env.filters.update(
    duration=duration,
    size=size,
    profile_name=timeline.profile_name,
    log_message=timeline.log_message,
    localtime=localtime,
    media_path=media_path,
    filename=lambda path: Path(path).name,
)


def records(path):
    with path.open("rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError, UnicodeError:
                continue  # A concurrent append may still be in progress.
            if isinstance(row, dict) and not row.get("dry_run"):
                yield row


def history_revision(trace_ids):
    # Clear only the history that was present when the user opened the confirmation.
    return hashlib.sha256(json.dumps(trace_ids).encode()).hexdigest()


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


def remove_history(paths, kind, key, revision=None):
    # Keep the worker log and the completed-file registry intact.
    with _lock:
        jobs = logged_jobs(paths)
        deleted = deleted_traces()
        visible = [job["trace_id"] for job in jobs if job["trace_id"] not in deleted]
        if kind in ("all", "after"):
            expected = key if kind == "all" else revision
            if not visible or history_revision(visible) != expected:
                raise ValueError("History changed. Refresh and try again.")
            if kind == "after":
                if key not in visible:
                    raise ValueError("This entry has already left history.")
                # Terminal events are newest first, before any filters or pagination.
                visible = visible[:visible.index(key)]
            deleted.update(visible)
        elif key in visible:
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


def pagination(request, total, *, size, page=None):
    pages = max(1, (total + size - 1) // size)
    if page is None:
        value = request.query_params.get("page", "1")
        try:
            page = pages if value == "last" else int(value)
        except ValueError:
            page = 1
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


def queue_page(request, view, online, current):
    size = request.state.page_size
    if view == "overview":
        size = max(1, min(20, request.state.settings["dashboard"].get("overview_queue_size", 5)))
    page = 1 if view == "overview" else None
    database = DASH / "queue.sqlite3"
    if not online or not database.exists():
        return [], pagination(request, 0, size=size), None, current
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
        pager = pagination(request, total, size=size, page=page)
        rows = db.execute(
            "SELECT *" + available + " ORDER BY position LIMIT ? OFFSET ?", (size, pager["offset"])
        ).fetchall()
        rows = [
            dict(row, profile=library.default_profile(request.state.settings, row["name"]))
            if row["added"]
            else row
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


def worker_status(interval):
    try:
        status = json.loads((DASH / "status.json").read_text())
    except FileNotFoundError, ValueError:
        status = {}
    online = time.time() - status.get("updated", 0) < max(15, status.get("interval", interval) * 4)
    current = status.get("current") if online else None
    # Elapsed time still advances during long VMAF trials with no new samples.
    tick = status.get("updated") if current and not current.get("suspended_at") else None
    return online, current, tick


def file_stamp(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def dashboard_revision():
    interval = max(1, current_settings()["dashboard"]["refresh_seconds"])
    online, current, tick = worker_status(interval)
    today = datetime.now(UTC).date()
    revision = (
        online,
        current,
        tick,
        file_stamp(DASH / "queue.sqlite3"),
        file_stamp(DASH / "queue.sqlite3-wal"),
        file_stamp(DASH / "history-deletions.json"),
        file_stamp(LOGS),
        file_stamp(LOGS / f"encoder-{today}.jsonl"),
        _changes.revision,
    )
    return interval, revision


@routes.get("/events", response_class=EventSourceResponse)
async def updates(request: Request):
    stopping = request.app.state.stopping
    previous = None
    while not stopping.is_set():
        interval, revision = await asyncio.to_thread(dashboard_revision)
        if revision != previous:
            # The first event also catches up after a disconnect. Only /panel sends job data.
            yield ServerSentEvent(raw_data="changed")
            previous = revision
        try:
            await asyncio.wait_for(stopping.wait(), timeout=interval)
        except TimeoutError:
            pass


def live_data(request, view):
    online, current, _ = worker_status(request.state.settings["dashboard"]["refresh_seconds"])
    paths = log_paths() if view in ("logs", "history", "detail") else []
    jobs = summaries(paths) if view in ("history", "detail") else []
    return online, current, jobs, paths


def history_page(request, jobs, current, selected, masked):
    if current and any(job["trace_id"] == current["trace_id"] for job in jobs):
        current = None
    query = request.query_params.get("q", "").strip().casefold()
    outcome = request.query_params.get("outcome")

    def display_name(job):
        if masked:
            return video_label(job.get("job_id") or job["trace_id"])
        watch = request.state.settings["watch"]
        source = library.display_path(job["source"], watch)
        destination = library.display_path(job.get("destination"), watch)
        return f"{source} {destination or ''}"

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
                page = index // request.state.page_size + 1
                break
    pager = pagination(request, len(jobs), size=request.state.page_size, page=page)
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


@dashboard.get("/logs")
@dashboard.get("/history")
@dashboard.get("/queue")
@dashboard.get("/")
def home(request: Request):
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "default_output": library.default_output(request.state.settings["watch"]),
            "demo": "RABBIT_DEMO_DIR" in os.environ,
            "profiles": request.state.settings["profiles"],
        },
    )


async def settings_body(request: Request):
    if request.headers.get("X-Encoder-Mode") != "live" or "RABBIT_DEMO_DIR" in os.environ:
        raise HTTPException(403)
    if request.method == "POST":
        if content_type(request) != "application/toml":
            raise HTTPException(415)
        return await read_body(request)


@dashboard.get("/settings")
@dashboard.post("/settings")
def local_settings(request: Request, body: Annotated[bytes | None, Depends(settings_body)]):
    global config
    try:
        with _settings_lock:
            data = settings.read_local(STATE)
            if data is None:
                data = settings.EXAMPLE.read_bytes()
            revision = hashlib.sha256(data).hexdigest()
            if body is not None:
                if request.headers.get("if-match") != f'"{revision}"':
                    return JSONResponse(
                        {"error": "Settings changed. Reopen the editor before saving."}, 409
                    )
                data = body
                config = settings.save_local(STATE, data, config)
                revision = hashlib.sha256(data).hexdigest()
                log.info("Saved %s", settings.LOCAL)
            return {"text": data.decode("utf-8-sig"), "revision": revision}
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        return JSONResponse({"error": str(exc)}, 400)
    except OSError:
        log.exception("Cannot access settings in the state directory")
        return JSONResponse(
            {"error": "Check the container's permissions on the state folder."}, 503
        )


@dashboard.get("/panel")
def panel(request: Request):
    view = request.query_params.get("view", "overview")
    if view not in ("overview", "queue", "history", "logs", "detail"):
        raise HTTPException(404)
    selected = request.query_params.get("job")
    masked = request.query_params.get("live") != "1"
    online, current, jobs, paths = live_data(request, view)
    queue = pager = control = None
    newer_counts = {}
    revision = None
    if view in ("history", "detail") and jobs and not masked:
        trace_ids = [job["trace_id"] for job in jobs]
        newer_counts = {trace: index for index, trace in enumerate(trace_ids)}
        revision = history_revision(trace_ids)
    if view in ("overview", "queue"):
        queue, pager, control, current = queue_page(request, view, online, current)
    elif view == "history":
        jobs, pager, current, selected = history_page(request, jobs, current, selected, masked)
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
        if view == "history":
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
                current["predicted_bytes"] = (
                    search["video_bytes"] + current["estimated_retained_bytes"]
                )
    elapsed = percent = eta = search_age = None
    if current and "started" in current:
        now = current.get("suspended_at", time.time())
        paused = current.get("paused_seconds", 0)
        elapsed = now - current["started"] - paused
        if search:
            search_age = monitor.search_age(search, paused, now)
    if (
        current
        and current.get("duration_seconds")
        and (current.get("stage") in ("encode", "copy") or current.get("checking_decode"))
    ):
        total = current["duration_seconds"]
        done = current.get("out_seconds", 0)
        percent = min(100, int(100 * done / total))
        try:
            eta = (total - done) / float(current["speed"].rstrip("x"))
        except KeyError, ValueError, AttributeError, ZeroDivisionError:
            pass
    return templates.TemplateResponse(
        request,
        "panel.html",
        {
            "view": view,
            "default_output": library.default_output(request.state.settings["watch"]),
            "demo": "RABBIT_DEMO_DIR" in os.environ,
            "timezone": TIMEZONE.key,
            "masked": masked,
            "online": online,
            "current": current,
            "queue": queue,
            "jobs": jobs,
            "pager": pager,
            "control": control,
            "active_trace": active_trace,
            "inspecting_live": inspecting_live,
            "history_revision": revision,
            "newer_counts": newer_counts,
            "job": job,
            "rows": rows,
            "truncated": truncated,
            "steps": steps,
            "stages": stages,
            "benchmarks": benchmarks,
            "percent": percent,
            "eta": eta,
            "elapsed": elapsed,
            "search": search,
            "search_age": search_age,
        },
    )


async def live_json(request: Request, limit):
    if (
        request.headers.get("X-Encoder-Mode") != "live"
        or content_type(request) != "application/json"
    ):
        raise HTTPException(403)
    try:
        data = json.loads(await read_body(request, limit))
    except ValueError, RecursionError:
        raise HTTPException(400) from None
    if not isinstance(data, dict):
        raise HTTPException(400)
    return data


async def queue_request(request: Request):
    # A selection can contain hundreds of files.
    return await live_json(request, 1024 * 1024)


async def job_request(request: Request):
    return await live_json(request, 16384)


@dashboard.post("/control")
def queue_control(data: Annotated[dict, Depends(job_request)]):
    if not isinstance(data.get("trace", ""), str):
        raise HTTPException(400)
    action = data.get("action")
    try:
        result = monitor.request_control(DASH / "queue.sqlite3", action, data.get("trace"))
    except ValueError as exc:
        return PlainTextResponse(str(exc), 409)
    except sqlite3.Error:
        log.exception("Queue control failed")
        return PlainTextResponse("Cannot reach the worker queue.", 503)
    log.info("Queue action %s, state %s", action, result)
    return {"state": result}


@dashboard.post("/library")
def import_folder(request: Request, data: Annotated[dict, Depends(queue_request)]):
    if "RABBIT_DEMO_DIR" in os.environ and (
        data.get("action") != "browse_output" or STATE != Path(os.environ["RABBIT_DEMO_DIR"])
    ):
        raise HTTPException(403)
    try:
        result = library.plan(request.state.settings, STATE, data)
        if data["action"] == "add":
            log.info("Queued %d files from %r", result["count"], data["folder"])
        return result
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, 409)
    except OSError, sqlite3.Error:
        log.exception("Cannot scan library or access queue")
        return JSONResponse(
            {"error": "Check the library mount, folder permissions and worker status."}, 503
        )


def queue_ref(item):
    if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
        raise HTTPException(400)
    if type(item.get("added")) not in (int, float) or not 0 <= item["added"] < 1e12:
        raise HTTPException(400)
    return item["id"], item["added"]


def queue_selection(items):
    if not isinstance(items, list) or not items:
        raise HTTPException(400)
    jobs = {queue_ref(item) for item in items}
    if len(jobs) != len(items):
        raise HTTPException(400)
    return jobs


@dashboard.post("/queue/requeue")
def requeue(request: Request, data: Annotated[dict, Depends(queue_request)]):
    if not all(isinstance(data.get(k), str) for k in ("id", "path", "profile")):
        raise HTTPException(400)
    try:
        job = next((j for j in summaries(log_paths()) if j["trace_id"] == data["id"]), None)
        if not job or not job.get("source"):
            return PlainTextResponse("This history entry is no longer available.", 409)
        library.requeue(request.state.settings, STATE, job, data["path"], data["profile"])
    except ValueError as exc:
        return PlainTextResponse(str(exc), 409)
    except OSError, sqlite3.Error:
        log.exception("Cannot requeue a file from History")
        return PlainTextResponse("Check the mounted folders and worker queue.", 409)
    log.info("Requeued history entry %s", data["id"])
    return Response(status_code=204)


@dashboard.post("/queue/move")
def move(request: Request, data: Annotated[dict, Depends(queue_request)]):
    jobs = queue_selection(data.get("jobs"))
    action = data.get("action")
    anchor = None
    if action in ("before", "after"):
        anchor = queue_ref(data.get("anchor"))
        if anchor in jobs:
            raise HTTPException(400)
    elif action not in ("top", "bottom", "up", "down") or "anchor" in data:
        raise HTTPException(400)
    try:
        index = monitor.move_queued(DASH / "queue.sqlite3", jobs, action, anchor)
    except ValueError as exc:
        return PlainTextResponse(str(exc), 409)
    except sqlite3.Error:
        log.exception("Cannot reorder the queue")
        return PlainTextResponse("Cannot reach the worker queue.", 503)
    log.info("Queue move %s for %d jobs", action, len(jobs))
    return {"page": index // request.state.page_size + 1}


@dashboard.post("/remove")
def remove(data: Annotated[dict, Depends(queue_request)]):
    kind, key = data.get("kind"), data.get("id")
    try:
        if kind == "queue":
            jobs = queue_selection(data.get("jobs", [data]))
            monitor.remove_queued(DASH / "queue.sqlite3", jobs)
            key = len(jobs)
        elif kind in ("history", "all", "after") and isinstance(key, str) and key:
            remove_history(log_paths(), kind, key, data.get("revision"))
        else:
            raise HTTPException(400)
    except ValueError as exc:
        return PlainTextResponse(str(exc), 409)
    except OSError, sqlite3.Error:
        log.exception("Cannot remove dashboard entry")
        return PlainTextResponse("Cannot update the dashboard. Check the state directory.", 503)
    log.info("Dashboard removal %s %s", kind, key)
    return Response(status_code=204)


@dashboard.post("/destination")
def destination(request: Request, data: Annotated[dict, Depends(job_request)]):
    if not all(isinstance(data.get(k), str) for k in ("id", "path", "previous")):
        raise HTTPException(400)
    profile = data.get("profile", "")
    previous_profile = data.get("previousProfile", "")
    if not isinstance(profile, str) or not isinstance(previous_profile, str):
        raise HTTPException(400)
    if profile and profile not in request.state.settings["profiles"]:
        raise HTTPException(400)
    previous_base = data.get("previousBase")
    if previous_base is not None and not isinstance(previous_base, str):
        raise HTTPException(400)
    try:
        path, base = data["path"], None
        if path.startswith("/") or previous_base is not None:
            if not path.startswith(("/library/", "/output/")):
                raise ValueError("Choose a destination inside a mounted folder.")
            base, path = library.Library(request.state.settings["watch"]).destination(path)
        monitor.edit(
            DASH / "queue.sqlite3",
            data["id"],
            path,
            data["previous"],
            base=base,
            previous_base=previous_base,
            default=library.default_output(request.state.settings["watch"]),
            profile=profile,
            previous_profile=previous_profile,
        )
    except ValueError as exc:
        return PlainTextResponse(str(exc), 409)
    except OSError, sqlite3.Error:
        log.exception("Cannot update the output path")
        return PlainTextResponse("Check the mounted folders and permissions.", 409)
    log.info("Edited queued job %s, profile %s", data["id"], profile or "default")
    return Response(status_code=204)


routes.include_router(dashboard)


def create_app():
    app = FastAPI(openapi_url=None)
    app.state.stopping = asyncio.Event()
    app.mount("/static", StaticFiles(directory=ROOT / "static"))
    app.include_router(routes)
    # One web worker. Restarting it expires all sign-ins.
    app.add_middleware(
        SessionMiddleware,
        secret_key=secrets.token_urlsafe(32),
        session_cookie="rabbit_demo_session"
        if "RABBIT_DEMO_DIR" in os.environ
        else "rabbit_session",
        max_age=7 * 86400,
    )
    app.middleware("http")(private)
    return app


app = create_app()


async def serve(application, address):
    from granian.constants import Interfaces
    from granian.server.embed import Server

    server = Server(
        application, interface=Interfaces.ASGI, websockets=False, address=address, port=8080
    )

    def stop():
        # End open event streams before Granian waits for in-flight requests.
        application.state.stopping.set()
        server.stop()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop)
    await server.serve()


if __name__ == "__main__":
    if not PASSWORD:
        raise SystemExit("Set WEB_PASSWORD before starting the dashboard.")
    asyncio.run(serve(app, "0.0.0.0"))
