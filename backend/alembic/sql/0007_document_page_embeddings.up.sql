-- pgvector is installed by the preceding 0002_vectors migration.
-- IF NOT EXISTS also supports installations that used --create-table first.
CREATE TABLE IF NOT EXISTS document_page_embeddings (
    version_id UUID NOT NULL,
    page_number INTEGER NOT NULL,
    page_text TEXT NOT NULL,
    content_hash VARCHAR(64) NOT NULL,
    summary TEXT NOT NULL,
    summary_model VARCHAR(128) NOT NULL,
    embedding_model VARCHAR(128) NOT NULL,
    dimensions INTEGER NOT NULL,
    embedding vector NOT NULL,
    summary_seconds DOUBLE PRECISION NOT NULL,
    embedding_seconds DOUBLE PRECISION NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT pk_document_page_embeddings
        PRIMARY KEY (version_id, page_number),
    CONSTRAINT fk_document_page_embeddings_version
        FOREIGN KEY (version_id) REFERENCES document_versions(id) ON DELETE CASCADE,
    CONSTRAINT ck_document_page_embeddings_page_number_positive
        CHECK (page_number > 0),
    CONSTRAINT ck_document_page_embeddings_page_text_not_empty
        CHECK (length(trim(page_text)) > 0),
    CONSTRAINT ck_document_page_embeddings_summary_not_empty
        CHECK (length(trim(summary)) > 0),
    CONSTRAINT ck_document_page_embeddings_content_hash
        CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_document_page_embeddings_dimensions
        CHECK (dimensions BETWEEN 1 AND 16000),
    CONSTRAINT ck_document_page_embeddings_vector_dimensions
        CHECK (vector_dims(embedding) = dimensions),
    CONSTRAINT ck_document_page_embeddings_durations
        CHECK (summary_seconds >= 0 AND embedding_seconds >= 0)
);

COMMENT ON TABLE document_page_embeddings IS
    '문서 버전·페이지를 복합 기본키로 식별하는 페이지별 LLM 요약 임베딩. document_blocks 원문을 block_index 순서로 결합해 요약한 결과를 저장.';
