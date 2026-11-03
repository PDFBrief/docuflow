CREATE TABLE announcement_embedding_jobs (
    announcement_id VARCHAR(64) NOT NULL,
    model_id VARCHAR(100) NOT NULL,
    content TEXT NOT NULL,
    content_hash VARCHAR(64) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    error_message TEXT,
    CONSTRAINT pk_announcement_embedding_jobs PRIMARY KEY (announcement_id, model_id),
    CONSTRAINT fk_announcement_embedding_jobs_announcement_id_announcements
        FOREIGN KEY (announcement_id) REFERENCES announcements(id) ON DELETE CASCADE,
    CONSTRAINT fk_announcement_embedding_jobs_model_id_embedding_models
        FOREIGN KEY (model_id) REFERENCES embedding_models(id) ON DELETE RESTRICT,
    CONSTRAINT ck_announcement_embedding_jobs_status
        CHECK (status IN ('queued', 'running', 'completed', 'failed')),
    CONSTRAINT ck_announcement_embedding_jobs_attempts CHECK (attempts BETWEEN 0 AND 3),
    CONSTRAINT ck_announcement_embedding_jobs_content_hash CHECK (content_hash ~ '^[0-9a-f]{64}$')
);
CREATE INDEX ix_announcement_embedding_jobs_ready
    ON announcement_embedding_jobs(status, available_at);
