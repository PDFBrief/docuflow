"""Throttle successful polling access logs without changing requests or errors."""

import logging
import os
import re
import threading
import time


class NoticeSyncAccessFilter(logging.Filter):
    def __init__(self, interval_seconds=30.0, classification_interval_seconds=30.0):
        super().__init__()
        self.interval = max(0.0, interval_seconds)
        self.last_logged = None
        self.classification_interval = max(0.0, classification_interval_seconds)
        self.classification_last_logged = None
        self.lock = threading.Lock()

    def filter(self, record):
        # Uvicorn access arguments: client, method, path, HTTP version, status.
        args = record.args
        if not isinstance(args, tuple) or len(args) != 5:
            return True
        _, method, path, _, status = args
        path = str(path).split("?", 1)[0]
        classification = bool(re.fullmatch(r'/api/preparations/[^/]+/classification', path))
        if method != "GET" or (path != "/api/notices/sync/status" and not classification):
            return True
        try:
            successful = 200 <= int(status) < 300
        except (TypeError, ValueError):
            return True
        if not successful:
            return True
        with self.lock:
            now = time.monotonic()
            # One bounded counter for all classification polling; changing notices or
            # clients cannot flood logs or grow an unbounded per-path cache.
            last = self.classification_last_logged if classification else self.last_logged
            interval = self.classification_interval if classification else self.interval
            if last is not None and now - last < interval:
                return False
            if classification:
                self.classification_last_logged = now
            else:
                self.last_logged = now
        return True


def configure_access_logging():
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, NoticeSyncAccessFilter) for item in logger.filters):
        interval = float(os.getenv("NOTICE_SYNC_ACCESS_LOG_INTERVAL_SECONDS", "30"))
        classification_interval = float(os.getenv("CLASSIFICATION_ACCESS_LOG_INTERVAL_SECONDS", "30"))
        logger.addFilter(NoticeSyncAccessFilter(interval, classification_interval))
