ALTER TABLE draft_section_sources
    DROP CONSTRAINT ck_draft_section_sources_source_type;

ALTER TABLE draft_section_sources
    ADD CONSTRAINT ck_draft_section_sources_source_type
    CHECK (source_type IN ('applicant','company','announcement','template'));
