"""Exercise folder imports with inert path fixtures. No media tools are involved."""

import json
import logging
import os
import sqlite3
import tempfile
import time
import tomllib
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from rabbit import history, media, monitor, settings, web, worker
from tests.login import sign_in


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root, self.output, self.state, self.errors = (
            self.base / name for name in ("library", "out", "state", "errors")
        )
        for path in (self.root, self.output, self.state, self.errors):
            path.mkdir()
        self.cfg = tomllib.loads(settings.DEFAULTS.read_text())
        self.w = self.cfg["watch"]
        self.w.update(
            watch_dir=str(self.root),
            output_dir=str(self.output),
            state_dir=str(self.state),
            error_dir=str(self.errors),
            settle_time=0,
        )
        self.jobs = self.enterContext(closing(sqlite3.connect(self.state / "jobs.sqlite3")))
        worker.init_database(self.jobs)
        self.queue_path = self.state / "dashboard" / "queue.sqlite3"
        self.restart()
        self.args = SimpleNamespace(limit=None, once=False, dry_run=False)
        self.enterContext(
            patch.multiple(
                web,
                STATE=self.state,
                DASH=self.state / "dashboard",
                LOGS=self.state / "logs",
                config=self.cfg,
                USERNAME="admin",
                PASSWORD=b"test",
            )
        )
        self.client = TestClient(web.app, follow_redirects=False)
        sign_in(self.client, "admin", "test")
        self.headers = {"X-Encoder-Mode": "live"}
        self.options = {"folder": "Shows", "layout": "mirror", "recursive": True}
        self.file = self.fixture("Shows/Café/One.mkv")

    def fixture(self, name):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("placeholder")
        return p

    def restart(self):
        if hasattr(self, "queue"):
            self.queue.close()
        self.queue = monitor.open_queue(self.state)
        self.addCleanup(self.queue.close)

    def post(self, action, **opts):
        return self.client.post(
            "/library", headers=self.headers, json={**self.options, **opts, "action": action}
        )

    def add(self, **opts):
        plan = self.post("preview", **opts)
        self.assertEqual(plan.status_code, 200)
        result = self.post("add", token=plan.json()["token"], **opts)
        self.assertEqual(result.status_code, 200, result.json())
        return result.json()

    def work(self):
        return worker.process_queue(self.args, self.cfg, self.jobs, self.queue)

    def test_save_during_work_only_changes_subsequent_queued_files(self):
        for name in ("Two", "Three", "Four"):
            self.fixture(f"Shows/Café/{name}.mkv")
        self.add()
        local = self.state / settings.LOCAL
        local.write_text("[encode]\nbaseline_vmaf=97")
        args = SimpleNamespace(
            **vars(self.args), config=None, downscale_4k=None, profile=None, quality=None
        )
        seen = []

        def process(path, dest, signature, config, *args, **kwargs):
            if not seen:
                revision = self.client.get("/settings", headers=self.headers).json()["revision"]
                response = self.client.post(
                    "/settings",
                    headers={
                        "Content-Type": "application/toml",
                        **self.headers,
                        "If-Match": f'"{revision}"',
                    },
                    content="[encode]\nbaseline_vmaf=96\nprofile='anime'\n[media]\nremove_tags=['title']",
                )
                self.assertEqual(response.status_code, 200)
            elif len(seen) == 1:
                local.write_text("[encode]\nbaseline_vmaf=101")
            elif len(seen) == 2:
                local.write_text("[encode]\nbaseline_vmaf=95")
            encode = config["encode"]
            seen.append((encode["baseline_vmaf"], encode["profile"], config["media"]["remove_tags"]))

        env = {key.upper(): self.w[key] for key in ("watch_dir", "output_dir", "error_dir", "state_dir")}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("rabbit.worker.process", side_effect=process),
            patch("rabbit.worker.time.sleep", side_effect=StopIteration),
            self.assertLogs("rabbit.settings", level="WARNING"),
            self.assertRaises(StopIteration),
        ):
            worker.run_queue(args, worker.load_config(args), self.jobs)
        self.assertEqual(
            seen,
            [(97, "live", []), (96, "anime", ["title"]), (96, "anime", ["title"]), (95, "live", [])],
        )
        self.assertFalse(self.waiting())

    def test_private_picker(self):
        self.assertEqual(
            TestClient(web.app, follow_redirects=False).post("/library").status_code, 401
        )
        self.assertEqual(self.client.post("/library", json={}).status_code, 403)
        with patch.dict(os.environ, RABBIT_DEMO_DIR="demo"):
            self.assertEqual(self.post("browse").status_code, 403)
        (self.state / "dashboard/status.json").write_text(json.dumps({"updated": time.time()}))
        self.assertNotIn(b'id="add-folder"', self.client.get("/panel").content)
        self.assertIn(b'id="add-folder"', self.client.get("/panel?live=1").content)
        self.assertEqual(
            self.post("browse", folder="").json(), {"folders": ["Shows"], "videos": 0, "files": []}
        )
        self.assertEqual(self.post("browse").json()["folders"], ["Café"])

    def test_input_picker_shows_only_supported_videos_in_current_folder(self):
        self.fixture("Shows/Café/.hidden.mp4")
        self.fixture("Shows/Café/notes.txt")
        self.fixture("Shows/Café/a.MP4")
        self.fixture("Shows/Café/Other/inside.mkv")
        (self.file.parent / "linked.mp4").symlink_to(self.file)
        self.assertEqual(
            self.post("browse", folder="Shows/Café").json(),
            {"folders": ["Other"], "files": ["a.MP4", "One.mkv"], "videos": 2},
        )
        self.assertFalse(self.work())

    def test_queue_only_selected_files_in_the_open_folder(self):
        self.fixture("Shows/Café/Two.MP4")
        self.fixture("Shows/Café/Two.mkv")
        self.fixture("Shows/Café/Other/One.mkv")
        selection = {"folder": "Shows/Café", "files": ["One.mkv", "Two.MP4"], "recursive": False}
        plan = self.post("preview", **selection).json()
        self.assertEqual((plan["found"], plan["count"]), (2, 2))
        self.fixture("Shows/Café/New.mkv")
        result = self.post("add", token=plan["token"], **selection)
        self.assertEqual(result.status_code, 200)
        self.restart()
        self.assertEqual(
            self.queue.execute("SELECT name,destination FROM queue ORDER BY position").fetchall(),
            [("Shows/Café/One.mkv", "One.mp4"), ("Shows/Café/Two.MP4", "Two.MP4")],
        )

    def test_invalid_or_stale_file_selection_never_imports_the_folder(self):
        self.fixture("Shows/Café/Other.mkv")
        selection = {"folder": "Shows/Café", "recursive": False}
        for files in ([], None, "One.mkv", [None], ["../One.mkv"], ["Other.mkv", "missing.mkv"]):
            with self.subTest(files=files):
                self.assertEqual(self.post("preview", files=files, **selection).status_code, 409)
        selection["files"] = ["One.mkv"]
        token = self.post("preview", **selection).json()["token"]
        self.file.unlink()
        self.file.symlink_to("Other.mkv")
        self.assertEqual(self.post("add", token=token, **selection).status_code, 409)
        self.assertFalse(self.waiting())

    def test_preview_warns_about_output_files_and_rechecks_before_adding(self):
        (self.output / "Café").mkdir()
        target = self.output / "Café/One.mp4"
        preview = self.post("preview").json()
        target.write_text("keep me")
        changed = self.post("add", token=preview["token"])
        self.assertEqual(changed.status_code, 409)
        self.assertIn("already exists: /output/Café/One.mp4", changed.json()["error"])
        preview = self.post("preview").json()
        self.assertEqual(preview["count"], 0)
        self.assertEqual(preview["existing"], 1)
        self.assertEqual(preview["existing_paths"], ["Café/One.mp4"])
        self.fixture("Shows/another.mp4")
        self.assertEqual(self.add()["examples"], ["another.mp4"])
        self.assertEqual(target.read_text(), "keep me")

    def test_controls_follow_claim_and_processing_stage(self):
        self.add()
        key = self.queue.execute("SELECT id FROM queue").fetchone()[0]
        monitor.claim(self.queue, key, trace="current")
        for stage, view, live, can_stop, can_pause in (
            (None, "queue", 0, True, False),
            ("search", "overview", 0, True, True),
            ("encode", "queue", 1, True, True),
            ("copy", "overview", 1, True, True),
            ("validation", "overview", 0, True, True),
            ("publish", "queue", 1, False, False),
        ):
            with self.subTest(stage=stage):
                current = {
                    "trace_id": "current",
                    "source": str(self.file),
                    "stage": stage,
                    "started": time.time(),
                    "input_bytes": 11,
                    "duration_seconds": 40,
                    "out_seconds": 10,
                    "checking_decode": stage == "validation",
                }
                data = (True, current if stage else None, [], [])
                with patch.object(web, "live_data", return_value=data):
                    panel = self.client.get(f"/panel?view={view}&live={live}").text
                self.assertEqual('data-action="options"' in panel, can_stop)
                self.assertEqual('data-action="suspend"' in panel, can_pause)
                if not live:
                    self.assertNotIn(self.file.name, panel)
                if stage == "validation":
                    self.assertIn("25% checked", panel)

    def test_queue_controls_require_waiting_or_active_work(self):
        (self.state / "dashboard/status.json").write_text(json.dumps({"updated": time.time()}))

        def check(action=None):
            for view in ("overview", "queue"):
                panel = self.client.get(f"/panel?live=1&view={view}")
                self.assertEqual(panel.status_code, 200)
                self.assertIn(b'id="add-folder"', panel.content)
                if action:
                    self.assertIn(f'data-action="{action}"'.encode(), panel.content)
                else:
                    self.assertNotIn(b"data-action=", panel.content)

        check()
        monitor.request_control(self.queue_path, "pause")
        check()
        self.add()
        check("resume")
        monitor.request_control(self.queue_path, "resume")
        check("pause")
        key = self.queue.execute("SELECT id FROM queue").fetchone()[0]
        monitor.claim(self.queue, key)
        check("pause")
        monitor.release(self.queue, key, keep=False)
        check()

    def waiting(self):
        return [
            {"id": key, "added": added}
            for key, added in self.queue.execute(
                "SELECT id, added FROM queue WHERE running=0 ORDER BY position"
            )
        ]

    def move(self, action, jobs, **options):
        return self.client.post(
            "/queue/move", headers=self.headers, json=dict(action=action, jobs=jobs, **options)
        )

    def test_reorder_across_pages_survives_restart_and_controls_worker_order(self):
        for name in ("Two", "Three", "Four", "Five"):
            self.fixture(f"Shows/{name}.mp4")
        self.add()
        paths = {
            key: self.root / name for key, name in self.queue.execute("SELECT id, name FROM queue")
        }
        a, b, c, d, e = self.waiting()
        monitor.request_control(self.queue_path, "pause")
        with patch.dict(self.cfg["dashboard"], page_size=2):
            self.assertEqual(self.move("bottom", [d, b]).json(), {"page": 3})
            self.assertEqual(self.waiting(), [a, c, e, b, d])
            self.assertEqual(self.move("top", [d, b]).json(), {"page": 1})
            self.assertEqual(self.waiting(), [b, d, a, c, e])
        self.move("down", [b, d, c])
        self.assertEqual(self.waiting(), [a, b, d, e, c])
        self.move("up", [d, e, c])
        self.assertEqual(self.waiting(), [a, d, e, c, b])
        self.move("after", [a, e], anchor=c)
        self.assertEqual(self.waiting(), [d, c, a, e, b])
        self.move("before", [b], anchor=a)
        self.restart()
        self.assertFalse(self.work())
        monitor.request_control(self.queue_path, "resume")
        with patch("rabbit.worker.process") as process:
            for job in (d, c, b, a, e):
                self.assertTrue(self.work())
                self.assertEqual(process.call_args.args[0], paths[job["id"]])
        self.assertFalse(self.work())

    def test_move_racing_a_worker_claim_and_bulk_removal(self):
        files = [self.file, self.fixture("Shows/B.mp4"), self.fixture("Shows/C.mp4")]
        self.add()
        a, b, c = self.waiting()
        self.assertEqual(self.move("top", [b]).status_code, 200)
        self.assertIsNone(monitor.claim(self.queue, a["id"], expected_added=a["added"]))
        self.assertIsNotNone(monitor.claim(self.queue, b["id"], expected_added=b["added"]))
        self.assertEqual(self.move("top", [b, c]).status_code, 409)
        self.assertEqual(self.move("before", [c], anchor=b).status_code, 409)
        self.assertEqual(self.waiting(), [a, c])
        self.assertEqual(self.move("top", [c]).status_code, 200)

        def remove(jobs):
            return self.client.post(
                "/remove", headers=self.headers, json={"kind": "queue", "jobs": jobs}
            )

        self.assertEqual(remove([a, b, c]).status_code, 409)
        self.assertEqual(self.waiting(), [c, a])
        self.assertEqual(remove([a, c]).status_code, 204)
        self.assertEqual(monitor.control_state(self.queue), "running")
        self.restart()
        self.assertEqual(self.waiting(), [b])
        self.assertTrue(all(path.exists() for path in files))

    def test_invalid_queue_moves_leave_order_intact(self):
        self.fixture("Shows/B.mp4")
        self.add()
        a, b = self.waiting()
        data = {"jobs": [b], "action": "top"}
        self.assertEqual(
            TestClient(web.app, follow_redirects=False).post("/queue/move", json=data).status_code,
            401,
        )
        self.assertEqual(self.client.post("/queue/move", json=data).status_code, 403)
        self.assertEqual(self.move("top", []).status_code, 400)
        self.assertEqual(self.move("bottom", [a, a]).status_code, 400)
        self.assertEqual(self.move("before", [a], anchor=a).status_code, 400)
        self.assertEqual(self.move("after", [a]).status_code, 400)
        self.assertEqual(self.move("top", [dict(b, added=0)]).status_code, 409)
        self.assertEqual(self.waiting(), [a, b])

    def test_stop_and_remove_keeps_original_and_other_jobs_after_restart(self):
        self.fixture("Shows/Café/Two.mkv")
        self.add(layout="flat")
        pending = self.output / ".encoder-staging/pending.mp4"

        def stop_during_mux(*args, **kwargs):
            pending.write_bytes(b"incomplete")
            (trace,) = self.queue.execute("SELECT active FROM control").fetchone()
            response = self.client.post(
                "/control", json={"action": "remove", "trace": trace}, headers=self.headers
            )
            self.assertEqual(response.status_code, 200)
            monitor.check_interrupted()

        with (
            worker.lock_staging(self.output),
            patch("rabbit.media.probe"),
            patch("rabbit.policy.tune_job", return_value=self.cfg),
            patch("rabbit.policy.decide", return_value=(30, "test", None)),
            patch("rabbit.media.mux", side_effect=stop_during_mux),
            self.assertLogs("encoder", "INFO") as logs,
        ):
            self.assertTrue(self.work())
        self.assertTrue(next(r for r in logs.records if r.event == "interrupted").fields["removed_from_queue"])
        self.assertFalse(pending.exists())
        self.assertFalse((self.output / "One.mp4").exists())
        self.assertEqual(self.file.read_text(), "placeholder")
        self.restart()
        self.assertFalse(self.work())
        self.assertEqual(
            self.queue.execute("SELECT name FROM queue").fetchall(), [("Shows/Café/Two.mkv",)]
        )
        self.assertEqual(self.post("preview", layout="flat").json()["examples"], ["One.mp4"])

    def test_remove_waiting_job_survives_restart_and_allows_reimport(self):
        self.add()
        key, added = self.queue.execute("SELECT id, added FROM queue").fetchone()
        payload = {"kind": "queue", "id": key, "added": added}

        def remove():
            return self.client.post("/remove", headers=self.headers, json=payload)

        self.assertEqual(remove().status_code, 204)
        self.assertIsNone(monitor.claim(self.queue, key))
        self.assertEqual(monitor.control_state(self.queue), "idle")
        self.restart()
        self.assertFalse(self.work())
        self.assertEqual(self.file.read_text(), "placeholder")
        self.assertEqual(self.add()["count"], 1)
        self.assertEqual(remove().status_code, 409)  # stale dialog for the previous import
        payload["added"] = self.queue.execute("SELECT added FROM queue").fetchone()[0]
        self.assertIsNotNone(monitor.claim(self.queue, key))
        self.assertEqual(remove().status_code, 409)
        self.assertEqual(monitor.control_state(self.queue), "running")

    def test_browsing_the_separate_output_mount(self):
        (self.output / "TV/Shows").mkdir(parents=True)
        (self.output / ".encoder-staging").mkdir()
        (self.output / "outside").symlink_to(self.root)
        (self.output / "file.mp4").touch()
        self.assertEqual(self.post("browse_output", folder="").json(), {"folders": ["TV"]})
        self.assertEqual(self.post("browse_output", folder="TV").json(), {"folders": ["Shows"]})
        for name in ("outside", "../library", "/tmp", ".encoder-staging", "file.mp4"):
            self.assertEqual(self.post("browse_output", folder=name).status_code, 409)
        self.assertFalse(self.work())
        self.assertEqual(self.add(prefix="TV/Shows")["examples"], ["TV/Shows/Café/One.mp4"])

    def test_rejects_escapes_and_prunes_managed_folders(self):
        self.fixture("Shows/.private/One.mkv")
        self.fixture("Shows/Output/Other.mp4")
        self.w["output_dir"] = str(self.root / "Shows/Output")
        (self.root / "Shows/link").symlink_to(self.base)
        (self.root / "Shows/Other.mkv").symlink_to(self.file)
        self.assertEqual(self.post("browse").json()["folders"], ["Café"])
        self.assertEqual(self.post("preview").json()["count"], 1)
        for invalid in (
            "/",
            "../",
            "Shows/link",
            "Shows/Output",
            "Shows/.private",
            "Shows/../Shows",
            None,
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.post("browse", folder=invalid).status_code, 409)
        for opts in (
            {"prefix": "../out"},
            {"recursive": "false"},
            {"profile": "fake"},
            {"layout": "fake"},
        ):
            self.assertEqual(self.post("preview", **opts).status_code, 409)

    def test_snapshot_restart_edits_and_no_automatic_additions(self):
        self.assertFalse(self.work())
        monitor.request_control(self.queue_path, "pause")
        self.assertEqual(self.add(prefix="TV", profile="grain")["examples"], ["TV/Café/One.mp4"])
        self.assertFalse(self.work())
        self.assertEqual(self.post("preview").json()["queued"], 1)
        key, profile = self.queue.execute("SELECT id,profile_override FROM queue").fetchone()
        self.assertEqual(profile, "grain")
        monitor.edit(
            self.queue_path,
            key,
            "Custom/One.mp4",
            "TV/Café/One.mp4",
            previous_profile="grain",
            profile="anime",
        )
        self.fixture("Shows/Two.mp4")
        self.restart()
        self.assertFalse(self.work())
        monitor.request_control(self.queue_path, "resume")
        with patch("rabbit.worker.process") as process:
            self.assertTrue(self.work())
            self.assertFalse(self.work())
            process.assert_called_once()
            self.assertEqual(
                process.call_args.args[:2], (self.file, self.output / "Custom/One.mp4")
            )
            self.assertEqual(process.call_args.args[3]["encode"]["profile"], "anime")
        result = self.post("preview").json()
        self.assertEqual((result["count"], result["completed"]), (2, 1))
        self.assertTrue(self.file.exists())

    def test_flat_recursive_conflicts_and_existing_outputs(self):
        self.fixture("Shows/other/ONE.mp4")
        self.fixture("Shows/Two.mkv")
        self.fixture("Shows/other/empty.mp4").write_bytes(b"")
        self.fixture("Shows/notes.txt")
        self.assertEqual(self.post("preview", recursive=False).json()["found"], 1)
        result = self.add(layout="flat")
        self.assertEqual((result["count"], result["conflicts"], result["empty"]), (1, 2, 1))
        self.assertEqual(result["examples"], ["Two.mp4"])
        (self.output / "Café").symlink_to(self.errors)
        self.assertEqual(self.post("preview").json()["conflicts"], 1)
        (self.output / "other").mkdir()
        (self.output / "other/ONE.mp4").touch()
        self.assertEqual(self.post("preview").json()["conflicts"], 2)
        self.assertEqual(self.post("preview", prefix="new").json()["count"], 2)

    def test_stale_confirmation_and_repeat_submit(self):
        token = self.post("preview").json()["token"]
        self.fixture("Shows/Two.mkv")
        self.assertEqual(self.post("add", token=token).status_code, 409)
        self.assertFalse(self.work())
        self.assertEqual(self.add()["count"], 2)
        self.assertEqual(self.post("add", token=token).status_code, 409)
        self.assertEqual(self.queue.execute("SELECT count(*) FROM queue").fetchone()[0], 2)

    def test_source_changes_and_symlink_swaps(self):
        self.add()
        self.file.write_text("replacement")
        with patch("rabbit.worker.process") as process, self.assertLogs("encoder", "WARNING"):
            self.assertTrue(self.work())
            self.add()
            self.file.parent.rename(self.base / "moved")
            self.file.parent.symlink_to(self.base / "moved")
            self.assertTrue(self.work())
            process.assert_not_called()
        self.assertFalse(self.work())

    def test_import_is_immediately_ready_even_with_cli_settle_time(self):
        self.w["settle_time"] = 60
        self.add()
        with (
            patch("rabbit.worker.process", side_effect=media.Review("check tracks")),
            self.assertLogs("encoder", "ERROR"),
        ):
            self.assertTrue(self.work())
        self.assertEqual(self.file.read_text(), "placeholder")
        (report,) = self.errors.glob("*/reason.json")
        self.assertEqual(json.loads(report.read_text())["status"], "review")
        self.assertFalse(self.work())
        self.assertEqual(self.add()["count"], 1)

    def test_restart_reconciles_done_and_retry_delay(self):
        self.add()
        with (
            patch("rabbit.worker.process", side_effect=OSError("busy")),
            self.assertLogs("encoder", "ERROR"),
        ):
            self.assertTrue(self.work())
        self.restart()
        self.assertFalse(self.work())
        with self.queue:
            self.queue.execute("UPDATE queue SET ready_at=0")
        with self.jobs:
            self.jobs.execute("UPDATE jobs SET status='done'")
        with patch("rabbit.worker.process") as process:
            self.assertTrue(self.work())
            self.assertFalse(self.work())
            process.assert_not_called()

    def test_requeue_review_from_history_keeps_source_and_rechecks_destination(self):
        self.add()
        logs = self.state / "logs"
        with (
            self.assertLogs("encoder", "INFO"),
            patch("rabbit.worker.process", side_effect=media.Review("check tracks")),
        ):
            logging.getLogger("encoder").addHandler(history.DailyLog(logs, 90, False))
            self.assertTrue(self.work())
        (job,) = web.summaries(web.log_paths())
        target = "/library/Converted/New.mp4"
        data = {"id": job["trace_id"], "path": target, "profile": "anime"}

        def retry(**changes):
            return self.client.post("/queue/requeue", headers=self.headers, json=data | changes)

        self.assertEqual(self.client.post("/queue/requeue", json=data).status_code, 403)
        self.assertEqual(retry(id="missing").status_code, 409)
        self.assertEqual(retry(path="/library/../other.mp4").status_code, 409)
        self.assertEqual(retry(profile="missing").status_code, 409)
        original = self.file.rename(self.file.with_suffix(".bak"))
        self.assertEqual(retry().status_code, 409)
        self.file.write_text("different source")
        self.assertEqual(retry().status_code, 409)
        original.replace(self.file)
        existing = self.fixture("Converted/New.mp4")
        self.assertEqual(retry().status_code, 409)
        self.assertEqual(existing.read_text(), "placeholder")
        existing.unlink()
        self.assertEqual(retry().status_code, 204)
        self.assertEqual(retry().status_code, 409)
        self.restart()
        with patch("rabbit.worker.process") as process:
            self.assertTrue(self.work())
            source, destination, _, config, *_ = process.call_args.args
            self.assertEqual((source, destination), (self.file, existing))
            self.assertEqual(config["encode"]["profile"], "anime")
        self.assertEqual(self.file.read_text(), "placeholder")
        self.assertFalse(self.work())
        self.assertEqual(web.summaries(web.log_paths()), [job])

    def test_history_rerun_preserves_previous_output_and_scan_completion(self):
        self.add()
        first = self.output / "Café/One.mp4"
        second = self.output / "Second.mp4"

        def publish(src, dest, *args, **kwargs):
            dest.write_text("first" if not first.exists() else "second")

        def requeue(job, path):
            return self.client.post(
                "/queue/requeue", headers=self.headers,
                json={"id": job["trace_id"], "path": f"/output/{path}", "profile": ""},
            ).status_code

        with (
            self.assertLogs("encoder", "INFO"),
            worker.lock_staging(self.output),
            patch("rabbit.media.probe"),
            patch("rabbit.policy.tune_job", side_effect=lambda path, info, cfg, *_: cfg),
            patch("rabbit.policy.decide", return_value=(None, "copy", None)),
            patch("rabbit.media.mux", side_effect=publish),
            patch("rabbit.media.validate"),
        ):
            logging.getLogger("encoder").addHandler(history.DailyLog(self.state / "logs", 90, False))
            self.assertTrue(self.work())
            (original,) = web.summaries(web.log_paths())
            self.assertEqual(requeue(original, "Café/One.mp4"), 409)
            self.assertEqual(requeue(original, second.name), 204)
            self.restart()
            self.w["max_attempts"] = 1
            with patch("rabbit.media.probe", side_effect=OSError("offline")):
                self.assertTrue(self.work())
            failed, previous = web.summaries(web.log_paths())
            self.assertEqual((failed["event"], previous), ("failed", original))
            self.assertEqual(self.post("preview").json()["existing"], 1)
            self.assertEqual(requeue(failed, second.name), 204)
            self.assertTrue(self.work())
            self.assertFalse(self.work())
        self.assertEqual(first.read_text(), "first")
        self.assertEqual(second.read_text(), "second")
        self.assertEqual(self.file.read_text(), "placeholder")
        self.assertEqual([j["event"] for j in web.summaries(web.log_paths())], ["done", "failed", "done"])

    def test_rescan_checks_the_destination_and_can_recreate_a_deleted_output(self):
        self.cfg["encode"]["max_average_video_kbps"] = 0
        self.add(prefix="Archive")
        output = self.output / "Archive/Café/One.mp4"

        def encode(src, dest, *args, **kwargs):
            dest.write_bytes(b"encoded")

        with (
            worker.lock_staging(self.output),
            patch("rabbit.media.probe"),
            patch("rabbit.policy.tune_job", side_effect=lambda path, info, cfg, *_: cfg),
            patch("rabbit.policy.decide", return_value=(24, "encode", None)),
            patch("rabbit.media.mux", side_effect=encode),
            patch("rabbit.media.validate"),
        ):
            self.assertTrue(self.work())
            self.restart()
            blocked = self.post("preview", prefix="Archive").json()
            self.assertEqual((blocked["count"], blocked["existing"]), (0, 1))
            other = self.post("preview", profile="anime").json()
            self.assertEqual((other["count"], other["completed"], other["same_settings"]), (1, 1, 0))

            output.unlink()
            result = self.add(prefix="Archive")
            self.assertEqual((result["count"], result["same_settings"]), (1, 1))
            self.assertTrue(self.work())
            self.assertFalse(self.work())
        self.assertEqual(output.read_bytes(), b"encoded")
        self.assertEqual(self.file.read_text(), "placeholder")

    def test_root_can_be_browsed_but_never_imported(self):
        self.assertEqual(self.post("browse", folder="").status_code, 200)
        for action in ("preview", "add"):
            for path in ("", ".", "/", "/library", "..", "Shows/.."):
                with self.subTest(action=action, path=path):
                    self.assertEqual(self.post(action, folder=path).status_code, 409)
        self.assertFalse(self.work())

    def test_adjacent_output_is_scoped_and_ignores_old_results(self):
        self.fixture("Shows/output/Café/One.mp4")
        self.fixture("Shows/Two.mkv")
        plan = self.post("preview", beside=True).json()
        self.assertEqual((plan["found"], plan["conflicts"], plan["count"]), (2, 1, 1))
        self.assertEqual(plan["examples"], ["Two.mp4"])
        self.assertEqual(self.post("add", beside=False, token=plan["token"]).status_code, 409)
        self.assertEqual(self.post("preview", beside=True, prefix="elsewhere").status_code, 409)
        self.assertEqual(self.post("preview", beside="false").status_code, 409)
        self.assertFalse(self.work())

    def test_adjacent_output_rejects_symlink_and_read_only_folder(self):
        with patch(
            "rabbit.library.os.access", side_effect=lambda folder, mode: folder == self.output
        ):
            self.assertIn("read-only", self.post("preview", beside=True).json()["error"])
            self.assertEqual(self.post("preview").status_code, 200)
        (self.root / "Shows/output").symlink_to(self.errors)
        self.assertEqual(self.post("preview", beside=True).status_code, 409)
        self.assertFalse(self.work())

    def test_adjacent_output_survives_edit_restart_and_rescan(self):
        target = self.root / "Shows/output"
        self.add(beside=True)
        self.assertFalse(target.exists())
        (key,) = self.queue.execute("SELECT id FROM queue").fetchone()
        monitor.edit(self.queue_path, key, "Custom/Film.mp4", "Café/One.mp4")
        self.restart()

        def copy(src, dest, *args, **kwargs):
            self.assertEqual(dest.parent, target / ".rabbit-output")
            dest.write_bytes(src.read_bytes())

        with (
            worker.lock_staging(self.output),
            patch("rabbit.media.probe"),
            patch("rabbit.policy.tune_job", side_effect=lambda path, info, cfg, *_: cfg),
            patch("rabbit.policy.decide", return_value=(None, "copy", None)),
            patch("rabbit.media.mux", side_effect=copy),
            patch("rabbit.media.validate"),
        ):
            self.assertTrue(self.work())
        self.assertEqual((target / "Custom/Film.mp4").read_bytes(), self.file.read_bytes())
        self.assertFalse((self.output / "Custom/Film.mp4").exists())
        self.assertEqual(self.post("preview").json()["found"], 1)
        self.assertEqual(self.post("browse", folder="Shows/output").status_code, 409)
        self.assertEqual(self.post("browse").json()["folders"], ["Café"])

    def test_recover_adjacent_after_verification(self):
        self.add(beside=True)
        (key,) = self.queue.execute("SELECT id FROM queue").fetchone()
        root = self.root / "Shows/output"
        tmp = worker.adjacent_pending(root, key)
        tmp.parent.mkdir(parents=True)
        tmp.write_text("verified")
        dest = root / "Café/One.mp4"
        job = {
            "source": str(self.file),
            "destination": str(dest),
            "beside": "Shows",
            "job_id": key,
            "attempt": 1,
        }
        worker.prepare(self.jobs, tmp, worker.stamp(self.file), job, {}, time.monotonic())
        with worker.lock_staging(self.output, self.jobs, self.w):
            self.assertEqual(dest.read_text(), "verified")
            self.assertFalse(tmp.exists())
            with patch("rabbit.worker.process") as process:
                self.assertTrue(self.work())
                process.assert_not_called()

    def test_library_only_and_external_defaults(self):
        with patch.dict(os.environ, {"WATCH_DIR": str(self.root), "OUTPUT_DIR": "/output"}):
            for mounted in (False, True):
                with patch.object(Path, "exists", return_value=mounted):
                    cfg = settings.load(settings.DEFAULTS)
                self.assertEqual(
                    cfg["watch"]["output_dir"], "/output" if mounted else str(self.root / "output")
                )
        self.w["output_dir"] = str(self.root / "output")
        (self.root / "output").mkdir()
        page = self.client.get("/").text
        self.assertIn('value="/library/output"', page)
        self.assertNotIn('data-mount="/output"', page)
        self.assertEqual(self.post("preview", output="/output/TV").status_code, 409)
        self.assertEqual(self.post("browse", folder="").json()["folders"], ["Shows"])
        self.assertEqual(
            self.post("browse_output", path="/library").json()["folders"], ["output", "Shows"]
        )
        self.add(output="/library/output/TV")
        with patch("rabbit.worker.process") as process:
            self.assertTrue(self.work())
            self.assertEqual(process.call_args.args[1], self.root / "output/TV/Café/One.mp4")

    def test_full_paths_reject_invalid_targets_and_nested_private_mounts(self):
        (self.root / "link").symlink_to(self.output)
        for target in (
            "/tmp",
            "/libraryX",
            "/library/../private",
            "/library/link/TV",
            "/library/.hidden",
            "/output//folder",
            "/library/Shows",
            None,
        ):
            with self.subTest(target=target):
                self.assertEqual(self.post("preview", output=target).status_code, 409)
        self.w["error_dir"] = str(self.root / "Encoded/Café")
        Path(self.w["error_dir"]).mkdir(parents=True)
        self.assertEqual(self.post("preview", output="/library/Encoded").json()["conflicts"], 1)
        self.assertEqual(self.post("browse_output", path="/library/Encoded").json()["folders"], [])
        self.assertEqual(self.post("preview", output="/library").json()["count"], 1)

    def test_edit_moves_between_mounts_and_locks_old_destination(self):
        self.add(output="/output/Series")
        key, previous = self.queue.execute("SELECT id,destination FROM queue").fetchone()

        def edit(path, base="", prior=previous):
            return self.client.post(
                "/destination",
                headers=self.headers,
                json={"id": key, "path": path, "previous": prior, "previousBase": base},
            )

        self.assertEqual(edit("/library/Shows/Café/One.mkv").status_code, 409)
        self.assertEqual(edit("/library/Encoded/Final.mp4").status_code, 204)
        self.assertEqual(edit("/output/Other.mp4", prior="Final.mp4").status_code, 409)
        self.assertIsNone(monitor.claim(self.queue, key, expected_base=""))
        self.restart()
        (self.state / "dashboard/status.json").write_text(json.dumps({"updated": time.time()}))
        for view in ("overview", "queue"):
            live = self.client.get(f"/panel?live=1&view={view}").text
            self.assertIn('title="One.mkv">One.mkv</strong>', live)
            self.assertIn("/library/Shows/Café/One.mkv", live)
            self.assertIn("/library/Encoded/Final.mp4", live)
            private = self.client.get(f"/panel?view={view}").text
            for part in ("Shows", "Café", "Final.mp4", "Encoded/"):
                self.assertNotIn(part, private)
        with patch("rabbit.worker.process") as process:
            self.assertTrue(self.work())
            self.assertEqual(process.call_args.args[1], self.root / "Encoded/Final.mp4")

    def test_custom_output_publication_and_rescan(self):
        self.assertEqual(self.add(output="/library/Shows/Results", profile="grain")["count"], 1)
        self.assertFalse((self.root / "Shows/Results").exists())
        self.restart()
        with (
            patch("rabbit.media.probe"),
            patch("rabbit.policy.tune_job", side_effect=lambda path, info, cfg, *_: cfg),
            patch("rabbit.policy.decide", return_value=(None, "copy", None)),
            patch(
                "rabbit.media.mux",
                side_effect=lambda src, dest, *a, **kw: dest.write_bytes(src.read_bytes()),
            ),
            patch("rabbit.media.validate"),
        ):
            self.assertTrue(self.work())
        result = self.root / "Shows/Results/Café/One.mp4"
        self.assertEqual(result.read_bytes(), self.file.read_bytes())
        self.assertEqual(self.post("preview").json()["found"], 1)
        self.fixture("Shows/Results/Other.mp4")
        self.assertEqual(self.post("preview").json()["found"], 2)
        result.write_text("new unrelated file")
        self.assertEqual(self.post("preview").json()["found"], 3)

    def test_duplicate_full_path_across_different_bases(self):
        self.add(output="/library/Encoded")
        self.fixture("Films/ONE.mp4")
        self.assertEqual(
            self.post("preview", folder="Films", output="/library/Encoded/Café").json()[
                "conflicts"
            ],
            1,
        )
        self.add(folder="Films", output="/output")
        key, previous = self.queue.execute(
            "SELECT id,destination FROM queue WHERE name LIKE 'Films/%'"
        ).fetchone()
        self.assertEqual(
            self.client.post(
                "/destination",
                headers=self.headers,
                json={
                    "id": key,
                    "path": "/library/Encoded/Café/One.mp4",
                    "previous": previous,
                    "previousBase": "",
                },
            ).status_code,
            409,
        )
