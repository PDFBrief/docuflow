"""Stored whole/page/paragraph retrieval, shared by API jobs and scripts."""

import math
from sqlalchemy import text

from app.services.paragraph_quality import is_meaningful_paragraph

PAGE_SQL = text("""
    SELECT bp.page_number AS company_page, bp.summary AS company_summary,
           hit.version_id AS notice_version_id, hit.page_number AS notice_page,
           hit.summary AS notice_summary, hit.similarity
    FROM document_page_embeddings bp
    LEFT JOIN LATERAL (
        SELECT ap.version_id, ap.page_number, ap.summary,
               1 - (ap.embedding <=> bp.embedding) AS similarity
        FROM document_page_embeddings ap
        WHERE ap.version_id = ANY(CAST(:versions AS uuid[]))
          AND ap.embedding_model = bp.embedding_model AND ap.dimensions = bp.dimensions
          AND vector_norm(ap.embedding) > 0
        ORDER BY ap.embedding <=> bp.embedding, ap.version_id, ap.page_number
        LIMIT :top_k
    ) hit ON TRUE
    WHERE bp.version_id = :company_version
      AND bp.embedding_model = :model AND bp.dimensions = :dimensions
      AND vector_norm(bp.embedding) > 0
    ORDER BY bp.page_number, hit.similarity DESC NULLS LAST, hit.version_id, hit.page_number
""")

PARAGRAPH_SQL = text("""
    SELECT ap.id AS notice_paragraph_id, ap.content AS notice_content,
           ap.embedding_text AS notice_input,
           hit.paragraph_id AS company_paragraph_id, hit.content AS company_content,
           hit.embedding_text AS company_input, hit.sources, hit.similarity
    FROM document_paragraphs ap
    JOIN document_paragraph_embeddings ae ON ae.paragraph_id = ap.id AND ae.input_hash=ap.input_hash
    JOIN embedding_models am ON am.id=ae.model_id
    LEFT JOIN LATERAL (
        SELECT bp.id AS paragraph_id,bp.content,bp.embedding_text,
               1 - (be.embedding <=> ae.embedding) AS similarity,
               (SELECT jsonb_agg(jsonb_build_object('block_id',s.block_id,'role',s.source_role,
                       'start',s.source_start,'end',s.source_end) ORDER BY s.source_order)
                FROM document_paragraph_blocks s WHERE s.paragraph_id=bp.id) AS sources
        FROM document_paragraphs bp
        JOIN document_paragraph_embeddings be ON be.paragraph_id=bp.id AND be.input_hash=bp.input_hash
        WHERE bp.version_id=:company_version
          AND bp.page_number IS NOT DISTINCT FROM :company_page
          AND be.model_id=ae.model_id AND be.dimensions=ae.dimensions
          AND vector_norm(be.embedding)>0
        ORDER BY be.embedding <=> ae.embedding,bp.paragraph_index,bp.id
        LIMIT :top_k
    ) hit ON TRUE
    WHERE ap.version_id=:notice_version AND ap.page_number IS NOT DISTINCT FROM :notice_page
      AND am.model_name=:model AND ae.dimensions=:dimensions AND vector_norm(ae.embedding)>0
    ORDER BY ap.paragraph_index,hit.similarity DESC NULLS LAST,hit.paragraph_id
""")

MATCH_SQL = text("""
    SELECT d.id AS document_id, d.name, d.owner_id, v.id AS version_id,
           ue.id AS uploaded_embedding_id, ue.model_id,
           m.model_name AS embedding_model, m.revision, ue.dimensions,
           CASE WHEN v.artifacts #>> '{summary_embedding,model_id}' = ue.model_id
                THEN v.artifacts #>> '{summary_embedding,summary}' END AS summary,
           match.name AS notice_name, match.document_id AS notice_document_id,
           match.version_id AS notice_version_id, match.file_hash AS notice_file_hash,
           match.summary AS notice_summary, match.similarity
    FROM documents d
    JOIN document_versions v ON v.document_id = d.id AND v.is_current
    JOIN embeddings ue ON ue.version_id = v.id
    JOIN embedding_vectors uv ON uv.embedding_id = ue.id
    JOIN embedding_models m ON m.id = ue.model_id
    LEFT JOIN LATERAL (
        SELECT nd.id AS document_id, nd.name, nv.id AS version_id, nv.sha256 AS file_hash,
               CASE WHEN nv.artifacts #>> '{summary_embedding,model_id}' = ne.model_id
                    THEN nv.artifacts #>> '{summary_embedding,summary}' END AS summary,
               1 - (av.embedding <=> uv.embedding) AS similarity
        FROM documents nd
        JOIN document_versions nv ON nv.document_id = nd.id AND nv.is_current
        JOIN embeddings ne ON ne.version_id = nv.id
        JOIN embedding_vectors av ON av.embedding_id = ne.id
        WHERE nd.source_type = 'announcement' AND nd.deleted_at IS NULL
          AND nd.announcement_id = :announcement_id
          AND (cardinality(CAST(:excluded_hashes AS text[]))=0 OR nv.sha256 <> ALL(CAST(:excluded_hashes AS text[])))
          AND ne.model_id = ue.model_id
          AND ne.dimensions = ue.dimensions
          AND vector_norm(av.embedding) > 0
        ORDER BY av.embedding <=> uv.embedding, nd.id, nv.id
        LIMIT :top_k
    ) match ON TRUE
    WHERE d.id = :document_id AND d.source_type = 'user_upload'
      AND d.deleted_at IS NULL AND vector_norm(uv.embedding) > 0
    ORDER BY ue.model_id, match.similarity DESC NULLS LAST, match.document_id
""")


def preview(value, length):
    return " ".join((value or "").split())[:length]


def compare(
    connection, document_id, announcement_id, top_k, preview_length, excluded_hashes=()
):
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
                "excluded_hashes": list(excluded_hashes),
            },
        )
        .mappings()
        .all()
    )
    if not rows:
        print(
            "비교 가능한 업로드 전체 문서 벡터가 없습니다. 전체 임베딩 완료 여부를 확인하세요."
        )
        return []
    embedding_id = None
    rank = 0
    candidates = []
    for row in rows:
        if embedding_id != row["uploaded_embedding_id"]:
            embedding_id, rank = row["uploaded_embedding_id"], 0
            print(
                f"\n[문서 후보: 전체 임베딩 비교] 모델={row['embedding_model']}, "
                f"model_id={row['model_id']}, revision={row['revision']}, 차원={row['dimensions']}"
            )
            print(f"  업로드 version_id={row['version_id']}")
            print(
                f"  업로드 전체 요약: {preview(row['summary'], preview_length) or '(저장된 요약 없음)'}"
            )
        if row["notice_document_id"] is None:
            print("  같은 모델 등록·차원의 공고 전체 문서 벡터가 없습니다.")
            continue
        similarity = float(row["similarity"])
        if not math.isfinite(similarity):
            print("  유효하지 않은 유사도: 벡터 데이터를 확인하세요.")
            continue
        rank += 1
        candidates.append({**dict(row), "announcement_id": announcement_id})
        print(
            f"  {rank}위 후보 | 코사인 유사도 {similarity:.6f} | {row['notice_name']}"
        )
        print(
            f"    document_id={row['notice_document_id']} / version_id={row['notice_version_id']}"
        )
        print(
            f"    공고 전체 요약: {preview(row['notice_summary'], preview_length) or '(저장된 요약 없음)'}"
        )
    print(
        "\n위 결과는 다음 단계로 넘길 문서 후보입니다. 점수 임계값은 적용하지 않습니다."
    )
    return candidates


def hierarchical_compare(connection, document_id, args):
    whole = compare(
        connection,
        document_id,
        args.announcement_id,
        args.top_k,
        args.preview_length,
        getattr(args, "excluded_hashes", ()),
    )
    report = {
        "document_id": document_id,
        "announcement_id": args.announcement_id,
        "document_matches": whole,
        "page_matches": [],
        "paragraph_matches": [],
        "missing": [],
    }
    groups = {}
    for match in whole:
        groups.setdefault(match["uploaded_embedding_id"], []).append(match)
    if not groups:
        report["missing"].append("no_comparable_whole_document_vectors")
    for matches in groups.values():
        first = matches[0]
        params = {
            "company_version": first["version_id"],
            "model": first["embedding_model"],
            "dimensions": first["dimensions"],
            "top_k": args.top_k,
            "versions": list(dict.fromkeys(r["notice_version_id"] for r in matches)),
        }
        pages = connection.execute(PAGE_SQL, params).mappings().all()
        valid_pages = [
            dict(r)
            for r in pages
            if r["notice_version_id"] is not None
            and math.isfinite(float(r["similarity"]))
        ]
        if not valid_pages:
            report["missing"].append(f'no_comparable_page_vectors:{first["model_id"]}')
        for page in valid_pages:
            page.update(
                company_document_id=document_id,
                company_version_id=first["version_id"],
                model=first["embedding_model"],
                dimensions=first["dimensions"],
            )
            report["page_matches"].append(page)
            print(
                f"  [페이지 후보] B {page['company_page']}쪽 ↔ A {page['notice_page']}쪽 "
                f"cosine={page['similarity']:.6f}"
            )
            paragraphs = (
                connection.execute(
                    PARAGRAPH_SQL,
                    {
                        **params,
                        "company_page": page["company_page"],
                        "notice_version": page["notice_version_id"],
                        "notice_page": page["notice_page"],
                    },
                )
                .mappings()
                .all()
            )
            valid = [
                dict(r)
                for r in paragraphs
                if r["company_paragraph_id"] is not None
                and math.isfinite(float(r["similarity"]))
                and is_meaningful_paragraph(r["notice_content"], r["notice_input"])
                and is_meaningful_paragraph(r["company_content"], r["company_input"])
            ]
            if not valid:
                report["missing"].append(
                    f'no_comparable_paragraph_vectors:{page["notice_version_id"]}:{page["notice_page"]}'
                )
            notice_name = next(
                r["notice_name"]
                for r in matches
                if r["notice_version_id"] == page["notice_version_id"]
            )
            for paragraph in valid:
                paragraph.update(
                    company_document_id=document_id,
                    company_version_id=first["version_id"],
                    company_name=first["name"],
                    owner_id=first["owner_id"],
                    company_page=page["company_page"],
                    notice_name=notice_name,
                    notice_version_id=page["notice_version_id"],
                    notice_page=page["notice_page"],
                    document_score=next(
                        r["similarity"]
                        for r in matches
                        if r["notice_version_id"] == page["notice_version_id"]
                    ),
                    page_score=page["similarity"],
                    model=first["embedding_model"],
                )
            report["paragraph_matches"].extend(valid)
        print(
            f"  페이지 후보 {len(valid_pages)}개 / 누적 단락 근거 후보 {len(report['paragraph_matches'])}개"
        )
    return report


def evidence_groups(reports):
    """Keep owners separate; deduplicate the same paragraph found via several paths."""
    owners = {}
    for report in reports:
        for row in report["paragraph_matches"]:
            owner = owners.setdefault(str(row["owner_id"]), {})
            key = (str(row["notice_version_id"]), str(row["notice_paragraph_id"]))
            group = owner.setdefault(
                key,
                {
                    "notice_content": row["notice_content"],
                    "notice_name": row["notice_name"],
                    "notice_page": row["notice_page"],
                    "evidence": {},
                },
            )
            paragraph_id = str(row["company_paragraph_id"])
            previous = group["evidence"].get(paragraph_id)
            if previous is None or row["similarity"] > previous["similarity"]:
                group["evidence"][paragraph_id] = row
    return owners
