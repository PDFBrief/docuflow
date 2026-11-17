"""Supervise the CPU worker in its own process; API event loop stays responsive."""

import asyncio
import logging
import subprocess
import sys
from app.core.config import BACKEND_ROOT

log = logging.getLogger("uvicorn.error")


async def supervise(stop, module="app.services.announcement_embedding_worker"):
    process = None
    try:
        while not stop.is_set():
            if process is None or process.poll() is not None:
                try:
                    process = subprocess.Popen(
                        [
                            sys.executable,
                            "-m",
                            module,
                        ],
                        cwd=BACKEND_ROOT,
                        stdout=sys.stdout,
                        stderr=sys.stderr,
                        creationflags=(
                            subprocess.CREATE_NO_WINDOW
                            if sys.platform == "win32"
                            else 0
                        ),
                    )
                except OSError:
                    log.exception("백그라운드 워커 시작 실패: %s", module)
            for _ in range(10):
                if stop.is_set():
                    break
                await asyncio.sleep(1)
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait)
