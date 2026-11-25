from contextlib import asynccontextmanager
import asyncio
import os
import threading
from fastapi import FastAPI
from pydantic import BaseModel
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)

from app.core.access_logging import configure_access_logging

configure_access_logging()

from app.routers.notices import router as notices_router
from app.routers.auth import router as auth_router
from app.routers.admin import router as admin_router
from app.routers.chat import router as chat_router
from app.routers.preparations import router as preparations_router
from app.routers.document_classification import router as classification_router
from app.routers.ocr import router as ocr_router
from app.routers.company_information import router as company_information_router


@asynccontextmanager
async def lifespan(app):
    stop = threading.Event()
    task = None
    embedding_task = None
    company_task = None
    from app.services.announcement_worker_process import supervise
    upload_task = asyncio.create_task(supervise(stop, module="app.services.chat_upload_worker"))
    classification_task = asyncio.create_task(supervise(stop, module="app.services.document_classification_worker"))
    from app.services.llm.draft_jobs import enabled as draft_jobs_enabled

    draft_task = (asyncio.create_task(supervise(stop, module="app.services.draft_job_worker"))
                  if draft_jobs_enabled() else None)
    if os.getenv("COMPANY_INFORMATION_ENABLED", "true").lower() in ("1", "true", "yes"):
        from app.services.announcement_worker_process import supervise

        company_task = asyncio.create_task(
            supervise(stop, module="app.services.company_information_worker")
        )
    if os.getenv("ANNOUNCEMENT_EMBEDDING_ENABLED", "true").lower() in (
        "1",
        "true",
        "yes",
    ):
        from app.services.announcement_worker_process import supervise

        embedding_task = asyncio.create_task(supervise(stop))
    if os.getenv("NOTICE_SYNC_ENABLED", "true").lower() in ("1", "true", "yes"):
        from app.services.notice_collection import scheduler

        task = asyncio.create_task(scheduler(stop))
    try:
        yield
    finally:
        stop.set()
        await upload_task
        await classification_task
        if draft_task:
            await draft_task
        if task:
            await task
        if embedding_task:
            await embedding_task
        if company_task:
            await company_task
        from app.database import dispose_async_engine

        await dispose_async_engine()


app = FastAPI(title="AutoDocument API", version="0.1.0", lifespan=lifespan)
app.include_router(notices_router)
app.include_router(classification_router)
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(chat_router)
app.include_router(preparations_router)
app.include_router(ocr_router)
app.include_router(company_information_router)


class HealthResponse(BaseModel):
    status: str
    service: str


@app.get("/api/health", response_model=HealthResponse, tags=["health"])
def health() -> HealthResponse:
    return HealthResponse(status="ok", service="AutoDocument API")
