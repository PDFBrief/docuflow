import logging
import unittest
from unittest.mock import patch

from app.core.access_logging import NoticeSyncAccessFilter, configure_access_logging


def record(path="/api/notices/sync/status", status=200, method="GET"):
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
        ("client:1234", method, path, "1.1", status), None,
    )


class AccessLoggingTests(unittest.TestCase):
    def test_classification_polls_share_throttle_across_notices_but_not_sync(self):
        filter_ = NoticeSyncAccessFilter(30)
        with patch('app.core.access_logging.time.monotonic', side_effect=[0, 0, 5, 15, 30]):
            self.assertTrue(filter_.filter(record(path='/api/preparations/notice-a/classification')))
            self.assertTrue(filter_.filter(record()))
            self.assertFalse(filter_.filter(record(path='/api/preparations/notice-a/classification?x=1')))
            self.assertFalse(filter_.filter(record(path='/api/preparations/notice-b/classification')))
            self.assertTrue(filter_.filter(record(path='/api/preparations/notice-b/classification')))

    def test_classification_errors_and_writes_are_not_suppressed(self):
        filter_ = NoticeSyncAccessFilter()
        path = '/api/preparations/notice/classification'
        filter_.filter(record(path=path))
        for item in (record(path=path, status=500), record(path=path, status=401),
                     record(path=path, method='PUT'), record(path=path + '/retry', method='POST'),
                     record(path=path + '/document')):
            self.assertTrue(filter_.filter(item))

    def test_only_one_successful_poll_is_logged_per_interval(self):
        filter_ = NoticeSyncAccessFilter(30)
        with patch("app.core.access_logging.time.monotonic", side_effect=[0, 3, 29, 30]):
            self.assertEqual([filter_.filter(record()) for _ in range(4)], [True, False, False, True])

    def test_error_other_paths_and_other_methods_are_never_suppressed(self):
        filter_ = NoticeSyncAccessFilter(30)
        filter_.filter(record())
        for item in (record(status=500), record(status=401), record(path="/api/health"), record(method="POST")):
            self.assertTrue(filter_.filter(item))

    def test_query_parameters_do_not_bypass_throttle(self):
        filter_ = NoticeSyncAccessFilter(30)
        with patch("app.core.access_logging.time.monotonic", return_value=0):
            self.assertTrue(filter_.filter(record(path="/api/notices/sync/status?x=1")))
            self.assertFalse(filter_.filter(record(path="/api/notices/sync/status?x=2")))

    def test_unknown_log_format_is_preserved_and_zero_interval_logs_every_poll(self):
        filter_ = NoticeSyncAccessFilter(0)
        self.assertTrue(filter_.filter(logging.makeLogRecord({"args": ()})))
        self.assertTrue(filter_.filter(record()))
        self.assertTrue(filter_.filter(record()))

    def test_installation_uses_setting_and_is_idempotent(self):
        logger = logging.Logger("fixture")
        with patch("app.core.access_logging.logging.getLogger", return_value=logger), patch.dict(
            "os.environ", {"NOTICE_SYNC_ACCESS_LOG_INTERVAL_SECONDS": "60"}
        ):
            configure_access_logging()
            configure_access_logging()
        self.assertEqual(len(logger.filters), 1)
        self.assertEqual(logger.filters[0].interval, 60)
