"""Search progress is observational and never decides the final CRF."""

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from rabbit import history, media, monitor, policy, timeline, web
from tests.login import sign_in


class SearchProgressTests(unittest.TestCase):
    def setUp(self):
        self.limits = {"max_encoded_percent": 100, "min_savings": 10, "max_average_video_kbps": 4000}

    def test_trial_diagnostics_follow_the_crf_across_pipes_and_masking(self):
        progress = policy.SearchProgress(97, self.limits, policy.VideoBudget(10_000_000, 500_000, 16))
        sample = {
            "type": "sample-encode-done",
            "crf": 18,
            "vmaf": 96,
            "predicted_encode_size": 9_600_000,
            "predicted_encode_percent": 101,
            "from_cache": True,
            "path": "/private/movie.mp4",
        }
        with self.assertLogs("encoder") as logs:
            # JSON can be read before the last clip score arrives on stderr.
            progress("stdout", json.dumps(sample))
            for index, score in enumerate((92, 97, 99), 1):
                progress("stderr", f"[INFO] sample {index}/3 crf 18 VMAF {score} (cache)")
            progress("stderr", "[INFO] sample 1/3 crf 24 VMAF 98")
            progress("stdout", json.dumps(dict(sample, crf=24, vmaf=94)))
            progress.finish()
        first, second = [
            dict(event="sample", **r.fields) for r in logs.records if r.event == "sample"
        ]
        self.assertEqual(first["median_vmaf"], 97)
        self.assertEqual(first["predicted_video_kbps"], 4800)
        self.assertEqual(first["savings_percent"], -1)
        self.assertIsNone(second["median_vmaf"])
        masked = web.masked_event(first, {})
        self.assertNotIn("private", repr(masked))
        text = timeline.log_message(masked)
        self.assertEqual(text, history.trial_text(first))
        for reason in ("Below VMAF 97", "101.00%", "Below 10% savings", "Over 4,000 kbps"):
            self.assertIn(reason, text)

    def test_live_samples_and_waiting(self):
        with monitor.running({}, {}), patch("rabbit.policy.log_event") as event:
            budget = policy.VideoBudget(10_000_000, 500_000, 20)
            progress = policy.SearchProgress(97, self.limits, budget)
            progress("stderr", "[INFO ab_av1::command::sample_encode] encoding sample 1/4 crf 37.5")
            fields = monitor._active["search"]
            self.assertEqual((fields["attempt"], fields["sample"], fields["total"]), (1, 1, 4))
            self.assertEqual(fields["crf"], 37.5)
            progress("stderr", "[INFO ab_av1::vmaf] vmaf private.mp4 vs reference private.mkv")
            self.assertEqual(monitor._active["search"]["phase"], "Scoring")
            with patch("rabbit.policy.time.time", return_value=progress.fields["updated"] + 90):
                progress(None, "")
                self.assertEqual(event.call_args.kwargs["quiet_seconds"], 90)
            progress(
                "stderr",
                "[INFO ab_av1::command::sample_encode] sample 1/4 crf 37.5 VMAF 91.22 (15%)",
            )
            self.assertEqual(event.call_args.kwargs["sample_vmaf"], 91.22)
            self.assertEqual(progress.fields["completed"], 1)
            progress(
                "stdout",
                '{"type":"sample-encode-done","crf":37.5,"vmaf":92.8,"predicted_encode_size":3000000}',
            )
            progress("stderr", "[INFO ab_av1::command::sample_encode] encoding sample 1/4 crf 23")
            self.assertEqual(progress.fields["attempt"], 2)
            self.assertEqual(progress.fields["completed"], 0)
            self.assertEqual(progress.fields["mean_crf"], 37.5)
            self.assertEqual(progress.fields["mean"], 92.8)
            self.assertEqual(progress.fields["video_bytes"], 3000000)
            self.assertNotIn("private", repr(event.call_args_list))
            self.assertNotIn("private", repr(monitor._active))
            policy.SearchProgress(94, self.limits, budget)
            self.assertNotIn("mean", monitor._active["search"])

    def test_progress_precedes_exit_and_large_stderr_cannot_block_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            ack = Path(tmp) / "ack"
            script = """
import sys, time
from pathlib import Path
print('start', file=sys.stderr, flush=True)
for _ in range(200):
    if Path(sys.argv[1]).exists():
        break
    time.sleep(0.01)
else:
    sys.exit(2)
sys.stderr.write('x' * 150000)
print('{"type":"crf-search-error"}', end='')
sys.exit(1)
"""

            def progress(stream, line):
                if stream == "stderr" and line == "start":
                    ack.touch()

            result = media.execute([sys.executable, "-c", script, str(ack)], progress=progress)
            self.assertIsInstance(result, subprocess.CompletedProcess)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, "start\n" + "x" * 150000)
            self.assertIsNone(policy.parse_search(result))

    def test_dashboard_displays_attempt_progress_in_both_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            now = time.time()
            active = {
                "source": "private.mkv",
                "trace_id": "abc",
                "started": now - 300,
                "input_bytes": 1000000000,
                "stage": "search",
                "max_average_video_kbps": 8000,
                "video_kbps": 12800,
                "video_seconds": 100,
                "duration_seconds": 110,
                "estimated_retained_bytes": 25000000,
                "predicted_video_kbps": 9140,
                "search": {
                    "updated": now - 65,
                    "target": 97,
                    "attempt": 2,
                    "phase": "Encoding",
                    "crf": 20,
                    "sample": 3,
                    "total": 4,
                    "completed": 2,
                    "mean_crf": 37.5,
                    "mean": 92.8,
                    "video_bytes": 90000000,
                },
            }
            (state / "status.json").write_text(json.dumps({"updated": now, "current": active}))
            with patch.multiple(web, DASH=state, LOGS=state, USERNAME="admin", PASSWORD=b"test"):
                client = TestClient(web.app, follow_redirects=False)
                sign_in(client, "admin", "test")
                for live in (0, 1):
                    response = client.get(f"/panel?live={live}")
                    html = response.text
                    self.assertIn("Search limit 8000 kbps", html)
                    self.assertIn("12800 kbps video", html)
                    self.assertIn("115.0 MB", html)
                    self.assertIn("7200 kbps video", html)
                    self.assertNotIn("9140 kbps", html)
                    self.assertIn("Attempt 2 · Encoding sample 3 of 4", html)
                    self.assertIn('max="4" value="2"', html)
                    self.assertIn("Last progress 1m 05s ago", html)
                    self.assertIn("Last result from CRF 37.5", html)
                    self.assertIn("92.8", html)
                    self.assertEqual("private.mkv" in html, bool(live))

                active.update(suspended_at=now - 20, paused_seconds=30)
                active["search"]["paused_seconds"] = 10
                (state / "status.json").write_text(json.dumps({"updated": now, "current": active}))
                self.assertIn("Last progress 25s ago", client.get("/panel").text)

                active["search"] = {"target": 96, "attempt": 1, "phase": "Preparing", "updated": now}
                active["predicted_bytes"] = 500_000_000
                (state / "status.json").write_text(json.dumps({"updated": now, "current": active}))
                html = client.get("/panel").text
                self.assertIn("12800 kbps video", html)
                self.assertNotIn("9140 kbps", html)
                self.assertNotIn("500.0 MB", html)
