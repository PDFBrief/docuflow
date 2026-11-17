import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(sys.platform == "win32", "Windows worker output regression")
class WorkerProcessOutputTests(unittest.TestCase):
    def test_supervised_worker_output_reaches_parent_streams(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "worker_output_fixture.py").write_text(
                "import os, sys, time\n"
                "print('WORKER_STDOUT', flush=True)\n"
                "print('WORKER_STDERR', file=sys.stderr, flush=True)\n"
                "open(os.environ['WORKER_READY'], 'w').close()\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            parent = """
import asyncio, os, threading
from pathlib import Path
from app.services.announcement_worker_process import supervise

async def run():
    stop = threading.Event()
    task = asyncio.create_task(supervise(stop, module='worker_output_fixture'))
    try:
        for _ in range(150):
            if Path(os.environ['WORKER_READY']).exists():
                break
            await asyncio.sleep(.1)
        else:
            raise TimeoutError('worker did not start')
    finally:
        stop.set()
        await task

asyncio.run(run())
"""
            env = os.environ.copy()
            env["PYTHONPATH"] = os.pathsep.join(
                filter(None, [directory, str(Path.cwd()), env.get("PYTHONPATH")])
            )
            env["WORKER_READY"] = str(path / "ready")
            result = subprocess.run(
                [sys.executable, "-c", parent],
                capture_output=True,
                text=True,
                env=env,
                timeout=25,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WORKER_STDOUT", result.stdout)
        self.assertIn("WORKER_STDERR", result.stderr)
