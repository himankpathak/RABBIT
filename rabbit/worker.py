"""Process a persistent queue of library imports or run an explicit CLI batch."""

import argparse
import errno
import filecmp
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path

from . import history, library, media, monitor, policy, settings
from .history import event, stage

log = logging.getLogger(__name__)


def load_config(args):
    return apply_options(args, settings.load(args.config))


def apply_options(args, config):
    e = config["encode"]
    if args.downscale_4k is not None:
        e["downscale_4k_to_1080p"] = args.downscale_4k
    if args.profile:
        config["route"] = "cli"
        e["profile"] = args.profile
    e["quality"] = args.quality or e["quality"]
    settings.validate(config)
    return config


def stamp(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ino


class PublicationError(RuntimeError):
    """Keep the recovery record and stop before another job can reuse staging."""


def init_database(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, path TEXT, status TEXT, "
        "attempts INTEGER, updated REAL, error TEXT, completed INTEGER NOT NULL DEFAULT 0, "
        "encoding_signature TEXT)"
    )
    columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
    if "completed" not in columns:
        with db:
            db.execute("BEGIN")
            db.execute("ALTER TABLE jobs ADD COLUMN completed INTEGER NOT NULL DEFAULT 0")
            db.execute("UPDATE jobs SET completed=1 WHERE status='done'")
    if "encoding_signature" not in columns:
        db.execute("ALTER TABLE jobs ADD COLUMN encoding_signature TEXT")
    db.execute(
        "CREATE TABLE IF NOT EXISTS publication (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS outputs (path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER)"
    )


def record(db, key, path, status, attempts, error):
    with db:
        db.execute(
            """INSERT INTO jobs (id,path,status,attempts,updated,error,completed)
               VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
               status=excluded.status, attempts=excluded.attempts, updated=excluded.updated,
               error=excluded.error, completed=jobs.completed OR excluded.completed""",
            (key, str(path), status, attempts, time.time(), error, status == "done"),
        )
        if status == "done":
            row = db.execute("SELECT data FROM publication WHERE id=1").fetchone()
            if row:
                published = json.loads(row[0])
                if published["job"]["job_id"] == key:
                    db.execute(
                        "UPDATE jobs SET encoding_signature=? WHERE id=?",
                        (published.get("encoding_signature"), key),
                    )
                    db.execute(
                        "INSERT OR REPLACE INTO outputs VALUES (?,?,?)",
                        (published["job"]["destination"], *published["output_stamp"][:2]),
                    )
                    db.execute("DELETE FROM publication WHERE id=1")


def prepare(db, tmp, signature, job, metrics, started, *, encoding_signature=None):
    # Commit the proof of validation before making the output visible.
    with tmp.open("rb") as stream:
        os.fsync(stream.fileno())
    data = json.dumps(
        {
            "job": job,
            "encoding_signature": encoding_signature,
            "metrics": metrics,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "input_stamp": signature,
            "output_stamp": stamp(tmp),
        }
    )
    with db:
        db.execute("INSERT INTO publication VALUES (1, ?)", (data,))


def adjacent_pending(output, key):
    """Keep the temporary file on the same mount as its final hard link."""
    staging = output / ".rabbit-output"
    if staging.is_symlink() or staging.resolve() != staging:
        raise ValueError("Unsafe output staging folder")
    return staging / f"{key}.mp4"


def recover(db, output, tmp, watch=None):
    row = db.execute("SELECT data FROM publication WHERE id=1").fetchone()
    if not row:
        return
    data = json.loads(row[0])
    job = data["job"]
    src, dest = Path(job["source"]), Path(job["destination"])
    base = job.get("output_base")
    if not base and job.get("beside"):
        base = f"/library/{job['beside']}/output"
    if base:
        output = library.Library(watch).output_folder(base)
        tmp = adjacent_pending(output, job["job_id"])
    relative = dest.relative_to(output)
    if ".." in relative.parts or dest.parent.resolve() != dest.parent or dest.is_symlink():
        raise PublicationError(f"Unsafe recovery destination {dest}")
    with history.job_context(**job):
        published = os.path.lexists(dest)
        valid = tmp.is_file() and not tmp.is_symlink() and list(stamp(tmp)) == data["output_stamp"]
        if published:
            if not valid or not dest.samefile(tmp):
                raise PublicationError(
                    f"Cannot verify existing output {dest}. Check staging before restarting."
                )
        elif (
            valid
            and src.is_file()
            and not src.is_symlink()
            and list(stamp(src)) == data["input_stamp"]
        ):
            if len(relative.parts) > 1:
                with monitor.output_folder(output, relative) as fd:
                    os.link(tmp, dest.name, dst_dir_fd=fd)
            else:
                os.link(tmp, dest)
        else:
            # No published output. An incomplete or stale file must never be reused.
            with db:
                db.execute("DELETE FROM publication WHERE id=1")
            event("recovery", "Discarding stale staged file for %s", src, level=logging.WARNING)
            return
        record(db, job["job_id"], src, "done", job["attempt"], "")
        if base:
            tmp.unlink(missing_ok=True)
        stage("complete")
        event(
            "done",
            "Recovered verified output %s",
            dest,
            recovered=True,
            elapsed_seconds=data["elapsed_seconds"],
            **data["metrics"],
        )


def check_video_bitrate(path, output, limit, metrics, *, average_limit=0):
    """Measure the final video average and report overshoots without discarding the encode."""
    video = next(stream for stream in output["streams"] if stream["codec_type"] == "video")
    rate = media.stream_rate(video, allow_tags=False)
    method = "stream"
    if not rate:
        method = "packets"
        try:
            rate = media.packet_bytes(path) * 8 / media.video_seconds(video, output)
        except (OSError, RuntimeError, ValueError, media.Review) as exc:
            if average_limit:
                raise media.Review(f"Cannot verify the {average_limit} kbps video average") from exc
            event(
                "bitrate_unavailable",
                "Cannot measure video bitrate: %s",
                exc,
                level=logging.WARNING,
            )
            return
    metrics.update(output_video_kbps=rate / 1000, output_bitrate_source=method)
    predicted = metrics.get("predicted_video_kbps")
    if average_limit and rate > average_limit * 1000:
        event(
            "bitrate_warning",
            "Video averaged %s kbps, above the search limit of %d kbps",
            round(rate / 1000, 4),
            average_limit,
            level=logging.WARNING,
            predicted_video_kbps=predicted,
            output_video_kbps=rate / 1000,
            output_bitrate_source=method,
            max_average_video_kbps=average_limit,
        )
    elif predicted:
        event(
            "bitrate_check",
            "AV1 video %.1f kbps estimated, %.1f kbps measured (%s)",
            predicted, rate / 1000, method,
            predicted_video_kbps=predicted,
            output_video_kbps=rate / 1000,
            output_bitrate_source=method,
        )
    if limit and rate > limit * 1000:
        event(
            "bitrate_warning",
            "Video averaged %.1f kbps, exceeding the SVT cap of %d kbps",
            rate / 1000,
            limit,
            level=logging.WARNING,
            output_video_kbps=rate / 1000,
            max_video_kbps=limit,
        )


def process(path, dest, signature, config, state, dry, metrics=None, *, journal=None):
    if metrics is None:
        metrics = {}
    stage("preflight")
    if not dry and os.path.lexists(dest):
        raise media.Review(f"Destination exists: {dest}")
    m = config["media"]
    stage("probe")
    info = media.probe(path, m)
    log.debug("Source %s", info)
    stage("analysis")
    requested = config
    with tempfile.TemporaryDirectory(dir=state) as samples:
        config = policy.tune_job(path, info, config, samples, metrics)
        stage("analysis")
        with sample_cache(state, samples):
            crf, reason, scale = policy.decide(path, info, config, samples, metrics)
    action = "stream copy" if crf is None else f"encode CRF {crf}"
    metrics.update(action="copy" if crf is None else "encode", crf=crf, reason=reason)
    limit = config["encode"].get("max_video_kbps", 0)
    average_limit = config["encode"].get("max_average_video_kbps", 0)
    if limit and crf is not None:
        predicted = metrics["predicted_video_kbps"]
        event(
            "bitrate_estimate",
            "Estimated video %.1f kbps, SVT cap %d kbps",
            predicted,
            limit,
            level=logging.WARNING if predicted > limit else logging.INFO,
            predicted_video_kbps=predicted,
            max_video_kbps=limit,
        )
    metrics.update(
        output_width=scale.width if scale else metrics.get("width"),
        output_height=scale.height if scale else metrics.get("height"),
    )
    if scale:
        action += f" at {scale.width}x{scale.height}"
    stage("decision")
    event(
        "decision",
        "%s%s (%s) -> %s",
        "DRY RUN " if dry else "",
        action,
        reason,
        dest,
        **metrics,
    )
    if dry:
        return
    staging = config.get("staging", dest.parent / ".encoder-staging")
    tmp = config.get("pending", staging / "pending.mp4")
    prepared = False
    try:
        monitor.check_interrupted()
        stage(metrics["action"])
        media.mux(path, tmp, info, config, crf, scale=scale)
        savings = (signature[0] - tmp.stat().st_size) * 100 / signature[0]
        if crf is not None and savings < config["encode"]["min_savings"]:
            metrics.update(
                action="copy",
                crf=None,
                reason="actual savings below threshold",
                discarded_encode_bytes=tmp.stat().st_size,
                output_width=metrics.get("width"),
                output_height=metrics.get("height"),
            )
            event(
                "fallback",
                "Actual savings %.2f%% too low, switching to stream copy",
                savings,
                **metrics,
            )
            stage("copy")
            tmp.unlink()
            crf = None
            scale = None
            media.mux(path, tmp, info, config, crf)
        stage("validation")
        output = media.validate(
            tmp,
            info,
            m,
            crf is not None,
            expected_pixel_format=config["encode"]["pixel_format"],
            scale=scale,
        )
        if crf is not None and (limit or average_limit or "predicted_video_kbps" in metrics):
            check_video_bitrate(tmp, output, limit, metrics, average_limit=average_limit)
        metrics.update(metadata_checked=m["remove_tags"], decode_checked=m["verify_decode"])
        monitor.check_interrupted()
        stage("publish")
        if stamp(path) != signature:
            raise RuntimeError("Input changed during processing")
        size = tmp.stat().st_size
        metrics.update(
            output_bytes=size,
            saved_bytes=signature[0] - size,
            savings_percent=round((signature[0] - size) * 100 / signature[0], 3),
        )
        if journal is not None:
            db, job, started = journal
            encoding_signature = None
            if crf is not None:
                encoding_signature = library.encoding_signature(
                    requested, requested["encode"]["profile"],
                    automatic=requested.get("route", "default") == "default",
                )
            prepare(db, tmp, signature, job, metrics, started, encoding_signature=encoding_signature)
            prepared = True
            if path.is_symlink() or stamp(path) != signature:
                raise PublicationError("Input changed during publication")
        if "output_fd" in config:
            os.link(tmp, dest.name, dst_dir_fd=config["output_fd"])
        else:
            os.link(tmp, dest)  # atomic publication, never overwrite
        event(
            "published",
            "Published %s actual savings %.2f%%",
            dest,
            metrics["savings_percent"],
            **metrics,
        )
    except Exception as exc:
        if prepared or isinstance(exc, sqlite3.Error):
            raise PublicationError(
                "Publication interrupted. Restart to reconcile staged output."
            ) from exc
        raise
    finally:
        if not prepared:
            tmp.unlink(missing_ok=True)


def move_to_errors(path, directory, signature, report):
    """Use a unique case folder so duplicate input names never collide."""

    def unchanged():
        if path.resolve() != path.absolute() or stamp(path) != signature:
            raise OSError("Input changed, refusing to move it")

    unchanged()
    case = directory / f"{path.name[:48]}--{uuid.uuid4().hex[:12]}"
    case.mkdir(mode=0o750)  # Allow the NAS group to inspect the report.
    target = case / path.name
    reason = case / "reason.json"
    partial = case / ".partial"
    try:
        reason.write_text(json.dumps(report, indent=2, ensure_ascii=True) + "\n", encoding="utf8")
        unchanged()
        try:
            path.rename(target)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            # Separate Docker bind mounts can cross a mount boundary even on one NAS.
            with path.open("rb") as source, partial.open("xb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
            if not filecmp.cmp(path, partial, shallow=False):
                raise OSError("Error copy differs from source")
            shutil.copystat(path, partial)
            unchanged()
            partial.rename(target)
            unchanged()
            path.unlink()
    except OSError:
        # Once the target exists, retain it even if removing the source failed.
        if not target.exists():
            partial.unlink(missing_ok=True)
            reason.unlink(missing_ok=True)
            case.rmdir()
        raise
    return target


def watch_files(watch, w):
    """Walk in a stable order. Prune our own folders even through Docker bind mounts."""

    def identity(path):
        info = path.stat()
        return info.st_dev, info.st_ino

    visited = set()
    for key in ("output_dir", "state_dir", "error_dir"):
        if w.get(key) and Path(w[key]).is_dir():
            visited.add(identity(Path(w[key])))

    def scan_error(exc):
        if Path(exc.filename) == watch:
            raise exc
        log.warning("Cannot scan folder: %s", exc)

    for root, dirs, files in os.walk(watch, onerror=scan_error, followlinks=False):
        folder = Path(root)
        try:
            folder_id = identity(folder)
        except OSError as exc:
            scan_error(exc)
            dirs.clear()
            continue
        if folder_id in visited or folder.is_symlink():
            dirs.clear()
            continue
        visited.add(folder_id)
        if w.get("recursive", False):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        else:
            dirs[:] = [d for d in w.get("folders", {}) if d in dirs] if folder == watch else []
        for name in sorted(files):
            if not name.startswith(".") and Path(name).suffix.lower() in w["extensions"]:
                yield folder / name


def with_profile(cfg, profile, route):
    return {**cfg, "route": route, "encode": {**cfg["encode"], "profile": profile}}


def scan(args, cfg, db, seen, queue=None):
    w = cfg["watch"]
    watch, output = [Path(w[k]).resolve() for k in ("watch_dir", "output_dir")]
    recursive = w.get("recursive", False)
    paths = [Path(os.path.abspath(args.file))] if args.file else list(watch_files(watch, w))
    if args.file and not paths[0].is_file():
        raise FileNotFoundError(paths[0])
    failed = 0
    entries = []
    cooling = []
    for path in paths:
        below_watch = path.is_relative_to(watch)
        source = path.relative_to(watch) if below_watch else Path(path.name)
        profile = None
        if len(source.parts) == 2 or (recursive and len(source.parts) > 1):
            profile = w.get("folders", {}).get(source.parts[0])
        in_watch = below_watch and (recursive or path.parent == watch or profile is not None)
        if (
            path.is_symlink()
            or any(part.startswith(".") for part in source.parts)
            or path.suffix.lower() not in w["extensions"]
            or (args.file and in_watch and path.resolve() != path)
        ):
            if args.file:
                raise ValueError("Unsupported, hidden or symlink input")
            continue
        if not path.is_file():
            continue
        try:
            signature = stamp(path)
        except FileNotFoundError:
            continue
        dest = output / path.with_suffix(".mp4").name
        if recursive and in_watch:
            dest = output / source
            if source.suffix.lower() != ".mp4":
                dest = dest.with_suffix(".mp4")
        key = library.job_id(path, signature[:2], output)
        row = db.execute(
            "SELECT status, attempts, updated, completed FROM jobs WHERE id=?", (key,)
        ).fetchone()
        attempts = 0
        # A quarantined original that reappears in the inbox was returned for another try.
        if row and row[0] == "quarantined":
            row = None
        if row and not args.dry_run:
            status, attempts, updated, completed = row
            if completed and (not args.once or os.path.lexists(dest)):
                continue
            if status == "done" or args.retry:
                attempts = 0
            elif status == "review" or attempts >= w["max_attempts"]:
                failed += 1
                continue
            elif time.time() - updated < w["retry_seconds"]:
                cooling.append(key)
                failed += 1
                continue
        previous = seen.get(path)
        if previous is None:
            trace_id = uuid.uuid4().hex
            event(
                "retry" if row else "detected",
                "%s %s (%s)",
                "Retrying" if row else "Detected",
                path,
                history.size(signature[0]),
                source=str(path),
                destination=str(dest),
                input_bytes=signature[0],
                trace_id=trace_id,
                waiting="settle" if signature[0] else "empty",
            )
        else:
            trace_id = previous[2]
        if previous is None or previous[0] != signature:
            seen[path] = signature, time.monotonic(), trace_id
        job_config = cfg
        if profile and cfg.get("route") != "cli":
            job_config = with_profile(cfg, profile, "folder")
        entries.append((path, signature, key, dest, job_config, attempts, trace_id, in_watch))
    if queue is not None:
        # Retain the queue order across scans and restarts, including files sent to the back.
        positions = dict(queue.execute("SELECT id, position FROM queue WHERE position >= 0"))
        entries.sort(key=lambda entry: positions.get(entry[2], float("inf")))
        monitor.sync(
            queue,
            (
                (
                    key,
                    str(path.relative_to(watch))
                    if recursive and path.is_relative_to(watch)
                    else path.name,
                    config["encode"]["profile"],
                    signature[0],
                    str(dest.relative_to(output)),
                    i,
                )
                for i, (path, signature, key, dest, config, *_) in enumerate(entries)
            ),
            cooling,
        )
    failed += process_entries(args, cfg, db, seen, queue, entries)
    for old in seen.keys() - set(paths):
        event(
            "removed",
            "Input disappeared before processing %s",
            old,
            source=str(old),
            trace_id=seen[old][2],
        )
        del seen[old]
    return int(bool(failed))


def process_entries(args, cfg, db, seen, queue, entries, *, added=None):
    imported = added is not None
    w = cfg["watch"]
    default_output, state = (Path(w[k]).resolve() for k in ("output_dir", "state_dir"))
    failed = count = 0
    for path, signature, key, dest, job_config, attempts, trace_id, in_watch in entries:
        output_base = job_config.get("output_base", "")
        output = job_config.get("output_root", default_output)
        if args.limit and count >= args.limit:
            break
        if not signature[0]:
            failed += 1
            continue
        wait = 0 if imported else w["settle_time"] - (time.monotonic() - seen[path][1])
        if wait > 0:
            if not args.once:
                continue
            time.sleep(wait)
        if (
            path.is_symlink()
            or (in_watch and path.resolve() != path)
            or not path.is_file()
            or stamp(path) != signature
        ):
            event(
                "unstable",
                "Still changing, skipping %s",
                path,
                level=logging.WARNING,
                source=str(path),
                trace_id=trace_id,
            )
            if imported:
                monitor.release(queue, key, keep=False)
            failed += 1
            continue
        count += 1
        default = str(dest.relative_to(output))
        try:
            relative = default
            if queue is not None:
                claimed = monitor.claim(
                    queue, key, default, trace_id, expected_base=output_base, expected_added=added
                )
                if claimed is None:
                    break
                relative, override = claimed
                if override:
                    if override not in cfg["profiles"]:
                        raise ValueError(f"Unknown queue profile: {override}")
                    job_config = with_profile(cfg, override, "queue")
            dest = output / relative
            if imported and "/" in relative:
                # Recheck mirrored folders after the scan, including nested state/error mounts.
                library.Library(w).output_folder(
                    str(Path(output_base or library.default_output(w)) / Path(relative).parent)
                )
            if not imported and relative != default and os.path.lexists(dest):
                raise FileExistsError(dest)
            if output_base:
                # Only create the output tree once the queue has actually claimed the job.
                root = Path(w["watch_dir"]).resolve()
                staging = output.relative_to(root) / ".rabbit-output"
                with monitor.output_folder(root, staging / "file") as fd:
                    pending = adjacent_pending(output, key)
                    try:
                        os.unlink(pending.name, dir_fd=fd)
                    except FileNotFoundError:
                        pass
                job_config = dict(job_config, pending=pending)
            if not args.dry_run and (output_base or "/" in relative):
                with monitor.output_folder(output, relative) as fd:
                    job_config = dict(
                        job_config,
                        output_fd=os.dup(fd),
                        staging=output / ".encoder-staging",
                    )
        except ValueError, OSError:
            log.exception("Cannot apply job settings for %s: %s", path, dest)
            if imported:
                event(
                    "review",
                    "Check the profile and output path for %s",
                    path,
                    source=str(path),
                    job_id=key,
                    trace_id=trace_id,
                    input_bytes=signature[0],
                    profile=job_config["encode"]["profile"],
                    elapsed_seconds=0,
                    error="Invalid profile or output path",
                )
            if queue is not None:
                monitor.release(queue, key, keep=not imported)
            failed += 1
            continue
        with history.job_context(
            source=str(path),
            destination=str(dest),
            job_id=key,
            trace_id=trace_id,
            attempt=attempts + 1,
            output_base=output_base,
            input_bytes=signature[0],
            profile=job_config["encode"]["profile"],
        ) as job:
            started = time.monotonic()
            event("started", "Processing %s", path)
            status, error = "done", ""
            metrics = {}
            try:
                with monitor.running(job, metrics, queue):
                    process(
                        path,
                        dest,
                        signature,
                        job_config,
                        state,
                        args.dry_run,
                        metrics,
                        journal=(db, job, started),
                    )
            except monitor.Interrupted:
                kept = monitor.release(queue, key, keep=True)
                reason = "Kept in the queue. This file will start over." if kept else "Removed from the queue."
                event(
                    "interrupted",
                    "Stopped %s. %s",
                    path,
                    reason,
                    removed_from_queue=not kept,
                    error=reason,
                    elapsed_seconds=round(time.monotonic() - started, 3),
                    **metrics,
                )
                seen.pop(path, None)
                continue
            except PublicationError:
                raise
            except Exception as exc:  # noqa: BLE001 - isolate failures to the current file
                status = "review" if isinstance(exc, media.Review) else "failed"
                error = str(exc)
                failed += 1
                retry = status == "failed" and attempts + 1 < w["max_attempts"] and not args.dry_run
                event(
                    status,
                    "%s %s: %s",
                    status,
                    path,
                    error,
                    level=logging.ERROR,
                    exc_info=True,
                    error=error,
                    error_type=type(exc).__name__,
                    retry_after_seconds=w["retry_seconds"] if retry else None,
                    elapsed_seconds=round(time.monotonic() - started, 3),
                    **metrics,
                )
                if not args.dry_run and not retry and w["error_dir"] and in_watch:
                    report = {
                        **job,
                        "timestamp": datetime.now(UTC).isoformat(),
                        "status": status,
                        "error": error,
                        "error_type": type(exc).__name__,
                        "metrics": metrics,
                    }
                    stage("report" if imported else "quarantine")
                    try:
                        directory = Path(w["error_dir"])
                        if imported:
                            case = directory / trace_id
                            case.mkdir(mode=0o750)
                            (case / "reason.json").write_text(json.dumps(report, indent=2) + "\n")
                        else:
                            moved = move_to_errors(path, directory, signature, report)
                    except OSError:
                        event(
                            "quarantine_failed",
                            "Could not record failure for %s in %s",
                            path,
                            w["error_dir"],
                            level=logging.ERROR,
                            exc_info=True,
                        )
                    else:
                        if not imported:
                            status = "quarantined"
                            event(
                                "quarantined",
                                "Moved %s to %s",
                                path,
                                moved,
                                error_path=str(moved),
                                outcome=status,
                                error=error,
                            )
            finally:
                if "output_fd" in job_config:
                    os.close(job_config["output_fd"])
            if not args.dry_run:
                stage("record")
                record(db, key, path, status, attempts + 1, error)
                if status == "done":
                    job_config.get("pending", output / ".encoder-staging" / "pending.mp4").unlink(
                        missing_ok=True
                    )
            if status == "done":
                stage("complete")
                event(
                    "dry_run" if args.dry_run else "done",
                    "Finished %s",
                    path,
                    elapsed_seconds=round(time.monotonic() - started, 3),
                    **metrics,
                )
            if queue is not None:
                monitor.release(
                    queue, key, keep=status == "failed" and retry, delay=w["retry_seconds"]
                )
        seen.pop(path, None)
    return failed


def process_queue(args, cfg, db, queue):
    """Read one ready row at a time so imports and queue edits survive concurrent work."""
    w = cfg["watch"]
    if queue.execute("SELECT paused FROM control").fetchone()[0]:
        return False
    row = monitor.next_ready(queue)
    if not row:
        return False
    key, name, default, added, size, queued_profile, output_base = row
    previous = db.execute(
        "SELECT status, attempts, updated FROM jobs WHERE id=?", (key,)
    ).fetchone()
    same_batch = previous and previous[2] >= added
    if same_batch and (previous[0] in ("done", "review") or previous[1] >= w["max_attempts"]):
        # A restart can occur between recording the result and releasing the queue row.
        monitor.release(queue, key, keep=False)
        return True
    attempts = previous[1] if same_batch else 0
    if attempts and previous[2] + w["retry_seconds"] > time.time():
        with queue:
            queue.execute(
                "UPDATE queue SET ready_at=? WHERE id=?", (previous[2] + w["retry_seconds"], key)
            )
        return True
    trace = uuid.uuid4().hex
    path = Path(w["watch_dir"]).resolve() / name
    try:
        root = library.Library(w)
        parts = library.parts(name)
        if not parts:
            raise ValueError("Missing input path")
        parent = root.folder("/".join(parts[:-1]))
        path = parent / parts[-1]
        if path.is_symlink() or not path.is_file() or path.resolve() != path:
            raise ValueError("Source missing or no longer a regular file. Scan the folder again.")
        signature = stamp(path)
        if library.job_id(path, signature[:2], root.output) != key:
            raise ValueError("Source changed since the scan. Scan the folder again.")
        output = root.output_folder(output_base or root.default)
        dest = output / monitor.check_path(default)
    except (ValueError, OSError) as exc:
        event(
            "review",
            "Cannot use queued input %s: %s",
            path,
            exc,
            level=logging.WARNING,
            trace_id=trace,
            job_id=key,
            source=str(path),
            input_bytes=size,
            elapsed_seconds=0,
            profile=queued_profile,
            error=str(exc),
        )
        record(db, key, path, "review", attempts, str(exc))
        monitor.release(queue, key, keep=False)
        return True
    job_config = cfg
    profile = w.get("folders", {}).get(parts[0])
    if profile and len(parts) > 1:
        job_config = with_profile(cfg, profile, "folder")
    event(
        "retry" if attempts else "detected",
        "Queued input %s (%s)",
        path,
        history.size(signature[0]),
        job_id=key,
        source=str(path),
        destination=str(dest),
        input_bytes=signature[0],
        trace_id=trace,
    )
    if output_base:
        job_config = dict(job_config, output_base=output_base, output_root=output)
    entry = (path, signature, key, dest, job_config, attempts, trace, True)
    process_entries(args, cfg, db, {}, queue, [entry], added=added)
    return True


def lock_file(path):
    lock = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock
    except Exception:
        lock.close()
        raise


@contextmanager
def sample_cache(state, temp):
    # Cover the entire VMAF ladder. A concurrent CLI run can still reuse its own samples.
    try:
        lock = lock_file(state / ".sample-cache.lock")
    except OSError as exc:
        log.warning("Using a temporary ab-av1 cache: %s", exc)
        previous = os.environ.get("XDG_CACHE_HOME")
        os.environ["XDG_CACHE_HOME"] = str(temp)
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop("XDG_CACHE_HOME", None)
            else:
                os.environ["XDG_CACHE_HOME"] = previous
    else:
        with lock:
            yield


def prune_cache(state, days):
    """Expire whole ab-av1 databases, including those from older encoder builds."""
    root = state / "cache"
    if not root.is_dir() or root.is_symlink():
        return
    cutoff = time.time() - days * 86400
    try:
        with lock_file(state / ".sample-cache.lock"):
            for build in root.iterdir():
                if not re.fullmatch(r"[0-9a-f]{16}", build.name) or build.is_symlink():
                    continue
                parent = build / "ab-av1"
                db = parent / "sample-encode-cache"
                if parent.is_symlink() or db.is_symlink() or not db.is_dir():
                    continue
                # Creating the database changes its parent's mtime. Writes inside it do not.
                if parent.stat().st_mtime > cutoff:
                    continue
                size = sum(p.lstat().st_size for p in db.rglob("*") if p.is_file())
                shutil.rmtree(db)
                with suppress(OSError):
                    parent.rmdir()
                    build.rmdir()
                event(
                    "cache_reset",
                    "Removed expired ab-av1 cache %s (%s)",
                    build.name,
                    history.size(size),
                    build_id=build.name,
                    removed_bytes=size,
                )
    except OSError as exc:
        log.warning("Deferred ab-av1 cache cleanup: %s", exc)


def lock_staging(output, db=None, watch=None):
    staging = output / ".encoder-staging"
    if staging.is_symlink():
        raise ValueError("Unsafe output staging folder")
    staging.mkdir(exist_ok=True)
    lock = lock_file(staging / "worker.lock")
    try:
        pending = staging / "pending.mp4"
        if db is not None:
            recover(db, output, pending, watch)
        if pending.exists():
            event(
                "recovery",
                "Discarding interrupted output %s",
                pending,
                level=logging.WARNING,
            )
            pending.unlink()
        return lock
    except Exception:
        lock.close()
        raise


def check_grain(paths, cfg):
    """Preview automatic routing without folder or profile overrides."""
    detection = {**cfg["grain_detection"], "mode": "auto"}
    preview = {**cfg, "grain_detection": detection}
    settings.validate(preview)
    positions = ", ".join(f"{p:.0%}" for p in detection["positions"])
    print(
        f"Samples at {positions}. Need {detection['min_hits']} scores >= {detection['threshold']}."
    )
    failed = False
    count = 0
    for source in paths:
        try:
            files = sorted(source.iterdir()) if source.is_dir() else [source]
        except OSError as exc:
            print(f"{source}: {exc}", file=sys.stderr)
            failed = True
            continue
        for path in files:
            if path != source and (
                path.is_symlink()
                or not path.is_file()
                or path.suffix.lower() not in cfg["watch"]["extensions"]
            ):
                continue
            count += 1
            try:
                resolved = path.resolve(strict=True)
                info = media.probe(resolved, cfg["media"])
                video = media.main_video(info)
                passthrough = not policy.can_encode(video, cfg["encode"])
                metrics = {}
                with tempfile.TemporaryDirectory() as temp:
                    policy.tune_job(resolved, info, preview, temp, metrics, preview=True)
                if "grain_skipped" in metrics:
                    print(f"{path}: skipped ({metrics['grain_skipped']})")
                    continue
                scores = ", ".join("n/a" if x is None else str(x) for x in metrics["grain_scores"])
                route = "passthrough" if passthrough else metrics["profile"]
                print(f"{path}: [{scores}]  hint={metrics['grain_hint']}  auto={route}")
            except (
                OSError,
                ValueError,
                RuntimeError,
                media.Review,
                subprocess.TimeoutExpired,
            ) as exc:
                failed = True
                print(f"{path}: {exc}", file=sys.stderr)
    if not count:
        print("No videos found.", file=sys.stderr)
    return int(failed or not count)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", type=Path, help="standalone TOML file, bypassing config.local.toml"
    )
    parser.add_argument("--once", action="store_true", help="scan one batch then exit")
    parser.add_argument("--file", type=Path, help="process one file then exit")
    parser.add_argument(
        "--check-grain",
        type=Path,
        nargs="+",
        metavar="PATH",
        help="preview grain detection on files or folders without starting the worker",
    )
    parser.add_argument("--limit", type=int, help="maximum jobs in a single batch")
    parser.add_argument("--retry", action="store_true", help="retry review and failed jobs once")
    parser.add_argument(
        "--dry-run", action="store_true", help="sample only, no output or job records"
    )
    parser.add_argument(
        "--downscale-4k",
        action=argparse.BooleanOptionalAction,
        help="override 4K to 1080p downscaling for this run",
    )
    parser.add_argument("--profile")
    parser.add_argument("--quality", choices=["clean", "unknown", "degraded"])
    args = parser.parse_args()
    args.once = bool(args.once or args.file or args.dry_run or args.retry or args.limit)
    cfg = load_config(args)
    if args.check_grain:
        return check_grain(args.check_grain, cfg)
    w = cfg["watch"]
    directory = history.configure(w, Path(w["state_dir"]), args.dry_run)
    event(
        "startup",
        "Writing daily logs to %s",
        directory,
        python=sys.version,
        config=cfg,
        arguments=sys.argv[1:],
    )
    try:
        return run_worker(args, cfg, parser)
    except Exception, SystemExit:
        log.exception("Worker stopped with an error")
        raise


def configure_tools(cfg, state):
    versions = media.check_tools(cfg["encode"]["enabled"], cfg["encode"]["pixel_format"])
    # Avoid reusing quality estimates from a different encoder or scoring build.
    build_id = hashlib.sha256(repr(versions).encode()).hexdigest()[:16]
    os.environ["XDG_CACHE_HOME"] = str(state / "cache" / build_id)


def run_worker(args, cfg, parser):
    w = cfg["watch"]
    watch, output, state = [Path(w[k]).resolve() for k in ("watch_dir", "output_dir", "state_dir")]
    if Path(w["output_dir"]).is_symlink():
        parser.error("The output directory must not be a symbolic link")
    if watch == output or state in (watch, output):
        parser.error("Use separate watch, output and state directories")
    if watch.is_relative_to(output) or watch.is_relative_to(state):
        parser.error("Keep the library outside output and state directories")
    errors = Path(w["error_dir"]).resolve() if w["error_dir"] else None
    if errors in (watch, output, state):
        parser.error("Use a separate error directory")
    for folder in w.get("folders", {}):
        if watch / folder in (output, state, errors):
            parser.error("Profile folders must be separate from output, state and errors")
    if not args.file and not watch.is_dir():
        parser.error(f"Library directory not found: {watch}")
    state.mkdir(parents=True, exist_ok=True)
    if not args.config and not args.dry_run:
        settings.create_example(state)
    configure_tools(cfg, state)
    db = sqlite3.connect(":memory:" if args.dry_run else state / "jobs.sqlite3")
    init_database(db)
    if not args.dry_run:
        if errors and (not args.file or args.file.resolve().is_relative_to(watch)):
            errors.mkdir(parents=True, exist_ok=True)
            if any(errors.samefile(folder) for folder in (watch, output, state) if folder.exists()):
                parser.error("Error directory is mounted over another worker directory")
        output.mkdir(parents=True, exist_ok=True)
        _lock = lock_staging(output, db, w)  # held until the worker exits
    log.info("Library %s output %s profile %s", watch, output, cfg["encode"]["profile"])
    if args.once:
        if not args.dry_run:
            prune_cache(state, w["retention_days"])
        return scan(args, cfg, db, {})
    return run_queue(args, cfg, db)


def reload_settings(args, cfg, state, changes):
    if args.config or not (candidate := changes.read(state, cfg)):
        return cfg
    try:
        apply_options(args, candidate)
        if any(candidate["encode"][k] != cfg["encode"][k] for k in ("enabled", "pixel_format")):
            configure_tools(candidate, state)
        if any(candidate["watch"][k] != cfg["watch"][k] for k in ("log_level", "retention_days")):
            history.configure(candidate["watch"], state, args.dry_run)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        log.error("Keeping previous settings. Cannot apply %s: %s", settings.LOCAL, exc)
        return cfg
    event("settings", "Loaded %s", settings.LOCAL, config=candidate)
    return candidate


def run_queue(args, cfg, db):
    state = Path(cfg["watch"]["state_dir"]).resolve()
    queue, stop = monitor.start(state, lambda: max(1, cfg["dashboard"]["refresh_seconds"]))
    changes = settings.LocalChanges()
    previous_state = None
    last_cleanup = None
    try:
        while True:
            cfg = reload_settings(args, cfg, state, changes)
            w = cfg["watch"]
            try:
                cleanup = (datetime.now(UTC).date(), w["retention_days"])
                if cleanup != last_cleanup:
                    prune_cache(state, w["retention_days"])
                    last_cleanup = cleanup
                mode = monitor.control_state(queue)
                if mode != previous_state:
                    event("queue_state", "Queue is %s", mode, queue_state=mode)
                    previous_state = mode
                if process_queue(args, cfg, db, queue):
                    continue
            except OSError:
                log.exception("Queue check failed, retrying")
            time.sleep(w["poll_interval"])
    finally:
        stop.set()
        queue.close()


if __name__ == "__main__":
    raise SystemExit(main())
