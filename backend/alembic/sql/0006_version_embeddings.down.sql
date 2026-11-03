-- Downgrade clears version-level vectors; the old chunk_id association cannot
-- be reconstructed automatically.
DELETE FROM embedding_vectors;
DELETE FROM embeddings;

ALTER TABLE embeddings DROP CONSTRAINT IF EXISTS uq_embeddings_version_model;
ALTER TABLE embeddings DROP CONSTRAINT IF EXISTS fk_embeddings_version_id_document_versions;
ALTER TABLE embeddings DROP COLUMN IF EXISTS version_id;
ALTER TABLE embeddings ADD COLUMN chunk_id UUID NOT NULL;
ALTER TABLE embeddings
    ADD CONSTRAINT fk_embeddings_chunk_id_chunks
    FOREIGN KEY (chunk_id) REFERENCES chunks(id) ON DELETE CASCADE;
ALTER TABLE embeddings
    ADD CONSTRAINT uq_embeddings_chunk_model UNIQUE (chunk_id, model_id);
