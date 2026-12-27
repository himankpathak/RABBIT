"""Run the dashboard and encoder together for the lifetime of one container."""

import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def shutdown(children):
    # Include the encoder's FFmpeg/ab-av1 processes, even if their parent exited.
    for child in children:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
            os.killpg(child.pid, signal.SIGCONT)  # Allow a paused encode to handle termination.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        alive = False
        for child in children:
            child.poll()
            with suppress(ProcessLookupError):
                os.killpg(child.pid, 0)
                alive = True
        if not alive:
            return
        time.sleep(0.1)
    for child in children:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def main():
    if len(sys.argv) > 1:
        # Preserve direct worker commands such as docker run ... rabbit --once.
        os.environ.pop("WEB_USERNAME", None)
        os.environ.pop("WEB_PASSWORD", None)
        from .worker import main as run_worker

        return run_worker()

    if not os.getenv("WEB_PASSWORD"):
        raise SystemExit("Set WEB_PASSWORD before starting RABBIT.")

    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    children = {}
    try:
        for module in ("rabbit.web", "rabbit.worker"):
            if stopping:
                return 0
            env = os.environ.copy()
            if module == "rabbit.worker":
                env.pop("WEB_USERNAME", None)
                env.pop("WEB_PASSWORD")
            children[module] = subprocess.Popen(
                [sys.executable, "-m", module], cwd=ROOT, env=env, start_new_session=True
            )
        while not stopping:
            for module, child in children.items():
                if child.poll() is not None:
                    print(
                        f"{module} exited with status {child.returncode}. Stopping RABBIT.",
                        file=sys.stderr,
                    )
                    return 1
            time.sleep(0.25)
        return 0
    finally:
        shutdown(children.values())


if __name__ == "__main__":
    raise SystemExit(main())
