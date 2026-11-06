"""Read-only comparison of existing uploaded/announcement page-summary vectors.

Run from backend:
  .venv/Scripts/python.exe scripts/test_document_page_similarity.py --announcement-id PBLN_...
  This compares all uploaded documents linked to that announcement's preparations.
  .venv/Scripts/python.exe scripts/test_document_page_similarity.py --document-id UUID
  Add --announcement-id PBLN_... to override the preparation's announcement.
  Repeat --document-id to compare multiple uploaded documents.
"""

import argparse
import math
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text

from app.database import get_engine

MATCH_SQL = text("""
    SELECT d.id AS document_id, d.name, v.id AS version_id,
           p.page_number, p.summary, p.embedding_model, p.dimensions,
           match.name AS notice_name, match.document_id AS notice_document_id,
           match.version_id AS notice_version_id,
           match.page_number AS notice_page, match.summary AS notice_summary,
           match.similarity
    FROM documents d
    JOIN document_versions v ON v.document_id = d.id AND v.is_current
    JOIN document_page_embeddings p ON p.version_id = v.id
    LEFT JOIN LATERAL (
        SELECT nd.id AS document_id, nd.name, nv.id AS version_id,
               np.page_number, np.summary,
               1 - (np.embedding <=> p.embedding) AS similarity
        FROM documents nd
        JOIN document_versions nv ON nv.document_id = nd.id AND nv.is_current
        JOIN document_page_embeddings np ON np.version_id = nv.id
        WHERE nd.source_type = 'announcement' AND nd.deleted_at IS NULL
          AND nd.announcement_id = :announcement_id
          AND np.embedding_model = p.embedding_model
          AND np.dimensions = p.dimensions
          AND vector_norm(np.embedding) > 0
        ORDER BY np.embedding <=> p.embedding, nd.id, np.page_number
        LIMIT :top_k
    ) match ON TRUE
    WHERE d.id = :document_id AND d.source_type = 'user_upload'
      AND d.deleted_at IS NULL AND vector_norm(p.embedding) > 0
    ORDER BY p.page_number, match.similarity DESC, match.document_id, match.page_number
""")


def preview(value, length):
    return " ".join((value or "").split())[:length]


def compare(connection, document_id, announcement_id, top_k, preview_length):
    document = (
        connection.execute(
            text("""
            SELECT d.name, prep.announcement_id
            FROM documents d
            LEFT JOIN preparations prep
              ON prep.id = d.preparation_id AND prep.owner_id = d.owner_id
            WHERE d.id = :document_id AND d.source_type = 'user_upload'
              AND d.deleted_at IS NULL
        """),
            {"document_id": document_id},
        )
        .mappings()
        .first()
    )
    if not document:
        raise ValueError(f"사용자 업로드 문서를 찾지 못했습니다: {document_id}")
    announcement_id = announcement_id or document["announcement_id"]
    if not announcement_id:
        raise ValueError("연결된 공고가 없습니다. --announcement-id를 지정하세요.")
    print(f"\n업로드 문서: {document['name']} ({document_id})")
    print(f"비교 공고: {announcement_id}")
    rows = (
        connection.execute(
            MATCH_SQL,
            {
                "document_id": document_id,
                "announcement_id": announcement_id,
                "top_k": top_k,
            },
        )
        .mappings()
        .all()
    )
    if not rows:
        print(
            "비교 가능한 업로드 페이지 벡터가 없습니다. 페이지 임베딩 완료 여부를 확인하세요."
        )
        return
    page = None
    rank = 0
    for row in rows:
        if page != row["page_number"]:
            page, rank = row["page_number"], 0
            print(
                f"\n[업로드 페이지 {page}] 모델={row['embedding_model']}, 차원={row['dimensions']}"
            )
            print(f"  업로드 요약: {preview(row['summary'], preview_length)}")
        if row["notice_document_id"] is None:
            print("  같은 모델·차원의 공고 페이지 벡터가 없습니다.")
            continue
        similarity = float(row["similarity"])
        if not math.isfinite(similarity):
            print("  유효하지 않은 유사도: 벡터 데이터를 확인하세요.")
            continue
        rank += 1
        print(
            f"  {rank}위 | 유사도 {similarity:.6f} | {row['notice_name']} | 페이지 {row['notice_page']}"
        )
        print(
            f"    document_id={row['notice_document_id']} / version_id={row['notice_version_id']}"
        )
        print(f"    공고 요약: {preview(row['notice_summary'], preview_length)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--document-id", type=uuid.UUID, action="append")
    parser.add_argument("--announcement-id")
    parser.add_argument("--top-k", type=int, default=3)
    parser.add_argument("--preview-length", type=int, default=200)
    args = parser.parse_args()
    if not args.document_id and not args.announcement_id:
        parser.error("--announcement-id 또는 --document-id를 지정하세요.")
    if args.top_k < 1 or args.preview_length < 0:
        parser.error("top-k는 1 이상, preview-length는 0 이상이어야 합니다.")
    try:
        with get_engine().connect() as connection:
            with connection.begin():
                connection.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
                connection.execute(text("SET LOCAL statement_timeout = '60s'"))
                document_ids = args.document_id
                if not document_ids:
                    document_ids = connection.execute(
                        text("""
                            SELECT d.id
                            FROM documents d
                            JOIN preparations prep
                              ON prep.id = d.preparation_id
                             AND prep.owner_id = d.owner_id
                            WHERE prep.announcement_id = :announcement_id
                              AND d.source_type = 'user_upload'
                              AND d.deleted_at IS NULL
                            ORDER BY d.name, d.id
                        """),
                        {"announcement_id": args.announcement_id},
                    ).scalars().all()
                    if not document_ids:
                        raise ValueError(
                            "해당 공고에 연결된 업로드 문서가 없습니다. "
                            "공고의 준비 공간에 회사 문서를 업로드했는지 확인하세요."
                        )
                    print(f"자동 선택된 업로드 문서: {len(document_ids)}개")
                for document_id in document_ids:
                    compare(
                        connection,
                        document_id,
                        args.announcement_id,
                        args.top_k,
                        args.preview_length,
                    )
    except ValueError as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
