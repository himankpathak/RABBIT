"""Check container lifecycle without binding a port or touching real media."""

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import rabbit


@unittest.skipUnless(os.name == "posix", "the container runs on Linux")
class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        package = self.root / "rabbit"
        package.mkdir()
        (package / "__init__.py").touch()
        shutil.copy(Path(rabbit.__file__).with_name("__main__.py"), package)
        for script in ("worker", "web"):
            (package / f"{script}.py").write_text("""
import os, signal, sys
from pathlib import Path
name = Path(sys.argv[0]).stem
assert ("WEB_PASSWORD" in os.environ) == (name == "web")
assert ("WEB_USERNAME" in os.environ) == (name == "web")
Path(name).write_text(str(os.getpid()))
signal.pause()
""")

    def launch(self, password="test"):
        proc = subprocess.Popen(
            [sys.executable, "-m", "rabbit"],
            cwd=self.root,
            env=dict(os.environ, WEB_USERNAME="operator", WEB_PASSWORD=password),
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.wait, timeout=8)
        self.addCleanup(proc.terminate)
        return proc

    def services(self, proc):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                self.fail(proc.stderr.read())
            try:
                return [int((self.root / name).read_text()) for name in ("worker", "web")]
            except FileNotFoundError, ValueError:
                time.sleep(0.05)
        self.fail("Services did not start")

    def test_password_required_before_worker_starts(self):
        proc = self.launch("")
        self.assertNotEqual(proc.wait(timeout=5), 0)
        self.assertIn("WEB_PASSWORD", proc.stderr.read())
        self.assertFalse((self.root / "worker").exists())

    def test_stop_with_paused_process(self):
        proc = self.launch()
        worker, dashboard = self.services(proc)
        os.kill(worker, signal.SIGSTOP)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=8), 0)
        for pid in (worker, dashboard):
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_unexpected_exit_stops_peer(self):
        for index in (0, 1):
            with self.subTest(index=index):
                proc = self.launch()
                pids = self.services(proc)
                os.kill(pids[index], signal.SIGKILL)
                self.assertEqual(proc.wait(timeout=8), 1)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pids[1 - index], 0)
                for name in ("worker", "web"):
                    (self.root / name).unlink()
