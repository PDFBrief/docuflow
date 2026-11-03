CREATE TABLE embedding_vectors (
	embedding_id UUID NOT NULL, 
	dimensions INTEGER NOT NULL, 
	embedding VECTOR NOT NULL, 
	CONSTRAINT pk_embedding_vectors PRIMARY KEY (embedding_id), 
	CONSTRAINT fk_embedding_vectors_embedding_dimensions FOREIGN KEY(embedding_id, dimensions) REFERENCES embeddings (id, dimensions) ON DELETE CASCADE, 
	CONSTRAINT ck_embedding_vectors_vector_dimensions CHECK (vector_dims(embedding) = dimensions)
)

;
