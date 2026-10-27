from fastapi import FastAPI
from pydantic import BaseModel
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)

from app.routers.notices import router as notices_router
from app.routers.auth import router as auth_router

app = FastAPI(title="AutoDocument API", version="0.1.0")
app.include_router(notices_router)
app.include_router(auth_router)


class HealthResponse(BaseModel):
    status: str
    service: str


@app.get("/api/health", response_model=HealthResponse, tags=["health"])
def health() -> HealthResponse:
    return HealthResponse(status="ok", service="AutoDocument API")
