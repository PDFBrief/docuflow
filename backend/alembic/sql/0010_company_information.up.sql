
CREATE TABLE company_information_documents (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID NOT NULL, 
	preparation_id UUID NOT NULL, 
	announcement_id VARCHAR(64) NOT NULL, 
	version INTEGER NOT NULL, 
	status VARCHAR(24) DEFAULT 'queued' NOT NULL, 
	snapshot JSONB NOT NULL, 
	snapshot_hash VARCHAR(64) NOT NULL, 
	requirements JSONB DEFAULT '[]' NOT NULL, 
	missing_information JSONB DEFAULT '[]' NOT NULL, 
	diagnostics JSONB DEFAULT '{}' NOT NULL, 
	unit_count INTEGER DEFAULT '0' NOT NULL, 
	error_message TEXT, 
	locked_by VARCHAR(64), 
	lease_expires_at TIMESTAMP WITH TIME ZONE, 
	attempts INTEGER DEFAULT '0' NOT NULL, 
	finished_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_company_information_documents PRIMARY KEY (id), 
	CONSTRAINT uq_company_information_version UNIQUE (preparation_id, version), 
	CONSTRAINT uq_company_information_owner UNIQUE (id, owner_id), 
	CONSTRAINT fk_company_information_preparation_owner FOREIGN KEY(preparation_id, owner_id) REFERENCES preparations (id, owner_id) ON DELETE CASCADE, 
	CONSTRAINT ck_company_information_documents_status CHECK (status IN ('queued','running','ready','needs_review','failed','superseded')), 
	CONSTRAINT ck_company_information_documents_counts CHECK (version>0 AND unit_count>=0 AND attempts>=0), 
	CONSTRAINT fk_company_information_documents_announcement_id_announcements FOREIGN KEY(announcement_id) REFERENCES announcements (id) ON DELETE RESTRICT
)

;

CREATE INDEX ix_company_information_documents_owner_id ON company_information_documents (owner_id);

CREATE INDEX ix_company_information_documents_preparation_id ON company_information_documents (preparation_id);

CREATE UNIQUE INDEX uq_company_information_active ON company_information_documents (preparation_id) WHERE status IN ('queued','running');


CREATE TABLE company_information_units (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	document_id UUID NOT NULL, 
	owner_id UUID NOT NULL, 
	position INTEGER NOT NULL, 
	content TEXT NOT NULL, 
	context TEXT NOT NULL, 
	embedding_text TEXT NOT NULL, 
	input_hash VARCHAR(64) NOT NULL, 
	embedding_model VARCHAR(100) NOT NULL, 
	dimensions INTEGER NOT NULL, 
	embedding VECTOR NOT NULL, 
	source_refs JSONB NOT NULL, 
	requirement_links JSONB NOT NULL, 
	CONSTRAINT pk_company_information_units PRIMARY KEY (id), 
	CONSTRAINT fk_company_information_unit_owner FOREIGN KEY(document_id, owner_id) REFERENCES company_information_documents (id, owner_id) ON DELETE CASCADE, 
	CONSTRAINT uq_company_information_unit_position UNIQUE (document_id, position), 
	CONSTRAINT ck_company_information_units_vector CHECK (position>=0 AND dimensions BETWEEN 1 AND 16000 AND vector_dims(embedding)=dimensions), 
	CONSTRAINT ck_company_information_units_content CHECK (length(trim(content))>0 AND length(trim(embedding_text))>0)
)

;

CREATE INDEX ix_company_information_units_document_id ON company_information_units (document_id);
