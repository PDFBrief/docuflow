"""Throttle successful notice-status access logs without changing polling."""

import logging
import os
import threading
import time


class NoticeSyncAccessFilter(logging.Filter):
    def __init__(self, interval_seconds=30.0):
        super().__init__()
        self.interval = max(0.0, interval_seconds)
        self.last_logged = None
        self.lock = threading.Lock()

    def filter(self, record):
        # Uvicorn access arguments: client, method, path, HTTP version, status.
        args = record.args
        if not isinstance(args, tuple) or len(args) != 5:
            return True
        _, method, path, _, status = args
        if method != "GET" or str(path).split("?", 1)[0] != "/api/notices/sync/status":
            return True
        try:
            successful = 200 <= int(status) < 300
        except (TypeError, ValueError):
            return True
        if not successful:
            return True
        with self.lock:
            now = time.monotonic()
            if self.last_logged is not None and now - self.last_logged < self.interval:
                return False
            self.last_logged = now
        return True


def configure_access_logging():
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, NoticeSyncAccessFilter) for item in logger.filters):
        interval = float(os.getenv("NOTICE_SYNC_ACCESS_LOG_INTERVAL_SECONDS", "30"))
        logger.addFilter(NoticeSyncAccessFilter(interval))
