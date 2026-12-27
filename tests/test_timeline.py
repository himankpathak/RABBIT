"""History uses structured fields so verbose tool output stays out of the timeline."""

import unittest

from rabbit import history, timeline


class TimelineTests(unittest.TestCase):
    def test_file_units_and_legacy_messages(self):
        for count, text in (
            (0, "0 B"),
            (999, "999 B"),
            (1_000, "1.0 KB"),
            (25_600_425, "25.6 MB"),
            (1_601_733_233, "1.60 GB"),
            (1_500_000_000_000, "1.50 TB"),
        ):
            self.assertEqual(history.size(count), text)
            self.assertEqual(timeline.log_message({"message": f"({count} bytes)"}), f"({text})")
        self.assertEqual(
            timeline.log_message({"message": "estimated retained bytes=25600425"}),
            "estimated retained 25.6 MB",
        )

    def test_search_retries_and_verification(self):
        rows = [
            {"event": "scale"},
            {"event": "search", "target_vmaf": 97},
            {
                "event": "estimate",
                "target_vmaf": 97,
                "crf": 21,
                "sample_vmaf": 97.23,
                "predicted_bytes": 800_000_000,
            },
            {
                "event": "bitrate_budget",
                "predicted_video_kbps": 6500,
                "max_average_video_kbps": 5000,
            },
            {"event": "search", "target_vmaf": 96.5},
            {"event": "search_miss"},
            {"event": "search", "target_vmaf": 96},
            {"event": "sample", "sample": {"crf": 24, "vmaf": 96.02, "from_cache": True}},
            {
                "event": "bitrate_budget",
                "predicted_video_kbps": 4800,
                "max_average_video_kbps": 5000,
            },
            # Older jobs had no estimate event.
            {
                "event": "decision",
                "target_vmaf": 96,
                "action": "encode",
                "crf": 24,
                "sample_vmaf": 96.02,
                "predicted_bytes": 600_000_000,
                "encode_bit_depth": 10,
            },
            {"event": "bitrate_check", "predicted_video_kbps": 4800, "output_video_kbps": 4871},
        ]
        steps = timeline.build(
            rows, {"search_width": 1920, "search_height": 1080, "input_bytes": 1_000_000_000}, True
        )
        self.assertIn("1920 × 1080", steps[0]["parts"])
        self.assertIn("20.0% smaller", steps[1]["parts"])
        self.assertIn("Over 5,000 kbps limit", steps[1]["parts"])
        self.assertEqual(steps[2]["tone"], "warning")
        self.assertEqual(steps[3]["trials"], ["CRF 24 · VMAF 96.02 · cached"])
        self.assertIn("600.0 MB estimated", steps[3]["parts"])
        self.assertIn("4,800 kbps video", steps[3]["parts"])
        self.assertEqual(steps[4]["title"], "Encoding AV1 at CRF 24")
        self.assertIn("10-bit", steps[4]["parts"])
        self.assertEqual(steps[-1]["parts"], ["4,800 kbps estimated", "4,871 kbps measured"])

    def test_passthrough_and_discarded_encode_are_distinct(self):
        rows = [
            {"event": "search", "target_vmaf": 97},
            {"event": "estimate", "target_vmaf": 97, "predicted_bytes": 91_000, "min_savings": 10},
            {"event": "decision", "action": "copy", "reason": "insufficient whole-file savings"},
        ]
        search, decision = timeline.build(rows, {"input_bytes": 100_000}, True)
        self.assertIn("Below 10% minimum savings", search["parts"])
        self.assertEqual(decision["title"], "Passthrough")
        self.assertIn("Estimated savings were too low", decision["parts"])
        rows = [
            {"event": "fallback", "discarded_encode_bytes": 91_000},
            {"event": "done", "output_bytes": 100_012, "saved_bytes": -12},
        ]
        fallback, outcome = timeline.build(rows, None, False)
        self.assertIn("91.0 KB discarded", fallback["parts"])
        self.assertIn("12 B larger", outcome["parts"])

    def test_failure_and_raw_diagnostics_stay_private(self):
        rows = [
            {"event": "search", "target_vmaf": 97},
            {"event": "sample", "sample": {"crf": "/private/path"}},
            {"event": "log", "level": "WARNING", "message": "/private/path"},
            {
                "event": "failed",
                "error": "Trouble reading /private/path\nlong diagnostic",
                "retry_after_seconds": 90,
            },
        ]
        self.assertNotIn("private", str(timeline.build(rows, None, True)))
        error = timeline.build(rows, None, False)[-1]
        self.assertEqual(error["parts"], ["Trouble reading /private/path", "Retry in 1m 30s"])
