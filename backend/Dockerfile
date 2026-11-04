FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/app \
    HF_HOME=/home/app/.cache/huggingface \
    PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True \
    OMP_NUM_THREADS=2 \
    MKL_NUM_THREADS=2
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements-server.txt ./
RUN python -m pip install --no-cache-dir torch==2.10.0 \
        --index-url https://download.pytorch.org/whl/cu126 \
    && python -m pip install --no-cache-dir paddlepaddle-gpu==3.3.1 \
        --index-url https://www.paddlepaddle.org.cn/packages/stable/cu126/ \
    && python -m pip install --no-cache-dir -r requirements-server.txt \
    && python -m pip check

RUN useradd --create-home --uid 10001 app \
    && mkdir -p /app/storage /home/app/.cache /home/app/.paddlex /home/app/.paddleocr \
    && chown -R app:app /app /home/app
COPY --chown=app:app app ./app
COPY --chown=app:app scripts ./scripts
COPY --chown=app:app alembic ./alembic
COPY --chown=app:app alembic.ini ./
USER app

EXPOSE 8000
# A single API worker avoids duplicating the in-process collection scheduler.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
