"""Restart and control tests. All databases and media live in temporary directories."""

import json
import os
import select
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rabbit import library, media, monitor, policy, web, worker
from tests.login import sign_in

ROOT = Path(__file__).resolve().parents[1]


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.watch, self.out, self.state, self.errors = (
            self.base / name for name in ("watch", "out", "state", "errors")
        )
        for path in (self.watch, self.out, self.state, self.errors):
            path.mkdir()
        self.src = self.watch / "a.mkv"
        self.src.write_bytes(b"original")
        self.dest = self.out / "a.mp4"
        self.pending = self.out / ".encoder-staging" / "pending.mp4"
        self.db = self.enterContext(closing(sqlite3.connect(self.state / "jobs.sqlite3")))
        worker.init_database(self.db)
        self.cfg = tomllib.loads((ROOT / "config.toml").read_text())
        self.cfg["watch"].update(
            watch_dir=str(self.watch),
            output_dir=str(self.out),
            state_dir=str(self.state),
            error_dir=str(self.errors),
            settle_time=0,
            max_attempts=1,
        )
        self.args = SimpleNamespace(file=None, once=False, limit=None, retry=False, dry_run=False)
        self.database = self.state / "dashboard" / "queue.sqlite3"

    def start_queue(self):
        return self.enterContext(closing(monitor.open_queue(self.state)))

    def test_recursive_queue_and_publication(self):
        self.cfg["watch"]["recursive"] = True
        self.src.unlink()
        folders = {"Shows/Café/Season 01": "live", "grain/Film/Extras": "grain"}
        for folder in folders:
            parent = self.watch / folder
            parent.mkdir(parents=True)
            (parent / "Part 1.MP4").write_bytes(folder.encode())
        queue = self.start_queue()
        monitor.request_control(self.database, "pause")
        self.assertEqual(worker.scan(self.args, self.cfg, self.db, {}, queue), 0)
        self.assertEqual(
            set(queue.execute("SELECT name, destination, profile FROM queue")),
            {(f"{f}/Part 1.MP4", f"{f}/Part 1.MP4", profile) for f, profile in folders.items()},
        )
        self.assertEqual(list(self.out.iterdir()), [])

        def copy(src, dest, *args, **kwargs):
            dest.write_bytes(src.read_bytes())

        monitor.request_control(self.database, "resume")
        with (
            worker.lock_staging(self.out),
            patch("rabbit.media.probe"),
            patch("rabbit.policy.tune_job", side_effect=lambda path, info, cfg, *_: cfg),
            patch("rabbit.policy.decide", return_value=(None, "copy", None)),
            patch("rabbit.media.mux", side_effect=copy),
            patch("rabbit.media.validate"),
        ):
            self.assertEqual(worker.scan(self.args, self.cfg, self.db, {}, queue), 0)
        for folder in folders:
            self.assertEqual((self.out / folder / "Part 1.MP4").read_bytes(), folder.encode())

    def test_switching_layout_preserves_edits_and_completed_jobs(self):
        self.assertFalse(self.cfg["watch"]["recursive"])
        folder = self.watch / "grain"
        folder.mkdir()
        self.src.rename(folder / "a.mkv")
        (folder / "b.mkv").write_bytes(b"second")
        (folder / "extra").mkdir()
        (folder / "extra" / "c.mkv").write_bytes(b"third")
        queue = self.start_queue()
        monitor.request_control(self.database, "pause")
        worker.scan(self.args, self.cfg, self.db, {}, queue)
        self.assertEqual(
            queue.execute("SELECT name, destination FROM queue ORDER BY position").fetchall(),
            [("a.mkv", "a.mp4"), ("b.mkv", "b.mp4")],
        )
        key = queue.execute("SELECT id FROM queue WHERE name='a.mkv'").fetchone()[0]
        monitor.edit(self.database, key, "Custom/a.mp4", "a.mp4")
        # Simulate restarting with a queue created by a pre-recursion worker.
        queue.execute("ALTER TABLE queue DROP COLUMN default_destination")
        queue.execute("ALTER TABLE queue DROP COLUMN profile_override")
        queue.close()
        queue = self.start_queue()
        self.cfg["watch"]["recursive"] = True
        monitor.request_control(self.database, "resume")
        with patch("rabbit.worker.process") as process:
            self.assertEqual(worker.scan(self.args, self.cfg, self.db, {}, queue), 0)
            self.assertEqual(
                [str(call.args[1].relative_to(self.out)) for call in process.call_args_list],
                ["Custom/a.mp4", "grain/b.mp4", "grain/extra/c.mp4"],
            )
            self.cfg["watch"]["recursive"] = False
            self.assertEqual(worker.scan(self.args, self.cfg, self.db, {}, queue), 0)
            self.assertEqual(process.call_count, 3)

    def test_recursive_preserves_case_only_queue_edit(self):
        queue = self.start_queue()
        entry = ("a", "Show/One.MP4", "live", 8, "Show/One.MP4", 0)
        monitor.sync(queue, [entry])
        monitor.edit(self.database, "a", "Show/One.mp4", "Show/One.MP4")
        monitor.sync(queue, [entry])
        self.assertEqual(monitor.claim(queue, "a"), ("Show/One.mp4", ""))

    def test_recursive_scan_skips_hidden_symlinks_and_managed_folders(self):
        w = self.cfg["watch"]
        w["recursive"] = True
        for key in ("output_dir", "state_dir", "error_dir"):
            parent = self.watch / "nested" / key
            parent.mkdir(parents=True)
            (parent / "ignored.mp4").write_bytes(b"ignored")
            w[key] = str(parent)
        (self.watch / ".hidden").mkdir()
        (self.watch / ".hidden" / "video.mp4").write_bytes(b"ignored")
        (self.watch / "nested" / "loop").symlink_to(self.watch)
        (self.watch / "external").symlink_to(self.out)
        (self.out / "outside.mp4").write_bytes(b"outside")
        (self.watch / "link.mp4").symlink_to(self.src)
        with patch("rabbit.worker.process") as process:
            self.assertEqual(worker.scan(self.args, self.cfg, self.db, {}), 0)
            process.assert_called_once()
            self.assertEqual(process.call_args.args[0], self.src)

    def test_nested_single_file_dry_run_and_unsafe_output(self):
        self.cfg["watch"]["recursive"] = True
        folder = self.watch / "Shows" / "Season 1"
        folder.mkdir(parents=True)
        self.args.file = self.src.rename(folder / self.src.name)
        self.args.once = self.args.dry_run = True
        with patch("rabbit.worker.process") as process:
            self.assertEqual(worker.scan(self.args, self.cfg, self.db, {}), 0)
            self.assertEqual(process.call_args.args[1], self.out / "Shows/Season 1/a.mp4")
            self.assertFalse((self.out / "Shows").exists())
            self.args.dry_run = False
            (self.out / "Shows").symlink_to(self.errors)
            with self.assertLogs("rabbit.worker", "ERROR"):
                self.assertEqual(worker.scan(self.args, self.cfg, self.db, {}), 1)
            process.assert_called_once()
            self.assertFalse((self.errors / "Season 1").exists())

    def test_drain_in_batch_and_restart_with_edited_path(self):
        queue = self.start_queue()
        (self.watch / "b.mkv").write_bytes(b"second")

        def finish_first(*args, **kwargs):
            self.assertEqual(args[0], self.src)
            (key,) = queue.execute("SELECT id FROM queue WHERE name='b.mkv'").fetchone()
            monitor.edit(self.database, key, "Edited/b.mp4", "b.mp4", profile="grain")
            self.assertEqual(monitor.request_control(self.database, "pause"), "draining")

        with patch("rabbit.worker.process", side_effect=finish_first) as process:
            worker.scan(self.args, self.cfg, self.db, {}, queue)
            self.assertEqual(process.call_count, 1)
        self.assertEqual(monitor.control_state(queue), "paused")
        queue.close()
        reopened = self.start_queue()
        with patch("rabbit.worker.process") as process:
            worker.scan(self.args, self.cfg, self.db, {}, reopened)
            process.assert_not_called()
            self.assertEqual(monitor.request_control(self.database, "resume"), "idle")
            worker.scan(self.args, self.cfg, self.db, {}, reopened)
            process.assert_called_once()
            self.assertEqual(process.call_args.args[1], self.out / "Edited/b.mp4")
            job = process.call_args.args[3]
            self.assertEqual((job["route"], job["encode"]["profile"]), ("queue", "grain"))
            self.assertEqual(self.cfg["encode"]["profile"], "live")

    def test_edit_during_batch_overrides_folder_and_auto_detection_for_one_job(self):
        queue = self.start_queue()
        folder = self.watch / "grain"
        folder.mkdir()
        for name in ("b.mkv", "c.mkv"):
            (folder / name).write_bytes(b"next")
        self.cfg["grain_detection"]["mode"] = "auto"
        selected = {}

        def process(path, dest, signature, cfg, *args, **kwargs):
            if path == self.src:
                key = queue.execute("SELECT id FROM queue WHERE name='b.mkv'").fetchone()[0]
                monitor.edit(self.database, key, "b.mp4", "b.mp4", profile="live")
                return
            metrics = {}
            policy.tune_job(path, {}, cfg, None, metrics)
            selected[path.name] = metrics["profile"], metrics["route"], metrics["tune"]

        with patch("rabbit.worker.process", side_effect=process):
            self.assertEqual(worker.scan(self.args, self.cfg, self.db, {}, queue), 0)
        self.assertEqual(selected, {"b.mkv": ("live", "queue", 0), "c.mkv": ("grain", "folder", 6)})

    def test_stop_requeues_without_failure(self):
        queue = self.start_queue()
        with worker.lock_staging(self.out):

            def interrupted(*args, **kwargs):
                self.pending.write_bytes(b"incomplete")
                (trace,) = queue.execute("SELECT active FROM control").fetchone()
                self.assertEqual(monitor.request_control(self.database, "stop", trace), "stopping")
                self.assertTrue(monitor.stop_requested())
                raise monitor.Interrupted()

            with (
                patch("rabbit.media.probe"),
                patch("rabbit.policy.tune_job", return_value=self.cfg),
                patch("rabbit.policy.decide", return_value=(30, "test", None)),
                patch("rabbit.media.mux", side_effect=interrupted),
            ):
                worker.scan(self.args, self.cfg, self.db, {}, queue)
        self.assertFalse(self.pending.exists())
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.src.read_bytes(), b"original")
        self.assertEqual(monitor.control_state(queue), "paused")
        self.assertEqual(queue.execute("SELECT name,running FROM queue").fetchall(), [("a.mkv", 0)])
        self.assertFalse(self.db.execute("SELECT * FROM jobs").fetchall())
        self.assertFalse(list(self.errors.iterdir()))

    def test_move_to_back_starts_next_and_preserves_order_on_restart(self):
        queue = self.start_queue()
        for name in ("b.mkv", "c.mkv"):
            (self.watch / name).write_bytes(b"original")
        order = []

        def process(path, *args, **kwargs):
            order.append(path.name)
            (trace,) = queue.execute("SELECT active FROM control").fetchone()
            if len(order) == 1:
                self.assertEqual(monitor.request_control(self.database, "next", trace), "skipping")
                self.assertTrue(monitor.stop_requested())
                raise monitor.Interrupted()
            if len(order) == 2:
                self.assertEqual(
                    monitor.request_control(self.database, "finish", trace), "draining"
                )

        with patch("rabbit.worker.process", side_effect=process):
            worker.scan(self.args, self.cfg, self.db, {}, queue)
            self.assertEqual(order, ["a.mkv", "b.mkv"])
            self.assertEqual(monitor.control_state(queue), "paused")
            queue.close()
            queue = self.start_queue()
            monitor.request_control(self.database, "resume")
            self.assertEqual(worker.scan(self.args, self.cfg, self.db, {}, queue), 0)
        self.assertFalse(list(self.errors.iterdir()))
        self.assertEqual(order, ["a.mkv", "b.mkv", "c.mkv", "a.mkv"])

    def test_controls_require_authentication_live_mode_and_current_attempt(self):
        queue = self.start_queue()
        monitor.sync(queue, [("id", "a.mkv", "live", 8, "a.mp4", 0)])
        self.enterContext(
            patch.multiple(web, DASH=self.database.parent, USERNAME="admin", PASSWORD=b"test")
        )
        client = web.app.test_client()
        payload = {"action": "pause"}
        self.assertEqual(client.post("/control", json=payload).status_code, 401)
        sign_in(client, "admin", "test")
        self.assertEqual(client.post("/control", json=payload).status_code, 403)
        self.assertNotIn(b"data-action=", client.get("/panel").data)

        def post(action, trace=""):
            return client.post(
                "/control",
                json={"action": action, "trace": trace},
                headers={"X-Encoder-Mode": "live"},
            )

        self.assertEqual(post("pause").json["state"], "paused")
        self.assertIsNone(monitor.claim(queue, "id"))
        self.assertEqual(post("resume").json["state"], "idle")
        monitor.claim(queue, "id", trace="new")
        self.assertEqual(post("stop", "old").status_code, 409)
        self.assertEqual(post("pause").json["state"], "draining")
        self.assertEqual(post("resume").json["state"], "running")
        self.assertEqual(post("suspend", "old").status_code, 409)
        self.assertEqual(post("next", "new").status_code, 409)
        self.assertEqual(post("finish", "old").status_code, 409)
        self.assertEqual(post("suspend", "new").json["state"], "pausing")
        self.assertEqual(post("resume").status_code, 409)
        self.assertEqual(post("continue", "old").status_code, 409)
        self.assertEqual(post("continue", "new").json["state"], "running")
        self.assertEqual(post("suspend", "new").json["state"], "pausing")
        self.assertEqual(post("finish", "new").json["state"], "draining")
        self.assertEqual(post("stop", "new").json["state"], "stopping")
        self.assertEqual(post("resume").status_code, 409)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process signals")
    def test_pause_and_resume_search_includes_the_sample_encoder(self):
        queue = self.start_queue()
        monitor.sync(queue, [("id", "a.mkv", "live", 8, "a.mp4", 0)])
        monitor.claim(queue, "id", trace="search")
        child = """
import os, signal
signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGCONT])
print(os.getpid(), flush=True)
signal.sigwait([signal.SIGCONT])
print(os.getpid(), flush=True)
"""
        parent = "import subprocess, sys; subprocess.check_call([sys.executable, '-c', sys.argv[1]])"
        pids = []

        def progress(stream, line):
            if stream == "stdout":
                pids.append(int(line))
                if len(pids) == 1:
                    monitor.request_control(self.database, "suspend", "search")

        def resume(event, *args, **kwargs):
            if event == "suspended":
                self.assertEqual(monitor.control_state(queue), "suspended")
                monitor.request_control(self.database, "continue", "search")

        with (
            monitor.running({"trace_id": "search"}, {}, queue),
            patch.object(monitor, "event", side_effect=resume),
        ):
            result = media.execute([sys.executable, "-c", parent, child], timeout=5, progress=progress)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(pids), 2)
        self.assertEqual(pids[0], pids[1])
        self.assertEqual(monitor.control_state(queue), "running")

    @unittest.skipUnless(hasattr(os, "pidfd_open"), "requires Linux process descriptors")
    def test_stop_quiet_search_terminates_child_and_preserves_queue(self):
        queue = self.start_queue()
        monitor.sync(queue, [("id", "a.mkv", "live", 8, "a.mp4", 0)])
        monitor.claim(queue, "id", trace="search")
        parent = """
import subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
print(child.pid, flush=True)
child.wait()
"""
        exited = select.poll()

        def progress(stream, line):
            if stream == "stdout":
                child = os.pidfd_open(int(line))
                self.addCleanup(os.close, child)
                exited.register(child, select.POLLIN)
                monitor.request_control(self.database, "stop", "search")

        with (
            monitor.running({"trace_id": "search"}, {}, queue),
            self.assertRaises(monitor.Interrupted),
        ):
            media.execute([sys.executable, "-c", parent], timeout=5, progress=progress)
        self.assertTrue(exited.poll(2000), "Stopping a search left its child running")
        monitor.release(queue, "id", keep=True)
        self.assertEqual(monitor.control_state(queue), "paused")
        self.assertEqual(queue.execute("SELECT id,running FROM queue").fetchall(), [("id", 0)])

    def test_restart_while_suspended_preserves_queue_pause_only(self):
        queue = self.start_queue()
        monitor.sync(queue, [("id", "a.mkv", "live", 8, "a.mp4", 0)])
        monitor.claim(queue, "id", trace="original")
        monitor.request_control(self.database, "suspend", "original")
        with queue:
            queue.execute("UPDATE control SET hold='suspended'")
        queue.close()
        reopened = self.start_queue()
        self.assertEqual(monitor.control_state(reopened), "paused")
        self.assertIsNone(monitor.claim(reopened, "id"))
        self.assertEqual(monitor.request_control(self.database, "resume"), "idle")
        self.assertEqual(monitor.claim(reopened, "id", trace="retry"), ("a.mp4", ""))
        with self.assertRaises(ValueError):
            monitor.request_control(self.database, "continue", "original")
        with monitor.running({"trace_id": "retry"}, {}, reopened):
            self.assertFalse(monitor.stop_requested())

    def test_conflicting_output_is_never_accepted_or_overwritten(self):
        with worker.lock_staging(self.out):
            self.pending.write_bytes(b"verified")
            self.dest.write_bytes(b"unrelated")
            job = {
                "source": str(self.src),
                "destination": str(self.dest),
                "job_id": "test",
                "attempt": 1,
            }
            worker.prepare(self.db, self.pending, worker.stamp(self.src), job, {}, time.monotonic())
        with self.assertRaises(worker.PublicationError):
            worker.lock_staging(self.out, self.db)
        self.assertEqual(self.dest.read_bytes(), b"unrelated")
        self.assertEqual(self.pending.read_bytes(), b"verified")
        self.assertFalse(self.db.execute("SELECT * FROM jobs").fetchall())

    @unittest.skipUnless(os.getenv("MEDIA_TESTS") and os.name == "posix", "requires real FFmpeg")
    def test_interrupt_and_crash_during_real_mux(self):
        # Fix the CRF and pace the input so the test can stop a running SVT-AV1 process.
        script = """
from rabbit import worker, media
worker.policy.decide = lambda *args: (32, "test", None)
mux = media.run_mux
def paced(args):
    args = list(args)
    args.insert(args.index("-i"), "-re")
    return mux(args)
media.run_mux = paced
worker.main()
"""
        media.run(
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=640x360:r=25:d=6",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            self.src,
        )
        env = dict(
            os.environ,
            WATCH_DIR=str(self.watch),
            STATE_DIR=str(self.state),
            OUTPUT_DIR=str(self.out),
            ERROR_DIR=str(self.errors),
            SETTLE_TIME="0",
            POLL_INTERVAL="1",
            MAX_ATTEMPTS="1",
        )

        def wait_for(condition):
            deadline = time.monotonic() + 15
            while not condition():
                if list(self.errors.iterdir()):
                    self.fail(next(self.errors.glob("*/reason.json")).read_text())
                self.assertIsNone(proc.poll(), "worker exited early")
                self.assertLess(time.monotonic(), deadline, "worker transition timed out")
                time.sleep(0.1)

        def active():
            if (
                not self.pending.exists()
                or self.pending.stat().st_mtime < started
                or not self.database.exists()
            ):
                return None
            with closing(sqlite3.connect(self.database)) as q:
                return q.execute("SELECT active FROM control").fetchone()[0]

        # A worker only consumes explicit imports. Seed the same queue as the dashboard.
        (self.watch / "Series").mkdir()
        self.src = self.src.rename(self.watch / "Series" / self.src.name)
        queue = self.start_queue()
        queue.close()
        options = {"folder": "Series", "layout": "flat", "recursive": False}
        plan = library.plan(self.cfg, self.state, dict(options, action="preview"))
        library.plan(self.cfg, self.state, dict(options, action="add", token=plan["token"]))
        started = time.time()
        for phase in ("kill", "stop", "restart"):
            with (
                self.subTest(phase=phase),
                subprocess.Popen(
                    [sys.executable, "-c", script, "--config", ROOT / "config.toml"],
                    env=env,
                    cwd=ROOT,
                    start_new_session=True,
                    stderr=subprocess.DEVNULL,
                ) as proc,
            ):
                try:
                    if phase == "restart":
                        wait_for(
                            lambda started=started: (
                                (self.database.parent / "status.json").stat().st_mtime > started
                            )
                        )
                        with closing(sqlite3.connect(self.database)) as q:
                            self.assertEqual(monitor.control_state(q), "paused")
                            self.assertEqual(
                                q.execute("SELECT name,running FROM queue").fetchall(),
                                [("Series/a.mkv", 0)],
                            )
                        self.assertFalse(self.pending.exists())
                        monitor.request_control(self.database, "resume")
                    wait_for(active)
                    if phase != "kill":
                        trace = active()
                        with closing(sqlite3.connect(self.database)) as q:
                            monitor.request_control(self.database, "suspend", trace)
                            wait_for(lambda: monitor.control_state(q) == "suspended")
                            if sys.platform == "linux":
                                children = Path(f"/proc/{proc.pid}/task/{proc.pid}/children")
                                (pid,) = children.read_text().split()
                                stat = Path(f"/proc/{pid}/stat")
                                self.assertEqual(stat.read_text().split()[2], "T")
                            if phase == "stop":
                                monitor.request_control(self.database, "stop", trace)
                                wait_for(lambda: monitor.control_state(q) == "paused")
                                self.assertFalse(self.pending.exists())
                            else:
                                monitor.request_control(self.database, "continue", trace)
                                if sys.platform == "linux":
                                    wait_for(lambda stat=stat: stat.read_text().split()[2] != "T")
                                self.assertEqual(active(), trace)
                                wait_for(lambda: monitor.control_state(q) == "idle")
                                info = media.run(
                                    "ffprobe",
                                    "-v",
                                    "error",
                                    "-count_frames",
                                    "-select_streams",
                                    "v:0",
                                    "-show_entries",
                                    "stream=codec_name,nb_read_frames",
                                    "-of",
                                    "json",
                                    self.dest,
                                )
                                stream = json.loads(info)["streams"][0]
                                self.assertEqual(stream["codec_name"], "av1")
                                self.assertEqual(int(stream["nb_read_frames"]), 150)
                finally:
                    if proc.poll() is None:
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
            started = time.time()
            self.assertTrue(self.src.exists())
            if phase != "restart":
                self.assertFalse(self.dest.exists())
                self.assertFalse(self.db.execute("SELECT * FROM jobs").fetchall())
            self.assertFalse(list(self.errors.iterdir()))

    @unittest.skipUnless(os.getenv("MEDIA_TESTS"), "set MEDIA_TESTS=1 for FFmpeg crash tests")
    def test_kill_and_restart(self):
        folder = self.watch / "Shows" / "Season 01"
        folder.mkdir(parents=True)
        self.src = self.src.rename(folder / self.src.name)
        # A child exits abruptly at a specific boundary, bypassing Python cleanup.
        script = """
import os, sys
from rabbit import worker
boundary = sys.argv.pop()
def crash(*args, **kwargs):
    os._exit(81)
if boundary == 'validate':
    worker.media.validate = crash
if boundary == 'link':
    worker.os.link = crash
if boundary == 'record':
    worker.record = crash
if boundary == 'skip':
    worker.process = crash
sys.exit(worker.main())
"""
        media.run(
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x180:d=1",
            "-c:v",
            "mpeg4",
            self.src,
        )
        config = self.base / "config.toml"
        config.write_text(
            (ROOT / "config.toml")
            .read_text()
            .replace("enabled = true", "enabled = false")
            .replace("recursive = false", "recursive = true")
        )
        for boundary in ("validate", "link", "record"):
            with self.subTest(boundary=boundary):
                sub = self.base / boundary
                env = dict(
                    os.environ,
                    WATCH_DIR=str(self.watch),
                    STATE_DIR=str(sub / "state"),
                    OUTPUT_DIR=str(sub / "out"),
                    ERROR_DIR=str(self.errors),
                    SETTLE_TIME="0",
                )

                def invoke(cut, expected, env=env):
                    result = subprocess.run(
                        [sys.executable, "-c", script, "--once", "--config", str(config), cut],
                        env=env,
                        cwd=ROOT,
                        check=False,
                        timeout=25,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)

                invoke(boundary, 81)
                pending = sub / "out" / ".encoder-staging" / "pending.mp4"
                dest = sub / "out" / "Shows" / "Season 01" / "a.mp4"
                self.assertTrue(pending.exists())
                inode = pending.stat().st_ino
                self.assertEqual(dest.exists(), boundary == "record")
                invoke("retry" if boundary == "validate" else "skip", 0)
                invoke("skip", 0)
                self.assertFalse(pending.exists())
                self.assertTrue(dest.is_file())
                if boundary != "validate":
                    self.assertEqual(dest.stat().st_ino, inode)
                self.assertTrue(self.src.exists())
                self.assertFalse(list(self.errors.iterdir()))
                rows = [
                    json.loads(line)
                    for f in (sub / "state" / "logs").glob("*.jsonl")
                    for line in f.read_text().splitlines()
                ]
                self.assertEqual(sum(row["event"] == "done" for row in rows), 1)
