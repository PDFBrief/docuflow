import os
from pathlib import Path
from dotenv import load_dotenv
from sqlalchemy.engine import make_url

BACKEND_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(BACKEND_ROOT / ".env", override=False)


def get_database_url():
    value = os.getenv("DATABASE_URL", "")
    if not value:
        raise RuntimeError("DATABASE_URL is not configured in backend/.env")
    url = make_url(value)
    if url.drivername not in ("postgresql", "postgresql+psycopg"):
        raise RuntimeError("PostgreSQL with psycopg is required")
    return url.set(drivername="postgresql+psycopg")
