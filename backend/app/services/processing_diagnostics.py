"""오류 확인용 코드: 처리 단계와 원래 예외를 문서별로 추적한다."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import inspect
import logging
import os
import time
from urllib.parse import urlsplit, urlunsplit

log = logging.getLogger(__name__)
_context = ContextVar("processing_diagnostics", default={})


# 오류 확인용 코드: 병렬 파일 작업마다 식별자를 분리하고 중첩 단계에 전달한다.
@contextmanager
def diagnostic_stage(stage, **fields):
    context = {
        **_context.get(),
        **{k: str(v) for k, v in fields.items() if v is not None},
    }
    token = _context.set(context)
    started = time.perf_counter()

    def emit(status, error=None):
        details = dict(context)
        if error is not None:
            details.update(error_type=type(error).__name__, error=str(error))
            response = getattr(error, "response", None)
            if response is not None:
                details["http_status"] = response.status_code
            original = getattr(error, "orig", None)
            if original is not None:
                details["db_error"] = str(original)
                details["sqlstate"] = getattr(original, "sqlstate", None)
        log.log(
            logging.ERROR if error else logging.INFO,
            "processing_stage | stage=%s | status=%s | elapsed_seconds=%.3f | context=%s",
            stage,
            status,
            time.perf_counter() - started,
            details,
            exc_info=error is not None,
        )

    try:
        emit("started")
        yield
    except Exception as error:
        emit("failed", error)
        raise
    else:
        emit("completed")
    finally:
        _context.reset(token)


# 오류 확인용 코드: ORM 조회 없이 인자에서 식별자를 확보해 실패한 DB 세션도 기록한다.
def diagnosed(stage):
    def decorate(function):
        signature = inspect.signature(function)

        @wraps(function)
        def wrapped(*args, **kwargs):
            values = signature.bind(*args, **kwargs).arguments
            fields = {
                key: values[key]
                for key in ("version_id", "image_path", "source_path", "filename")
                if key in values
            }
            if "url" in values:
                parsed = urlsplit(values["url"])
                fields["download_url"] = urlunsplit(
                    (parsed.scheme, parsed.hostname or "", parsed.path, "", "")
                )
            if stage == "embedding_request":
                fields.update(
                    model=os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest"),
                    endpoint="/api/embed",
                )
            if stage == "summary_request":
                fields["endpoint"] = "/api/generate"
            if "self" in values and hasattr(values["self"], "model"):
                fields["model"] = values["self"].model
            document = values.get("doc", values.get("document"))
            if document is not None:
                fields.update(
                    document_id=document.id,
                    announcement_id=document.announcement_id,
                    filename=document.name,
                )
            with diagnostic_stage(stage, **fields):
                return function(*args, **kwargs)

        return wrapped

    return decorate
