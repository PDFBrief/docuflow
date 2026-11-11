CREATE TABLE announcements (
	id VARCHAR(64) NOT NULL, 
	title TEXT NOT NULL, 
	agency TEXT DEFAULT '' NOT NULL, 
	executing_agency TEXT DEFAULT '' NOT NULL, 
	category VARCHAR(32) DEFAULT '기타' NOT NULL, 
	regions TEXT[] DEFAULT '{}'::text[] NOT NULL, 
	target TEXT DEFAULT '' NOT NULL, 
	application_period TEXT DEFAULT '' NOT NULL, 
	apply_start DATE, 
	apply_end DATE, 
	description TEXT DEFAULT '' NOT NULL, 
	source_url TEXT DEFAULT '' NOT NULL, 
	application_url TEXT DEFAULT '' NOT NULL, 
	views BIGINT DEFAULT '0' NOT NULL, 
	source_created_at TIMESTAMP WITH TIME ZONE, 
	source_updated_at TIMESTAMP WITH TIME ZONE, 
	last_fetched_at TIMESTAMP WITH TIME ZONE, 
	payload_hash VARCHAR(64), 
	raw_payload JSONB DEFAULT '{}'::jsonb NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_announcements PRIMARY KEY (id), 
	CONSTRAINT ck_announcements_valid_period CHECK (apply_start IS NULL OR apply_end IS NULL OR apply_start <= apply_end), 
	CONSTRAINT ck_announcements_views_nonnegative CHECK (views >= 0)
);

COMMENT ON TABLE announcements IS '사용자와 독립적으로 수집하는 지원공고 및 원문 메타데이터.';

CREATE INDEX ix_announcements_apply_end ON announcements (apply_end);

CREATE INDEX ix_announcements_category ON announcements (category);

CREATE INDEX ix_announcements_regions_gin ON announcements USING gin (regions);

CREATE TABLE embedding_models (
	id VARCHAR(100) NOT NULL, 
	model_name TEXT NOT NULL, 
	revision VARCHAR(128) NOT NULL, 
	dimensions INTEGER NOT NULL, 
	distance_metric VARCHAR(16) DEFAULT 'cosine' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_embedding_models PRIMARY KEY (id), 
	CONSTRAINT uq_embedding_models_id_dimensions UNIQUE (id, dimensions), 
	CONSTRAINT uq_embedding_models_name_revision UNIQUE (model_name, revision), 
	CONSTRAINT ck_embedding_models_dimensions CHECK (dimensions BETWEEN 1 AND 16000), 
	CONSTRAINT ck_embedding_models_distance CHECK (distance_metric IN ('cosine','l2','inner_product'))
);

COMMENT ON TABLE embedding_models IS '모델·리비전·벡터 차원. 구체적 모델 선택은 미확정.';

CREATE TABLE users (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	username VARCHAR(64) NOT NULL, 
	password_hash TEXT NOT NULL, 
	is_active BOOLEAN DEFAULT true NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_users PRIMARY KEY (id), 
	CONSTRAINT ck_users_username_not_empty CHECK (length(trim(username)) > 0), 
	CONSTRAINT ck_users_password_hash_not_empty CHECK (length(password_hash) > 0)
);

COMMENT ON TABLE users IS '로그인 사용자. 비밀번호 원문 대신 해시만 저장.';

CREATE UNIQUE INDEX uq_users_username_lower ON users (lower(username));

CREATE TABLE document_categories (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	description TEXT DEFAULT '' NOT NULL, 
	priority INTEGER DEFAULT '0' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_document_categories PRIMARY KEY (id), 
	CONSTRAINT uq_categories_owner_name UNIQUE (owner_id, name), 
	CONSTRAINT uq_categories_id_owner UNIQUE (id, owner_id), 
	CONSTRAINT ck_document_categories_priority_nonnegative CHECK (priority >= 0), 
	CONSTRAINT fk_document_categories_owner_id_users FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE CASCADE
);

COMMENT ON TABLE document_categories IS '사용자 정의 분류명·설명·우선순위.';

CREATE TABLE folders (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID NOT NULL, 
	parent_id UUID, 
	name VARCHAR(255) NOT NULL, 
	is_shared BOOLEAN DEFAULT false NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_folders PRIMARY KEY (id), 
	CONSTRAINT uq_folders_id_owner UNIQUE (id, owner_id), 
	CONSTRAINT fk_folders_parent_owner FOREIGN KEY(parent_id, owner_id) REFERENCES folders (id, owner_id) ON DELETE CASCADE, 
	CONSTRAINT uq_folders_parent_name UNIQUE (parent_id, name), 
	CONSTRAINT ck_folders_not_own_parent CHECK (id <> parent_id), 
	CONSTRAINT ck_folders_name_not_empty CHECK (length(trim(name)) > 0), 
	CONSTRAINT ck_folders_sharing_on_root_only CHECK (parent_id IS NULL OR is_shared = false), 
	CONSTRAINT fk_folders_owner_id_users FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE CASCADE
);

COMMENT ON TABLE folders IS '개인 루트와 하위 폴더. 루트의 공유 설정을 하위 자료가 상속.';

CREATE INDEX ix_folders_owner_id ON folders (owner_id);

CREATE UNIQUE INDEX uq_folders_owner_root ON folders (owner_id) WHERE parent_id IS NULL;

CREATE TABLE sessions (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	user_id UUID NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	revoked_at TIMESTAMP WITH TIME ZONE, 
	CONSTRAINT pk_sessions PRIMARY KEY (id), 
	CONSTRAINT ck_sessions_valid_expiration CHECK (expires_at > created_at), 
	CONSTRAINT ck_sessions_token_hash_sha256 CHECK (token_hash ~ '^[0-9a-f]{64}$'), 
	CONSTRAINT fk_sessions_user_id_users FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE, 
	CONSTRAINT uq_sessions_token_hash UNIQUE (token_hash)
);

COMMENT ON TABLE sessions IS '만료·폐기 가능한 로그인 세션. 토큰 원문은 저장하지 않음.';

CREATE INDEX ix_sessions_expires_at ON sessions (expires_at);

CREATE INDEX ix_sessions_user_id ON sessions (user_id);

CREATE TABLE preparations (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID NOT NULL, 
	announcement_id VARCHAR(64) NOT NULL, 
	folder_id UUID NOT NULL, 
	status VARCHAR(20) DEFAULT 'preparing' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_preparations PRIMARY KEY (id), 
	CONSTRAINT uq_preparations_owner_announcement UNIQUE (owner_id, announcement_id), 
	CONSTRAINT uq_preparations_id_owner UNIQUE (id, owner_id), 
	CONSTRAINT uq_preparations_folder UNIQUE (folder_id), 
	CONSTRAINT fk_preparations_folder_owner FOREIGN KEY(folder_id, owner_id) REFERENCES folders (id, owner_id) ON DELETE CASCADE, 
	CONSTRAINT ck_preparations_status CHECK (status IN ('preparing','ready','archived')), 
	CONSTRAINT fk_preparations_owner_id_users FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE CASCADE, 
	CONSTRAINT fk_preparations_announcement_id_announcements FOREIGN KEY(announcement_id) REFERENCES announcements (id) ON DELETE RESTRICT
);

COMMENT ON TABLE preparations IS '사용자가 담은 공고별 준비 공간. 파일 존재 여부와 담기 상태를 분리.';

CREATE INDEX ix_preparations_announcement_id ON preparations (announcement_id);

CREATE TABLE documents (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID, 
	folder_id UUID, 
	preparation_id UUID, 
	announcement_id VARCHAR(64), 
	category_id UUID, 
	parent_document_id UUID, 
	source_type VARCHAR(24) NOT NULL, 
	name TEXT NOT NULL, 
	relative_path TEXT NOT NULL, 
	source_url TEXT, 
	deleted_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_documents PRIMARY KEY (id), 
	CONSTRAINT uq_documents_id_owner UNIQUE (id, owner_id), 
	CONSTRAINT fk_documents_parent_owner FOREIGN KEY(parent_document_id, owner_id) REFERENCES documents (id, owner_id) ON DELETE CASCADE, 
	CONSTRAINT ck_documents_not_own_parent CHECK (id <> parent_document_id), 
	CONSTRAINT fk_documents_folder_owner FOREIGN KEY(folder_id, owner_id) REFERENCES folders (id, owner_id) ON DELETE CASCADE, 
	CONSTRAINT fk_documents_preparation_owner FOREIGN KEY(preparation_id, owner_id) REFERENCES preparations (id, owner_id) ON DELETE CASCADE, 
	CONSTRAINT fk_documents_category_owner FOREIGN KEY(category_id, owner_id) REFERENCES document_categories (id, owner_id) ON DELETE RESTRICT, 
	CONSTRAINT ck_documents_source_ownership CHECK ((source_type = 'announcement' AND owner_id IS NULL AND folder_id IS NULL AND preparation_id IS NULL AND announcement_id IS NOT NULL) OR (source_type IN ('user_upload','generated') AND owner_id IS NOT NULL AND folder_id IS NOT NULL AND announcement_id IS NULL)), 
	CONSTRAINT ck_documents_names_not_empty CHECK (length(trim(name)) > 0 AND length(trim(relative_path)) > 0), 
	CONSTRAINT ck_documents_relative_path CHECK (relative_path !~ '(^|/)\.\.(/|$)' AND left(relative_path, 1) <> '/'), 
	CONSTRAINT fk_documents_owner_id_users FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE CASCADE, 
	CONSTRAINT fk_documents_announcement_id_announcements FOREIGN KEY(announcement_id) REFERENCES announcements (id) ON DELETE CASCADE
);

COMMENT ON TABLE documents IS '공식 첨부와 개인 업로드의 소유권 분리. ZIP 원본·하위 파일·폴더 경로 보관.';

CREATE INDEX ix_documents_announcement_id ON documents (announcement_id);

CREATE INDEX ix_documents_owner_id ON documents (owner_id);

CREATE INDEX ix_documents_preparation_id ON documents (preparation_id);

CREATE TABLE document_versions (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	document_id UUID NOT NULL, 
	version_number INTEGER NOT NULL, 
	sha256 VARCHAR(64) NOT NULL, 
	storage_key TEXT NOT NULL, 
	mime_type VARCHAR(128) NOT NULL, 
	byte_size BIGINT NOT NULL, 
	is_current BOOLEAN DEFAULT true NOT NULL, 
	extraction_status VARCHAR(20) DEFAULT 'pending' NOT NULL, 
	full_text TEXT, 
	page_count INTEGER, 
	artifacts JSONB DEFAULT '{}'::jsonb NOT NULL, 
	error_message TEXT, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_document_versions PRIMARY KEY (id), 
	CONSTRAINT uq_versions_document_number UNIQUE (document_id, version_number), 
	CONSTRAINT uq_versions_document_hash UNIQUE (document_id, sha256), 
	CONSTRAINT uq_versions_id_document UNIQUE (id, document_id), 
	CONSTRAINT ck_document_versions_positive_version_size CHECK (version_number > 0 AND byte_size >= 0), 
	CONSTRAINT ck_document_versions_sha256 CHECK (sha256 ~ '^[0-9a-f]{64}$'), 
	CONSTRAINT ck_document_versions_page_count CHECK (page_count IS NULL OR page_count >= 0), 
	CONSTRAINT ck_document_versions_extraction_status CHECK (extraction_status IN ('pending','running','completed','failed')), 
	CONSTRAINT fk_document_versions_document_id_documents FOREIGN KEY(document_id) REFERENCES documents (id) ON DELETE CASCADE
);

COMMENT ON TABLE document_versions IS '원본은 파일 저장소에 두고 위치·해시·추출 텍스트·변환 산출물을 저장.';

CREATE UNIQUE INDEX uq_versions_current ON document_versions (document_id) WHERE is_current;

CREATE TABLE agent_runs (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID NOT NULL, 
	preparation_id UUID, 
	form_version_id UUID, 
	idempotency_key VARCHAR(128), 
	status VARCHAR(24) DEFAULT 'queued' NOT NULL, 
	current_step VARCHAR(100), 
	model_name TEXT, 
	model_revision VARCHAR(128), 
	state JSONB DEFAULT '{}'::jsonb NOT NULL, 
	priority INTEGER DEFAULT '0' NOT NULL, 
	locked_by VARCHAR(128), 
	lease_expires_at TIMESTAMP WITH TIME ZONE, 
	cancel_requested BOOLEAN DEFAULT false NOT NULL, 
	started_at TIMESTAMP WITH TIME ZONE, 
	finished_at TIMESTAMP WITH TIME ZONE, 
	error_message TEXT, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_agent_runs PRIMARY KEY (id), 
	CONSTRAINT uq_agent_runs_id_owner UNIQUE (id, owner_id), 
	CONSTRAINT uq_agent_runs_owner_idempotency UNIQUE (owner_id, idempotency_key), 
	CONSTRAINT fk_agent_runs_preparation_owner FOREIGN KEY(preparation_id, owner_id) REFERENCES preparations (id, owner_id) ON DELETE CASCADE, 
	CONSTRAINT ck_agent_runs_status CHECK (status IN ('queued','running','waiting_input','completed','failed','cancelled')), 
	CONSTRAINT ck_agent_runs_running_lease CHECK (status <> 'running' OR (locked_by IS NOT NULL AND lease_expires_at IS NOT NULL)), 
	CONSTRAINT fk_agent_runs_owner_id_users FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE CASCADE, 
	CONSTRAINT fk_agent_runs_form_version_id_document_versions FOREIGN KEY(form_version_id) REFERENCES document_versions (id) ON DELETE RESTRICT
);

COMMENT ON TABLE agent_runs IS '사용자별 독립 Agent 실행·상태 체크포인트·중복 요청·취소·워커 임대.';

CREATE INDEX ix_agent_runs_lease ON agent_runs (lease_expires_at) WHERE status = 'running';

CREATE INDEX ix_agent_runs_owner_status ON agent_runs (owner_id, status);

CREATE INDEX ix_agent_runs_ready ON agent_runs (priority, created_at) WHERE status = 'queued';

CREATE TABLE chunks (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	version_id UUID NOT NULL, 
	chunk_index INTEGER NOT NULL, 
	content TEXT NOT NULL, 
	token_count INTEGER DEFAULT '0' NOT NULL, 
	chunk_metadata JSONB DEFAULT '{}'::jsonb NOT NULL, 
	search_vector TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple'::regconfig, content)) STORED, 
	CONSTRAINT pk_chunks PRIMARY KEY (id), 
	CONSTRAINT uq_chunks_version_index UNIQUE (version_id, chunk_index), 
	CONSTRAINT uq_chunks_id_version UNIQUE (id, version_id), 
	CONSTRAINT ck_chunks_counts_nonnegative CHECK (chunk_index >= 0 AND token_count >= 0), 
	CONSTRAINT fk_chunks_version_id_document_versions FOREIGN KEY(version_id) REFERENCES document_versions (id) ON DELETE CASCADE
);

COMMENT ON TABLE chunks IS '문서 버전에 연결된 검색 조각. simple 사전은 한국어 형태소 분석기가 아님.';

CREATE INDEX ix_chunks_search_gin ON chunks USING gin (search_vector);

CREATE TABLE document_blocks (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	version_id UUID NOT NULL, 
	block_index INTEGER NOT NULL, 
	block_type VARCHAR(24) NOT NULL, 
	page_number INTEGER, 
	source_locator JSONB DEFAULT '{}'::jsonb NOT NULL, 
	content TEXT NOT NULL, 
	table_data JSONB, 
	extraction_method VARCHAR(24) NOT NULL, 
	confidence NUMERIC(5, 4), 
	CONSTRAINT pk_document_blocks PRIMARY KEY (id), 
	CONSTRAINT uq_blocks_version_index UNIQUE (version_id, block_index), 
	CONSTRAINT uq_blocks_id_version UNIQUE (id, version_id), 
	CONSTRAINT ck_document_blocks_position CHECK (block_index >= 0 AND (page_number IS NULL OR page_number > 0)), 
	CONSTRAINT ck_document_blocks_confidence CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1), 
	CONSTRAINT ck_document_blocks_block_type CHECK (block_type IN ('heading','paragraph','table','image','other')), 
	CONSTRAINT ck_document_blocks_method CHECK (extraction_method IN ('direct','ocr','manual')), 
	CONSTRAINT fk_document_blocks_version_id_document_versions FOREIGN KEY(version_id) REFERENCES document_versions (id) ON DELETE CASCADE
);

COMMENT ON TABLE document_blocks IS '페이지·문단·표·셀 등 출처 위치와 추출 품질.';

CREATE TABLE document_classifications (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	version_id UUID NOT NULL, 
	category_id UUID, 
	label TEXT NOT NULL, 
	model_name TEXT NOT NULL, 
	model_revision VARCHAR(128) NOT NULL, 
	confidence NUMERIC(5, 4), 
	reason TEXT DEFAULT '' NOT NULL, 
	evidence JSONB DEFAULT '[]'::jsonb NOT NULL, 
	needs_review BOOLEAN DEFAULT true NOT NULL, 
	reviewed_by UUID, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_document_classifications PRIMARY KEY (id), 
	CONSTRAINT ck_document_classifications_confidence CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1), 
	CONSTRAINT fk_document_classifications_version_id_document_versions FOREIGN KEY(version_id) REFERENCES document_versions (id) ON DELETE CASCADE, 
	CONSTRAINT fk_document_classifications_category_id_document_categories FOREIGN KEY(category_id) REFERENCES document_categories (id) ON DELETE SET NULL, 
	CONSTRAINT fk_document_classifications_reviewed_by_users FOREIGN KEY(reviewed_by) REFERENCES users (id) ON DELETE SET NULL
);

COMMENT ON TABLE document_classifications IS '버전별 AI 분류 근거·복수 라벨·사용자 검토 이력.';

CREATE INDEX ix_document_classifications_version_id ON document_classifications (version_id);

CREATE TABLE processing_jobs (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID, 
	version_id UUID NOT NULL, 
	stage VARCHAR(24) NOT NULL, 
	pipeline_version VARCHAR(128) NOT NULL, 
	status VARCHAR(24) DEFAULT 'queued' NOT NULL, 
	priority INTEGER DEFAULT '0' NOT NULL, 
	attempt INTEGER DEFAULT '0' NOT NULL, 
	max_attempts INTEGER DEFAULT '3' NOT NULL, 
	available_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	locked_by VARCHAR(128), 
	locked_at TIMESTAMP WITH TIME ZONE, 
	lease_expires_at TIMESTAMP WITH TIME ZONE, 
	cancel_requested BOOLEAN DEFAULT false NOT NULL, 
	started_at TIMESTAMP WITH TIME ZONE, 
	finished_at TIMESTAMP WITH TIME ZONE, 
	result JSONB DEFAULT '{}'::jsonb NOT NULL, 
	error_message TEXT, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_processing_jobs PRIMARY KEY (id), 
	CONSTRAINT uq_processing_jobs_version_stage_pipeline UNIQUE (version_id, stage, pipeline_version), 
	CONSTRAINT ck_processing_jobs_stage CHECK (stage IN ('download','extract','ocr','classify','embed','export')), 
	CONSTRAINT ck_processing_jobs_status CHECK (status IN ('queued','running','completed','failed','cancelled')), 
	CONSTRAINT ck_processing_jobs_attempts CHECK (attempt >= 0 AND max_attempts > 0 AND attempt <= max_attempts), 
	CONSTRAINT ck_processing_jobs_running_lease CHECK (status <> 'running' OR (locked_by IS NOT NULL AND lease_expires_at IS NOT NULL)), 
	CONSTRAINT fk_processing_jobs_owner_id_users FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE CASCADE, 
	CONSTRAINT fk_processing_jobs_version_id_document_versions FOREIGN KEY(version_id) REFERENCES document_versions (id) ON DELETE CASCADE
);

COMMENT ON TABLE processing_jobs IS '비동기 문서 작업. 중복 방지·재시도·워커 임대·취소·단계별 복구.';

CREATE INDEX ix_processing_jobs_lease ON processing_jobs (lease_expires_at) WHERE status = 'running';

CREATE INDEX ix_processing_jobs_owner_id ON processing_jobs (owner_id);

CREATE INDEX ix_processing_jobs_ready ON processing_jobs (priority, available_at) WHERE status = 'queued';

CREATE TABLE agent_messages (
	id BIGINT GENERATED BY DEFAULT AS IDENTITY, 
	run_id UUID NOT NULL, 
	role VARCHAR(16) NOT NULL, 
	content TEXT NOT NULL, 
	message_data JSONB DEFAULT '{}'::jsonb NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_agent_messages PRIMARY KEY (id), 
	CONSTRAINT ck_agent_messages_role CHECK (role IN ('user','assistant','tool','system')), 
	CONSTRAINT fk_agent_messages_run_id_agent_runs FOREIGN KEY(run_id) REFERENCES agent_runs (id) ON DELETE CASCADE
);

COMMENT ON TABLE agent_messages IS '사용자별 실행에 격리된 대화·보완 질문·응답.';

CREATE INDEX ix_agent_messages_run_id ON agent_messages (run_id);

CREATE TABLE agent_run_documents (
	run_id UUID NOT NULL, 
	version_id UUID NOT NULL, 
	document_id UUID NOT NULL, 
	role VARCHAR(24) NOT NULL, 
	added_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_agent_run_documents PRIMARY KEY (run_id, version_id), 
	CONSTRAINT fk_run_documents_version_document FOREIGN KEY(version_id, document_id) REFERENCES document_versions (id, document_id) ON DELETE RESTRICT, 
	CONSTRAINT ck_agent_run_documents_role CHECK (role IN ('template','input','reference','announcement')), 
	CONSTRAINT fk_agent_run_documents_run_id_agent_runs FOREIGN KEY(run_id) REFERENCES agent_runs (id) ON DELETE CASCADE
);

COMMENT ON TABLE agent_run_documents IS '실행이 사용한 정확한 문서 버전. 공유 문서도 현재 권한을 확인한 뒤 연결.';

CREATE TABLE agent_steps (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	run_id UUID NOT NULL, 
	step_index INTEGER NOT NULL, 
	step_type VARCHAR(32) NOT NULL, 
	attempt INTEGER DEFAULT '1' NOT NULL, 
	status VARCHAR(24) DEFAULT 'pending' NOT NULL, 
	input_refs JSONB DEFAULT '{}'::jsonb NOT NULL, 
	output JSONB DEFAULT '{}'::jsonb NOT NULL, 
	started_at TIMESTAMP WITH TIME ZONE, 
	finished_at TIMESTAMP WITH TIME ZONE, 
	error_message TEXT, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_agent_steps PRIMARY KEY (id), 
	CONSTRAINT uq_agent_steps_run_index_attempt UNIQUE (run_id, step_index, attempt), 
	CONSTRAINT uq_agent_steps_id_run UNIQUE (id, run_id), 
	CONSTRAINT ck_agent_steps_position_attempt CHECK (step_index >= 0 AND attempt > 0), 
	CONSTRAINT ck_agent_steps_status CHECK (status IN ('pending','running','completed','failed','cancelled','waiting_input')), 
	CONSTRAINT fk_agent_steps_run_id_agent_runs FOREIGN KEY(run_id) REFERENCES agent_runs (id) ON DELETE CASCADE
);

COMMENT ON TABLE agent_steps IS '실행 단계별 입력 참조·결과·재시도 기록.';

CREATE TABLE chunk_blocks (
	chunk_id UUID NOT NULL, 
	block_id UUID NOT NULL, 
	version_id UUID NOT NULL, 
	CONSTRAINT pk_chunk_blocks PRIMARY KEY (chunk_id, block_id), 
	CONSTRAINT fk_chunk_blocks_chunk_version FOREIGN KEY(chunk_id, version_id) REFERENCES chunks (id, version_id) ON DELETE CASCADE, 
	CONSTRAINT fk_chunk_blocks_block_version FOREIGN KEY(block_id, version_id) REFERENCES document_blocks (id, version_id) ON DELETE CASCADE
);

COMMENT ON TABLE chunk_blocks IS '청크와 원문 블록 연결. 서로 다른 문서 버전의 출처 연결을 방지.';

CREATE TABLE drafts (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID NOT NULL, 
	preparation_id UUID, 
	run_id UUID, 
	form_version_id UUID, 
	output_document_id UUID, 
	title TEXT NOT NULL, 
	status VARCHAR(24) DEFAULT 'editing' NOT NULL, 
	revision INTEGER DEFAULT '1' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_drafts PRIMARY KEY (id), 
	CONSTRAINT fk_drafts_preparation_owner FOREIGN KEY(preparation_id, owner_id) REFERENCES preparations (id, owner_id) ON DELETE CASCADE, 
	CONSTRAINT fk_drafts_run_owner FOREIGN KEY(run_id, owner_id) REFERENCES agent_runs (id, owner_id) ON DELETE RESTRICT, 
	CONSTRAINT fk_drafts_output_owner FOREIGN KEY(output_document_id, owner_id) REFERENCES documents (id, owner_id) ON DELETE RESTRICT, 
	CONSTRAINT ck_drafts_status CHECK (status IN ('editing','review','approved','exported')), 
	CONSTRAINT ck_drafts_revision CHECK (revision > 0), 
	CONSTRAINT fk_drafts_owner_id_users FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE CASCADE, 
	CONSTRAINT fk_drafts_form_version_id_document_versions FOREIGN KEY(form_version_id) REFERENCES document_versions (id) ON DELETE RESTRICT
);

COMMENT ON TABLE drafts IS '기본 비공개 신청서 초안. revision으로 동시 수정 충돌 검출.';

CREATE INDEX ix_drafts_owner_id ON drafts (owner_id);

CREATE TABLE embeddings (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	chunk_id UUID NOT NULL, 
	model_id VARCHAR(100) NOT NULL, 
	dimensions INTEGER NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_embeddings PRIMARY KEY (id), 
	CONSTRAINT uq_embeddings_chunk_model UNIQUE (chunk_id, model_id), 
	CONSTRAINT uq_embeddings_id_dimensions UNIQUE (id, dimensions), 
	CONSTRAINT fk_embeddings_model_dimensions FOREIGN KEY(model_id, dimensions) REFERENCES embedding_models (id, dimensions) ON DELETE RESTRICT, 
	CONSTRAINT fk_embeddings_chunk_id_chunks FOREIGN KEY(chunk_id) REFERENCES chunks (id) ON DELETE CASCADE
);

COMMENT ON TABLE embeddings IS '청크별 임베딩 메타데이터. 실제 벡터 값은 pgvector 설치 후 embedding_vectors에 저장.';

CREATE TABLE processing_events (
	id BIGINT GENERATED BY DEFAULT AS IDENTITY, 
	job_id UUID NOT NULL, 
	event_type VARCHAR(64) NOT NULL, 
	level VARCHAR(10) DEFAULT 'info' NOT NULL, 
	message TEXT DEFAULT '' NOT NULL, 
	event_data JSONB DEFAULT '{}'::jsonb NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_processing_events PRIMARY KEY (id), 
	CONSTRAINT ck_processing_events_level CHECK (level IN ('debug','info','warning','error')), 
	CONSTRAINT fk_processing_events_job_id_processing_jobs FOREIGN KEY(job_id) REFERENCES processing_jobs (id) ON DELETE CASCADE
);

COMMENT ON TABLE processing_events IS '작업 진행·오류 로그. 전체 OCR 본문이나 비밀정보를 로그에 복사하지 않음.';

CREATE INDEX ix_processing_events_job_id ON processing_events (job_id);

CREATE TABLE agent_events (
	id BIGINT GENERATED BY DEFAULT AS IDENTITY, 
	run_id UUID NOT NULL, 
	step_id UUID, 
	event_type VARCHAR(64) NOT NULL, 
	message TEXT DEFAULT '' NOT NULL, 
	event_data JSONB DEFAULT '{}'::jsonb NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_agent_events PRIMARY KEY (id), 
	CONSTRAINT fk_agent_events_step_run FOREIGN KEY(step_id, run_id) REFERENCES agent_steps (id, run_id) ON DELETE CASCADE, 
	CONSTRAINT fk_agent_events_run_id_agent_runs FOREIGN KEY(run_id) REFERENCES agent_runs (id) ON DELETE CASCADE
);

COMMENT ON TABLE agent_events IS '작업별 진행 이벤트. 증가하는 ID로 재연결 후 이어서 조회.';

CREATE INDEX ix_agent_events_run_id ON agent_events (run_id);

CREATE TABLE draft_revisions (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	draft_id UUID NOT NULL, 
	revision INTEGER NOT NULL, 
	edited_by UUID, 
	snapshot JSONB NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_draft_revisions PRIMARY KEY (id), 
	CONSTRAINT uq_draft_revisions_draft_revision UNIQUE (draft_id, revision), 
	CONSTRAINT ck_draft_revisions_revision CHECK (revision > 0), 
	CONSTRAINT fk_draft_revisions_draft_id_drafts FOREIGN KEY(draft_id) REFERENCES drafts (id) ON DELETE CASCADE, 
	CONSTRAINT fk_draft_revisions_edited_by_users FOREIGN KEY(edited_by) REFERENCES users (id) ON DELETE SET NULL
);

COMMENT ON TABLE draft_revisions IS '사용자 수정 전후 초안 스냅샷 이력.';

CREATE TABLE draft_sections (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	draft_id UUID NOT NULL, 
	field_key VARCHAR(255) NOT NULL, 
	field_label TEXT NOT NULL, 
	position INTEGER NOT NULL, 
	content TEXT DEFAULT '' NOT NULL, 
	status VARCHAR(24) DEFAULT 'needs_input' NOT NULL, 
	revision INTEGER DEFAULT '1' NOT NULL, 
	writing_rules JSONB DEFAULT '{}'::jsonb NOT NULL, 
	missing_information JSONB DEFAULT '[]'::jsonb NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_draft_sections PRIMARY KEY (id), 
	CONSTRAINT uq_sections_draft_field UNIQUE (draft_id, field_key), 
	CONSTRAINT ck_draft_sections_position_revision CHECK (position >= 0 AND revision > 0), 
	CONSTRAINT ck_draft_sections_status CHECK (status IN ('generated','needs_input','user_edited','approved')), 
	CONSTRAINT fk_draft_sections_draft_id_drafts FOREIGN KEY(draft_id) REFERENCES drafts (id) ON DELETE CASCADE
);

COMMENT ON TABLE draft_sections IS '양식 항목별 초안·작성 지침·미확인 정보·검토 상태.';

CREATE TABLE draft_section_sources (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	section_id UUID NOT NULL, 
	version_id UUID NOT NULL, 
	block_id UUID, 
	chunk_id UUID, 
	source_type VARCHAR(24) NOT NULL, 
	excerpt TEXT NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_draft_section_sources PRIMARY KEY (id), 
	CONSTRAINT fk_draft_sources_block_version FOREIGN KEY(block_id, version_id) REFERENCES document_blocks (id, version_id) ON DELETE RESTRICT, 
	CONSTRAINT fk_draft_sources_chunk_version FOREIGN KEY(chunk_id, version_id) REFERENCES chunks (id, version_id) ON DELETE RESTRICT, 
	CONSTRAINT ck_draft_section_sources_has_locator CHECK (block_id IS NOT NULL OR chunk_id IS NOT NULL), 
	CONSTRAINT ck_draft_section_sources_source_type CHECK (source_type IN ('applicant','company','announcement','template')),
	CONSTRAINT fk_draft_section_sources_section_id_draft_sections FOREIGN KEY(section_id) REFERENCES draft_sections (id) ON DELETE CASCADE, 
	CONSTRAINT fk_draft_section_sources_version_id_document_versions FOREIGN KEY(version_id) REFERENCES document_versions (id) ON DELETE RESTRICT
);

COMMENT ON TABLE draft_section_sources IS '초안 문장과 기업·공고 근거 연결. 다른 버전의 위치를 잘못 연결하지 못하게 제약.';

CREATE INDEX ix_draft_section_sources_section_id ON draft_section_sources (section_id);


CREATE FUNCTION docuflow_touch_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$;


CREATE TRIGGER trg_announcements_updated BEFORE UPDATE ON announcements FOR EACH ROW EXECUTE FUNCTION docuflow_touch_updated_at();

CREATE TRIGGER trg_users_updated BEFORE UPDATE ON users FOR EACH ROW EXECUTE FUNCTION docuflow_touch_updated_at();

CREATE TRIGGER trg_document_categories_updated BEFORE UPDATE ON document_categories FOR EACH ROW EXECUTE FUNCTION docuflow_touch_updated_at();

CREATE TRIGGER trg_folders_updated BEFORE UPDATE ON folders FOR EACH ROW EXECUTE FUNCTION docuflow_touch_updated_at();

CREATE TRIGGER trg_preparations_updated BEFORE UPDATE ON preparations FOR EACH ROW EXECUTE FUNCTION docuflow_touch_updated_at();

CREATE TRIGGER trg_documents_updated BEFORE UPDATE ON documents FOR EACH ROW EXECUTE FUNCTION docuflow_touch_updated_at();

CREATE TRIGGER trg_document_versions_updated BEFORE UPDATE ON document_versions FOR EACH ROW EXECUTE FUNCTION docuflow_touch_updated_at();

CREATE TRIGGER trg_agent_runs_updated BEFORE UPDATE ON agent_runs FOR EACH ROW EXECUTE FUNCTION docuflow_touch_updated_at();

CREATE TRIGGER trg_processing_jobs_updated BEFORE UPDATE ON processing_jobs FOR EACH ROW EXECUTE FUNCTION docuflow_touch_updated_at();

CREATE TRIGGER trg_agent_steps_updated BEFORE UPDATE ON agent_steps FOR EACH ROW EXECUTE FUNCTION docuflow_touch_updated_at();

CREATE TRIGGER trg_drafts_updated BEFORE UPDATE ON drafts FOR EACH ROW EXECUTE FUNCTION docuflow_touch_updated_at();

CREATE TRIGGER trg_draft_sections_updated BEFORE UPDATE ON draft_sections FOR EACH ROW EXECUTE FUNCTION docuflow_touch_updated_at();


CREATE FUNCTION docuflow_create_personal_folder() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO folders (owner_id, name, is_shared) VALUES (NEW.id, '개인 폴더', false);
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_users_personal_folder AFTER INSERT ON users FOR EACH ROW EXECUTE FUNCTION docuflow_create_personal_folder();

COMMENT ON COLUMN announcements.id IS '기업마당 pblancId';
