"""Exchange a small queue and a heartbeat between the worker and the web service."""

import json
import logging
import os
import signal
import sqlite3
import threading
import time
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from .history import event

log = logging.getLogger(__name__)
_active = {}
_queue = None


def update(**fields):
    if _active:
        _active.update(fields)


@contextmanager
def running(job, metrics, queue=None):
    global _active, _queue
    _queue = queue
    _active = {"started": time.time(), "job": job, "metrics": metrics}
    try:
        yield
    finally:
        _active = {}
        _queue = None


def heartbeat(directory, interval, stop):
    """Keep long searches distinguishable from a stopped container."""
    tmp = directory / "status.tmp"
    while not stop.is_set():
        seconds = interval()
        active = _active.copy()
        job = active.pop("job", {}).copy()
        metrics = active.pop("metrics", {}).copy()
        try:
            current = {**job, **metrics, **active}
            tmp.write_text(json.dumps({"updated": time.time(), "interval": seconds, "current": current}))
            tmp.replace(directory / "status.json")
        except OSError:
            log.exception("Cannot publish dashboard status")
        stop.wait(seconds)


def open_queue(state):
    folder = state / "dashboard"
    folder.mkdir(exist_ok=True)
    db = sqlite3.connect(folder / "queue.sqlite3")
    db.execute("""CREATE TABLE IF NOT EXISTS queue (
        id TEXT PRIMARY KEY, name TEXT, profile TEXT, bytes INTEGER, destination TEXT,
        running INTEGER DEFAULT 0, position INTEGER, default_destination TEXT,
        profile_override TEXT NOT NULL DEFAULT '')""")
    db.execute("""CREATE TABLE IF NOT EXISTS control (
        id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL, interrupt TEXT, active TEXT)""")
    with db:
        for column in ("added", "ready_at"):
            if not db.execute(
                "SELECT 1 FROM pragma_table_info('queue') WHERE name=?", (column,)
            ).fetchone():
                db.execute(f"ALTER TABLE queue ADD COLUMN {column} REAL NOT NULL DEFAULT 0")
        columns = {row[1] for row in db.execute("PRAGMA table_info(queue)")}
        if "output_base" not in columns:
            db.execute("ALTER TABLE queue ADD COLUMN output_base TEXT NOT NULL DEFAULT ''")
            if "beside" in columns:
                db.execute(
                    "UPDATE queue SET output_base='/library/' || beside || '/output' WHERE beside!=''"
                )
        db.execute("CREATE INDEX IF NOT EXISTS queue_order ON queue(position)")
        # Scans refresh the folder profile. Only a queue edit changes the override.
        if not db.execute(
            "SELECT 1 FROM pragma_table_info('queue') WHERE name='profile_override'"
        ).fetchone():
            db.execute("ALTER TABLE queue ADD COLUMN profile_override TEXT NOT NULL DEFAULT ''")
        if not db.execute(
            "SELECT 1 FROM pragma_table_info('queue') WHERE name='default_destination'"
        ).fetchone():
            # Older workers always flattened paths and used a lowercase .mp4 extension.
            db.execute("ALTER TABLE queue ADD COLUMN default_destination TEXT")
            db.executemany(
                "UPDATE queue SET default_destination=? WHERE id=?",
                [
                    (Path(name).with_suffix(".mp4").name, key)
                    for key, name in db.execute("SELECT id, name FROM queue")
                ],
            )
        if not db.execute(
            "SELECT 1 FROM pragma_table_info('control') WHERE name='hold'"
        ).fetchone():
            db.execute("ALTER TABLE control ADD COLUMN hold TEXT")
        db.execute("INSERT OR IGNORE INTO control(id,paused) VALUES(1,0)")
        # Only the queue pause survives a restart. The old FFmpeg process is gone.
        db.execute("UPDATE control SET interrupt=NULL, active=NULL, hold=NULL")
        for (name,) in db.execute("SELECT name FROM queue WHERE running=1"):
            log.warning("Recovering an interrupted queue entry %s", name)
        db.execute("UPDATE queue SET running=0")
    return db


def start(state, interval):
    db = open_queue(state)
    stop = threading.Event()
    threading.Thread(target=heartbeat, args=(state / "dashboard", interval, stop), daemon=True).start()
    return db, stop


def sync(db, entries, cooling=()):
    # Follow layout changes only for destinations that still match the previous default.
    with db:
        db.execute("UPDATE queue SET position=NULL")
        db.executemany(
            """INSERT INTO queue (id,name,profile,bytes,destination,position,default_destination)
            VALUES (?1,?2,?3,?4,?5,?6,?5) ON CONFLICT(id) DO UPDATE SET
            position=excluded.position, profile=excluded.profile, name=excluded.name,
            destination=CASE WHEN queue.destination=queue.default_destination
                THEN excluded.destination ELSE queue.destination END,
            default_destination=excluded.default_destination""",
            entries,
        )
        db.executemany("UPDATE queue SET position=-1 WHERE id=?", ((key,) for key in cooling))
        db.execute("DELETE FROM queue WHERE position IS NULL")


def check_path(value):
    if not isinstance(value, str) or not value.lower().endswith(".mp4"):
        raise ValueError("Enter a filename ending in .mp4.")
    for part in value.split("/"):
        if (
            not part
            or part.startswith(".")
            or part.strip() != part
            or not part.isprintable()
            or "\\" in part
            or ":" in part
            or len(part.encode()) > 255
        ):
            raise ValueError(
                "Use folder and file names without hidden entries, backslashes or colons."
            )
    if len(value.encode()) > 2048:
        raise ValueError("The path is too long.")
    return value


def edit(
    database,
    key,
    value,
    previous,
    *,
    profile="",
    previous_profile="",
    base=None,
    previous_base=None,
    default="/output",
):
    check_path(value)
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT output_base FROM queue WHERE id=?", (key,)).fetchone()
        if not current or (previous_base is not None and current[0] != previous_base):
            raise ValueError("This job started or changed. Refresh the queue.")
        if base is None:
            base = current[0]
        target = f"{base or default}/{value}".casefold()
        for root, dest in db.execute(
            "SELECT output_base,destination FROM queue WHERE id!=?", (key,)
        ):
            if f"{root or default}/{dest}".casefold() == target:
                raise ValueError("Another job uses that output path.")
        if not db.execute(
            """UPDATE queue SET destination=?, profile_override=?, output_base=?
            WHERE id=? AND running=0 AND destination=? AND profile_override=?""",
            (value, profile, base, key, previous, previous_profile),
        ).rowcount:
            raise ValueError("This job started or changed. Refresh the queue.")


def remove_queued(database, jobs):
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db, db:
        removed = db.executemany(
            "DELETE FROM queue WHERE id=? AND added=? AND running=0 AND position>=0",
            jobs,
        ).rowcount
        if removed != len(jobs):
            raise ValueError("A selected job started or left the queue. Nothing was removed.")


def move_queued(database, jobs, action, anchor=None):
    """Move waiting jobs in queue order, even when selected across pages."""
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            "SELECT id, added, position FROM queue WHERE running=0 AND position>=0 ORDER BY position"
        ).fetchall()
        # A rescan can reuse a job ID. The import time identifies this particular entry.
        order = [(key, added) for key, added, _ in rows]
        if not jobs.issubset(order) or (anchor and anchor not in order):
            raise ValueError("A job started or left the queue. Nothing was moved.")
        if action in ("up", "down"):
            step = -1 if action == "up" else 1
            indices = range(1, len(order)) if step == -1 else range(len(order) - 2, -1, -1)
            for i in indices:
                if order[i] in jobs and order[i + step] not in jobs:
                    order[i], order[i + step] = order[i + step], order[i]
        else:
            moving = [item for item in order if item in jobs]
            order = [item for item in order if item not in jobs]
            if anchor:
                index = order.index(anchor) + (action == "after")
            else:
                index = 0 if action == "top" else len(order)
            order[index:index] = moving

        # Reuse existing slots so a running or interrupted job retains its position.
        db.executemany(
            "UPDATE queue SET position=? WHERE id=?",
            ((pos, new) for (old, _, pos), (new, _) in zip(rows, order) if old != new),
        )
        selected = [i for i, item in enumerate(order) if item in jobs]
        return selected[-1] if action in ("bottom", "down") else selected[0]


def next_ready(db):
    return db.execute(
        """SELECT id, name, default_destination, added, bytes, profile, output_base FROM queue
           WHERE running=0 AND position>=0 AND ready_at<=? ORDER BY position LIMIT 1""",
        (time.time(),),
    ).fetchone()


def claim(db, key, default=None, trace=None, *, expected_base=None, expected_added=None):
    with db:
        # Serialize pause requests with claims, even between two files in a batch.
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT paused FROM control").fetchone()[0]:
            return None
        if expected_added is not None:
            # The user may have reordered the queue while the worker checked the source.
            first = next_ready(db)
            if not first or first[0] != key or first[3] != expected_added:
                return None
        claimed = db.execute(
            """UPDATE queue SET running=1
               WHERE id=? AND running=0 AND (? IS NULL OR output_base=?)
               RETURNING destination, profile_override""",
            (key, expected_base, expected_base),
        ).fetchone()
        if claimed is None:
            return None
        db.execute("UPDATE control SET active=?", (trace or key,))
        value, profile = claimed
    return (value if value == default else check_path(value)), profile


@contextmanager
def output_folder(root, relative):
    """Pin each subdirectory beneath the output mount, refusing symlinks."""
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in Path(relative).parent.parts:
            try:
                os.mkdir(part, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


class Interrupted(Exception):
    """An operator stopped an encode. Leave the source and retry count alone."""


def control_state(db):
    # The claim and its release bracket the entire attempt, including publication.
    paused, interrupt, hold, busy = db.execute(
        "SELECT paused, interrupt, hold, EXISTS(SELECT 1 FROM queue WHERE running=1) FROM control"
    ).fetchone()
    if interrupt and busy:
        return "stopping" if paused else "skipping"
    if not paused:
        return "running" if busy else "idle"
    if not busy:
        return "paused"
    return hold or "draining"


def request_control(database, action, key=None):
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        state = control_state(db)
        if action in ("stop", "next", "finish", "suspend", "continue"):
            if not key or not db.execute("SELECT 1 FROM control WHERE active=?", (key,)).fetchone():
                raise ValueError("The running file has changed. Refresh and try again.")
        elif action not in ("pause", "resume"):
            raise ValueError("Unknown queue action.")
        allowed = {
            "pause": ("idle", "running"),
            "resume": ("draining", "paused"),
            "suspend": ("running",),
            "continue": ("pausing", "suspended"),
            "finish": ("running", "pausing", "suspended"),
            "stop": ("running", "draining", "pausing", "suspended"),
            "next": ("running", "draining", "pausing", "suspended"),
        }
        if state not in allowed[action]:
            raise ValueError("The queue state changed. Refresh and try again.")
        if action == "next":
            last = db.execute(
                "SELECT max(position) FROM queue WHERE running=0 AND position>=0"
            ).fetchone()[0]
            if last is None:
                raise ValueError("There is no other file in the queue.")
            db.execute("UPDATE queue SET position=? WHERE running=1", (last + 1,))
        db.execute(
            "UPDATE control SET paused=?, interrupt=?, hold=?",
            (
                action not in ("resume", "continue", "next"),
                key if action in ("stop", "next") else None,
                "pausing" if action == "suspend" else None,
            ),
        )
        return control_state(db)


def release(db, key, *, keep, delay=0):
    with db:
        if keep:
            db.execute(
                "UPDATE queue SET running=0, ready_at=? WHERE id=?", (time.time() + delay, key)
            )
        else:
            db.execute("DELETE FROM queue WHERE id=?", (key,))
        db.execute("UPDATE control SET interrupt=NULL, active=NULL, hold=NULL")


def paused_seconds():
    return _active.get("metrics", {}).get("paused_seconds", 0)


def search_age(search, paused, now):
    since_update = paused - search.get("paused_seconds", 0)
    return max(0, now - search["updated"] - since_update)


def active_clock():
    """Monotonic time excluding operator pauses, for tool timeouts and timings."""
    return time.monotonic() - paused_seconds()


def check_interrupted(proc=None, *, group=False):
    if stop_requested(proc, group=group):
        raise Interrupted("Stopped by operator")


def _signal_tool(proc, sig, group):
    # Only ab-av1 has a private process group. Other tools share the worker's group.
    if group:
        if proc.returncode is not None:
            return
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, sig)
    else:
        proc.send_signal(sig)


def stop_requested(proc=None, *, group=False):
    """Pause the current tool, or wait between tools before starting more work."""
    if not _queue or not _active:
        return False
    key = _active["job"]["trace_id"]
    interrupt, hold = _queue.execute("SELECT interrupt, hold FROM control").fetchone()
    if hold != "pausing":
        return interrupt == key

    try:
        if proc is not None:
            _signal_tool(proc, signal.SIGSTOP, group)
            if proc.returncode is not None:
                return False
            status = os.waitid(os.P_PID, proc.pid, os.WSTOPPED | os.WEXITED | os.WNOWAIT)
            if status.si_code != os.CLD_STOPPED:
                return False
        with _queue:
            if not _queue.execute(
                "UPDATE control SET hold='suspended' WHERE active=? AND hold='pausing'", (key,)
            ).rowcount:
                return _queue.execute("SELECT interrupt FROM control").fetchone()[0] == key
        started = time.monotonic()
        update(suspended_at=time.time())
        event("suspended", "Paused current job in place")
        while True:
            interrupt, hold = _queue.execute("SELECT interrupt, hold FROM control").fetchone()
            if proc is not None and proc.poll() is not None:
                raise RuntimeError(f"{proc.args[0]} exited while paused")
            if hold != "suspended":
                break
            time.sleep(0.25)
    finally:
        # Never leave Popen waiting on a stopped child, even on a database error.
        if proc is not None:
            _signal_tool(proc, signal.SIGCONT, group)
    seconds = time.monotonic() - started
    metrics = _active["metrics"]
    metrics["paused_seconds"] = round(paused_seconds() + seconds, 3)
    _active.pop("suspended_at")
    event("pause_ended", "Paused for %.1f seconds", seconds, paused_seconds=round(seconds, 3))
    return interrupt == key
