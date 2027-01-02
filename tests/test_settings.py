"""Exercise the public config and private overrides without using host settings."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rabbit import settings, worker


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.base = folder / "config.toml"
        self.local = folder / "config.local.toml"
        self.example = settings.DEFAULTS.with_name("config.local.example.toml")
        self.base.write_bytes(settings.DEFAULTS.read_bytes())
        self.enterContext(patch.object(settings, "DEFAULTS", self.base))
        self.args = SimpleNamespace(config=None, downscale_4k=None, profile=None, quality=None)

    def test_optional_local_and_example(self):
        defaults = settings.load()
        self.local.write_bytes(self.example.read_bytes())
        self.assertEqual(settings.load(), defaults)
        self.assertEqual(worker.load_config(self.args), defaults)

    def test_encoding_and_watch_defaults_and_overrides(self):
        config = worker.load_config(self.args)
        self.assertFalse(config["watch"]["recursive"])
        self.assertEqual(config["encode"]["baseline_vmaf"], 97)
        self.assertEqual(config["encode"]["pixel_format"], "yuv420p10le")
        self.local.write_text(
            '[watch]\nrecursive = true\n[encode]\npixel_format = "yuv420p"\nbaseline_vmaf = 96'
        )
        config = worker.load_config(self.args)
        self.assertTrue(config["watch"]["recursive"])
        self.assertEqual(config["encode"]["baseline_vmaf"], 96)
        self.assertEqual(config["encode"]["bitrate_vmaf_targets"], [95])
        self.assertEqual(config["encode"]["pixel_format"], "yuv420p")
        self.local.write_text('[encode]\npixel_format = "invalid"')
        with self.assertRaisesRegex(ValueError, "pixel_format"):
            worker.load_config(self.args)

    def test_average_limit_and_ordered_targets(self):
        config = worker.load_config(self.args)
        self.assertEqual(config["encode"]["min_input_video_kbps"], 0)
        self.assertEqual(config["encode"]["max_average_video_kbps"], 10000)
        self.assertEqual(config["encode"]["max_video_kbps"], 0)
        self.assertEqual(config["encode"]["bitrate_vmaf_targets"], [96, 95])
        prefix = "[encode]\nbaseline_vmaf=97\n"
        self.local.write_text(
            prefix + "max_average_video_kbps=5000\nbitrate_vmaf_targets=[96.5,96,95.5,95]"
        )
        local = worker.load_config(self.args)["encode"]
        self.assertEqual(local["max_average_video_kbps"], 5000)
        self.assertEqual(local["bitrate_vmaf_targets"], [96.5, 96, 95.5, 95])
        for invalid in (
            "min_input_video_kbps=-1",
            "min_input_video_kbps=true",
            "max_average_video_kbps=-1",
            "max_average_video_kbps=true",
            "bitrate_vmaf_targets=[97]",
            "bitrate_vmaf_targets=[96,96]",
            "bitrate_vmaf_targets=[95,96]",
            "bitrate_vmaf_targets=[false]",
            "bitrate_vmaf_targets=[0]",
        ):
            self.local.write_text(prefix + invalid)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                worker.load_config(self.args)

    def test_metadata_cleanup_is_opt_in(self):
        self.assertEqual(worker.load_config(self.args)["media"]["remove_tags"], [])
        self.local.write_text('[media]\nremove_tags = ["title", "comment"]')
        self.assertEqual(
            worker.load_config(self.args)["media"]["remove_tags"], ["title", "comment"]
        )

    def test_partial_tables_lists_and_optional_keys(self):
        self.local.write_text("""
[watch]
extensions = [".mkv"]
[watch.folders]
film = "grain"
[profiles.grain]
preset = 3
[profiles.live]
tune = 0
[encode]
keyint = 120
[dashboard]
page_size = 25
""")
        config = worker.load_config(self.args)
        self.assertEqual(config["watch"]["extensions"], [".mkv"])
        self.assertEqual(config["watch"]["folders"]["film"], "grain")
        self.assertEqual(config["watch"]["folders"]["anime"], "anime")
        self.assertEqual(config["profiles"]["grain"]["preset"], 3)
        self.assertEqual(config["profiles"]["grain"]["tune"], 6)
        self.assertEqual(config["encode"]["keyint"], 120)
        self.assertEqual(config["dashboard"]["page_size"], 25)
        self.assertEqual(settings.load(self.base)["dashboard"]["page_size"], 10)

    def test_precedence(self):
        self.local.write_text("""
[watch]
poll_interval = 60
[encode]
downscale_4k_to_1080p = true
profile = "anime"
""")
        os.environ["POLL_INTERVAL"] = "45"
        self.args.downscale_4k = False
        self.args.profile = "grain"
        self.assertTrue(settings.load()["encode"]["downscale_4k_to_1080p"])
        config = worker.load_config(self.args)
        self.assertEqual(config["watch"]["poll_interval"], 45)
        self.assertFalse(config["encode"]["downscale_4k_to_1080p"])
        self.assertEqual(config["encode"]["profile"], "grain")

    def test_bad_local_settings_are_rejected(self):
        for text in (
            "[encode]\npresett = 3",
            '[encode]\nenabled = "false"',
            "[profiles.gran]\npreset = 5",
            "watch = 4",
            "[broken",
        ):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "config.local.toml"):
                self.local.write_text(text)
                settings.load()

    def test_state_overrides_replace_legacy_and_standalone_skips_both(self):
        state = self.base.parent / "state"
        state.mkdir()
        os.environ["STATE_DIR"] = str(state)
        self.local.write_text("[encode]\nbaseline_vmaf = 98")
        settings.create_example(state)
        self.assertFalse((state / settings.LOCAL).exists())
        self.assertEqual(settings.load()["encode"]["baseline_vmaf"], 98)
        (state / settings.LOCAL).write_text("[dashboard]\npage_size = 30")
        self.assertEqual(settings.load()["encode"]["baseline_vmaf"], 97)
        self.assertEqual(worker.load_config(self.args)["dashboard"]["page_size"], 30)
        self.assertEqual(settings.load(self.base)["dashboard"]["page_size"], 10)

    def test_first_start_creates_an_example_only_once(self):
        state = self.base.parent / "state"
        state.mkdir()
        os.environ["STATE_DIR"] = str(state)
        initial = settings.load()
        settings.create_example(state)
        self.assertEqual((state / settings.LOCAL).read_bytes(), self.example.read_bytes())
        self.assertEqual(settings.load(), initial)
        (state / settings.LOCAL).write_text("[watch]\nrecursive = true")
        settings.create_example(state)
        self.assertTrue(settings.load()["watch"]["recursive"])

    def test_failed_replacement_preserves_the_original(self):
        state = self.base.parent / "state"
        state.mkdir()
        settings.create_example(state)
        original = (state / settings.LOCAL).read_bytes()
        replace = os.replace

        def fail_save(src, dst):
            if dst.name == settings.LOCAL:
                raise PermissionError("directory is read-only")
            replace(src, dst)

        with (
            patch("rabbit.settings.os.replace", side_effect=fail_save),
            self.assertRaises(PermissionError),
        ):
            settings.save_local(state, b"[encode]\nbaseline_vmaf=96", settings.load())
        self.assertEqual((state / settings.LOCAL).read_bytes(), original)
        self.assertEqual((state / "config.local.toml.bak").read_bytes(), original)
        self.assertEqual(len(list(state.iterdir())), 2)
