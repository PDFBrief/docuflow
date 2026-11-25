"""초안 결과의 데이터베이스 저장과 생성 파일 관리를 담당합니다."""

from pathlib import Path
import logging
from uuid import UUID

from sqlalchemy import or_, select, text

from app.services.llm.contracts import AgentContext, ToolFailure, ToolSource
from .doc_draft_models import DraftWorkflowState, _require_current_scope
from .doc_draft_rendering import render_draft_file

log = logging.getLogger(__name__)


def persist_draft_node(context: AgentContext, result: DraftWorkflowState) -> dict:
    """초안과 항목, 출처, 첫 리비전을 하나의 트랜잭션으로 저장합니다."""
    import os
    from datetime import datetime, timezone
    from uuid import uuid4

    from app.database import get_session_factory
    from app.models import (
        AgentRun,
        AgentRunDocument,
        Document,
        DocumentBlock,
        DocumentVersion,
        NativeFormBlock,
        Draft,
        DraftRevision,
        DraftSection,
        DraftSectionSource,
    )

    preparation_id = result["preparation_id"]
    form = result["selected_form"]
    form_document_id = form["document_id"]
    form_version_id = form["version_id"]
    idempotency_key = f"document_draft:{context.request_id}"
    now = datetime.now(timezone.utc)

    # 재시도 때 저장된 결과를 돌려줄 수 있도록 JSON 호환 스냅샷을 보관합니다.
    section_payload = [
        {
            **section,
            "sources": [
                source.model_dump(mode="json") for source in section["sources"]
            ],
        }
        for section in result["sections"]
    ]
    missing = result.get("missing_information", [])

    with get_session_factory()() as db, db.begin():
        preparation = _require_current_scope(db, context)
        if preparation.id != preparation_id:
            raise ToolFailure(
                "permission_denied",
                "현재 공고의 준비 공간이 변경되었습니다. 다시 요청해 주세요.",
            )
        # 중복 요청 키를 확인하기 전에 같은 요청의 재시도를 직렬화합니다.
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": f"docuflow:draft:{context.user_id}:{context.request_id}"},
        )
        current_form = db.execute(
            select(Document, DocumentVersion)
            .join(DocumentVersion, DocumentVersion.document_id == Document.id)
            .where(
                Document.id == form_document_id,
                Document.deleted_at.is_(None),
                or_(
                    (Document.source_type == "user_upload")
                    & (Document.owner_id == context.user_id)
                    & (Document.preparation_id == preparation.id),
                    (Document.source_type == "announcement")
                    & (Document.announcement_id == context.announcement_id),
                ),
                DocumentVersion.id == form_version_id,
                DocumentVersion.is_current.is_(True),
            )
        ).first()
        if current_form is None:
            raise ToolFailure(
                "not_found",
                "신청서 버전이 변경되었거나 현재 준비 공간에서 사용할 수 없습니다. 다시 요청해 주세요.",
            )

        existing_run = db.scalar(
            select(AgentRun)
            .where(
                AgentRun.owner_id == context.user_id,
                AgentRun.idempotency_key == idempotency_key,
            )
            .with_for_update()
        )
        if existing_run is not None:
            if existing_run.form_version_id != form_version_id:
                raise ToolFailure(
                    "invalid_arguments",
                    "같은 요청 ID로 다른 신청서 초안을 저장할 수 없습니다.",
                )
            if existing_run.state.get("draft_id"):
                return dict(existing_run.state)
            raise ToolFailure(
                "unavailable",
                "같은 요청의 초안 저장이 완료되지 않았습니다. 새 요청으로 다시 시도해 주세요.",
                retryable=True,
            )

        # 출처를 저장하기 전에 사용자와 준비 건의 접근 범위를 다시 검증합니다.
        source_rows: list[tuple[DraftSection, ToolSource, str]] = []
        run_sources: dict[UUID, tuple[UUID, str]] = {
            form_version_id: (form_document_id, "template")
        }
        for section in result["sections"]:
            for source in section["sources"]:
                if (source.block_id is None) == (source.native_block_id is None):
                    raise ToolFailure(
                        "unavailable",
                        "출처 위치가 없어 초안을 안전하게 저장할 수 없습니다.",
                    )
                if (
                    source.native_block_id is not None
                    and source.source_type != "template"
                ):
                    raise ToolFailure(
                        "permission_denied",
                        "원본 표 좌표는 신청서 출처로만 사용할 수 있습니다.",
                    )
                block_model = (
                    NativeFormBlock if source.native_block_id else DocumentBlock
                )
                block_id = source.native_block_id or source.block_id
                source_row = db.execute(
                    select(Document, DocumentVersion)
                    .join(DocumentVersion, DocumentVersion.document_id == Document.id)
                    .join(
                        block_model,
                        (block_model.version_id == DocumentVersion.id)
                        & (block_model.id == block_id),
                    )
                    .where(
                        Document.id == source.document_id,
                        DocumentVersion.id == source.version_id,
                        DocumentVersion.is_current.is_(True),
                        Document.deleted_at.is_(None),
                    )
                ).first()
                if source_row is None:
                    raise ToolFailure(
                        "not_found",
                        "초안의 근거 문서가 변경되었거나 삭제되었습니다. 다시 요청해 주세요.",
                    )
                document, _version = source_row
                source_type = source.source_type
                if source_type == "template":
                    allowed = document.id == form_document_id and (
                        (
                            document.source_type == "user_upload"
                            and document.owner_id == context.user_id
                            and document.preparation_id == preparation.id
                        )
                        or (
                            document.source_type == "announcement"
                            and document.announcement_id == context.announcement_id
                        )
                    )
                elif source_type in ("applicant", "company"):
                    allowed = (
                        document.source_type == "user_upload"
                        and document.owner_id == context.user_id
                        and document.preparation_id == preparation.id
                    )
                elif source_type == "announcement":
                    allowed = (
                        document.source_type == "announcement"
                        and document.announcement_id == context.announcement_id
                    )
                else:
                    allowed = False
                if not allowed:
                    raise ToolFailure(
                        "permission_denied",
                        "초안 근거가 현재 공고의 접근 범위에 속하지 않습니다.",
                    )
                role = {
                    "template": "template",
                    "applicant": "input",
                    "company": "reference",
                    "announcement": "announcement",
                }[source_type]
                run_sources.setdefault(source.version_id, (source.document_id, role))
                source_rows.append((section, source, source_type))

        run_id, draft_id = uuid4(), uuid4()
        persisted_result = {
            "draft_id": str(draft_id),
            "revision": 1,
            "preparation_id": str(preparation.id),
            "form_document_id": str(form_document_id),
            "sections": section_payload,
            "missing_information": missing,
        }
        run = AgentRun(
            id=run_id,
            owner_id=context.user_id,
            preparation_id=preparation.id,
            form_version_id=form_version_id,
            idempotency_key=idempotency_key,
            status="completed",
            current_step="draft_persisted",
            model_name=os.getenv("AGENT_MODEL_NAME", "qwen3:4b-instruct"),
            state=persisted_result,
            started_at=now,
            finished_at=now,
        )
        db.add(run)
        draft = Draft(
            id=draft_id,
            owner_id=context.user_id,
            preparation_id=preparation.id,
            run_id=run_id,
            form_version_id=form_version_id,
            title=f"{form['name']} 초안",
            status="editing",
            revision=1,
        )
        db.add(draft)
        db.flush()

        section_models: dict[str, DraftSection] = {}
        for section in result["sections"]:
            model = DraftSection(
                draft_id=draft_id,
                field_key=section["field_key"],
                field_label=section["field_label"],
                position=section["position"],
                content=section["content"],
                status=section["status"],
                revision=1,
                writing_rules={
                    **section["writing_rules"],
                    "draft_validation": {
                        "verification_status": section.get("verification_status"),
                        "original_fill_target": section.get("original_fill_target"),
                        "conflicting_evidence": section.get("conflicting_evidence", []),
                        "location_contract_version": (
                            1
                            if (section.get("original_fill_target") or {}).get("kind")
                            == "hancom_location"
                            else None
                        ),
                        "allow_unverified": section.get("allow_unverified", False),
                    },
                },
                missing_information=section["missing_information"],
            )
            db.add(model)
            section_models[section["field_key"]] = model
        db.flush()

        for section, source, source_type in source_rows:
            db.add(
                DraftSectionSource(
                    section_id=section_models[section["field_key"]].id,
                    version_id=source.version_id,
                    block_id=source.block_id,
                    native_block_id=source.native_block_id,
                    source_type=source_type,
                    excerpt=source.excerpt[:500],
                )
            )
        for version_id, (document_id, role) in run_sources.items():
            db.add(
                AgentRunDocument(
                    run_id=run_id,
                    version_id=version_id,
                    document_id=document_id,
                    role=role,
                )
            )
        db.add(
            DraftRevision(
                draft_id=draft_id,
                revision=1,
                edited_by=context.user_id,
                snapshot={
                    "title": draft.title,
                    "form_document_id": str(form_document_id),
                    "form_version_id": str(form_version_id),
                    "sections": section_payload,
                    "missing_information": missing,
                },
            )
        )
    return persisted_result


def create_draft_file_node(
    context: AgentContext, draft_id: UUID, sections: list[dict]
) -> dict:
    """확인된 신청서 빈칸을 채우고 결과 파일을 등록합니다."""
    import hashlib
    import os
    import tempfile
    from uuid import uuid4

    from app.database import get_session_factory
    from app.models import Document, DocumentVersion, Draft
    from app.services.notice_store import storage_path

    with get_session_factory()() as db:
        draft = db.scalar(
            select(Draft).where(
                Draft.id == draft_id,
                Draft.owner_id == context.user_id,
                Draft.preparation_id.is_not(None),
            )
        )
        if draft is None:
            raise ToolFailure("not_found", "??? ??? ?? ? ????.")
        preparation = _require_current_scope(db, context)
        if draft.preparation_id != preparation.id:
            raise ToolFailure("permission_denied", "??? ?? ??? ?? ??? ??? ????.")
        form_version = db.get(DocumentVersion, draft.form_version_id)
        form_document = (
            db.get(Document, form_version.document_id) if form_version else None
        )
        if form_version is None or form_document is None or not form_version.is_current:
            raise ToolFailure("not_found", "??? ?? ???? ?? ? ????.")
        template_path = storage_path(form_version.storage_key)
        if not template_path.is_file():
            raise ToolFailure("not_found", "?? ??? ??? ?? ? ????.")
        title = draft.title
        output_id = draft.output_document_id
        revision = draft.revision
        form_version_id = form_version.id
        form_checksum = form_version.sha256
        original_name = form_document.name

    if template_path.suffix.lower() in {".docx", ".hwp", ".hwpx"} and (
        hashlib.sha256(template_path.read_bytes()).hexdigest() != form_checksum
    ):
        raise ToolFailure(
            "revision_conflict", "신청서 원본이 저장된 버전과 일치하지 않습니다."
        )
    content, full_text, suffix, mime_type, applied = render_draft_file(
        template_path, title, sections
    )
    log.info(
        "draft_file_rendered request_id=%s section_count=%d target_count=%d "
        "content_count=%d target_with_content_count=%d applied_count=%d",
        context.request_id,
        len(sections),
        sum(bool(section.get("fill_target")) for section in sections),
        sum(bool((section.get("content") or "").strip()) for section in sections),
        sum(
            bool(section.get("fill_target"))
            and bool((section.get("content") or "").strip())
            for section in sections
        ),
        applied,
    )
    from collections import Counter

    log.info(
        "draft_validation_summary request_id=%s located_count=%d states=%s applied_count=%d",
        context.request_id,
        sum(
            bool(section.get("original_fill_target") or section.get("fill_target"))
            for section in sections
        ),
        dict(
            Counter(
                section.get("verification_status", "legacy") for section in sections
            )
        ),
        applied,
    )
    if applied == 0:
        return {"output_document_id": None, "download_url": None, "file_name": None}
    checksum = hashlib.sha256(content).hexdigest()
    created_path: Path | None = None
    temporary_path: Path | None = None
    repair_existing = False
    output = {}

    try:
        with get_session_factory()() as db, db.begin():
            preparation = _require_current_scope(db, context)
            draft = db.scalar(
                select(Draft)
                .where(
                    Draft.id == draft_id,
                    Draft.owner_id == context.user_id,
                    Draft.preparation_id == preparation.id,
                )
                .with_for_update()
            )
            if draft is None:
                raise ToolFailure("not_found", "??? ??? ?? ? ????.")
            current_form = db.scalar(
                select(DocumentVersion)
                .where(
                    DocumentVersion.id == form_version_id,
                    DocumentVersion.is_current.is_(True),
                )
                .with_for_update()
            )
            if (
                draft.revision != revision
                or draft.form_version_id != form_version_id
                or current_form is None
                or current_form.sha256 != form_checksum
            ):
                raise ToolFailure(
                    "revision_conflict",
                    "파일 생성 중 초안 또는 신청서가 변경되었습니다.",
                )

            generated = None
            existing_version = None
            if draft.output_document_id:
                generated = db.scalar(
                    select(Document).where(
                        Document.id == draft.output_document_id,
                        Document.owner_id == context.user_id,
                        Document.preparation_id == preparation.id,
                        Document.source_type == "generated",
                        Document.deleted_at.is_(None),
                    )
                )
                existing_version = db.scalar(
                    select(DocumentVersion).where(
                        DocumentVersion.document_id == draft.output_document_id,
                        DocumentVersion.is_current.is_(True),
                    )
                )
                if generated is None or existing_version is None:
                    raise ToolFailure(
                        "unavailable", "??? ?? ?? ??? ???? ?????.", retryable=True
                    )
                file_name = str(Path(generated.name).with_suffix(suffix))
                relative_path = f"generated/drafts/{draft_id}/{file_name}"
                current_path = storage_path(existing_version.storage_key)
                generated_artifact = (existing_version.artifacts or {}).get(
                    "generated", {}
                )
                if (
                    Path(generated.name).suffix.lower() == suffix
                    and current_path.is_file()
                    and generated_artifact.get("revision") == revision
                ):
                    return {
                        "output_document_id": str(generated.id),
                        "download_url": f"/api/preparations/{preparation.id}/files/{generated.id}",
                        "file_name": generated.name,
                    }
                if (
                    Path(generated.name).suffix.lower() == suffix
                    and not current_path.is_file()
                ):
                    # 파일 내용이 사라졌다면 기존 불변 저장 키에 파일을 복구합니다.
                    repair_existing = True
                    storage_key = existing_version.storage_key
                    output_id = generated.id
                else:
                    # 이전 출력 뒤 원본 신청서 형식이 바뀌어 새 버전을 만듭니다.
                    output_id = generated.id
                    generated.name = file_name
                    generated.relative_path = relative_path
                    all_versions = db.scalars(
                        select(DocumentVersion).where(
                            DocumentVersion.document_id == generated.id
                        )
                    ).all()
                    for old_version in all_versions:
                        old_version.is_current = False
                    version_id = uuid4()
                    storage_key = (
                        f"users/{context.user_id}/generated/drafts/{draft_id}/"
                        f"revision-{revision}-{version_id}{suffix}"
                    )
                    db.add(
                        DocumentVersion(
                            id=version_id,
                            document_id=generated.id,
                            version_number=max(
                                (v.version_number for v in all_versions), default=0
                            )
                            + 1,
                            sha256=checksum,
                            storage_key=storage_key,
                            mime_type=mime_type,
                            byte_size=len(content),
                            is_current=True,
                            extraction_status="completed",
                            full_text=full_text,
                            artifacts={
                                "generated": {
                                    "kind": "document_draft",
                                    "draft_id": str(draft_id),
                                    "revision": revision,
                                }
                            },
                        )
                    )
            else:
                from app.services.llm.draft_filenames import reserve_name
                file_name = reserve_name(db, context.user_id, preparation.id, original_name, suffix)
                relative_path = f"generated/drafts/{draft_id}/{file_name}"
                output_id = uuid4()
                version_id = uuid4()
                storage_key = (
                    f"users/{context.user_id}/generated/drafts/{draft_id}/"
                    f"revision-{revision}-{version_id}{suffix}"
                )
                generated = Document(
                    id=output_id,
                    owner_id=context.user_id,
                    folder_id=preparation.folder_id,
                    preparation_id=preparation.id,
                    source_type="generated",
                    name=file_name,
                    relative_path=relative_path,
                )
                db.add(generated)
                db.flush()
                db.add(
                    DocumentVersion(
                        id=version_id,
                        document_id=output_id,
                        version_number=1,
                        sha256=checksum,
                        storage_key=storage_key,
                        mime_type=mime_type,
                        byte_size=len(content),
                        is_current=True,
                        extraction_status="completed",
                        full_text=full_text,
                        artifacts={
                            "generated": {
                                "kind": "document_draft",
                                "draft_id": str(draft_id),
                                "revision": revision,
                            }
                        },
                    )
                )
            draft.output_document_id = output_id
            db.flush()

            target = storage_path(storage_key)
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=target.parent, prefix="draft-", suffix=".tmp", delete=False
            ) as staged:
                temporary_path = Path(staged.name)
                staged.write(content)
                staged.flush()
                os.fsync(staged.fileno())
            os.replace(temporary_path, target)
            temporary_path = None
            if not repair_existing:
                created_path = target
            output = {
                "output_document_id": str(output_id),
                "download_url": f"/api/preparations/{preparation.id}/files/{output_id}",
                "file_name": file_name,
            }
    except BaseException:
        if created_path is not None:
            created_path.unlink(missing_ok=True)
        raise
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return output
