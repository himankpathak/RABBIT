"""Cache rotation uses the age of each database, even when samples are added daily."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from rabbit import worker


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.state / "cache"

    def database(self, build, days):
        folder = self.root / build / "ab-av1" / "sample-encode-cache"
        folder.mkdir(parents=True)
        start = time.time() - days * 86400
        os.utime(folder.parent, (start, start))
        # Active writes and snapshot creation must not postpone rotation.
        (folder / "db").write_bytes(b"data")
        (folder / "snap.123").touch()
        return folder

    def test_reset_old_builds_only_and_report_size(self):
        old = self.database("0" * 16, 90)
        older = self.database("a" * 16, 100)
        recent = self.database("b" * 16, 89)
        unrelated = self.database("other", 100)
        other_cache = old.parents[1] / "keep"
        other_cache.touch()
        with patch.object(worker, "event") as event:
            worker.prune_cache(self.state, 90)
        self.assertFalse(old.exists())
        self.assertFalse(older.parents[1].exists())
        self.assertTrue(other_cache.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(unrelated.exists())
        self.assertEqual(event.call_count, 2)
        self.assertEqual(event.call_args.kwargs["removed_bytes"], 4)
        worker.prune_cache(self.state, 7)
        self.assertFalse(recent.exists())

    def test_skip_symlinks(self):
        outside = self.database("outside", 100)
        (self.root / ("f" * 16)).symlink_to(outside.parents[1], target_is_directory=True)
        worker.prune_cache(self.state, 90)
        self.assertTrue((outside / "db").exists())

    def test_search_blocks_rotation_and_parallel_run_uses_temporary_cache(self):
        old = self.database("1" * 16, 91)
        temp = self.state / "temp"
        with (
            patch.dict(os.environ, XDG_CACHE_HOME=str(old.parents[1])),
            worker.sample_cache(self.state, temp),
            self.assertLogs(worker.log, "WARNING"),
        ):
            worker.prune_cache(self.state, 90)
            self.assertTrue(old.exists())
            with worker.sample_cache(self.state, temp):
                self.assertEqual(os.environ["XDG_CACHE_HOME"], str(temp))
            self.assertEqual(os.environ["XDG_CACHE_HOME"], str(old.parents[1]))
        worker.prune_cache(self.state, 90)
        self.assertFalse(old.exists())
