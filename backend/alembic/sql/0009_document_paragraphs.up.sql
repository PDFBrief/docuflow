CREATE TABLE document_paragraphs (
 id UUID PRIMARY KEY,
 version_id UUID NOT NULL REFERENCES document_versions(id) ON DELETE CASCADE,
 paragraph_index INTEGER NOT NULL,
 page_number INTEGER,
 content TEXT NOT NULL,
 embedding_text TEXT NOT NULL,
 input_hash VARCHAR(64) NOT NULL,
 chunking_signature VARCHAR(64) NOT NULL,
 context_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
 CONSTRAINT uq_document_paragraphs_version_index UNIQUE(version_id, paragraph_index),
 CONSTRAINT uq_document_paragraphs_id_version UNIQUE(id, version_id),
 CONSTRAINT ck_document_paragraphs_position CHECK(paragraph_index >= 0 AND (page_number IS NULL OR page_number > 0)),
 CONSTRAINT ck_document_paragraphs_nonempty CHECK(length(trim(content)) > 0 AND length(trim(embedding_text)) > 0)
);
CREATE INDEX ix_document_paragraphs_version_id ON document_paragraphs(version_id);
CREATE TABLE document_paragraph_blocks (
 paragraph_id UUID NOT NULL,
 block_id UUID NOT NULL,
 version_id UUID NOT NULL,
 source_order INTEGER NOT NULL,
 source_start INTEGER NOT NULL,
 source_end INTEGER NOT NULL,
 source_role VARCHAR(16) NOT NULL,
 PRIMARY KEY(paragraph_id, block_id, source_order),
 CONSTRAINT fk_paragraph_blocks_paragraph_version FOREIGN KEY(paragraph_id, version_id) REFERENCES document_paragraphs(id, version_id) ON DELETE CASCADE,
 CONSTRAINT fk_paragraph_blocks_block_version FOREIGN KEY(block_id, version_id) REFERENCES document_blocks(id, version_id) ON DELETE CASCADE,
 CONSTRAINT ck_document_paragraph_blocks_source_range CHECK(source_order >= 0 AND source_start >= 0 AND source_end > source_start),
 CONSTRAINT ck_document_paragraph_blocks_source_role CHECK(source_role IN ('content','context'))
);
CREATE TABLE document_paragraph_embeddings (
 paragraph_id UUID NOT NULL,
 model_id VARCHAR(100) NOT NULL,
 dimensions INTEGER NOT NULL,
 input_hash VARCHAR(64) NOT NULL,
 embedding VECTOR NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 PRIMARY KEY(paragraph_id, model_id),
 CONSTRAINT fk_paragraph_embeddings_paragraph FOREIGN KEY(paragraph_id) REFERENCES document_paragraphs(id) ON DELETE CASCADE,
 CONSTRAINT fk_paragraph_embeddings_model_dimensions FOREIGN KEY(model_id, dimensions) REFERENCES embedding_models(id, dimensions) ON DELETE RESTRICT,
 CONSTRAINT ck_document_paragraph_embeddings_vector_dimensions CHECK(dimensions BETWEEN 1 AND 16000 AND vector_dims(embedding) = dimensions)
);
