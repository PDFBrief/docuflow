from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI(title="AutoDocument API", version="0.1.0")


class HealthResponse(BaseModel):
    status: str
    service: str


@app.get("/api/health", response_model=HealthResponse, tags=["health"])
def health() -> HealthResponse:
    return HealthResponse(status="ok", service="AutoDocument API")
