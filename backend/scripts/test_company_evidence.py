"""Read-only retrieval experiment for a source-backed company information A.

No production DB writes, OCR, summaries, or application-form agent execution.
New raw chunks use the same Ollama embedding endpoint as document summaries.
Existing document/page vectors participate only with the same model and dimension.
Missing summary vectors are reported, never silently replaced by raw-text vectors.
"""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import sys
from uuid import UUID

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
from preview_overlap_chunks import chunk_page
from remote_docuflow import add_remote_arguments, connection_settings


def normalized(vector):
    if not vector or any(
        not isinstance(x, (float, int)) or not math.isfinite(x) for x in vector
    ):
        raise ValueError("Invalid/nonfinite vector.")
    norm = math.sqrt(sum(x * x for x in vector))
    if not norm:
        raise ValueError("Zero vector cannot be compared by cosine.")
    return [x / norm for x in vector]


def cosine(left, right):
    if len(left) != len(right):
        raise ValueError("Different dimensions cannot be compared.")
    a, b = normalized(left), normalized(right)
    return max(-1.0, min(1.0, sum(x * y for x, y in zip(a, b))))


def vector_value(value):
    return json.loads(value) if isinstance(value, str) else list(value)


def compatible(left, right):
    # Same dimension alone does NOT imply the same vector space.
    return left["model"] == right["model"] and len(left["vector"]) == len(
        right["vector"]
    )


def retrieve(query, candidates, k, threshold, unit_vectors=None):
    unit_vectors = unit_vectors or {}
    query_unit = unit_vectors.get(query["id"]) or normalized(query["vector"])
    groups = {}
    for candidate in candidates:
        if not compatible(query, candidate):
            continue
        candidate_unit = unit_vectors.get(candidate["id"]) or normalized(
            candidate["vector"]
        )
        score = max(
            -1.0, min(1.0, sum(x * y for x, y in zip(query_unit, candidate_unit)))
        )
        groups.setdefault(candidate["level"], []).append(
            {
                "target_id": candidate["id"],
                "score": score,
                "passes_experimental_threshold": score >= threshold,
            }
        )
    return {
        level: sorted(matches, key=lambda m: (-m["score"], m["target_id"]))[:k]
        for level, matches in groups.items()
    }


def inventory(connection):
    from sqlalchemy import text

    tables = {
        name: connection.scalar(
            text("SELECT to_regclass(:name) IS NOT NULL"), {"name": name}
        )
        for name in (
            "embeddings",
            "embedding_vectors",
            "embedding_models",
            "document_page_embeddings",
        )
    }
    documents = [dict(r) for r in connection.execute(text("""
        SELECT d.source_type, count(*) AS count FROM documents d
        WHERE d.deleted_at IS NULL GROUP BY d.source_type
    """)).mappings()]
    owners = [dict(r) for r in connection.execute(text("""
        SELECT d.owner_id, count(*) AS documents,
          count(*) FILTER (WHERE EXISTS (SELECT 1 FROM document_blocks b WHERE b.version_id=v.id AND b.content<>'')) AS with_text
        FROM documents d JOIN document_versions v ON v.document_id=d.id AND v.is_current
        WHERE d.source_type='user_upload' AND d.deleted_at IS NULL GROUP BY d.owner_id
    """)).mappings()]
    notices = [dict(r) for r in connection.execute(text("""
        SELECT d.announcement_id, v.id AS version_id, d.name,
          (SELECT count(*) FROM document_blocks b WHERE b.version_id=v.id AND b.content<>'') AS blocks
        FROM documents d JOIN document_versions v ON v.document_id=d.id AND v.is_current
        WHERE d.source_type='announcement' AND d.deleted_at IS NULL
        ORDER BY blocks DESC, d.announcement_id, d.name LIMIT 20
    """)).mappings()]
    counts = {
        name: (
            connection.scalar(text(f"SELECT count(*) FROM {name}")) if exists else None
        )
        for name, exists in tables.items()
        if name != "embedding_models"
    }
    return {
        "tables": tables,
        "vector_rows": counts,
        "documents": documents,
        "company_owners": owners,
        "announcement_examples": notices,
    }


def load_documents(connection, args):
    from sqlalchemy import text, bindparam

    query = """SELECT d.id AS document_id,d.name,d.owner_id,d.source_type,d.announcement_id,
                 v.id AS version_id,v.artifacts
               FROM documents d JOIN document_versions v ON v.document_id=d.id
               WHERE d.deleted_at IS NULL AND v.is_current AND """
    if args.announcement_version_id:
        statement = text(
            query + "d.source_type='announcement' AND v.id IN :ids"
        ).bindparams(bindparam("ids", expanding=True))
        notice = [
            dict(r)
            for r in connection.execute(
                statement, {"ids": args.announcement_version_id}
            ).mappings()
        ]
        if {r["version_id"] for r in notice} != set(args.announcement_version_id):
            raise ValueError(
                "Some announcement version IDs are missing, deleted, or not current announcement documents."
            )
    else:
        notice = [
            dict(r)
            for r in connection.execute(
                text(query + "d.source_type='announcement' AND d.announcement_id=:a"),
                {"a": args.announcement_id},
            ).mappings()
        ]
    company = []
    if args.owner_id:
        statement = query + "d.source_type='user_upload' AND d.owner_id=:owner"
        params = {"owner": args.owner_id}
        if args.company_version_id:
            statement += " AND v.id IN :ids"
            params["ids"] = args.company_version_id
        sql = text(statement)
        if args.company_version_id:
            sql = sql.bindparams(bindparam("ids", expanding=True))
        company = [dict(r) for r in connection.execute(sql, params).mappings()]
        if args.company_version_id and {r["version_id"] for r in company} != set(
            args.company_version_id
        ):
            raise ValueError(
                "Some company versions are not current uploads owned by the selected owner."
            )
    for side, docs in [("announcement", notice), ("company", company)]:
        for doc in docs:
            doc["side"] = side
            doc["blocks"] = [
                dict(r)
                for r in connection.execute(
                    text("""
                SELECT id,block_index,block_type,page_number,content,source_locator,table_data
                FROM document_blocks WHERE version_id=:v ORDER BY block_index
            """),
                    {"v": doc["version_id"]},
                ).mappings()
            ]
    # Explicit local files are company evidence, not persisted user uploads.
    for path in args.company_text:
        content = path.read_text(encoding="utf-8-sig")
        identifier = (
            "local-" + hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]
        )
        company.append(
            {
                "document_id": identifier,
                "version_id": identifier,
                "name": path.name,
                "owner_id": None,
                "source_type": "local_company_text",
                "side": "company",
                "announcement_id": None,
                "artifacts": {},
                "local_path": str(path.resolve()),
                "blocks": [
                    {
                        "id": identifier,
                        "block_index": 0,
                        "block_type": "paragraph",
                        "page_number": None,
                        "content": content,
                    }
                ],
            }
        )
    if not notice:
        raise ValueError("No selected announcement documents.")
    if not company:
        raise ValueError(
            "No company documents. Select --owner-id with extracted uploads, or supply --company-text UTF8_FILE."
        )
    return notice + company


def stored_vectors(connection, doc, tables):
    from sqlalchemy import text

    if doc["source_type"] == "local_company_text":
        return []
    rows = []
    if all(
        tables.get(t) for t in ("embeddings", "embedding_vectors", "embedding_models")
    ):
        for r in connection.execute(
            text("""
            SELECT m.model_name AS model,e.model_id,m.revision,x.embedding::text AS vector
            FROM embeddings e JOIN embedding_vectors x ON x.embedding_id=e.id
            JOIN embedding_models m ON m.id=e.model_id WHERE e.version_id=:v
        """),
            {"v": doc["version_id"]},
        ).mappings():
            rows.append(
                {
                    "level": "document",
                    "page": None,
                    "text": (doc["artifacts"] or {})
                    .get("summary_embedding", {})
                    .get("summary", ""),
                    **dict(r),
                }
            )
    if tables.get("document_page_embeddings"):
        for r in connection.execute(
            text("""
            SELECT page_number AS page,summary AS text,embedding_model AS model,
                   embedding::text AS vector FROM document_page_embeddings WHERE version_id=:v
        """),
            {"v": doc["version_id"]},
        ).mappings():
            rows.append({"level": "page", **dict(r)})
    return rows


def source_metadata(doc):
    return {
        key: doc.get(key)
        for key in (
            "document_id",
            "version_id",
            "name",
            "owner_id",
            "source_type",
            "announcement_id",
            "side",
            "local_path",
        )
    }


def select_test_pair(connection, args, tables):
    """Select an explicit experimental pair by stored document cosine, not counts.

    Keep one owner's corpus. Automatic selection is exploratory and is recorded;
    it does not mean that the announcement is appropriate for that company.
    """
    from sqlalchemy import text

    if not all(
        tables.get(t) for t in ("embeddings", "embedding_vectors", "embedding_models")
    ):
        raise ValueError(
            "Automatic test requires stored document vectors; choose sources explicitly instead."
        )
    owner_filter = " AND u.owner_id=:owner" if args.owner_id else ""
    row = (
        connection.execute(
            text("""
        SELECT u.owner_id, av.id AS announcement_version_id, a.name AS announcement_name,
               u.name AS company_name, m.model_name,
               1 - (ux.embedding <=> ax.embedding) AS score
        FROM documents u
        JOIN document_versions uv ON uv.document_id=u.id AND uv.is_current
        JOIN embeddings ue ON ue.version_id=uv.id
        JOIN embedding_vectors ux ON ux.embedding_id=ue.id
        JOIN embedding_models m ON m.id=ue.model_id
        JOIN embeddings ae ON ae.model_id=ue.model_id AND ae.dimensions=ue.dimensions
        JOIN embedding_vectors ax ON ax.embedding_id=ae.id
        JOIN document_versions av ON av.id=ae.version_id AND av.is_current
        JOIN documents a ON a.id=av.document_id
        WHERE u.source_type='user_upload' AND u.deleted_at IS NULL
          AND a.source_type='announcement' AND a.deleted_at IS NULL
          AND EXISTS (SELECT 1 FROM document_blocks b WHERE b.version_id=uv.id AND b.content<>'')
          AND EXISTS (SELECT 1 FROM document_blocks b WHERE b.version_id=av.id AND b.content<>'')
    """ + owner_filter + " ORDER BY score DESC NULLS LAST, av.id, uv.id LIMIT 1"),
            {"owner": args.owner_id} if args.owner_id else {},
        )
        .mappings()
        .first()
    )
    if not row or row["score"] is None:
        raise ValueError(
            "No comparable company/announcement document vectors with extracted text."
        )
    args.owner_id = row["owner_id"]
    args.announcement_version_id = [row["announcement_version_id"]]
    args.announcement_id = None
    if not args.embedding_model:
        args.embedding_model = row["model_name"]
    print(
        f'AUTO TEST: {row["company_name"]} <-> {row["announcement_name"]}; '
        f'existing document cosine={row["score"]:.4f}; model={row["model_name"]}',
        flush=True,
    )
    return dict(row)


def create_report(records, diagnostics, args):
    queries = []
    unit_vectors = {record["id"]: normalized(record["vector"]) for record in records}
    for record in records:
        candidates = [r for r in records if r["side"] != record["side"]]
        queries.append(
            {
                "query_id": record["id"],
                "query_side": record["side"],
                "query_level": record["level"],
                "matches_by_target_level": retrieve(
                    record, candidates, args.top_k, args.min_score, unit_vectors
                ),
            }
        )
    by_id = {r["id"]: r for r in records}
    sections, used = [], set()
    for query in queries:
        q = by_id[query["query_id"]]
        if q["side"] != "announcement" or q["level"] != "paragraph":
            continue
        evidence = []
        for match in query["matches_by_target_level"].get("paragraph", []):
            if not match["passes_experimental_threshold"]:
                continue
            company = by_id[match["target_id"]]
            evidence.append({"record_id": company["id"], "score": match["score"]})
            used.add(company["id"])
        sections.append(
            {
                "announcement_record_id": q["id"],
                "company_evidence": evidence,
                "status": (
                    "candidate_evidence_review_required"
                    if evidence
                    else "no_evidence_above_threshold"
                ),
            }
        )
    return {
        "configuration": {
            "model": args.model,
            "size_characters": args.size,
            "overlap_target_characters": args.overlap,
            "top_k_per_level": args.top_k,
            "experimental_min_score": args.min_score,
            "max_chunks_per_document": args.max_chunks,
        },
        "diagnostics": diagnostics,
        "notes": [
            "Scores are cosine similarity, not probabilities, eligibility, or proof.",
            "Document/page text is a stored LLM summary; A quotes company paragraph originals only.",
            "Matching model names/dimensions are required; historical weight digests are unavailable.",
            "Missing summary layers are skipped and reported. No DB vectors are created.",
            "Related paragraphs may contradict or fail to satisfy announcement requirements; human review is required.",
        ],
        "records": records,
        "cross_similarity": queries,
        "company_A_sections": sections,
        "company_paragraphs_not_selected": [
            r["id"]
            for r in records
            if r["side"] == "company"
            and r["level"] == "paragraph"
            and r["id"] not in used
        ],
    }


def write_report(report, output):
    output.mkdir(parents=True, exist_ok=True)
    (output / "similarity.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    by_id = {r["id"]: r for r in report["records"]}
    lines = [
        "# 회사정보 A — 공고별 회사 원문 근거 초안",
        "자동 검토용 근거 모음입니다. 회사 사실의 최종 통합·자격 판정·신청서 초안이 아닙니다.",
        "유사도는 확률이 아닙니다. 공고 문장은 요구사항 참고이며 회사 사실로 사용하지 않습니다.",
    ]
    for i, section in enumerate(report["company_A_sections"], 1):
        q = by_id[section["announcement_record_id"]]
        lines += [
            f"\n## {i}. 공고 관련 내용",
            f'출처: {q["name"]} / 버전 {q["version_id"]} / 저장 페이지 {q["page"]} / {q["id"]}',
            "\n공고 원문:",
            "    " + q["raw_content"].replace("\n", "\n    "),
        ]
        if not section["company_evidence"]:
            lines.append("\n기준 이상 회사 근거 없음 — 회사 사실을 채우지 않음.")
        for evidence in section["company_evidence"]:
            r = by_id[evidence["record_id"]]
            lines += [
                f'\n### 회사 원문 후보 (cosine={evidence["score"]:.4f})',
                f'출처: {r["name"]} / 버전 {r["version_id"]} / 저장 페이지 {r["page"]} / {r["id"]}',
                f'블록: {[b["block_index"] for b in r["source_blocks"]]}',
                "    " + r["raw_content"].replace("\n", "\n    "),
            ]
    lines += [
        "\n## 실행 진단",
        "```json",
        json.dumps(report["diagnostics"], ensure_ascii=False, indent=2, default=str),
        "```",
    ]
    (output / "company_A_evidence.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    matches = [
        "# 공고 ↔ 회사 문서 코사인 유사도",
        "문서 전체·페이지는 저장된 요약 벡터이며, 단락은 이번에 생성한 원문 벡터입니다.",
        "층별 순위를 따로 표시합니다. 모델이 다르면 비교하지 않습니다. 점수는 자격 충족 여부가 아닙니다.",
    ]
    for query in report["cross_similarity"]:
        q = by_id[query["query_id"]]
        matches += [
            f'\n## {q["side"]} / {q["name"]} / {q["level"]} / 페이지 {q["page"]}',
            f'질의 ID: {q["id"]}',
            "    " + q["text"][:600].replace("\n", "\n    "),
        ]
        for level, hits in query["matches_by_target_level"].items():
            matches.append(f"\n대상 {level}:")
            for hit in hits:
                target = by_id[hit["target_id"]]
                matches.append(
                    f'- {hit["score"]:.4f} / {target["name"]} / 페이지 {target["page"]} / '
                    f'{target["id"]} / 기준 통과: {hit["passes_experimental_threshold"]}'
                )
    (output / "similarity.md").write_text("\n".join(matches) + "\n", encoding="utf-8")


def self_test():
    from types import SimpleNamespace

    assert abs(cosine([1, 0], [1, 0]) - 1) < 1e-9
    assert cosine([1, 0], [0, 1]) == 0
    assert cosine([1, 0], [-1, 0]) == -1
    for a, b in [([0, 0], [1, 0]), ([1], [1, 0]), ([float("nan")], [1])]:
        try:
            cosine(a, b)
        except ValueError:
            pass
        else:
            raise AssertionError("Invalid comparison accepted.")

    def record(id, side, vector, model="test", level="paragraph"):
        return dict(id=id, side=side, vector=vector, model=model, level=level)

    q = record("notice", "announcement", [1, 0])
    company = record("company", "company", [1, 0])
    wrong = record("wrong-model", "company", [1, 0], model="different")
    irrelevant = record("irrelevant", "company", [0, 1])
    args = SimpleNamespace(
        model="test", size=500, overlap=75, top_k=3, min_score=0.5, max_chunks=0
    )
    report = create_report([q, company, wrong, irrelevant], {}, args)
    evidence = report["company_A_sections"][0]["company_evidence"]
    assert [x["record_id"] for x in evidence] == ["company"]
    assert all(
        x["target_id"] != "wrong-model"
        for x in report["cross_similarity"][0]["matches_by_target_level"]["paragraph"]
    )
    assert not create_report([q, irrelevant], {}, args)["company_A_sections"][0][
        "company_evidence"
    ]
    # Verify all three retrieval levels and report serialization using explicit fixtures.
    import tempfile

    q.update(
        name="테스트 공고",
        version_id="fixture-notice",
        page=1,
        text="테스트 공고 원문",
        raw_content="테스트 공고 원문",
        source_blocks=[],
    )
    company.update(
        name="테스트 회사",
        version_id="fixture-company",
        page=1,
        text="테스트 회사 원문",
        raw_content="테스트 회사 원문",
        source_blocks=[{"block_index": 0}],
    )
    page = {
        **company,
        "id": "company-page",
        "level": "page",
        "text": "테스트 페이지 요약",
    }
    document = {
        **company,
        "id": "company-document",
        "level": "document",
        "text": "테스트 문서 요약",
    }
    wrong.update(name="다른 모델 테스트 자료", page=1, text="비교 제외 테스트 원문")
    report = create_report([q, company, page, document, wrong], {}, args)
    assert set(report["cross_similarity"][0]["matches_by_target_level"]) == {
        "document",
        "page",
        "paragraph",
    }
    assert [
        e["record_id"] for e in report["company_A_sections"][0]["company_evidence"]
    ] == ["company"]
    with tempfile.TemporaryDirectory(prefix="company-evidence-self-test-") as folder:
        write_report(report, Path(folder))
        assert json.loads(
            (Path(folder) / "similarity.json").read_text(encoding="utf-8")
        )["company_A_sections"]
        assert "테스트 회사 원문" in (Path(folder) / "company_A_evidence.md").read_text(
            encoding="utf-8"
        )
    print(
        "PASS: real cosine arithmetic, invalid vectors, model isolation, threshold, company-only evidence."
    )
    print(
        "PASS: three retrieval levels and JSON/Markdown reports (synthetic fixtures, not quality validation)."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="List available sources/vectors without model requests.",
    )
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument(
        "--auto-test",
        action="store_true",
        help="Select a company/announcement pair using existing document cosine, then run embedding and retrieval.",
    )
    parser.add_argument(
        "--embedding-model",
        help="Embedding model name; auto-test defaults to the selected stored vector model.",
    )
    parser.add_argument("--announcement-id")
    parser.add_argument(
        "--announcement-version-id", type=UUID, action="append", default=[]
    )
    parser.add_argument("--owner-id", type=UUID)
    parser.add_argument("--company-version-id", type=UUID, action="append", default=[])
    parser.add_argument(
        "--company-text",
        type=Path,
        action="append",
        default=[],
        help="Explicit local UTF-8 company evidence (optional fallback).",
    )
    parser.add_argument("--size", type=int, default=1000)
    parser.add_argument("--overlap", type=int, default=150)
    parser.add_argument("--top-k", type=int, default=3)
    parser.add_argument(
        "--min-score",
        type=float,
        default=0.5,
        help="Experimental threshold, not a calibrated eligibility score.",
    )
    parser.add_argument(
        "--max-chunks",
        type=int,
        default=0,
        help="Per document; 0 means all. Positive values produce a partial test.",
    )
    parser.add_argument("--output", type=Path)
    add_remote_arguments(parser)
    args = parser.parse_args()
    if args.output is None:
        args.output = BACKEND / "storage/company-evidence-test"
        if args.remote_docuflow:
            args.output /= "remote-docuflow"
    if args.self_test:
        self_test()
        from remote_docuflow import self_test as test_remote_connection

        test_remote_connection()
        return
    if (
        not 0 <= args.overlap < args.size
        or args.top_k < 1
        or not -1 <= args.min_score <= 1
        or args.max_chunks < 0
    ):
        parser.error("Invalid size, overlap, top-k, threshold, or chunk limit.")
    if not args.inspect:
        if args.auto_test and (
            args.announcement_id
            or args.announcement_version_id
            or args.company_text
            or args.company_version_id
        ):
            parser.error(
                "--auto-test accepts optional --owner-id but cannot combine with explicit document selections."
            )
        if not args.auto_test and bool(args.announcement_id) == bool(
            args.announcement_version_id
        ):
            parser.error(
                "Select exactly one of --announcement-id or --announcement-version-id."
            )
        if args.company_version_id and not args.owner_id:
            parser.error("--company-version-id requires --owner-id.")
    with connection_settings(args):
        run(args)


def run(args):
    from sqlalchemy import create_engine, text
    from app.core.config import get_database_url

    engine = create_engine(
        get_database_url(), connect_args={"connect_timeout": 8}, hide_parameters=True
    )
    try:
        with engine.connect() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            available = inventory(connection)
            available["connection"] = {
                "mode": "ssh_remote" if args.remote_docuflow else "configured_database",
                "database": connection.scalar(text("SELECT current_database()")),
                "ssh_host": args.ssh_host if args.remote_docuflow else None,
                "remote_db_host": args.remote_db_host if args.remote_docuflow else None,
            }
            args.output.mkdir(parents=True, exist_ok=True)
            (args.output / "inventory.json").write_text(
                json.dumps(available, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
            if args.inspect:
                print(json.dumps(available, ensure_ascii=False, indent=2, default=str))
                return
            auto_selection = (
                select_test_pair(connection, args, available["tables"])
                if args.auto_test
                else None
            )
            docs = load_documents(connection, args)
            for doc in docs:
                doc["existing"] = stored_vectors(connection, doc, available["tables"])
    finally:
        engine.dispose()
    # Release DB connection before potentially slow model requests.
    from app.services.summary_embedding import embed_summary

    if args.embedding_model:
        os.environ["SUMMARY_EMBEDDING_MODEL"] = args.embedding_model
    args.model = os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest")
    records, diagnostics = [], {
        "connection_mode": (
            "ssh_remote" if args.remote_docuflow else "configured_database"
        ),
        "inventory": available,
        "missing_or_excluded": [],
        "documents": [],
        "partial": False,
    }
    diagnostics["automatic_exploratory_selection"] = auto_selection
    cache_dir = args.output / "embedding-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    dimension = None
    for doc in docs:
        pages = {}
        for block in doc["blocks"]:
            pages.setdefault(block["page_number"], []).append(block)
        selected = []
        for page, blocks in pages.items():
            for chunk in chunk_page(blocks, args.size, args.overlap)["chunks"]:
                selected.append((page, chunk))
        if args.max_chunks and len(selected) > args.max_chunks:
            selected = selected[: args.max_chunks]
            diagnostics["partial"] = True
        diagnostics["documents"].append(
            {
                **source_metadata(doc),
                "selected_chunks": len(selected),
                "empty_blocks": sum(
                    not (b["content"] or "").strip() for b in doc["blocks"]
                ),
            }
        )
        for index, (page, chunk) in enumerate(selected):
            print(
                f'Embedding {doc["side"]}: {doc["name"]} {index+1}/{len(selected)}',
                flush=True,
            )
            payload = chunk["embedding_text"]
            digest = hashlib.sha256((args.model + "\0" + payload).encode()).hexdigest()
            cache_path = cache_dir / f"{digest}.json"
            result = (
                json.loads(cache_path.read_text(encoding="utf-8"))
                if cache_path.exists()
                else embed_summary(payload)
            )
            if result["model"] != args.model:
                raise ValueError(
                    "Embedding server model name differs from requested model; comparison stopped."
                )
            normalized(result["embedding"])
            if dimension is None:
                dimension = len(result["embedding"])
            if len(result["embedding"]) != dimension:
                raise ValueError("Embedding model dimension changed during run.")
            cache_path.write_text(json.dumps(result), encoding="utf-8")
            records.append(
                {
                    **source_metadata(doc),
                    "id": f'{doc["version_id"]}:paragraph:{page}:{index}',
                    "level": "paragraph",
                    "page": page,
                    "model": args.model,
                    "vector": result["embedding"],
                    "text": payload,
                    "raw_content": chunk["content"],
                    "source_blocks": chunk["source_blocks"],
                    "context_sources": chunk["context_sources"],
                    "review_flags": chunk["review_flags"],
                }
            )
    if not all(
        any(r["side"] == side and r["level"] == "paragraph" for r in records)
        for side in ("announcement", "company")
    ):
        raise ValueError("Both sides need nonempty extracted paragraph text.")
    for doc in docs:
        accepted = set()
        for index, stored in enumerate(doc["existing"]):
            vector = vector_value(stored["vector"])
            if stored["model"] != args.model or len(vector) != dimension:
                diagnostics["missing_or_excluded"].append(
                    {
                        "version_id": doc["version_id"],
                        "level": stored["level"],
                        "reason": "model_or_dimension_mismatch",
                        "model": stored["model"],
                    }
                )
                continue
            normalized(vector)
            accepted.add(stored["level"])
            records.append(
                {
                    **source_metadata(doc),
                    **stored,
                    "id": f'{doc["version_id"]}:{stored["level"]}:{index}',
                    "vector": vector,
                }
            )
        for level in ("document", "page"):
            if level not in accepted:
                diagnostics["missing_or_excluded"].append(
                    {
                        "version_id": doc["version_id"],
                        "level": level,
                        "reason": "no_compatible_stored_vector",
                    }
                )
    report = create_report(records, diagnostics, args)
    write_report(report, args.output)
    by_id = {r["id"]: r for r in records}
    shown = 0
    print("\nParagraph -> stored document/page similarity examples:", flush=True)
    for query in report["cross_similarity"]:
        if query["query_level"] != "paragraph":
            continue
        q = by_id[query["query_id"]]
        for level in ("document", "page"):
            for hit in query["matches_by_target_level"].get(level, [])[:1]:
                target = by_id[hit["target_id"]]
                print(
                    f'{q["side"]} {q["name"]} page={q["page"]} -> '
                    f'{target["name"]} ({level}, page={target["page"]}) cosine={hit["score"]:.4f}',
                    flush=True,
                )
                shown += 1
        if shown >= 10:
            break
    print(f'Records: {len(records)}; partial: {diagnostics["partial"]}')
    print(f"Results: {args.output.resolve()} / similarity.json / company_A_evidence.md")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as error:
        print(f"Test stopped: {error}", file=sys.stderr)
        sys.exit(1)
