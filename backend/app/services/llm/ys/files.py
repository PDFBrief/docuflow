"""Publish edited files while leaving the draft-generation implementation intact."""
import hashlib
from io import BytesIO
from uuid import UUID, uuid4

from sqlalchemy import select

from app.database import get_session_factory
from app.models import Document, DocumentVersion, DraftRevision, DraftSection, Preparation
from app.services.llm.contracts import AgentContext, ToolFailure
from app.services.notice_store import storage_path
from .service import scoped_draft


def _render(template_path, title, sections):
    from app.services.llm.ljh.doc_draft_rendering import render_draft_file
    from .draft_inline_fields import fill_date_sections, fill_inline_sections

    inline, regular = [], []
    for section in sections:
        target = section.get("fill_target") or {}
        (inline if target.get("kind") in {"hwpx_inline", "hwp_date", "pdf_date"} else regular).append(section)
    content, _, suffix, mime_type, _ = render_draft_file(template_path, title, regular)
    if inline:
        content = (fill_inline_sections(content, inline) if suffix == ".hwpx"
                   else fill_date_sections(content, inline, suffix))
    for section in regular:
        if section.get("status") != "user_edited":
            continue
        if section["content"].strip():
            if render_draft_file(template_path, title, [section])[4] != 1:
                raise ToolFailure("unavailable", "수정 항목을 파일에 반영할 입력 위치를 확인할 수 없습니다.")
            continue
        if suffix != ".docx":
            raise ToolFailure("unavailable", "이 형식에서 항목 전체 삭제의 파일 반영은 아직 지원하지 않습니다.")
        from docx import Document as DocxDocument
        from app.services.llm.ljh.doc_draft_rendering import _replace_paragraph_text
        from app.services.llm.ljh.doc_draft_models import _is_blank_slot

        document = DocxDocument(BytesIO(content))
        target = section["fill_target"]
        locator = target.get("source_locator") or {}
        try:
            if target["kind"] == "table_cell":
                cell = document.tables[int(locator["table_index"])].cell(int(target["row"]), int(target["column"]))
                if not _is_blank_slot(cell.text):
                    raise ValueError("Not a blank input")
                for paragraph in cell.paragraphs:
                    _replace_paragraph_text(paragraph, "", paragraph.text or None)
            elif target["kind"] == "paragraph_marker":
                paragraph = document.paragraphs[int(locator["paragraph_index"])]
                marker = target["marker"]
                if not _is_blank_slot(marker) or not _replace_paragraph_text(paragraph, "", marker):
                    raise ValueError("Missing input marker")
            else:
                raise ValueError("Unsupported input location")
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise ToolFailure("unavailable", "삭제한 항목의 파일 입력 위치를 확인할 수 없습니다.") from error
        output = BytesIO()
        document.save(output)
        content = output.getvalue()
    full_text = "\n\n".join(f"{s['field_label']}\n{s['content']}" for s in sections)
    return content, full_text, suffix, mime_type


def _draft_template(db, draft, context):
    form = db.get(DocumentVersion, draft.form_version_id)
    source = db.get(Document, form.document_id) if form else None
    if not source or source.deleted_at is not None or not (
        (source.source_type == "user_upload" and source.owner_id == context.user_id
         and source.preparation_id == draft.preparation_id)
        or (source.source_type == "announcement" and source.announcement_id == context.announcement_id)
    ):
        raise ToolFailure("not_found", "초안 작성에 사용한 신청서 버전을 확인할 수 없습니다.")
    return form


def refresh_draft_file(context: AgentContext, draft_id: UUID, revision: int, *, session_factory=None):
    factory = session_factory or get_session_factory()
    with factory() as db:
        draft = scoped_draft(db, context, draft_id)
        if draft.revision != revision:
            raise ToolFailure("revision_conflict", "초안이 변경되었습니다. 최신 버전을 다시 조회해주세요.")
        initial = db.scalar(select(DraftRevision).where(DraftRevision.draft_id == draft_id)
                            .order_by(DraftRevision.revision).limit(1))
        original = {s["field_key"]: s for s in (initial.snapshot.get("sections", []) if initial else [])}
        payload = []
        for section in db.scalars(select(DraftSection).where(DraftSection.draft_id == draft_id)
                                   .order_by(DraftSection.position, DraftSection.id)):
            metadata = original.get(section.field_key, {})
            validation = (section.writing_rules or {}).get('draft_validation') or {}
            if validation:
                metadata = {**metadata, **validation}
            target = metadata.get('original_fill_target') or metadata.get('fill_target') or {}
            if target.get('kind') == 'hancom_location' and str(target.get('version_id')) != str(draft.form_version_id):
                raise ToolFailure('unavailable', '저장된 입력 위치가 신청서 원본 버전과 다릅니다.')
            if section.status == 'user_edited' and metadata.get('original_fill_target'):
                # 자동 검증에 실패했어도 사용자가 수정한 값은 보존된 원래 위치를 사용합니다.
                metadata = {**metadata, 'fill_target': metadata['original_fill_target'],
                            'verification_status': 'user_edited'}
            if section.status == "user_edited" and (
                not metadata.get("fill_target") or metadata.get("value_status") == "filled"
            ):
                raise ToolFailure("unavailable", "수정 항목의 원본 입력 위치를 확인하지 못했습니다.")
            payload.append({**metadata, "field_label": section.field_label,
                            "content": section.content, "status": section.status})
        form_version_id = draft.form_version_id
        form = _draft_template(db, draft, context)
        template_path = storage_path(form.storage_key)
        title = draft.title
        source_checksum = form.sha256
        original_name = db.get(Document, form.document_id).name
    with template_path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != source_checksum:
            raise ToolFailure("revision_conflict", "초안 작성에 사용한 신청서 파일이 저장된 버전과 일치하지 않습니다.")
    content, full_text, suffix, mime_type = _render(template_path, title, payload)
    created_path = None
    try:
        with factory() as db, db.begin():
            draft = scoped_draft(db, context, draft_id)
            db.refresh(draft, with_for_update=True)
            form = _draft_template(db, draft, context)
            if (draft.revision != revision or draft.form_version_id != form_version_id
                    or form.sha256 != source_checksum):
                raise ToolFailure("revision_conflict", "파일 생성 중 초안 또는 원본이 변경되었습니다.")
            generated = db.get(Document, draft.output_document_id) if draft.output_document_id else None
            if generated and (generated.owner_id != context.user_id or generated.deleted_at is not None
                              or generated.preparation_id != draft.preparation_id or generated.source_type != "generated"):
                raise ToolFailure("permission_denied", "출력 파일의 접근 범위를 확인할 수 없습니다.")
            from app.services.llm.draft_filenames import reserve_name
            prior = db.scalar(select(DocumentVersion).where(DocumentVersion.document_id == generated.id,
                              DocumentVersion.is_current.is_(True))) if generated else None
            renamed = bool(prior and (prior.artifacts or {}).get('generated', {}).get('edited_name'))
            name = generated.name if generated and renamed and generated.name.lower().endswith(suffix) else reserve_name(
                db, context.user_id, draft.preparation_id, original_name, suffix, edited=True,
                exclude_id=generated.id if generated else None)
            if generated is None:
                preparation = db.get(Preparation, draft.preparation_id)
                generated = Document(id=uuid4(), owner_id=context.user_id, folder_id=preparation.folder_id,
                                     preparation_id=draft.preparation_id, source_type="generated",
                                     name=name, relative_path=f"generated/drafts/{draft_id}/{name}")
                db.add(generated)
                db.flush()
                draft.output_document_id = generated.id
            versions = list(db.scalars(select(DocumentVersion).where(DocumentVersion.document_id == generated.id)))
            current = next((v for v in versions if v.is_current), None)
            if (current and (current.artifacts or {}).get("generated", {}).get("revision") == revision
                    and storage_path(current.storage_key).is_file()):
                return _output(draft, generated)
            for version in versions:
                version.is_current = False
            db.flush()
            generated.name = name
            generated.relative_path = f"generated/drafts/{draft_id}/{name}"
            version_id = uuid4()
            key = f"users/{context.user_id}/generated/drafts/{draft_id}/revision-{revision}-{version_id}{suffix}"
            # Unique unpublished path: readers can only see it after the DB commit.
            created_path = storage_path(key)
            created_path.parent.mkdir(parents=True, exist_ok=True)
            with created_path.open("xb") as stream:
                stream.write(content)
            db.add(DocumentVersion(id=version_id, document_id=generated.id,
                version_number=max((v.version_number for v in versions), default=0) + 1,
                sha256=hashlib.sha256(content).hexdigest(), storage_key=key, mime_type=mime_type,
                byte_size=len(content), is_current=True, extraction_status="completed", full_text=full_text,
                artifacts={"generated": {"kind": "document_draft", "draft_id": str(draft_id), "revision": revision, "edited_name": True}}))
            output = _output(draft, generated)
    except BaseException:
        if created_path is not None:
            created_path.unlink(missing_ok=True)
        raise
    return output


def _output(draft, document):
    return {"output_document_id": str(document.id), "file_name": document.name,
            "download_url": f"/api/preparations/{draft.preparation_id}/files/{document.id}"}
