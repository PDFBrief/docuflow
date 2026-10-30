-- Destructive migration: old chunk-level embedding metadata and vectors are
-- intentionally removed because they cannot be safely mapped to one version
-- summary without re-running the embedding pipeline.
DELETE FROM embedding_vectors;
DELETE FROM embeddings;

ALTER TABLE embeddings DROP CONSTRAINT IF EXISTS uq_embeddings_chunk_model;
ALTER TABLE embeddings DROP CONSTRAINT IF EXISTS fk_embeddings_chunk_id_chunks;
ALTER TABLE embeddings DROP COLUMN IF EXISTS chunk_id;
ALTER TABLE embeddings ADD COLUMN version_id UUID NOT NULL;
ALTER TABLE embeddings
    ADD CONSTRAINT fk_embeddings_version_id_document_versions
    FOREIGN KEY (version_id) REFERENCES document_versions(id) ON DELETE CASCADE;
ALTER TABLE embeddings
    ADD CONSTRAINT uq_embeddings_version_model UNIQUE (version_id, model_id);

COMMENT ON TABLE embeddings IS '문서 버전별 요약 임베딩 메타데이터. 실제 벡터 값은 embedding_vectors에 저장.';
COMMENT ON COLUMN embeddings.version_id IS '요약문과 임베딩이 생성된 문서 버전.';
