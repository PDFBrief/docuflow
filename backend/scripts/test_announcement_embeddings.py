"""Standalone CPU embedding experiment; never imported by the application."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import insert, select, text
from app.database import get_engine
from app.models.documents import EmbeddingModel
from app.models.vectors import announcement_embeddings

MODEL = "Qwen/Qwen3-Embedding-0.6B"


def embedding_text(row):
    fields = [
        ("공고명", row["title"]),
        ("분류", row["category"]),
        ("지원 대상", row["target"]),
        ("사업 설명", row["description"]),
    ]
    return "\n".join(
        f"{label}: {value.strip()}"
        for label, value in fields
        if value and value.strip()
    )


def run(args):
    engine = get_engine()
    # Check prerequisites and read data before downloading a model.
    with engine.connect() as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        if (
            connection.scalar(text("SELECT to_regclass('announcement_embeddings')"))
            is None
        ):
            raise RuntimeError(
                "announcement_embeddings가 없습니다. 먼저 alembic upgrade head를 실행하세요."
            )
        rows = (
            connection.execute(
                text("""
            SELECT id, title, category, target, description FROM announcements
            ORDER BY id LIMIT :limit
        """),
                {"limit": args.limit},
            )
            .mappings()
            .all()
        )
    if not rows:
        raise RuntimeError("임베딩할 공고가 없습니다.")
    contents = [embedding_text(row) for row in rows]

    started = time.perf_counter()
    if args.mock:
        # Deliberately artificial values: only exercise DB insertion, NOT search quality.
        model_name, revision = "test-only/artificial-vector", "v1"
        dimensions = 3
        vectors = [[1.0, 0.0, 0.0] for _ in rows]
        print("MOCK: 실제 임베딩이 아닌 DB 입력 확인용 벡터입니다.")
    else:
        try:
            from huggingface_hub import HfApi
            from sentence_transformers import SentenceTransformer
        except ImportError as error:
            raise RuntimeError(
                "먼저 pip install -r requirements-embedding-test.txt를 실행하세요."
            ) from error
        # Record the actual downloaded revision, rather than the mutable 'main' name.
        revision = HfApi().model_info(MODEL, revision=args.revision).sha
        model_name = MODEL
        model = SentenceTransformer(MODEL, revision=revision, device="cpu")
        print(f"모델 준비: {time.perf_counter() - started:.2f}초")
        started = time.perf_counter()
        vectors = model.encode(
            contents,
            batch_size=args.batch_size,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=True,
        ).tolist()
        dimensions = len(vectors[0])
    print(f"벡터 생성: {len(rows)}개 / {time.perf_counter() - started:.2f}초")
    if len(vectors) != len(rows) or any(
        len(v) != dimensions or not all(math.isfinite(x) for x in v) for v in vectors
    ):
        raise RuntimeError("벡터 개수·차원·값 검증에 실패했습니다.")

    # Unique test registration avoids overwriting production embeddings/model metadata.
    model_id = "embedding-test-" + uuid.uuid4().hex
    test_revision = revision + ":test:" + uuid.uuid4().hex
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(
                insert(EmbeddingModel).values(
                    id=model_id,
                    model_name=model_name,
                    revision=test_revision,
                    dimensions=dimensions,
                    distance_metric="cosine",
                )
            )
            for row, content, vector in zip(rows, contents, vectors):
                connection.execute(
                    insert(announcement_embeddings).values(
                        announcement_id=row["id"],
                        model_id=model_id,
                        dimensions=dimensions,
                        content=content,
                        content_hash=hashlib.sha256(
                            content.encode("utf-8")
                        ).hexdigest(),
                        embedding=vector,
                    )
                )
            saved = (
                connection.execute(
                    select(announcement_embeddings).where(
                        announcement_embeddings.c.model_id == model_id
                    )
                )
                .mappings()
                .all()
            )
            expected = {
                row["id"]: (content, vector)
                for row, content, vector in zip(rows, contents, vectors)
            }
            if len(saved) != len(rows):
                raise RuntimeError("DB 저장 개수가 일치하지 않습니다.")
            for item in saved:
                content, vector = expected[item["announcement_id"]]
                if (
                    item["content"] != content
                    or item["content_hash"]
                    != hashlib.sha256(content.encode("utf-8")).hexdigest()
                    or len(item["embedding"]) != dimensions
                    or any(
                        not math.isclose(float(a), b, rel_tol=1e-5, abs_tol=1e-7)
                        for a, b in zip(item["embedding"], vector)
                    )
                ):
                    raise RuntimeError(
                        "DB에서 읽은 텍스트·해시·벡터가 원본과 다릅니다."
                    )
                print(
                    json.dumps(
                        {
                            "announcement_id": item["announcement_id"],
                            "model_id": model_id,
                            "dimensions": dimensions,
                            "content": item["content"],
                            "content_hash": item["content_hash"],
                            "vector_preview": [float(x) for x in item["embedding"][:5]],
                            "created_at": item["created_at"].isoformat(),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            if args.commit:
                transaction.commit()
                print(f"저장 완료. 테스트 model_id: {model_id}")
            else:
                transaction.rollback()
                remaining = connection.scalar(
                    select(text("count(*)"))
                    .select_from(announcement_embeddings)
                    .where(announcement_embeddings.c.model_id == model_id)
                )
                if remaining:
                    raise RuntimeError("롤백 후 테스트 데이터가 남았습니다.")
                print("입력·조회 검증 완료. 롤백하여 테스트 데이터는 남지 않습니다.")
        finally:
            if transaction.is_active:
                transaction.rollback()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--revision", default="main")
    parser.add_argument(
        "--commit", action="store_true", help="테스트 데이터를 DB에 유지"
    )
    parser.add_argument(
        "--mock", action="store_true", help="모델 없이 가짜 벡터로 DB 입력만 검사"
    )
    args = parser.parse_args()
    if 1 > args.limit or args.batch_size < 1:
        parser.error("limit은 1~100, batch-size는 1 이상이어야 합니다.")
    if args.mock and args.commit:
        parser.error(
            "가짜 벡터는 저장할 수 없습니다. --mock과 --commit을 함께 쓰지 마세요."
        )
    try:
        run(args)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
    finally:
        get_engine().dispose()
