"""Prepare the production model or run/resume all announcement embedding jobs."""

import argparse
import logging
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.announcement_embeddings import MODEL, REVISION
from app.services.announcement_embedding_worker import run

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--download-model",
        action="store_true",
        help="고정 리비전 모델 다운로드 후 종료",
    )
    parser.add_argument("--enqueue-only", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    if args.download_model:
        from sentence_transformers import SentenceTransformer

        SentenceTransformer(MODEL, revision=REVISION, device="cpu")
        print("정식 공고 임베딩 모델 준비 완료")
    else:
        run(args.once, args.enqueue_only, args.retry_failed)
