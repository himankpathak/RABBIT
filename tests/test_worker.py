import errno
import io
import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rabbit import grain, history, media, policy, worker

ROOT = Path(__file__).resolve().parents[1]


class Decisions(unittest.TestCase):
    def setUp(self):
        self.cfg = tomllib.loads((ROOT / "config.toml").read_text())
        self.e = self.cfg["encode"]
        self.profile = self.cfg["profiles"]["live"]
        self.video = {
            "codec_type": "video",
            "codec_name": "h264",
            "height": 1080,
            "width": 1920,
            "avg_frame_rate": "24000/1001",
            "pix_fmt": "yuv420p",
            "bit_rate": "4000000",
        }
        self.info = {"streams": [self.video], "format": {"size": 10000000, "duration": 20}}

    def test_boundaries(self):
        for kbps, savings, target in [
            (1999, 60, 95),
            (2000, 60, 95),
            (5000, 60, 95),
            (5001, 39.99, 97),
            (5001, 40, 94),
            (5001, 59.99, 94),
            (5001, 60, 93),
            (None, 80, 97),
        ]:
            self.assertEqual(
                policy.candidate(self.e, self.profile, self.video, kbps, savings), target
            )
        self.e["quality"] = "degraded"
        self.assertEqual(policy.candidate(self.e, self.profile, self.video, 6000, 80), 97)

    def test_fps_does_not_limit_lower_targets(self):
        for rate in ("15/1", "60000/1001", "120/1", "0/0"):
            video = dict(self.video, avg_frame_rate=rate)
            self.assertEqual(policy.candidate(self.e, self.profile, video, 6000, 60), 93)
        uhd = dict(self.video, width=3840, height=2160)
        self.assertEqual(policy.candidate(self.e, self.profile, uhd, 6000, 60), 97)

    @patch("rabbit.media.probe")
    def test_reject_wrong_encoded_bit_depth(self, probe):
        source = dict(self.info, chapters=[])
        probe.return_value = dict(source, streams=[dict(self.video, codec_name="av1")])
        with self.assertRaisesRegex(media.Review, "Expected yuv420p10le"):
            media.validate(
                None, source, self.cfg["media"], True, expected_pixel_format=self.e["pixel_format"]
            )

    def test_4k_scale_is_opt_in_and_preserves_framing(self):
        uhd = dict(self.video, width=3840, height=2160)
        self.assertIsNone(media.plan_scale(uhd, self.e))
        self.assertIsNone(media.plan_scale(uhd, {}))
        self.e["downscale_4k_to_1080p"] = True
        for width, height, expected in [
            (3840, 2160, (1920, 1080)),
            (3840, 1600, (1920, 800)),
            (4096, 2160, (1920, 1012)),
            (2160, 3840, (1080, 1920)),
            (1920, 1080, None),
            (2560, 1440, None),
            (7680, 4320, None),
        ]:
            with self.subTest(width=width, height=height):
                self.assertEqual(
                    media.plan_scale({"width": width, "height": height}, self.e), expected
                )
        uhd["side_data_list"] = [{"rotation": -90}]
        self.assertEqual(media.plan_scale(uhd, self.e), (1080, 1920))

    @patch("rabbit.policy.search")
    def test_4k_search_copy_and_hdr(self, search):
        self.e["downscale_4k_to_1080p"] = True
        self.video.update(width=3840, height=2160)
        search.return_value = None
        self.assertIsNone(policy.decide(None, self.info, self.cfg, None)[2])
        self.assertEqual(search.call_args.args[-1], (1920, 1080))
        self.video["codec_name"] = "av1"
        self.assertIsNone(policy.decide(None, self.info, self.cfg, None)[2])
        self.video["color_transfer"] = "smpte2084"
        with self.assertRaises(media.Review):
            policy.decide(None, self.info, self.cfg, None)
        self.assertEqual([call.args[2] for call in search.call_args_list], [97, 96, 95])

    @patch("rabbit.media.probe")
    def test_downscale_validation(self, probe):
        self.video.update(width=3840, height=2160)
        source = dict(self.info, chapters=[])
        probe.return_value = dict(source, streams=[dict(self.video, codec_name="av1")])
        with self.assertRaisesRegex(media.Review, "dimensions"):
            media.validate(None, source, self.cfg["media"], True, scale=media.Scale(1920, 1080))

    def test_ab_keyframe_defaults_and_override(self):
        self.assertIsNone(media.keyframes(self.info, self.e))
        self.info["format"]["duration"] = 180
        self.assertEqual(media.keyframes(self.info, self.e), 240)
        self.video.update(avg_frame_rate="60000/1001")
        self.assertEqual(media.keyframes(self.info, self.e), 599)
        self.video.update(avg_frame_rate="0/0", r_frame_rate="25/1")
        self.assertEqual(media.keyframes(self.info, self.e), 250)
        self.assertEqual(media.keyframes(self.info, dict(self.e, keyint=120)), 120)

    def test_grain_hint_ignores_uniform_changes(self):
        settings = self.cfg["grain_detection"]
        size = grain.WIDTH * grain.HEIGHT
        frame = bytes([120]) * size
        self.assertEqual(grain.score_pair(frame * 2, settings), 0)
        self.assertIsNone(grain.score_pair(frame + bytes([150]) * size, settings))
        self.assertIsNone(grain.score_pair(frame, settings))
        noisy = bytes([117, 123]) * (size // 2)
        self.assertGreater(grain.score_pair(frame + noisy, settings), settings["threshold"])

    def test_grain_preview_uses_thresholds_without_starting_worker(self):
        self.info["format"]["duration"] = 40
        with (
            patch.object(sys, "argv", ["rabbit", "--check-grain", __file__]),
            patch("rabbit.worker.load_config", return_value=self.cfg),
            patch("rabbit.worker.run_worker") as run_worker,
            patch("rabbit.history.configure") as configure,
            patch("rabbit.media.probe", return_value=self.info),
            patch("rabbit.media.run") as sample,
            patch.object(Path, "read_bytes"),
            patch(
                "rabbit.grain.score_pair",
                side_effect=[2.5, None, 3.0, 1, 2, 3, 1, None, 3, 3, 4, 5],
            ),
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            for _ in range(3):
                self.assertEqual(worker.main(), 0)
            self.video["codec_name"] = "av1"
            self.assertEqual(worker.main(), 0)
            self.info["format"]["duration"] = 15
            self.assertEqual(worker.main(), 0)
        self.assertIn("[2.5, n/a, 3.0]  hint=grain  auto=grain", output.getvalue())
        self.assertIn("hint=live  auto=live", output.getvalue())
        self.assertIn("hint=unknown  auto=live", output.getvalue())
        self.assertIn("skipped (shorter than 30 seconds)", output.getvalue())
        self.assertIn("hint=grain  auto=passthrough", output.getvalue())
        self.assertEqual(sample.call_count, 12)
        self.assertEqual(self.cfg["grain_detection"]["mode"], "suggest")
        run_worker.assert_not_called()
        configure.assert_not_called()

    @patch("rabbit.grain.suggest", return_value="grain")
    def test_profile_precedence_and_isolation(self, suggest):
        self.info["format"]["duration"] = 300

        def choose(cfg):
            return policy.tune_job(None, self.info, cfg, None, {})["encode"]

        self.assertEqual(choose(self.cfg)["tune"], 0)
        self.cfg["grain_detection"]["mode"] = "auto"
        result = choose(self.cfg)
        self.assertEqual((result["profile"], result["preset"], result["tune"]), ("grain", 2, 6))
        self.assertEqual(choose(dict(self.cfg, route="folder"))["tune"], 0)
        self.assertEqual(choose(dict(self.cfg, route="cli"))["tune"], 0)
        self.assertEqual(self.e["profile"], "live")
        self.assertEqual(suggest.call_count, 2)
        suggest.return_value = "unknown"
        self.assertEqual(choose(self.cfg)["profile"], "live")

    @patch("rabbit.media.run")
    @patch("rabbit.media.execute")
    def test_native_tune_shared_by_search_and_mux(self, execute, run):
        self.e["profile"] = "grain"
        job = policy.tune_job(None, self.info, self.cfg, None, {})
        execute.return_value = subprocess.CompletedProcess([], 1, '{"type":"crf-search-error"}', "")
        policy.decide("movie", self.info, job, "tmp")
        cmd = execute.call_args.args[0]
        self.assertNotIn("--keyint", cmd)
        self.assertNotIn("--scd", cmd)
        self.assertEqual(cmd[cmd.index("--svt") + 1], "tune=6")
        self.assertEqual(cmd[cmd.index("--preset") + 1], "2")
        self.info["chapters"] = []
        media.mux("movie", "out", self.info, job, 32.25)
        final = run.call_args.args
        self.assertNotIn("-g", final)
        self.assertIn("scd=0:crf=32.25:tune=6", final)
        self.assertEqual(final[final.index("-preset") + 1], "2")
        self.info["format"]["duration"] = 1800
        media.mux("movie", "out", self.info, job, 32.25)
        final = run.call_args.args
        self.assertEqual(final[final.index("-g") + 1], "240")
        self.assertIn("scd=1:crf=32.25:tune=6", final)

    @patch("rabbit.media.run")
    @patch("rabbit.media.execute")
    def test_video_cap_applies_to_search_and_encode_only(self, execute, run):
        self.assertEqual(media.svt_params(self.e), ["tune=0"])
        self.e["max_video_kbps"] = 3000
        self.info["format"]["size"] = 20_000_000  # 10 MB video and 10 MB retained.
        self.info["chapters"] = []
        execute.return_value = subprocess.CompletedProcess(
            [],
            0,
            json.dumps(
                {
                    "type": "crf-search-done",
                    "crf": 31,
                    "vmaf": 97.2,
                    "predicted_encode_size": 5_000_000,
                    "predicted_encode_seconds": 3,
                }
            ),
            "",
        )
        metrics = {}
        crf, _, _ = policy.decide("movie", self.info, self.cfg, "tmp", metrics)
        cmd = execute.call_args.args[0]
        self.assertEqual(
            [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--svt"], ["tune=0", "mbr=3000"]
        )
        self.assertEqual(metrics["predicted_video_kbps"], 2000)
        self.assertEqual(metrics["predicted_bytes"], 15_000_000)
        media.mux("movie", "out", self.info, self.cfg, crf)
        self.assertIn("scd=0:crf=31:tune=0:mbr=3000", run.call_args.args)
        media.mux("movie", "out", self.info, self.cfg, None)
        self.assertNotIn("-svtav1-params", run.call_args.args)

    @patch("rabbit.worker.event")
    @patch("rabbit.media.packet_bytes")
    def test_bitrate_check_excludes_audio_and_warns_on_overshoot(self, packets, event):
        self.info["streams"].insert(0, {"codec_type": "audio", "bit_rate": "1000000"})
        metrics = {}
        worker.check_video_bitrate(None, self.info, 4000, metrics)
        self.assertEqual(metrics["output_video_kbps"], 4000)
        event.assert_not_called()
        packets.assert_not_called()
        del self.video["bit_rate"]
        self.video["duration"] = "10"
        packets.return_value = 6_000_000
        worker.check_video_bitrate(None, self.info, 4000, metrics)
        self.assertEqual(metrics["output_video_kbps"], 4800)
        self.assertEqual(event.call_args.args[0], "bitrate_warning")
        packets.side_effect = RuntimeError("probe failed")
        worker.check_video_bitrate(None, self.info, 4000, {})
        self.assertEqual(event.call_args.args[0], "bitrate_unavailable")

    def test_audio_and_unknown_rate(self):
        self.info["format"]["size"] = 20000000
        self.info["streams"].append({"codec_type": "audio", "bit_rate": "3900000"})
        self.assertEqual(
            media.budget(None, self.info, self.video, self.cfg["media"]), (4000, 10000000)
        )
        del self.video["bit_rate"]
        rate, retained = media.budget(None, self.info, self.video, self.cfg["media"])
        self.assertIsNone(rate)
        self.assertEqual(retained, 9950000)

    def test_low_bitrate_passthrough_still_requires_clean_metadata(self):
        self.e.update(min_input_video_kbps=2500, downscale_4k_to_1080p=True)
        self.cfg["media"].update(remove_tags=["title"], verify_decode=False)
        self.video.update(width=3840, height=2160, bit_rate="2400000")
        self.info["streams"].append({"codec_type": "audio", "codec_name": "aac", "bit_rate": "384000"})
        self.info.update(chapters=[], format={"duration": 40, "size": 14_000_000})
        dirty = dict(self.info, format=dict(self.info["format"], tags={"title": "Old title"}))
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("rabbit.media.probe", side_effect=[dirty, dirty, dirty, self.info]),
            patch("rabbit.grain.suggest", side_effect=AssertionError("unexpected grain check")),
            patch("rabbit.policy.search", side_effect=AssertionError("unexpected CRF search")),
            patch("rabbit.media.run", side_effect=lambda *args: args[-1].write_bytes(b"copy")),
        ):
            root = Path(folder)
            src, dest = root / "input.mkv", root / "output.mp4"
            src.write_bytes(b"original")
            metrics = {}
            with worker.lock_staging(root):
                with self.assertRaisesRegex(media.Review, "Unwanted metadata"):
                    worker.process(src, dest, worker.stamp(src), self.cfg, root, False)
                self.assertFalse(dest.exists())
                worker.process(src, dest, worker.stamp(src), self.cfg, root, False, metrics)
            self.assertEqual(dest.read_bytes(), b"copy")
            self.assertEqual(src.read_bytes(), b"original")
            self.assertEqual(metrics["action"], "copy")
            self.assertEqual(metrics["video_kbps"], 2400)
            self.assertEqual(metrics["output_height"], 2160)
            self.assertEqual(metrics["metadata_checked"], ["title"])

    @patch("rabbit.policy.search")
    def test_input_minimum_allows_equal_and_unknown_rates(self, search):
        self.e["min_input_video_kbps"] = 2500
        search.return_value = self.prediction(97, 1000)
        self.info["format"]["size"] = 6_250_000
        self.video["bit_rate"] = "2500000"
        self.assertEqual(policy.decide(None, self.info, self.cfg, None)[0], 23)
        del self.video["bit_rate"]
        self.assertEqual(policy.decide(None, self.info, self.cfg, None)[0], 23)
        self.cfg["media"]["packet_scan"] = True
        with patch("rabbit.media.packet_bytes", return_value=6_000_000):
            self.assertIsNone(policy.decide(None, self.info, self.cfg, None)[0])

    def test_hdr_and_subtitles(self):
        self.video["color_transfer"] = "smpte2084"
        with self.assertRaises(media.Review):
            media.main_video(self.info)
        del self.video["color_transfer"]
        self.info["streams"].append({"codec_type": "subtitle", "codec_name": "ass"})
        with self.assertRaises(media.Review):
            media.main_video(self.info)

    def test_search_protocol(self):
        def parse(code, *messages):
            return policy.parse_search(
                subprocess.CompletedProcess(
                    [], code, "\n".join(map(json.dumps, messages)), "failure"
                )
            )

        result = {
            "type": "crf-search-done",
            "crf": 31.25,
            "vmaf": 97.1,
            "predicted_encode_seconds": 20,
            "predicted_encode_size": 100,
        }
        self.assertEqual(parse(0, {"type": "sample-encode-done", "crf": 33}, result), result)
        self.assertIsNone(parse(1, {"type": "crf-search-error"}))
        for code in (0, 1):
            with self.assertRaises(RuntimeError):
                parse(code, {"type": "sample-encode-done"})

    @patch("rabbit.policy.search")
    def test_second_search_and_savings(self, search):
        self.e.update(max_average_video_kbps=0, baseline_vmaf=95)
        def decide():
            return policy.decide(None, self.info, self.cfg, None)[0]

        self.video["bit_rate"] = "8000000"
        self.info["format"]["duration"] = 10
        base = {
            "crf": 30,
            "vmaf": 95,
            "predicted_encode_seconds": 60,
            "predicted_encode_size": 8000001,
        }
        search.return_value = base
        self.assertIsNone(decide())
        base["predicted_encode_size"] = 8000000
        self.assertEqual(decide(), 30)
        base["predicted_encode_size"] = 3000000
        self.assertEqual(decide(), 30)
        self.assertEqual(search.call_count, 3)
        self.profile["auto_lower"] = True
        self.e["quality"] = "clean"
        search.side_effect = [
            base,
            dict(base, crf=34, vmaf=93, predicted_encode_size=2900000),
            base,
            dict(base, crf=34, vmaf=93, predicted_encode_size=2500000),
        ]
        self.assertEqual(decide(), 30)
        self.assertEqual(decide(), 34)
        self.assertEqual(search.call_args.args[2], 93)

    def configure_average(self):
        self.e.update(
            baseline_vmaf=97,
            min_savings=10,
            max_average_video_kbps=8000,
            bitrate_vmaf_targets=[96, 95],
        )
        self.video.update(bit_rate="16000000", duration="10", width=3840, height=2160)
        self.info["format"].update(size=22_000_000)
        self.info["streams"].append({"codec_type": "audio", "bit_rate": "1600000"})

    @staticmethod
    def prediction(target, kbps):
        return {
            "crf": 120 - target,
            "vmaf": target + 0.1,
            "predicted_encode_seconds": 10,
            "predicted_encode_size": kbps * 1250,
        }

    @patch("rabbit.policy.search")
    def test_average_uses_first_qualifying_target_without_encoder_cap(self, search):
        self.configure_average()
        self.e["downscale_4k_to_1080p"] = True
        self.assertEqual(media.svt_params(self.e), ["tune=0"])
        for rates in ([8000], [9500, 7999], [12000, 8001, 7800]):
            with self.subTest(rates=rates):
                search.reset_mock()
                targets = [97, 96, 95][: len(rates)]
                search.side_effect = [self.prediction(t, rate) for t, rate in zip(targets, rates)]
                metrics = {}
                crf, _, scale = policy.decide("in", self.info, self.cfg, "tmp", metrics)
                self.assertEqual(crf, 120 - targets[-1])
                self.assertEqual([call.args[2] for call in search.call_args_list], targets)
                self.assertEqual(scale, media.Scale(1920, 1080))
                self.assertTrue(all(call.args[4] == scale for call in search.call_args_list))
                self.assertEqual(metrics["target_vmaf"], targets[-1])
                self.assertEqual(metrics["predicted_video_kbps"], rates[-1])
                self.assertEqual(metrics["predicted_bytes"], rates[-1] * 1250 + 2_000_000)

    @patch("rabbit.media.execute")
    def test_fractional_targets_reach_ab_av1_in_order(self, execute):
        self.configure_average()
        self.e.update(max_average_video_kbps=5000, bitrate_vmaf_targets=[96.5, 96, 95.5, 95])
        targets = [97, 96.5, 96, 95.5, 95]
        execute.side_effect = [
            subprocess.CompletedProcess(
                [], 0, json.dumps(dict(self.prediction(t, rate), type="crf-search-done")), ""
            )
            for t, rate in zip(targets, [8000, 7000, 6000, 5001, 5000])
        ]
        metrics = {}
        crf, _, _ = policy.decide("in", self.info, self.cfg, "tmp", metrics)
        commands = [call.args[0] for call in execute.call_args_list]
        self.assertEqual(
            [cmd[cmd.index("--min-vmaf") + 1] for cmd in commands], list(map(str, targets))
        )
        self.assertEqual((crf, metrics["predicted_video_kbps"]), (25, 5000))

    @patch("rabbit.policy.search")
    def test_retry_after_search_miss_and_insufficient_whole_file_savings(self, search):
        self.configure_average()
        self.e.update(max_average_video_kbps=15000, downscale_4k_to_1080p=True)
        # With 2 MB of audio, 17.8 MB of video saves exactly 10% on 22 MB.
        exact = self.prediction(95, 14240)
        too_large = dict(self.prediction(96, 14240), predicted_encode_size=17_800_001)
        search.side_effect = [None, too_large, exact]
        metrics = {}
        crf, _, scale = policy.decide("in", self.info, self.cfg, "tmp", metrics)
        self.assertEqual((crf, scale), (25, media.Scale(1920, 1080)))
        self.assertEqual((metrics["target_vmaf"], metrics["predicted_bytes"]), (95, 19_800_000))

        search.side_effect = [None, too_large, None]
        crf, reason, _ = policy.decide("in", self.info, self.cfg, "tmp")
        self.assertIsNone(crf)
        self.assertIn("whole-file savings", reason)

    @patch("rabbit.policy.search")
    def test_review_when_only_viable_target_is_over_budget(self, search):
        self.configure_average()
        search.side_effect = [None, self.prediction(96, 8100), self.prediction(95, 15000)]
        metrics = {}
        with self.assertRaisesRegex(media.Review, "8100"):
            policy.decide("in", self.info, self.cfg, "tmp", metrics)
        self.assertEqual((metrics["target_vmaf"], metrics["predicted_video_kbps"]), (96, 8100))

    @patch("rabbit.media.execute")
    def test_disabled_retries_and_tool_failure_never_relax_quality(self, execute):
        self.configure_average()
        for override in (
            {"quality": "degraded"},
            {"bitrate_vmaf_targets": []},
            {"max_average_video_kbps": 0},
        ):
            with self.subTest(override=override), patch.dict(self.e, override):
                execute.side_effect = [
                    subprocess.CompletedProcess([], 1, '{"type":"crf-search-error"}', "")
                ]
                crf, reason, _ = policy.decide("in", self.info, self.cfg, "tmp")
                self.assertIsNone(crf)
                self.assertIn("no CRF", reason)
        execute.side_effect = [subprocess.CompletedProcess([], 1, "", "encoder unavailable")]
        with self.assertRaisesRegex(RuntimeError, "encoder unavailable"):
            policy.decide("in", self.info, self.cfg, "tmp")

    @patch("rabbit.policy.search")
    def test_average_rejects_overshoot_bad_scores_and_unsafe_fallbacks(self, search):
        self.configure_average()
        search.side_effect = [
            self.prediction(97, 12000),
            self.prediction(95, 7500),
            self.prediction(95, 8001),
        ]
        with self.assertRaisesRegex(media.Review, "8000 kbps"):
            policy.decide("in", self.info, self.cfg, "tmp")
        self.assertEqual(search.call_count, 3)
        self.e["quality"] = "degraded"
        search.side_effect = [self.prediction(97, 9000)]
        with self.assertRaises(media.Review):
            policy.decide("in", self.info, self.cfg, "tmp")
        self.assertEqual(search.call_count, 4)

    def test_final_average_uses_only_video_and_requires_a_measurement(self):
        self.configure_average()
        metrics = {}
        self.video["bit_rate"] = "8000000"
        worker.check_video_bitrate(None, self.info, 0, metrics, average_limit=8000)
        self.assertEqual(metrics["output_video_kbps"], 8000)
        del self.video["bit_rate"]
        self.video["tags"] = {"BPS": "1000000"}  # copied input tag cannot verify the output
        with patch("rabbit.media.packet_bytes", return_value=10_000_001):
            worker.check_video_bitrate(None, self.info, 0, metrics, average_limit=8000)
        self.assertGreater(metrics["output_video_kbps"], 8000)
        self.assertEqual(metrics["output_bitrate_source"], "packets")
        with (
            patch("rabbit.media.packet_bytes", side_effect=RuntimeError),
            self.assertRaisesRegex(media.Review, "Cannot verify"),
        ):
            worker.check_video_bitrate(None, self.info, 0, {}, average_limit=8000)

    def test_validated_encode_above_search_limit_is_published_with_warning(self):
        self.configure_average()
        with tempfile.TemporaryDirectory() as d, worker.lock_staging(Path(d)):
            original, output = Path(d) / "original.mkv", Path(d) / "result.mp4"
            original.write_bytes(b"placeholder")
            with (
                patch("rabbit.media.probe", return_value=self.info),
                patch("rabbit.policy.tune_job", return_value=self.cfg),
                patch("rabbit.policy.search", return_value=self.prediction(97, 7900)),
                patch(
                    "rabbit.media.mux",
                    side_effect=lambda src, dest, *a, **kw: dest.write_bytes(b"small"),
                ),
                patch("rabbit.media.validate", return_value=self.info),
                self.assertLogs("encoder", "WARNING") as log,
            ):
                metrics = {}
                worker.process(original, output, worker.stamp(original), self.cfg, Path(d), False, metrics)
            self.assertEqual(metrics["output_video_kbps"], 16000)
            self.assertEqual(metrics["action"], "encode")
            self.assertIn("bitrate_warning", [row.event for row in log.records])
            self.assertEqual(original.read_bytes(), b"placeholder")
            self.assertEqual(output.read_bytes(), b"small")
            self.assertFalse((output.parent / ".encoder-staging/pending.mp4").exists())

    def test_exclusive_staging(self):
        with (
            tempfile.TemporaryDirectory() as d,
            worker.lock_staging(Path(d)),
            self.assertRaises(OSError),
        ):
            worker.lock_staging(Path(d))

    @patch("rabbit.media.validate")
    @patch("rabbit.media.mux")
    @patch("rabbit.policy.decide", return_value=(31, "test", media.Scale(1920, 1080)))
    @patch("rabbit.media.probe")
    def test_actual_size_fallback_and_failed_validation(self, probe, decide, mux, validate):
        with tempfile.TemporaryDirectory() as d, worker.lock_staging(Path(d)):
            src, dst = Path(d) / "in.mp4", Path(d) / "out.mp4"
            src.write_bytes(b"x" * 100)

            def render(source, temp, info, config, crf, *, scale=None):
                self.assertEqual(scale, (1920, 1080) if crf else None)
                temp.write_bytes(b"y" * 90 if crf else source.read_bytes())

            mux.side_effect = render
            validate.side_effect = media.Review("bad video")
            with self.assertRaises(media.Review):
                worker.process(src, dst, worker.stamp(src), self.cfg, Path(d), False)
            self.assertFalse(dst.exists())
            self.assertEqual([c.args[-1] for c in mux.call_args_list], [31, None])
            validate.side_effect = None
            worker.process(src, dst, worker.stamp(src), self.cfg, Path(d), False)
            self.assertEqual(src.read_bytes(), dst.read_bytes())


class ErrorFolderTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        self.watch = base / "watch"
        self.errors = base / "errors"
        self.watch.mkdir()
        self.errors.mkdir()
        self.src = self.watch / "bad.mp4"
        self.src.write_bytes(b"original")
        self.cfg = tomllib.loads((ROOT / "config.toml").read_text())
        self.cfg["watch"].update(
            watch_dir=str(self.watch),
            error_dir=str(self.errors),
            state_dir=str(base / "state"),
            output_dir=str(base / "output"),
            settle_time=0,
            max_attempts=2,
            retry_seconds=10,
        )
        self.args = SimpleNamespace(file=None, once=True, limit=None, retry=False, dry_run=False)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        worker.init_database(self.db)

    def scan(self):
        with self.assertLogs("encoder", level="ERROR"):
            self.assertEqual(worker.scan(self.args, self.cfg, self.db, {}), 1)

    @patch("rabbit.worker.process", side_effect=RuntimeError("failed probe"))
    def test_exhausted_retries_and_return(self, process):
        self.scan()
        self.assertTrue(self.src.exists())
        self.assertEqual(list(self.errors.iterdir()), [])
        self.assertEqual(worker.scan(self.args, self.cfg, self.db, {}), 1)
        self.assertEqual(process.call_count, 1)
        self.db.execute("UPDATE jobs SET updated = 0")
        self.scan()
        self.assertFalse(self.src.exists())
        (moved,) = self.errors.glob("*/bad.mp4")
        report = json.loads((moved.parent / "reason.json").read_text())
        self.assertEqual(report["attempt"], 2)
        self.assertEqual(report["error"], "failed probe")
        self.assertEqual(report["status"], "failed")
        self.assertEqual(self.db.execute("SELECT status FROM jobs").fetchone()[0], "quarantined")
        moved.rename(self.src)
        self.scan()
        self.assertTrue(self.src.exists())
        self.assertEqual(process.call_count, 3)

    @patch("rabbit.worker.process", side_effect=media.Review("review required"))
    def test_dry_run_external_and_disabled(self, _process):
        self.args.dry_run = True
        self.scan()
        self.assertTrue(self.src.exists())
        self.args.dry_run = False
        self.args.file = self.watch.parent / "external.mp4"
        self.args.file.write_bytes(b"outside")
        self.scan()
        self.assertTrue(self.args.file.exists())
        self.args.file = None
        self.cfg["watch"]["error_dir"] = ""
        self.scan()
        self.assertTrue(self.src.exists())
        self.assertEqual(list(self.errors.iterdir()), [])

    @patch("rabbit.worker.process", side_effect=media.Review("manual check"))
    def test_grain_folder_handling(self, process):
        folder = self.watch / "grain"
        folder.mkdir()
        src = self.src.rename(folder / self.src.name)
        skip = self.watch / "other"
        skip.mkdir()
        (skip / "other.mp4").write_bytes(b"untouched")
        (self.watch / "anime").symlink_to(skip, target_is_directory=True)
        self.scan()
        self.assertEqual(process.call_count, 1)
        self.assertEqual(process.call_args.args[3]["encode"]["profile"], "grain")
        self.assertEqual(self.cfg["encode"]["profile"], "live")
        self.assertFalse(src.exists())
        self.assertTrue((skip / "other.mp4").exists())

    @patch("rabbit.worker.process")
    def test_inbox_defaults_to_vq_and_ignores_old_folder(self, process):
        old = self.watch / "vq"
        old.mkdir()
        (old / "ignored.mp4").write_bytes(b"untouched")
        self.assertEqual(worker.scan(self.args, self.cfg, self.db, {}), 0)
        process.assert_called_once()
        self.assertEqual(process.call_args.args[0], self.src)
        settings = process.call_args.args[3]["encode"]
        self.assertEqual(
            (settings["profile"], settings["tune"], settings["preset"]), ("live", 0, 4)
        )

    def test_duplicate_names_and_changed_source(self):
        first = worker.move_to_errors(self.src, self.errors, worker.stamp(self.src), {})
        self.src.write_bytes(b"another")
        stamp = worker.stamp(self.src)
        self.src.write_bytes(b"new version")
        with self.assertRaises(OSError):
            worker.move_to_errors(self.src, self.errors, stamp, {})
        second = worker.move_to_errors(self.src, self.errors, worker.stamp(self.src), {})
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_bytes(), b"original")
        self.assertEqual(second.read_bytes(), b"new version")

    def test_mount_boundary_and_bad_copy(self):
        rename = Path.rename

        def cross_mount(path, target):
            if path == self.src:
                raise OSError(errno.EXDEV, "different mount")
            return rename(path, target)

        with patch.object(Path, "rename", cross_mount):
            with patch("rabbit.worker.shutil.copyfileobj"), self.assertRaises(OSError):
                worker.move_to_errors(self.src, self.errors, worker.stamp(self.src), {})
            self.assertEqual(self.src.read_bytes(), b"original")
            self.assertEqual(list(self.errors.iterdir()), [])
            target = worker.move_to_errors(self.src, self.errors, worker.stamp(self.src), {})
            self.assertEqual(target.read_bytes(), b"original")
            self.assertFalse(self.src.exists())


class LogTests(unittest.TestCase):
    def test_daily_rotation_and_retention(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            writer = history.DailyLog(directory, 2, False)
            today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            yesterday = today - timedelta(seconds=1)
            old = writer.path(yesterday.date() - timedelta(days=1))
            old.touch()
            unrelated = directory / "other-2001-01-01.jsonl"
            unrelated.touch()
            with history.job_context(source="file\nname.mp4"):
                for when in [yesterday, today, today]:
                    record = logging.makeLogRecord({"created": when.timestamp(), "msg": "a\nb"})
                    writer.handle(record)
            self.assertFalse(old.exists())
            self.assertTrue(unrelated.exists())
            self.assertEqual(len(writer.path(yesterday.date()).read_text().splitlines()), 1)
            lines = writer.path(today.date()).read_text().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[0])["source"], "file\nname.mp4")
            self.assertEqual(json.loads(lines[1])["message"], "a\nb")


def read_logs(folder):
    return [
        json.loads(line)
        for path in sorted(folder.glob("encoder-*.jsonl"))
        for line in path.read_text(encoding="utf8").splitlines()
    ]


@unittest.skipUnless(os.getenv("MEDIA_TESTS"), "set MEDIA_TESTS=1 for real FFmpeg and ab-av1")
class RealMedia(unittest.TestCase):
    # Exercise the shipped defaults even if the developer has a local config.
    worker_cmd = (sys.executable, "-m", "rabbit", "--config", ROOT / "config.toml")

    def test_failure_history(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            src = base / "broken.mp4"
            src.write_bytes(b"broken")
            env = dict(
                os.environ,
                OUTPUT_DIR=str(base / "out"),
                STATE_DIR=str(base / "state"),
                LOG_DIR=str(base / "custom"),
                LOG_LEVEL="WARNING",
                SETTLE_TIME="0",
                RETRY_SECONDS="3600",
                MAX_ATTEMPTS="2",
            )
            for options in [[], [], ["--retry"]]:
                result = subprocess.run(
                    [*self.worker_cmd, "--file", src, *options],
                    env=env,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 1)
            events = read_logs(base / "custom")
            failures = [e for e in events if e["event"] == "failed"]
            self.assertEqual(len(failures), 2)
            self.assertEqual(failures[0]["stage"], "probe")
            self.assertEqual(failures[0]["retry_after_seconds"], 3600)
            self.assertIn("RuntimeError", failures[0]["traceback"])
            self.assertEqual(failures[0]["job_id"], failures[1]["job_id"])
            self.assertEqual(sum(e["event"] == "retry" for e in events), 1)
            records = [e for e in events if e.get("trace_id") == failures[0]["trace_id"]]
            self.assertEqual(records[0]["event"], "detected")
            self.assertTrue(any(str(src) in e.get("command", []) for e in records))
            self.assertTrue(any(e.get("exit_code") and e.get("stderr") for e in records))

    def test_native_grain_route(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            watch = base / "watch"
            (watch / "grain").mkdir(parents=True)
            src = watch / "grain" / "texture.mp4"
            media.run(
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=640x360:rate=24,noise=alls=9:allf=t+u:all_seed=348",
                "-t",
                "1",
                "-c:v",
                "libx264",
                "-crf",
                "0",
                "-preset",
                "ultrafast",
                src,
            )
            env = dict(
                os.environ,
                WATCH_DIR=str(watch),
                OUTPUT_DIR=str(base / "out"),
                STATE_DIR=str(base / "state"),
                ERROR_DIR=str(base / "errors"),
                LOG_DIR="logs",
                SETTLE_TIME="0",
            )
            config = base / "8bit.toml"
            config.write_text((ROOT / "config.toml").read_text().replace("yuv420p10le", "yuv420p"))
            subprocess.run(
                [sys.executable, "-m", "rabbit", "--config", config, "--once"],
                env=env,
                check=True,
                capture_output=True,
            )
            logs = read_logs(base / "state" / "logs")
            (done,) = [e for e in logs if e["event"] == "done"]
            self.assertEqual(
                (done["route"], done["profile"], done["preset"], done["tune"]),
                ("folder", "grain", 2, 6),
            )
            self.assertEqual(done["encode_bit_depth"], 8)
            self.assertLessEqual(done["output_video_kbps"], 10000)
            self.assertGreaterEqual(done["sample_vmaf"], done["target_vmaf"])
            result = media.probe(base / "out" / src.name, {"probe_timeout": 10})
            self.assertEqual(result["streams"][0]["pix_fmt"], "yuv420p")
            self.assertFalse(any(e["event"] == "grain_hint" for e in logs))
            commands = [e["command"] for e in logs if e["event"] == "command" and e.get("job_id")]
            searches = [cmd for cmd in commands if "crf-search" in cmd]
            targets = [float(cmd[cmd.index("--min-vmaf") + 1]) for cmd in searches]
            self.assertEqual(targets, [97, 96, 95][: len(targets)])
            self.assertEqual(targets[-1], done["target_vmaf"])
            for search in searches:
                self.assertIn("tune=6", search)
                self.assertEqual(search[search.index("--pix-format") + 1], "yuv420p")
            self.assertTrue(
                any(
                    "-svtav1-params" in cmd and "tune=6" in cmd[cmd.index("-svtav1-params") + 1]
                    for cmd in commands
                )
            )

    def test_real_4k_downscale(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            watch = base / "watch"
            watch.mkdir()
            src = watch / "UHD.mp4"
            media.run(
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=3840x2160:rate=24",
                "-f",
                "lavfi",
                "-i",
                "sine",
                "-t",
                "1",
                "-c:v",
                "libx264",
                "-threads",
                "4",
                "-crf",
                "0",
                "-preset",
                "ultrafast",
                "-c:a",
                "aac",
                "-metadata",
                "title=dirty",
                "-metadata:s:a",
                "language=eng",
                src,
            )
            env = dict(
                os.environ,
                WATCH_DIR=str(watch),
                OUTPUT_DIR=str(base / "out"),
                STATE_DIR=str(base / "state"),
                ERROR_DIR=str(base / "errors"),
                LOG_DIR="logs",
                SETTLE_TIME="0",
            )
            cmd = [*self.worker_cmd, "--file", src, "--downscale-4k"]
            preview = subprocess.run(
                [*cmd, "--dry-run"], env=env, check=True, capture_output=True, text=True
            )
            self.assertIn("1920x1080", preview.stderr)
            self.assertFalse((base / "out").exists())
            subprocess.run(cmd, env=env, capture_output=True, check=True)
            out = media.probe(base / "out" / src.name, {"probe_timeout": 10})
            video, audio = out["streams"]
            self.assertEqual((video["width"], video["height"]), (1920, 1080))
            self.assertEqual((video["codec_name"], video["pix_fmt"]), ("av1", "yuv420p10le"))
            self.assertEqual(media.fps(video), 24)
            self.assertEqual((audio["codec_name"], audio["tags"]["language"]), ("aac", "eng"))
            self.assertEqual(out["format"]["tags"]["title"], "dirty")
            self.assertEqual(media.probe(src, {"probe_timeout": 10})["streams"][0]["width"], 3840)
            logs = read_logs(base / "state" / "logs")
            (done,) = [e for e in logs if e["event"] == "done"]
            self.assertEqual(
                (done["width"], done["search_width"], done["output_width"]), (3840, 1920, 1920)
            )
            commands = [e["command"] for e in logs if e["event"] == "command"]
            filters = [
                cmd[cmd.index(flag) + 1]
                for cmd in commands
                for flag in ("--vfilter", "-filter:v:0")
                if flag in cmd
            ]
            self.assertEqual(filters, ["scale=1920:1080:flags=lanczos"] * 3)

    def test_stream_copy_preserves_supported_metadata_by_default(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            watch = base / "watch"
            watch.mkdir()
            chapters = base / "chapters.txt"
            chapters.write_text(
                ";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\ntitle=Introduction\n"
            )
            media.run(
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=320x180:d=1",
                "-i",
                chapters,
                "-c:v",
                "mpeg4",
                "-map_chapters",
                "1",
                "-metadata",
                "title=First episode",
                "-metadata",
                "comment=Example",
                watch / "copy.mp4",
            )
            env = dict(
                os.environ,
                WATCH_DIR=str(watch),
                STATE_DIR=str(base / "state"),
                OUTPUT_DIR=str(base / "out"),
                ERROR_DIR=str(base / "errors"),
                LOG_DIR="logs",
                SETTLE_TIME="0",
            )
            subprocess.run([*self.worker_cmd, "--once"], env=env, check=True, capture_output=True)
            result = media.probe(base / "out/copy.mp4", {"probe_timeout": 10})
            self.assertEqual(result["format"]["tags"]["title"], "First episode")
            self.assertEqual(result["format"]["tags"]["comment"], "Example")
            self.assertEqual(result["chapters"][0]["tags"]["title"], "Introduction")
            (job,) = [e for e in read_logs(base / "state/logs") if e["event"] == "done"]
            self.assertEqual(job["action"], "copy")
            self.assertEqual(job["metadata_checked"], [])

    def test_end_to_end(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            watch, output = base / "watch", base / "out"
            watch.mkdir()
            src = watch / "movie.mp4"
            media.run(
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=640x360:rate=24",
                "-f",
                "lavfi",
                "-i",
                "sine",
                "-t",
                "3",
                "-c:v",
                "libx264",
                "-crf",
                "0",
                "-preset",
                "ultrafast",
                "-c:a",
                "aac",
                "-metadata:s:a",
                "language=eng",
                "-metadata",
                "title=dirty",
                "-metadata",
                "comment=bad",
                src,
            )
            data = src.read_bytes()
            env = dict(
                os.environ,
                WATCH_DIR=str(watch),
                ERROR_DIR=str(base / "errors"),
                OUTPUT_DIR=str(output),
                STATE_DIR=str(base / "state"),
                SETTLE_TIME="0",
                LOG_DIR="logs",
            )

            # Exercise explicit cleanup on an encode and two subsequent stream copies.
            config = base / "cleanup.toml"
            tags = ["title", "comment", "comments", "description"]
            config.write_text(
                (ROOT / "config.toml")
                .read_text()
                .replace("remove_tags = []", f"remove_tags = {json.dumps(tags)}")
                .replace("max_average_video_kbps = 10000", "max_average_video_kbps = 8000")
            )

            def batch(*args):
                return subprocess.run(
                    [sys.executable, "-m", "rabbit", "--config", config, "--once", *args],
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stderr

            self.assertIn("DRY RUN", batch("--dry-run"))
            self.assertFalse(output.exists())
            (cache,) = (base / "state/cache").glob("*/ab-av1/sample-encode-cache")
            published = batch()
            self.assertIn("(cached)", published)
            self.assertIn("Published", published)
            out = output / src.name
            self.assertEqual(src.read_bytes(), data)
            info = media.probe(out, {"probe_timeout": 10})
            self.assertEqual(info["streams"][0]["codec_name"], "av1")
            self.assertEqual(
                media.probe(src, {"probe_timeout": 10})["streams"][0]["pix_fmt"], "yuv420p"
            )
            self.assertEqual(info["streams"][0]["pix_fmt"], "yuv420p10le")
            self.assertEqual(media.fps(info["streams"][0]), 24)
            self.assertNotIn("title", info["format"]["tags"])
            self.assertNotIn("comment", info["format"]["tags"])
            self.assertEqual(info["streams"][1]["tags"]["language"], "eng")
            # Advance only the cache age. An idle batch should expire it and keep job history.
            os.utime(cache.parent, (1, 1))
            idle = batch()
            self.assertNotIn("Processing", idle)
            self.assertIn("Removed expired ab-av1 cache", idle)
            self.assertFalse(cache.exists())
            media.run(
                "ffmpeg",
                "-v",
                "error",
                "-i",
                out,
                "-c",
                "copy",
                "-metadata:s:v",
                "title=dirty",
                "-metadata",
                "description=bad",
                watch / "copy.mkv",
            )
            self.assertIn("stream copy", batch())
            benchmarks = [
                row for row in read_logs(base / "state/logs")
                if row["event"] == "command_exit" and "wall_seconds" in row
            ]
            self.assertEqual(
                [row["stage"] for row in benchmarks], ["encode", "validation", "copy", "validation"]
            )
            for row in benchmarks:
                self.assertGreaterEqual(row["user_seconds"] + row["system_seconds"], 0)
                self.assertGreaterEqual(row["wall_seconds"], 0)
                if sys.platform == "linux":
                    self.assertGreater(row["peak_rss_bytes"], 0)
            copied = media.probe(output / "copy.mp4", {"probe_timeout": 10})
            self.assertNotIn("description", copied["format"]["tags"])
            chapters = base / "chapters.txt"
            chapters.write_text(
                ";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=3000\ntitle=Dirty\n"
            )
            media.run(
                "ffmpeg",
                "-v",
                "error",
                "-i",
                out,
                "-i",
                chapters,
                "-c",
                "copy",
                "-map_chapters",
                "1",
                watch / "chapters.mp4",
            )
            self.assertIn("Published", batch())
            clean = media.probe(output / "chapters.mp4", {"probe_timeout": 10})
            self.assertFalse(clean["chapters"][0]["tags"]["title"].strip())
            self.assertIn("text", [s["codec_tag_string"] for s in clean["streams"]])
            (watch / "movie.mkv").write_bytes(data)
            with self.assertRaises(subprocess.CalledProcessError) as error:
                batch()
            self.assertIn("Destination exists", error.exception.stderr)
            self.assertFalse((watch / "movie.mkv").exists())
            (moved,) = (base / "errors").glob("*/movie.mkv")
            self.assertEqual(moved.read_bytes(), data)
            report = json.loads((moved.parent / "reason.json").read_text())
            self.assertEqual(report["status"], "review")
            self.assertEqual(report["stage"], "preflight")
            self.assertTrue(src.exists())
            self.assertEqual(out.stat().st_size, int(info["format"]["size"]))
            logs = read_logs(base / "state" / "logs")
            self.assertEqual(sum(e["event"] == "review" for e in logs), 1)
            self.assertEqual(sum(e["event"] == "dry_run" for e in logs), 1)
            done = [e for e in logs if e["event"] == "done"]
            self.assertEqual([e["action"] for e in done], ["encode", "copy", "copy"])
            self.assertEqual(done[0]["output_bytes"], out.stat().st_size)
            self.assertGreater(done[0]["elapsed_seconds"], 0)
            self.assertGreaterEqual(done[0]["sample_vmaf"], done[0]["target_vmaf"])
            self.assertTrue(done[0]["decode_checked"])
            packets = media.packet_bytes(out)
            seconds = media.video_seconds(media.main_video(info), info)
            self.assertAlmostEqual(done[0]["output_video_kbps"], packets * 8 / seconds / 1000, delta=0.01)
            self.assertAlmostEqual(
                done[0]["predicted_video_kbps"],
                done[0]["predicted_video_bytes"] * 8 / done[0]["video_seconds"] / 1000,
            )
            self.assertLess(done[0]["output_video_kbps"], out.stat().st_size * 8 / seconds / 1000)
            self.assertLessEqual(done[0]["output_video_kbps"], 8000)
            self.assertLessEqual(done[0]["predicted_video_kbps"], 8000)
            self.assertNotIn("output_video_kbps", done[1])
            self.assertTrue(all(job["metadata_checked"] == tags for job in done))
            self.assertIsNone(done[1]["crf"])
            selected = next(
                e
                for e in logs
                if e["event"] == "sample"
                and e["trace_id"] == done[0]["trace_id"]
                and e["crf"] == done[0]["crf"]
                and e["target_vmaf"] == done[0]["target_vmaf"]
            )
            self.assertTrue(selected["sample"]["from_cache"])
            self.assertEqual(selected["median_vmaf"], selected["sample_vmaf"])  # One full clip.
            self.assertEqual(selected["predicted_video_kbps"], done[0]["predicted_video_kbps"])


if __name__ == "__main__":
    unittest.main()
