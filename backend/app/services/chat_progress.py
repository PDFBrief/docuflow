"""Request-scoped progress; context propagates through async and worker threads."""
from contextvars import ContextVar
import logging

progress_reporter = ContextVar("chat_progress_reporter", default=None)


def report_progress(stage, *, completed=None, total=None):
    reporter = progress_reporter.get()
    if reporter is not None:
        try:
            reporter(stage, completed=completed, total=total)
        except Exception:
            # Progress reporting must never abort document generation.
            logging.getLogger(__name__).exception("Chat progress could not be saved")
