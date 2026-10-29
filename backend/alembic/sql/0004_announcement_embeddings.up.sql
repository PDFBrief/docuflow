-- Requires pgvector (0002_vectors) and an entry in embedding_models.
-- One current embedding per announcement and model. Re-embed when content_hash changes.
CREATE TABLE announcement_embeddings (
    id UUID NOT NULL DEFAULT gen_random_uuid(),
    announcement_id VARCHAR(64) NOT NULL,
    model_id VARCHAR(100) NOT NULL,
    dimensions INTEGER NOT NULL,
    content TEXT NOT NULL,
    content_hash VARCHAR(64) NOT NULL,
    embedding VECTOR NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    CONSTRAINT pk_announcement_embeddings PRIMARY KEY (id),
    CONSTRAINT uq_announcement_embeddings_announcement_model UNIQUE (announcement_id, model_id),
    CONSTRAINT fk_announcement_embeddings_announcement FOREIGN KEY (announcement_id)
        REFERENCES announcements (id) ON DELETE CASCADE,
    CONSTRAINT fk_announcement_embeddings_model_dimensions FOREIGN KEY (model_id, dimensions)
        REFERENCES embedding_models (id, dimensions) ON DELETE RESTRICT,
    CONSTRAINT ck_announcement_embeddings_content_not_empty CHECK (length(trim(content)) > 0),
    CONSTRAINT ck_announcement_embeddings_content_hash CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_announcement_embeddings_vector_dimensions CHECK (vector_dims(embedding) = dimensions)
);

CREATE INDEX ix_announcement_embeddings_model_id ON announcement_embeddings (model_id);

COMMENT ON TABLE announcement_embeddings IS '공고 API의 제목·설명·지원 대상 등을 결합한 검색용 텍스트와 임베딩. 첨부 문서 임베딩과 별도 관리.';
COMMENT ON COLUMN announcement_embeddings.content_hash IS '실제 임베딩한 content의 SHA-256. 변경 시 벡터와 함께 갱신.';
COMMENT ON COLUMN announcement_embeddings.created_at IS '현재 벡터 생성 시각. 재임베딩 시 함께 갱신.';
-- Add a dimension- and model-specific vector index after choosing the model.
