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
    libgl1 libglib2.0-0 libgomp1 fonts-nanum \
    && rm -rf /var/lib/apt/lists/*

COPY requirements-server.txt ./
COPY scripts/download_paddle_wheel.py /tmp/download_paddle_wheel.py
# Keep the verified 1.3 GB wheel across failed/repeated builds, but out of the image.
RUN --mount=type=cache,id=docuflow-paddle-cu118,target=/opt/gpu-wheels,sharing=locked \
    python /tmp/download_paddle_wheel.py --directory /opt/gpu-wheels \
    && python -m pip install --no-cache-dir -r requirements-server.txt \
        --extra-index-url https://download.pytorch.org/whl/cu126 \
    && python -m pip check

# cu11 and cu12 NCCL wheels both install nvidia/nccl/lib/libnccl.so.2.
# Preserve Torch's required library outside that overlapping package directory.
RUN python -m pip install --no-cache-dir --target /opt/torch-nccl nvidia-nccl-cu12==2.27.5
ENV LD_PRELOAD=/opt/torch-nccl/nvidia/nccl/lib/libnccl.so.2
# Normal image builds have no NVIDIA driver injection. Paddle needs libcuda.so.1
# even for import, so validate it only at runtime with scripts/check_gpu.py.
RUN python -c "import ctypes, os; library = ctypes.CDLL(os.environ['LD_PRELOAD']); library.ncclCommShrink; import torch; print('NCCL symbol and Torch import OK; Paddle check requires GPU runtime')"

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
