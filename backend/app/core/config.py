import os
from pathlib import Path
from dotenv import load_dotenv
from sqlalchemy.engine import make_url

BACKEND_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(BACKEND_ROOT / ".env", override=False)


def is_vultr_gpu():
    return os.getenv("MODEL_RUNTIME", "").strip().lower() == "vultr-gpu"


def embedding_device():
    return "cuda:0" if is_vultr_gpu() else "cpu"


def ollama_gpu_layers(variable_name):
    if is_vultr_gpu():
        return int(os.getenv(f"VULTR_{variable_name}", "99"))
    return int(os.getenv(variable_name, "0"))


def get_database_url():
    value = os.getenv("DATABASE_URL", "")
    if not value:
        raise RuntimeError("DATABASE_URL is not configured in backend/.env")
    url = make_url(value)
    if url.drivername not in ("postgresql", "postgresql+psycopg"):
        raise RuntimeError("PostgreSQL with psycopg is required")
    return url.set(drivername="postgresql+psycopg")
