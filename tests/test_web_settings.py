"""Exercise the live configuration editor with a private state directory."""

import json
import os
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from rabbit import monitor, settings, web
from tests.login import sign_in


class SettingsEditorTests(unittest.TestCase):
    auth = ("admin", "test-password")

    def setUp(self):
        self.headers = {"X-Encoder-Mode": "live"}
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = root / "state"
        self.state.mkdir()
        self.file = self.state / settings.LOCAL
        base = root / "config.toml"
        base.write_bytes(settings.DEFAULTS.read_bytes())
        self.enterContext(patch.object(settings, "DEFAULTS", base))
        self.enterContext(patch.dict(os.environ, {"STATE_DIR": str(self.state)}, clear=True))
        self.current = settings.load()
        self.enterContext(
            patch.multiple(
                web,
                STATE=self.state,
                DASH=self.state / "dashboard",
                config=self.current,
                USERNAME=self.auth[0],
                PASSWORD=self.auth[1].encode(),
            )
        )
        self.client = TestClient(web.app, follow_redirects=False)
        self.assertEqual(sign_in(self.client, *self.auth).status_code, 303)
        self.original = self.get()

    def get(self):
        response = self.client.get("/settings", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["cache-control"])
        return response.json()

    def save(self, text, revision=None):
        revision = revision or self.original["revision"]
        return self.client.post(
            "/settings",
            content=text,
            headers={
                "Content-Type": "application/toml",
                **self.headers,
                "If-Match": f'"{revision}"',
            },
        )

    def test_auth_mask_demo_and_request_limits(self):
        for method in (self.client.get, self.client.post):
            self.assertEqual(method("/settings").status_code, 403)
            with patch.dict(os.environ, RABBIT_DEMO_DIR="demo"):
                self.assertEqual(
                    method("/settings", headers=self.headers).status_code,
                    403,
                )
        self.assertEqual(self.save("a" * 16385).status_code, 413)
        self.assertEqual(self.save(iter([b"a" * 16384, b"b"])).status_code, 413)
        self.assertEqual(
            self.client.post("/settings", headers=self.headers).status_code,
            415,
        )
        self.assertFalse(self.file.exists())

    def test_save_updates_dashboard_and_preserves_backup_and_stale_editor_checks(self):
        settings.create_example(self.state)
        text = "# Keep comments\n[encode]\nbaseline_vmaf = 97\n[dashboard]\npage_size = 15\n"
        result = self.save(text)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.get()["text"], text)
        self.assertEqual(self.file.read_text(), text)
        self.assertEqual((self.state / "config.local.toml.bak").read_text(), self.original["text"])
        with closing(monitor.open_queue(self.state)) as queue:
            monitor.sync(queue, [(str(i), f"{i}.mkv", "live", 42, f"{i}.mp4", i) for i in range(20)])
        (web.DASH / "status.json").write_text(json.dumps({"updated": time.time()}))
        panel = self.client.get("/panel?view=queue&live=1").text
        self.assertIn("1–15 of 20", panel)
        self.assertEqual(self.save("[encode]\nbaseline_vmaf=96").status_code, 409)
        self.assertEqual(self.file.read_text(), text)

    def test_shared_retention_and_legacy_overrides(self):
        self.assertEqual(self.current["watch"]["retention_days"], 90)
        self.assertEqual(self.save("[watch]\nlog_retention_days=12").status_code, 200)
        self.assertEqual(settings.load()["watch"]["retention_days"], 12)
        revision = self.get()["revision"]
        self.assertEqual(self.save("[watch]\nretention_days=7", revision).status_code, 200)
        self.assertEqual(settings.load()["watch"]["retention_days"], 7)
        with patch.dict(os.environ, LOG_RETENTION_DAYS="19"):
            self.assertEqual(settings.load()["watch"]["retention_days"], 19)
            with patch.dict(os.environ, RETENTION_DAYS="21"):
                self.assertEqual(settings.load()["watch"]["retention_days"], 21)

    def test_invalid_settings_and_path_changes_do_not_replace_saved_file(self):
        settings.create_example(self.state)
        for data in (
            "",
            b"\xff",
            "[bad",
            "foo=3",
            "[watch]\nlog_retention_days=0",
            "[watch]\nretention_days=36501",
            "[watch]\nretention_days=true",
            "[watch]\nretention_days=30\nlog_retention_days=90",
            "[encode]\nbaseline_vmaf=150",
            "[encode]\nmax_video_kbps=-1",
            "[encode]\nmax_video_kbps=100001",
            "[encode]\nmax_video_kbps=true",
            "[grain_detection]\nthreshold=nan",
            "[encode]\nmin_samples=0",
            "[watch]\nlog_level='bogus'",
            "[encode]\ncandidates=[[4]]",
            "[media]\nremove_tags=[3]",
            "[watch]\nstate_dir='/tmp'",
            "[watch]\nwatch_dir='/output'",
            "[watch]\nlog_dir='/watch'",
            "[grain_detection]\npositions=[false]",
        ):
            with self.subTest(data=data):
                response = self.save(data)
                self.assertEqual(response.status_code, 400)
                self.assertIn("error", response.json())
        self.assertEqual(self.file.read_text(), self.original["text"])
        self.assertFalse((self.state / "config.local.toml.bak").exists())
