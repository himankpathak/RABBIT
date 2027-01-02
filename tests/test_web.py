"""Dashboard and worker boundary tests, without starting a server."""

import json
import re
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from rabbit import monitor, web
from tests import demo
from tests.login import sign_in


class DashboardTests(unittest.TestCase):
    auth = ("admin", "test-password")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dash = self.root / "dashboard"
        self.dash.mkdir()
        self.enterContext(
            patch.multiple(
                web,
                USERNAME=self.auth[0],
                PASSWORD=self.auth[1].encode(),
                DASH=self.dash,
                LOGS=self.root,
            )
        )
        self.enterContext(patch.dict(web.config["dashboard"], page_size=10, overview_queue_size=5))
        self.client = TestClient(web.app, follow_redirects=False)
        self.assertEqual(sign_in(self.client, *self.auth).status_code, 303)

    def panel(self, query=""):
        response = self.client.get("/panel?" + query)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["cache-control"])
        return response.text

    def test_login_and_empty_masked_views(self):
        guest = TestClient(web.app, follow_redirects=False)
        for url in ("/panel?live=1", "/settings", "/events"):
            self.assertEqual(guest.get(url).status_code, 401)
        for url in ("/destination", "/control", "/settings", "/logout"):
            self.assertEqual(guest.post(url).status_code, 401)
        self.assertIn("Waiting for the worker", self.panel())
        self.assertIn("0 files", self.panel("view=queue"))
        self.assertIn("0 jobs", self.panel("view=history"))
        self.assertIn("No events recorded", self.panel("view=logs"))
        (self.dash / "status.json").write_text(json.dumps({"updated": time.time()}))
        self.assertIn("Waiting for videos", self.panel())
        self.assertNotIn("Sample data", self.panel())
        self.assertNotIn("Filenames hidden", self.panel())
        self.assertEqual(self.client.post("/destination", json={}).status_code, 403)

    def test_live_updates_ignore_idle_heartbeats_but_detect_stalls_and_queue_edits(self):
        self.enterContext(patch.object(web, "STATE", self.root))
        status = self.dash / "status.json"
        clock = self.enterContext(patch.object(web, "time"))
        clock.time.return_value = 102
        with closing(monitor.open_queue(self.root)) as queue:
            status.write_text(json.dumps({"updated": 100, "interval": 2, "current": {}}))
            idle = web.dashboard_revision()
            status.write_text(json.dumps({"updated": 102, "interval": 2, "current": {}}))
            self.assertEqual(web.dashboard_revision(), idle)

            monitor.sync(queue, [("id", "sample.mp4", "live", 42, "sample.mp4", 0)])
            queued = web.dashboard_revision()
            self.assertNotEqual(queued, idle)
            self.assertIn("sample.mp4", self.panel("view=queue&live=1"))

            clock.time.return_value = 118
            self.assertNotEqual(web.dashboard_revision(), queued)
            self.assertIn("No heartbeat", self.panel())

    def test_dashboard_pages_can_be_opened_directly(self):
        for path in ("/", "/queue", "/history", "/logs"):
            with self.subTest(path=path):
                guest = TestClient(web.app, follow_redirects=False)
                prompt = guest.get(path)
                self.assertEqual(prompt.status_code, 302)
                self.assertNotIn("WWW-Authenticate", prompt.headers)
                self.assertEqual(
                    sign_in(guest, *self.auth, prompt.headers["location"]).headers["location"], path
                )
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(f'href="{path}" data-view='.encode(), response.content)
                self.assertNotIn(b"Masked", response.content)
                self.assertIn(b'id="privacy"', response.content)
                self.assertIn(b'id="panel"', response.content)
                self.assertIn(b"/static/app.js", response.content)
        self.assertEqual(self.client.get("/missing").status_code, 404)

    def test_rabbit_icon_is_shared_by_browser_and_dashboard(self):
        page = self.client.get("/").text
        self.assertIn('rel="icon" href="/static/rabbit.svg"', page)
        self.assertIn('<img src="/static/rabbit.svg"', page)
        icon = self.client.get("/static/rabbit.svg")
        self.assertEqual(icon.status_code, 200)
        self.assertEqual(icon.headers["content-type"], "image/svg+xml")

    def test_sign_in_and_out(self):
        client = TestClient(web.app, follow_redirects=False)
        form = client.get("/login")
        self.assertIn(b'autocomplete="username"', form.content)
        self.assertIn(b'autocomplete="current-password"', form.content)
        self.assertEqual(client.get("/static/app.css").status_code, 200)
        self.assertEqual(
            client.post(
                "/login", data={"username": self.auth[0], "password": self.auth[1]}
            ).status_code,
            401,
        )
        with patch.object(web, "USERNAME", "operator"):
            for user, password in (self.auth, ("operator", "wrong")):
                rejected = sign_in(client, user, password)
                self.assertEqual(rejected.status_code, 401)
                self.assertNotIn("WWW-Authenticate", rejected.headers)
                self.assertNotIn(password.encode(), rejected.content)
                self.assertEqual(client.get("/panel").status_code, 401)
            accepted = sign_in(client, "operator", self.auth[1], "/login?next=//example.com")
            self.assertEqual(accepted.headers["location"], "/")
            self.assertIn("httponly", accepted.headers["Set-Cookie"].lower())
            self.assertIn("samesite=lax", accepted.headers["Set-Cookie"].lower())
            self.assertEqual(client.get("/panel").status_code, 200)
            self.assertEqual(client.post("/logout").status_code, 403)
            token = re.search(r'name="csrf" value="([^"]+)"', client.get("/").text)[1]
            self.assertEqual(
                client.post("/logout", data={"csrf": token}).headers["location"], "/login"
            )
            self.assertEqual(client.get("/panel").status_code, 401)

    def test_login_fails_closed_without_password_or_after_restart(self):
        with patch.object(web, "PASSWORD", b""):
            self.assertEqual(self.client.get("/login").status_code, 503)
            self.assertEqual(self.client.get("/panel").status_code, 503)
        restarted = TestClient(web.create_app(), cookies=self.client.cookies)
        self.assertEqual(restarted.get("/panel").status_code, 401)

    def test_local_time_across_midnight_and_daylight_saving(self):
        self.enterContext(patch.object(web, "TIMEZONE", ZoneInfo("America/Los_Angeles")))
        self.assertEqual(web.localtime("2026-07-01T02:30:00Z"), "2026-06-30 · 19:30 PDT")
        self.assertEqual(web.localtime("2026-11-01T08:30:00Z"), "2026-11-01 · 01:30 PDT")
        self.assertEqual(web.localtime("2026-11-01T09:30:00Z"), "2026-11-01 · 01:30 PST")
        self.assertEqual(web.localtime("invalid"), "N/A")
        entry = {
            "timestamp": "2026-01-02T02:03:04+00:00",
            "trace_id": "example",
            "event": "done",
            "source": "example.mp4",
            "message": "Copied",
            "action": "copy",
            "input_bytes": 20,
            "output_bytes": 20,
            "elapsed_seconds": 1,
        }
        (self.root / "encoder-2026-01-02.jsonl").write_text(json.dumps(entry))
        history = self.panel("view=history&live=1")
        self.assertIn("01-01 18:03", history)
        self.assertIn("2026-01-01 · 18:03 PST", history)
        logs = self.panel("view=logs&live=1")
        self.assertIn("18:03:04", logs)
        self.assertIn("America/Los_Angeles", logs)
        self.assertIn(entry["timestamp"], logs)

    def test_status_and_history_escape_source_and_ignore_dry_runs(self):
        data = {
            "updated": time.time(),
            "current": {
                "source": "<private>.mkv",
                "trace_id": "a",
                "started": time.time() - 9,
                "input_bytes": 100,
                "stage": "encode",
                "video_kbps": 8888,
                "predicted_video_kbps": 4321,
                "predicted_bytes": 55000000,
                "height": 1080,
                "crf": 32,
                "encode_bit_depth": 8,
                "duration_seconds": 100,
                "out_seconds": 32,
                "speed": "2x",
            },
        }
        status = self.dash / "status.json"
        status.write_text(json.dumps(data))
        html = self.panel("live=1")
        self.assertIn("&lt;private&gt;", html)
        self.assertIn("32%", html)
        self.assertIn("AV1 · 8-bit", html)
        masked = self.panel()
        self.assertIn("AV1 · 8-bit", masked)
        self.assertIn("32%", masked)
        self.assertIn("1m 40s", masked)
        for panel in (html, masked):
            self.assertIn("8888 kbps video", panel)
            self.assertIn("55.0 MB", panel)
            self.assertIn("4321 kbps video", panel)
        self.assertIn(web.video_label("a"), masked)
        self.assertNotIn("private", masked)
        self.assertNotIn('class="art"', html)
        data["current"]["out_seconds"] = 74
        status.write_text(json.dumps(data))
        self.assertIn("74%", self.panel())
        self.assertIn("34s left", html)
        data["updated"] = 0
        status.write_text(json.dumps(data))
        self.assertIn("Waiting for the worker", self.panel("live=1"))
        base = {"timestamp": "2026-01-02T12:00:00Z", "trace_id": "a", "message": "test"}
        rows = [
            dict(base, event="command_exit", stage="search", seconds=87),
            dict(
                base,
                event="done",
                source="a.mkv",
                input_bytes=200,
                output_bytes=100,
                elapsed_seconds=120,
                action="encode",
                predicted_video_kbps=2460,
                output_video_kbps=2501.4,
                max_video_kbps=2500,
            ),
            dict(base, event="failed", source="dry.mkv", dry_run=True),
        ]
        (self.root / "encoder-2026-01-02.jsonl").write_text(
            "\n".join(map(json.dumps, rows)) + "\n{"
        )
        html = self.panel("view=history&live=1")
        self.assertIn("a.mkv", html)
        self.assertIn("1m 27s", html)
        self.assertIn("Average 2501.4 kbps", html)
        self.assertIn("Estimated 2460 kbps", html)
        self.assertIn("SVT cap 2500 kbps", html)
        self.assertNotIn("Search limit", html)
        self.assertNotIn("dry.mkv", html)

    def test_average_limit_review_shows_estimate_without_claiming_an_output(self):
        job = {
            "event": "review",
            "trace_id": "rate",
            "timestamp": "2026-01-02T12:00:00Z",
            "message": "Over budget",
            "source": "private.mkv",
            "input_bytes": 10000000,
            "elapsed_seconds": 60,
            "predicted_video_kbps": 8123,
            "max_average_video_kbps": 8000,
            "max_video_kbps": 0,
        }
        (self.root / "encoder-2026-01-02.jsonl").write_text(json.dumps(job))
        for live in (0, 1):
            html = self.panel(f"view=history&live={live}")
            self.assertIn("Search limit 8000 kbps", html)
            self.assertIn("Estimated 8123 kbps", html)
            self.assertNotIn("SVT cap", html)
            self.assertNotIn("Average 8123 kbps", html)
            self.assertEqual("private.mkv" in html, bool(live))

    def test_history_video_rates_use_media_duration_and_exclude_other_streams(self):
        job = {
            "trace_id": "old",
            "event": "done",
            "source": "file.mp4",
            "action": "encode",
            "input_bytes": 110_000_000,
            "output_bytes": 60_000_000,
            "estimated_retained_bytes": 10_000_000,
            "duration_seconds": 100,
            "elapsed_seconds": 750,
        }
        path = self.root / "encoder-2026-01-02.jsonl"
        path.write_text(json.dumps(job))
        for query in ("view=history", "view=detail&job=old&live=1"):
            html = self.panel(query)
            self.assertIn("≈ 8000 kbps video", html)
            self.assertIn("≈ 4000 kbps video", html)
        job.update(video_seconds=80, output_video_kbps=4912.3)
        path.write_text(json.dumps(job))
        html = self.panel("view=history")
        self.assertIn("≈ 10000 kbps video", html)
        self.assertIn("Average 4912.3 kbps video", html)
        job.update(action="copy", output_bytes=109_000_000, output_video_kbps=None)
        path.write_text(json.dumps(job))
        self.assertEqual(self.panel("view=history").count("≈ 10000 kbps video"), 2)
        del job["estimated_retained_bytes"]
        path.write_text(json.dumps(job))
        self.assertNotIn("kbps video", self.panel("view=history"))

    def test_recent_events_across_daily_files(self):
        paths = []
        for day, count in [(2, 3), (1, 199)]:
            path = self.root / f"encoder-2026-01-0{day}.jsonl"
            paths.append(path)
            path.write_text("\n".join(json.dumps({"message": f"{day}-{i}"}) for i in range(count)))
        events = web.events(paths)
        self.assertEqual([events[0]["message"], events[-1]["message"]], ["1-2", "2-2"])

    def test_active_job_follows_claim_and_completion_across_queue_and_history(self):
        queue = self.enterContext(closing(monitor.open_queue(self.root)))
        monitor.sync(queue, [("id", "private.mkv", "live", 500, "movie.mp4", 0)])
        monitor.claim(queue, "id", trace="live-trace")
        status = self.dash / "status.json"
        status.write_text(json.dumps({"updated": time.time()}))
        starting = self.panel("view=queue&live=1")
        self.assertIn("private.mkv", starting)
        self.assertNotIn("data-edit=", starting)
        self.assertNotIn('data-remove="queue"', starting)

        job = {
            "trace_id": "live-trace",
            "job_id": "id",
            "source": "/library/private.mkv",
            "stage": "encode",
            "started": time.time(),
            "duration_seconds": 40,
            "out_seconds": 10,
            "input_bytes": 500,
        }
        status.write_text(json.dumps({"updated": time.time(), "current": job}))
        log = self.root / "encoder-2026-01-01.jsonl"
        event = dict(job, timestamp="2026-01-01T00:00:00Z", event="started", message="private log")
        log.write_text(json.dumps(event) + "\n")
        query = "view=queue&job=live-trace"
        live = self.panel(query + "&live=1")
        self.assertIn('data-job="live-trace"', live)
        self.assertIn("25%", live)
        self.assertIn("private log", live)
        masked = self.panel(query)
        self.assertIn(web.video_label("id"), masked)
        self.assertNotIn("private", masked)
        for view in ("history", "detail"):
            self.assertNotIn("private log", self.panel(f"view={view}&job=live-trace&live=1"))
        self.assertIn("0 jobs", self.panel("view=history"))

        with log.open("a") as stream:
            print(json.dumps(dict(event, event="done", action="encode", output_bytes=300)), file=stream)
        monitor.release(queue, "id", keep=False)
        self.assertNotIn("live-trace", self.panel("view=queue&live=1"))
        history = self.panel("view=history&job=live-trace&live=1")
        self.assertEqual(history.count('data-job="live-trace"'), 1)
        self.assertIn('data-remove="history"', history)

    def test_history_pages_keep_previous_attempts_separate_during_a_rerun(self):
        self.enterContext(patch.dict(web.config["dashboard"], page_size=1))
        video = dict(job_id="same-file", source="/library/Shows/Coast.mkv", profile="live")
        active = dict(video, trace_id="current", stage="search", started=time.time())
        (self.dash / "status.json").write_text(json.dumps({"updated": time.time(), "current": active}))
        with (self.root / "encoder-2026-01-01.jsonl").open("w") as log:
            for trace, crf in (("first", 22), ("second", 29)):
                run = dict(video, trace_id=trace, action="encode", crf=crf, message="test")
                print(json.dumps(dict(run, event="decision")), file=log)
                print(json.dumps(dict(run, event="done")), file=log)

        for live in (0, 1):
            query = f"view=history&live={live}"
            for page, expected, other in ((1, 29, 22), (2, 22, 29)):
                result = self.panel(f"{query}&page={page}")
                self.assertNotIn("Finding CRF", result)
                self.assertIn(f"Encoding AV1 at CRF {expected}", result)
                self.assertNotIn(f"Encoding AV1 at CRF {other}", result)

    def test_large_queue_and_history(self):
        queue = self.enterContext(closing(monitor.open_queue(self.root)))
        demo.seed(self.root, queue)
        self.enterContext(patch.object(web, "LOGS", self.root / "logs"))
        (self.dash / "status.json").write_text(json.dumps({"updated": time.time()}))
        overview = self.panel("live=1")
        self.assertEqual(overview.count("data-edit="), 5)
        self.assertIn("Wild Coast S01E11", overview)
        self.assertNotIn("Wild Coast S01E01", overview)
        self.assertIn('class="count">50<', overview)
        queue_last = self.panel("view=queue&live=1&page=99")
        self.assertNotIn("Worker logs", queue_last)
        self.assertIn("41–50 of 50", queue_last)
        self.assertEqual(queue_last.count("data-edit="), 10)
        self.assertIn('data-edit="queue-49"', queue_last)
        self.assertNotIn('data-edit="queue-0"', queue_last)
        history = self.panel("view=history&live=1")
        self.assertIn("1–10 of 200", history)
        self.assertIn("Wild Coast S01E01", history)
        for path in ("/library/Series/Wild", "/output/Wild"):
            self.assertIn("1–10 of 10", self.panel(f"view=history&live=1&q={path}"))
            self.assertIn("No matching jobs", self.panel(f"view=history&q={path}"))
        self.assertEqual(history.count("data-label="), 10)
        self.assertNotIn("demo-S01E10-199", history)
        for label, count in (
            ("Encoded", 130),
            ("Passthrough", 30),
            ("Review", 20),
            ("Failed", 10),
            ("Interrupted", 10),
        ):
            filtered = self.panel(f"view=history&live=1&outcome={label}")
            self.assertIn(f"1–10 of {count}", filtered)
            self.assertEqual(filtered.count(f'data-label="{label}"'), 10)
        passthrough = self.panel("view=history&outcome=Passthrough")
        self.assertIn("<option>Passthrough</option>", passthrough)
        self.assertIn("Passthrough <b>", passthrough)
        interrupted = self.panel("view=history&outcome=Interrupted")
        self.assertIn("Stopped and kept in the queue", interrupted)
        self.assertNotIn("Saved output", interrupted)
        self.assertNotIn("Copied", passthrough)
        last = self.panel("view=history&live=1&page=20")
        self.assertIn("191–200 of 200", last)
        self.assertIn('data-job="demo-S01E10-199"', last)
        selected = self.panel("view=history&live=1&job=demo-S01E10-199")
        self.assertIn("191–200 of 200", selected)
        self.assertIn("Detected Rainforest", selected)
        result = self.panel("view=history&live=1&q=rainforest+at+dawn+s01e10")
        self.assertIn("1–1 of 1", result)
        self.assertIn("Detected Rainforest", result)
        self.assertNotIn('id="next"', result)
        oldest = self.panel("view=detail&live=1&job=demo-S01E10-199")
        self.assertIn("Rainforest at Dawn S01E10", oldest)
        self.assertIn("Detected Rainforest", oldest)
        logs = self.panel("view=logs&live=1")
        self.assertEqual(logs.count("<details>"), 200)
        self.assertIn("Night Sky over Iceland", logs)
        self.assertNotIn("Rainforest at Dawn S01E10", logs)

    def test_removal_requires_login_live_mode_and_specific_target(self):
        payload = {"kind": "all", "id": "unknown"}
        self.assertEqual(
            TestClient(web.app, follow_redirects=False).post("/remove", json=payload).status_code,
            401,
        )
        self.assertEqual(self.client.post("/remove", json=payload).status_code, 403)
        headers = {"X-Encoder-Mode": "live"}
        for data in ({}, {"kind": "all"}, {"kind": "queue", "id": "a"}, {"kind": "x", "id": "a"}):
            self.assertEqual(
                self.client.post("/remove", headers=headers, json=data).status_code, 400
            )

    def test_history_removal_preserves_logs_and_rejects_stale_clear(self):
        log = self.root / "encoder-2026-01-02.jsonl"

        def append(trace, event="done"):
            row = {
                "trace_id": trace,
                "event": event,
                "action": "copy",
                "timestamp": "2026-01-02",
                "source": f"{trace}.mkv",
                "input_bytes": 1_000_000,
                "message": f"Finished {trace}",
            }
            with log.open("a") as stream:
                print(json.dumps(row), file=stream)

        def remove(kind, key, **extra):
            return self.client.post(
                "/remove", headers={"X-Encoder-Mode": "live"}, json={"kind": kind, "id": key, **extra}
            ).status_code

        def revision():
            filtered = self.panel("view=history&live=1&outcome=Failed")
            return re.search(r'data-remove="all" data-key="([^"]+)"', filtered)[1]

        self.enterContext(patch.dict(web.config["dashboard"], page_size=1))
        append("earlier")
        append("old")
        append("failure", "failed")
        self.assertNotIn("data-remove=", self.panel("view=history"))
        self.assertEqual(remove("history", "old"), 204)
        self.assertEqual(remove("history", "old"), 409)
        self.assertNotIn("old.mkv", self.panel("view=detail&live=1&job=old"))
        old_revision = revision()
        append("new")
        self.assertEqual(remove("all", old_revision), 409)
        self.assertIn("new.mkv", self.panel("view=history&live=1"))
        append("newest", "review")
        self.assertEqual(remove("after", "failure", revision=old_revision), 409)
        self.assertEqual(remove("after", "old", revision=revision()), 409)
        self.assertEqual(
            [job["trace_id"] for job in web.summaries([log])],
            ["newest", "new", "failure", "earlier"],
        )
        self.assertEqual(remove("after", "failure", revision=revision()), 204)
        self.assertEqual([job["trace_id"] for job in web.summaries([log])], ["failure", "earlier"])
        self.assertIn("Finished newest", self.panel("view=logs&live=1"))
        self.assertEqual(remove("all", revision()), 204)
        self.assertIn("0 jobs", self.panel("view=history&live=1"))
        self.assertIn("Finished old", self.panel("view=logs&live=1"))
        append("later")
        self.assertEqual([job["trace_id"] for job in web.summaries([log])], ["later"])

    def test_masked_queue_history_and_logs_follow_real_jobs(self):
        queue = self.enterContext(closing(monitor.open_queue(self.root)))
        demo.seed(self.root, queue)
        self.enterContext(patch.object(web, "LOGS", self.root / "logs"))
        (self.dash / "status.json").write_text(json.dumps({"updated": time.time()}))
        last = self.panel("view=queue&page=5")
        self.assertIn("41–50 of 50", last)
        self.assertIn(web.video_label("queue-49"), last)
        self.assertNotIn("Rainforest", last)
        self.assertNotIn("data-edit=", last)
        self.assertNotIn("S01E13", last)
        self.assertNotRegex(last, r"Video [A-F0-9]{6}")
        self.assertRegex(last, r"\.(mkv|mp4|mov)")
        history = self.panel("view=history&page=20")
        self.assertIn("191–200 of 200", history)
        self.assertNotIn("Rainforest", history)
        self.assertIn("No matching jobs", self.panel("view=history&q=rainforest"))
        label = web.video_label("demo-S01E10-199")
        self.assertIn(label, self.panel(f"view=history&q={label}"))
        self.assertIn("1–10 of 130", self.panel("view=history&outcome=Encoded"))
        self.assertIn("Rainforest", self.panel("view=history&live=1&page=20"))

    def test_older_job_keeps_decisions_after_technical_log_rolls_over(self):
        common = {
            "trace_id": "trace",
            "source": "/library/private/movie.mp4",
            "timestamp": "2026-01-01T00:00:00Z",
            "input_bytes": 2_000_000_000,
            "profile": "live",
        }
        rows = [
            dict(common, event="detected"),
            dict(common, event="profile", preset=4, tune=0, route="default"),
            dict(common, event="search", target_vmaf=97),
            dict(common, event="sample", sample={"crf": 22, "vmaf": 96.7}),
            dict(common, event="sample", sample={"crf": 21.5, "vmaf": 97.09}),
        ]
        rows.extend([dict(common, event="search_progress", message="Scoring")] * 220)
        rows.extend(
            [
                dict(
                    common,
                    event="decision",
                    action="encode",
                    target_vmaf=97,
                    crf=21.5,
                    sample_vmaf=97.09,
                    predicted_bytes=1_500_000_000,
                ),
                dict(common, event="command", message="Starting ffmpeg"),
                dict(
                    common, event="command_exit", stage="encode", seconds=10,
                    user_seconds=60, system_seconds=4, wall_seconds=20,
                    peak_rss_bytes=2_100_000_000, stderr="private diagnostics",
                ),
                dict(common, event="command_exit", stage="validation", seconds=2, tool="ffprobe"),
                dict(common, event="done", action="encode", crf=21.5, output_bytes=1_400_000_000),
            ]
        )
        path = self.root / "encoder-2026-01-01.jsonl"
        path.write_text("\n".join(map(json.dumps, rows)))
        for query in ("view=history&live=1", "view=detail&job=trace"):
            html = self.panel(query)
            main, technical = html.split('<details id="technical-log">')
            self.assertIn("2 CRF tests", main)
            self.assertIn("1.50 GB estimated", main)
            self.assertIn("CRF 21.5", main)
            self.assertEqual(main.count("Avg CPU 3.20 cores"), 1)
            self.assertIn("Peak RAM 2.10 GB", main)
            self.assertIn("peak_rss_bytes", technical)
            self.assertNotIn("Starting ffmpeg", main)
            if "live=1" in query:
                self.assertIn("Starting ffmpeg", technical)
            else:
                self.assertNotIn("private", html)

    def test_masked_job_is_consistent_and_free_text_is_private(self):
        private = "/watch/private/film.mkv"
        job = {
            "timestamp": "2026-01-01T00:00:00Z",
            "source": private,
            "destination": "private/film.mp4",
            "message": f"Failed to open {private}",
            "error": private,
            "reason": private,
            "command": ["ffmpeg", private],
            "traceback": private,
            "details": {"path": private},
            "trace_id": "trace",
            "input_bytes": 2_500_000_000,
            "elapsed_seconds": 122,
        }
        rows = [
            dict(job, event="detected"),
            dict(job, event="command_exit", stage="probe", seconds=15, job_id="key"),
            dict(job, event="failed", job_id="key"),
        ]
        (self.root / "encoder-2026-01-01.jsonl").write_text("\n".join(map(json.dumps, rows)))
        for view in ("history", "detail&job=trace", "logs"):
            with self.subTest(view=view):
                html = self.panel("view=" + view)
                self.assertIn(web.video_label("key"), html)
                self.assertNotIn(web.video_label("trace"), html)
                self.assertNotIn("private", html)
                self.assertNotIn("film.", html)
        self.assertIn("2.50 GB", self.panel("view=history"))
        self.assertIn("15s", self.panel("view=history"))
        self.assertIn("private", self.panel("view=history&live=1"))
        self.assertIn("private", self.panel("view=logs&live=1"))

    def test_output_changes_are_atomic_and_survive_retries(self):
        queue = self.enterContext(closing(monitor.open_queue(self.root)))
        entries = [("a", "a.mkv", "live", 99, "a.mp4", 0), ("b", "b.mkv", "live", 99, "b.mp4", 1)]
        monitor.sync(queue, entries)

        def edit(path, previous="a.mp4"):
            return self.client.post(
                "/destination",
                headers={"X-Encoder-Mode": "live"},
                json={"id": "a", "path": path, "previous": previous},
            ).status_code

        for bad in (
            "../bad.mp4",
            "/bad.mp4",
            "a//b.mp4",
            "a.mkv",
            "b.mp4",
            ".encoder-staging/pending.mp4",
        ):
            self.assertEqual(edit(bad), 409)
        self.assertEqual(edit("Series/a.mp4"), 204)
        self.assertEqual(edit("stale.mp4"), 409)
        monitor.sync(queue, [], ["a"])
        monitor.sync(queue, entries)
        self.assertEqual(monitor.claim(queue, "a"), ("Series/a.mp4", ""))
        self.assertEqual(edit("late.mp4", "Series/a.mp4"), 409)

    def test_profile_override_can_be_changed_and_reset_before_claim(self):
        queue = self.enterContext(closing(monitor.open_queue(self.root)))
        entries = [("a", "a.mkv", "grain", 99, "a.mp4", 0)]
        monitor.sync(queue, entries)
        (self.dash / "status.json").write_text(json.dumps({"updated": time.time()}))

        def edit(profile, previous="", path="a.mp4"):
            return self.client.post(
                "/destination",
                headers={"X-Encoder-Mode": "live"},
                json={
                    "id": "a",
                    "path": path,
                    "previous": "a.mp4",
                    "profile": profile,
                    "previousProfile": previous,
                },
            ).status_code

        self.assertEqual(edit("missing", path="bad.mp4"), 400)
        self.assertEqual(edit([]), 400)
        self.assertEqual(edit("anime"), 204)
        self.assertEqual(edit("live", path="stale.mp4"), 409)
        monitor.sync(queue, entries)
        for view in ("overview", "queue"):
            page = self.panel(f"view={view}&live=1")
            self.assertIn('data-profile="anime" data-default="Film grain"', page)
            self.assertIn("<b>Anime</b>", page)
            self.assertNotIn("data-profile=", self.panel(f"view={view}"))
        self.assertEqual(edit("", "anime"), 204)
        self.assertIn("<b>Film grain</b>", self.panel("view=queue"))
        self.assertEqual(monitor.claim(queue, "a"), ("a.mp4", ""))
        self.assertEqual(edit("live"), 409)

    def test_symlink_subdirectory_is_rejected(self):
        (self.root / "link").symlink_to(self.dash, target_is_directory=True)
        with self.assertRaises(OSError), monitor.output_folder(self.root, "link/sub/file.mp4"):
            self.fail("Followed a symlink")
        self.assertFalse((self.dash / "sub").exists())
