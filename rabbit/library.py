"""Browse mounted folders and queue explicit one-time imports."""

import hashlib
import json
import os
import sqlite3
import stat
import time
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path

from . import monitor


def job_id(path, signature, output):
    # Keep the original ID format independent of layout and subsequent queue edits.
    flat = output / path.with_suffix(".mp4").name
    return hashlib.sha256(repr((str(path), signature[:2], str(flat))).encode()).hexdigest()


def parts(value):
    if not isinstance(value, str) or len(value) > 4096:
        raise ValueError("Choose a folder inside the selected mount.")
    if not value:
        return []
    names = value.split("/")
    if any(not visible(name) for name in names):
        raise ValueError("Choose a folder inside the selected mount.")
    return names


def visible(name):
    return bool(name) and not name.startswith(".") and "\\" not in name and name.isprintable()


def managed_output(path):
    return path.name.casefold() == "output" and os.path.lexists(path / ".rabbit-output")


def identity(info):
    return info.st_dev, info.st_ino


def default_output(watch):
    """Dashboard paths stay the same when the demo uses temporary host directories."""
    output = Path(watch["output_dir"])
    root = Path(watch["watch_dir"])
    if output.is_relative_to(root):
        return str(Path("/library") / output.relative_to(root))
    return "/output"


def display_path(value, watch):
    for key, mount in (("output_dir", default_output(watch)), ("watch_dir", "/library")):
        if value and Path(value).is_relative_to(watch[key]):
            return str(Path(mount) / Path(value).relative_to(watch[key]))
    return value


class Library:
    def __init__(self, watch):
        self.root = Path(watch["watch_dir"]).resolve(strict=True)
        output = Path(watch["output_dir"])
        if output.is_symlink():
            raise ValueError("The output folder cannot be a symbolic link.")
        self.output = output.resolve()
        self.default = default_output(watch)
        self.extensions = set(watch["extensions"])
        self.excluded = set()
        self.private = set()
        for key in ("output_dir", "state_dir", "error_dir"):
            if watch.get(key):
                path = Path(watch[key]).resolve()
                if self.root.is_relative_to(path):
                    raise ValueError("Keep the library outside output, state and errors.")
                if path.exists():
                    ident = identity(path.stat())
                    self.excluded.add(ident)
                    if key != "output_dir":
                        self.private.add(ident)

    def folder(self, relative, *, output=False, browsing=False, create=False):
        path = self.output if output else self.root
        blocked = self.private if browsing else self.excluded
        root_id = identity(path.stat())
        if root_id in blocked:
            raise ValueError("Check the library mount.")
        names = parts(relative)
        for index, name in enumerate(names):
            child = path / name
            try:
                info = child.lstat()
            except FileNotFoundError:
                if create:
                    self.check_write(path)
                    return path.joinpath(*names[index:])
                raise ValueError("Folder not found. Choose an existing folder.") from None
            if (
                not stat.S_ISDIR(info.st_mode)
                or identity(info) in blocked
                or identity(info) == root_id
            ):
                raise ValueError("This folder is unavailable.")
            if not browsing and managed_output(child):
                raise ValueError("Select a source folder inside the library.")
            path = child
        if create:
            self.check_write(path)
        return path

    @staticmethod
    def check_write(folder):
        if not os.access(folder, os.W_OK | os.X_OK):
            raise ValueError("The destination is read-only here. Choose a writable folder.")

    def output_folder(self, value, *, browse=False):
        """Only the library and optional output mount are writable from the dashboard."""
        if not isinstance(value, str) or value.endswith("/") or "//" in value:
            raise ValueError("Choose an output folder.")
        mount = "/library"
        if self.default == "/output" and (value == "/output" or value.startswith("/output/")):
            mount = "/output"
        if value != mount and not value.startswith(mount + "/"):
            raise ValueError("Choose a folder inside a mounted location.")
        relative = value[len(mount) + 1 :]
        if relative:
            monitor.check_path(relative + "/file.mp4")
        return self.folder(relative, output=mount == "/output", browsing=True, create=not browse)

    def destination(self, value):
        """Split an absolute dashboard path into a queue base and a relative MP4 path."""
        folder, _, filename = value.rpartition("/")
        if not folder or "//" in value or not filename:
            raise ValueError("Enter a full output path.")
        target = self.output_folder(folder) / monitor.check_path(filename)
        if os.path.lexists(target):
            raise ValueError("This output file already exists.")
        if folder == self.default or folder.startswith(self.default + "/"):
            return "", monitor.check_path(value[len(self.default) + 1 :])
        return folder, filename

    def contents(self, folder, *, directories_only=False):
        folders, files = [], []
        blocked = self.private if directories_only else self.excluded
        with os.scandir(folder) as entries:
            for entry in entries:
                if not visible(entry.name):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if identity(entry.stat(follow_symlinks=False)) not in blocked and (
                        directories_only or not managed_output(Path(entry.path))
                    ):
                        folders.append(entry.name)
                elif (
                    not directories_only
                    and Path(entry.name).suffix.lower() in self.extensions
                    and entry.is_file(follow_symlinks=False)
                ):
                    files.append(entry.name)
        return sorted(folders, key=str.casefold), sorted(files, key=str.casefold)

    def videos(self, folder, recursive, skip=None, selected_files=None):
        pending, seen = [folder], set()
        while pending:
            current = pending.pop()
            if current == skip:
                continue
            info = current.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or identity(info) in self.excluded
                or identity(info) in seen
            ):
                continue
            seen.add(identity(info))
            folders, files = self.contents(current)
            if selected_files is not None:
                if not selected_files.issubset(files):
                    raise ValueError("A selected video is unavailable. Choose the files again.")
                files = [name for name in files if name in selected_files]
            for name in files:
                path = current / name
                info = path.lstat()
                if stat.S_ISREG(info.st_mode):
                    yield path, (info.st_size, info.st_mtime_ns)
            if recursive and selected_files is None:
                pending.extend(current / name for name in reversed(folders))


def default_profile(config, name):
    folder, _, _ = name.partition("/")
    return config["watch"].get("folders", {}).get(folder, config["encode"]["profile"])


def encoding_signature(config, profile, *, automatic):
    encode = dict(config["encode"], profile=profile)
    options = [encode, config["media"], config["profiles"][profile]]
    detection = config.get("grain_detection", {})
    if automatic and profile == "live" and detection.get("mode") == "auto":
        options.extend([detection, config["profiles"]["grain"]])
    return hashlib.sha256(json.dumps(options, sort_keys=True).encode()).hexdigest()


def plan(config, state, data):
    """Preview and commit share eligibility checks. A changed selection needs a new preview."""
    w = config["watch"]
    library = Library(w)
    action = data.get("action")
    if action == "browse_output":
        if "path" in data:
            target = library.output_folder(data["path"], browse=True)
        else:
            target = library.folder(data.get("folder"), output=True, browsing=True)
        folders, _ = library.contents(target, directories_only=True)
        return {"folders": folders}
    folder = library.folder(data.get("folder"))
    if action == "browse":
        folders, files = library.contents(folder)
        return {"folders": folders, "videos": len(files), "files": files}
    layout, recursive = data.get("layout"), data.get("recursive")
    if (
        action not in ("preview", "add")
        or layout not in ("flat", "mirror")
        or type(recursive) is not bool
    ):
        raise ValueError("Choose a layout and whether to include subfolders.")
    if folder == library.root:
        raise ValueError("Choose an input folder inside the library.")
    selected_files = None
    if "files" in data:
        files = data["files"]
        if not isinstance(files, list) or not files or not all(isinstance(f, str) for f in files):
            raise ValueError("Select at least one video in this folder.")
        selected_files = set(files)
    beside = data.get("beside", False)
    if type(beside) is not bool or (beside and (data.get("prefix") or data.get("output"))):
        raise ValueError("Choose one output location.")
    if beside:
        target = "/library/" + data["folder"] + "/output"
    elif "output" in data:
        target = data["output"]
    else:
        target = str(Path(library.default).joinpath(*parts(data.get("prefix", ""))))
    output = library.output_folder(target)
    if output == folder:
        raise ValueError("Choose a different output folder or save in an output subfolder.")
    selected, prefix = target, Path()
    if output.is_relative_to(library.output):
        selected, prefix = "", output.relative_to(library.output)
    base = selected or library.default
    profile = data.get("profile", "")
    if not isinstance(profile, str) or (profile and profile not in config["profiles"]):
        raise ValueError("Choose an available profile.")
    counts = {"found": 0, "queued": 0, "conflicts": 0, "empty": 0}
    candidates = []
    conflicts, existing = [], []
    with closing(sqlite3.connect((state / "jobs.sqlite3").as_uri() + "?mode=ro", uri=True)) as jobs:
        completed = dict(jobs.execute("SELECT id, encoding_signature FROM jobs WHERE completed=1"))
        results = {
            path: (size, mtime) for path, size, mtime in jobs.execute("SELECT * FROM outputs")
        }
    checked = {}
    for path, signature in library.videos(folder, recursive, skip=output, selected_files=selected_files):
        if results.get(str(path)) == signature:
            continue
        counts["found"] += 1
        if not signature[0]:
            counts["empty"] += 1
            continue
        key = job_id(path, signature, library.output)
        source = path.relative_to(library.root)
        relative = path.relative_to(folder) if layout == "mirror" else Path(path.name)
        dest = prefix / (
            relative if relative.suffix.lower() == ".mp4" else relative.with_suffix(".mp4")
        )
        try:
            monitor.check_path(str(dest))
            if dest.parent not in checked:
                parent = str(Path(base) / dest.parent)
                checked[dest.parent] = library.output_folder(parent)
        except ValueError:
            counts["conflicts"] += 1
            conflicts.append(str(dest))
            continue
        if os.path.lexists(checked[dest.parent] / dest.name):
            counts["conflicts"] += 1
            existing.append(str(dest))
            continue
        default = default_profile(config, str(source))
        candidates.append((key, str(source), default, signature[0], str(dest), profile))

    with queue_entries(state, library.default, write=action == "add") as (db, queued, reserved):
        remaining = [row for row in candidates if row[0] not in queued]
        counts["queued"] = len(candidates) - len(remaining)
        targets = Counter(row[4].casefold() for row in remaining)
        ready = []
        for row in remaining:
            dest = row[4].casefold()
            if f"{base}/{dest}".casefold() in reserved or targets[dest] > 1:
                counts["conflicts"] += 1
                conflicts.append(row[4])
            else:
                ready.append(row)
        token = hashlib.sha256(repr((selected, ready)).encode()).hexdigest()
        if action == "add":
            if not ready or data.get("token") != token:
                if existing:
                    raise ValueError(f"Output already exists: {base}/{existing[0]}. Preview again.")
                raise ValueError("The folder or queue changed. Preview it again.")
            append_entries(db, ready, selected)
    previous = []
    same_settings = 0
    for key, source, default, _, _, override in ready:
        if key in completed:
            previous.append(source)
            automatic = not override and source.partition("/")[0] not in w.get("folders", {})
            if completed[key] == encoding_signature(config, override or default, automatic=automatic):
                same_settings += 1
    return {
        **counts,
        "completed": len(previous),
        "previous_paths": previous[:3],
        "same_settings": same_settings,
        "base": base,
        "token": token,
        "count": len(ready),
        "bytes": sum(r[3] for r in ready),
        "examples": [r[4] for r in ready[:3]],
        "existing": len(existing),
        "existing_paths": existing[:3],
        "blocked": conflicts[:3],
    }


def requeue(config, state, job, destination, profile):
    library = Library(config["watch"])
    source = Path(job["source"])
    if not source.is_relative_to(library.root):
        raise ValueError("This video is outside the mounted library.")
    name = str(source.relative_to(library.root))
    names = parts(name)
    if len(names) < 2 or source.suffix.lower() not in library.extensions:
        raise ValueError("Choose a video inside a library folder.")
    library.folder("/".join(names[:-1]))
    try:
        info = source.lstat()
    except FileNotFoundError:
        raise ValueError("The source is missing. Scan the folder again.") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("The source is missing or unavailable. Scan the folder again.")
    signature = (info.st_size, info.st_mtime_ns)
    key = job_id(source, signature, library.output)
    if key != job.get("job_id") or not info.st_size:
        raise ValueError("The source or library changed. Scan the folder again.")
    if profile and profile not in config["profiles"]:
        raise ValueError("Choose an available profile.")
    base, path = library.destination(destination)
    with queue_entries(state, library.default, write=True) as (db, queued, reserved):
        if key in queued:
            raise ValueError("This file is already in the queue.")
        if f"{base or library.default}/{path}".casefold() in reserved:
            raise ValueError("Another queued file uses this output path.")
        database = state / "jobs.sqlite3"
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as jobs:
            if jobs.execute(
                "SELECT 1 FROM outputs WHERE path=? AND size=? AND mtime=?", (str(source), *signature)
            ).fetchone():
                raise ValueError("This file is a RABBIT output.")
        row = (key, name, default_profile(config, name), info.st_size, path, profile)
        append_entries(db, [row], base)


@contextmanager
def queue_entries(state, default, *, write):
    database = state / "dashboard" / "queue.sqlite3"
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        queued, reserved = set(), set()
        for key, dest, saved in db.execute("SELECT id,destination,output_base FROM queue"):
            queued.add(key)
            reserved.add(f"{saved or default}/{dest}".casefold())
        yield db, queued, reserved


def append_entries(db, ready, selected):
    position = db.execute("SELECT coalesce(max(position),-1)+1 FROM queue").fetchone()[0]
    now = time.time()
    db.executemany(
        """INSERT INTO queue
        (id,name,profile,bytes,destination,profile_override,default_destination,position,added,ready_at,output_base)
        VALUES (?1,?2,?3,?4,?5,?6,?5,?7,?8,?8,?9)""",
        ((*row, position + i, now, selected) for i, row in enumerate(ready)),
    )
