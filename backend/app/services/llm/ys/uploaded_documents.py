"""Edit exact-name uploaded originals, preserving versions and retry identity."""
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from uuid import UUID, uuid4

from sqlalchemy import select, func
from sqlalchemy.dialects.postgresql import insert

from app.database import get_session_factory
from app.models import AgentRun, Announcement, Document, DocumentVersion, Preparation, ProcessingJob
from app.services.llm.contracts import ToolFailure, ToolResult
from app.services.notice_store import storage_path
from .uploaded_pdf import replace_pdf, assign_pdf_field
from .uploaded_hwpx import edit_hwpx
from .uploaded_hwp import edit_hwp
from .uploaded_docx import edit_docx
from .uploaded_xlsx import edit_xlsx

log = logging.getLogger(__name__)
STEP = "uploaded_text_replace"
MIME_TYPES = {
    ".pdf": "application/pdf", ".hwpx": "application/hwp+zip", ".hwp": "application/x-hwp",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
NATIVE_EDITORS = {".hwpx": edit_hwpx, ".hwp": edit_hwp, ".docx": edit_docx, ".xlsx": edit_xlsx}


def scope(context):
    return (Document.owner_id == context.user_id, Document.source_type == "user_upload",
            Document.deleted_at.is_(None), Preparation.owner_id == context.user_id,
            Preparation.announcement_id == context.announcement_id,
            Preparation.status != "archived")


def owned(db, context, identifier, *, lock=False):
    if context.uploaded_attachments and identifier not in {ref.document_id for ref in context.uploaded_attachments}:
        raise ToolFailure("permission_denied", "현재 대화에서 지정한 첨부 문서가 아닙니다.")
    query = select(Document).join(Preparation, Preparation.id == Document.preparation_id).where(
        Document.id == identifier, *scope(context))
    document = db.scalar(query.with_for_update(of=Document) if lock else query)
    if document is None:
        raise ToolFailure("not_found", "현재 공고의 준비 폴더에서 업로드 문서를 찾을 수 없습니다.")
    return document


def targets(db, context, filename):
    query = select(Document, DocumentVersion, Preparation.announcement_id, Announcement.title)
    query = (query
        .join(Preparation, Preparation.id == Document.preparation_id)
        .join(DocumentVersion, (DocumentVersion.document_id == Document.id) & DocumentVersion.is_current.is_(True))
        .outerjoin(Announcement, Announcement.id == Preparation.announcement_id)
        .where(*scope(context), Document.name == filename)
        .order_by(Document.id))
    attachments = {ref.document_id: ref for ref in context.uploaded_attachments if ref.filename == filename}
    frozen = {ref.document_id: ref for ref in context.resolved_edit_targets}
    if context.uploaded_attachments:
        query = query.where(Document.id.in_(attachments))
    if frozen:
        query = query.where(Document.id.in_(frozen))
    rows = db.execute(query).all()
    if attachments and {row[0].id for row in rows} != set(attachments):
        raise ToolFailure("revision_conflict", "첨부 문서의 이름이나 준비 폴더 상태가 변경됐습니다. 파일을 다시 확인해 주세요.")
    if frozen and {row[0].id for row in rows} != set(frozen):
        raise ToolFailure("revision_conflict", "확정한 수정 대상의 준비 폴더 상태가 변경됐습니다.")
    return [dict(document_id=str(d.id), version_id=str(frozen[d.id].version_id if frozen else attachments[d.id].version_id if attachments else v.id), filename=d.name,
                 preparation_id=str(d.preparation_id), announcement_id=notice, announcement_title=title,
                 version_number=v.version_number, **({"sha256": frozen[d.id].sha256, "regions": list(frozen[d.id].regions)} if frozen else {})) for d, v, notice, title in rows]


def find_uploaded_documents(context, arguments, *, session_factory=None):
    with (session_factory or get_session_factory())() as db:
        found = targets(db, context, arguments.filename)
    return ToolResult(status="success", data={"documents": found[:20], "total": len(found),
        "has_more": len(found) > 20, "matching_policy": "exact_filename_current_preparation"})


def read_original(version):
    try:
        content = storage_path(version.storage_key).read_bytes()
    except OSError as error:
        raise ToolFailure("not_found", "저장된 원본 파일을 찾지 못했습니다.") from error
    if hashlib.sha256(content).hexdigest() != version.sha256:
        raise ToolFailure("revision_conflict", "저장된 원본 파일의 해시가 변경되었습니다.")
    return content


def previous_result(versions, request_id, input_hash):
    for version in versions:
        meta = (version.artifacts or {}).get("uploaded_text_edit", {})
        if meta.get("request_id") == str(request_id) and meta.get("input_hash") == input_hash:
            return dict(status="updated", version_id=str(version.id), version_number=version.version_number,
                        replacement_count=meta["replacement_count"], pages=meta["pages"],
                        file_status="ready", index_status=version.extraction_status)
    return None


def cleanup_unpublished(path, identifier, factory):
    # An unacknowledged COMMIT may still have succeeded: never remove that file.
    try:
        with factory() as db:
            if db.get(DocumentVersion, identifier) is not None:
                return
    except Exception:
        log.exception("Could not verify document publication | version=%s", identifier)
        return
    path.unlink(missing_ok=True)


def edit_bytes(original, suffix, arguments, target=None):
    regions = (target or {}).get("regions", [])
    if regions and suffix == ".hwp":
        return edit_hwp(original, arguments, selected_dates=regions)
    if regions and suffix == ".hwpx":
        return edit_hwpx(original, arguments, selected_dates=regions)
    if suffix in NATIVE_EDITORS:
        return NATIVE_EDITORS[suffix](original, arguments)
    if arguments.original_text is None:
        return assign_pdf_field(original, arguments, selected_fields=regions or None)
    if regions:
        import pymupdf as pdf
        edited, count, pages = original, 0, set()
        before = []
        for region in regions:
            old = region["original_text"]
            before.append({"original_text": old, "page_number": region["page_number"]})
            if old == arguments.replacement_text:
                continue
            exact = arguments.model_copy(update={"original_text": old, "page_number": region["page_number"]})
            edited, n, affected = replace_pdf(edited, exact, target_rectangles={region["page_number"]: [pdf.Rect(region["rect"])]})
            count += n
            pages.update(affected)
        return edited if count else None, count, sorted(pages), before
    edited, count, pages = replace_pdf(original, arguments)
    return edited, count, pages, [{"original_text": arguments.original_text}]


def edit_one(context, arguments, target, input_hash, factory):
    identifier, expected = UUID(target["document_id"]), UUID(target["version_id"])
    with factory() as db:
        document = owned(db, context, identifier)
        suffix = PurePosixPath(document.name).suffix.lower()
        if document.name != arguments.filename or suffix not in MIME_TYPES:
            raise ToolFailure("invalid_arguments", "현재 텍스트 PDF, HWPX, HWP5, DOCX, XLSX의 내용 수정을 지원합니다.")
        versions = list(db.scalars(select(DocumentVersion).where(DocumentVersion.document_id == identifier)))
        cached = previous_result(versions, context.request_id, input_hash)
        if cached:
            return cached
        current = next((v for v in versions if v.is_current), None)
        if current is None or current.id != expected:
            raise ToolFailure("revision_conflict", "처리 중 최신 버전이 바뀌었습니다. 새 요청으로 다시 실행해 주세요.")
        original, checksum = read_original(current), current.sha256
        if target.get("sha256", checksum) != checksum:
            raise ToolFailure("revision_conflict", "질문 이후 문서 내용이 바뀌었습니다. 최신 파일에서 다시 확인해 주세요.")
    edited, count, pages, before_values = edit_bytes(original, suffix, arguments, target)
    if edited is None:
        return dict(status="unchanged", replacement_count=0, version_id=str(expected),
                    message="항목 값이 이미 요청한 값입니다." if arguments.original_text is None else "변경 전후 문자열이 같습니다.")
    published = None
    try:
        with factory() as db, db.begin():
            document = owned(db, context, identifier, lock=True)
            versions = list(db.scalars(select(DocumentVersion).where(DocumentVersion.document_id == identifier)))
            cached = previous_result(versions, context.request_id, input_hash)
            if cached:
                return cached
            old = next((v for v in versions if v.is_current), None)
            if old is None or old.id != expected or old.sha256 != checksum or document.name != arguments.filename:
                raise ToolFailure("revision_conflict", "문서 또는 버전이 변경되어 덮어쓰지 않았습니다.")
            digest = hashlib.sha256(edited).hexdigest()
            if any(v.sha256 == digest for v in versions):
                raise ToolFailure("invalid_arguments", "동일한 내용의 과거 버전이 존재합니다. 이번 수정은 적용하지 않았습니다.")
            version_id = uuid4()
            key = f"users/{context.user_id}/{identifier}/{version_id}{suffix}"
            published = storage_path(key)
            published.parent.mkdir(parents=True, exist_ok=True)
            with published.open("xb") as output:
                output.write(edited)
            old.is_current = False
            db.flush()
            meta = dict(request_id=str(context.request_id), input_hash=input_hash,
                previous_version_id=str(expected), original_text=arguments.original_text,
                replacement_text=arguments.replacement_text, field_hint=arguments.field_hint,
                operation="set_field" if arguments.original_text is None else "replace_text", before_values=before_values,
                replacement_count=count, pages=pages, document_format=suffix[1:])
            version = DocumentVersion(id=version_id, document_id=identifier,
                version_number=max(v.version_number for v in versions) + 1, sha256=digest,
                storage_key=key, mime_type=MIME_TYPES[suffix], byte_size=len(edited),
                is_current=True, extraction_status="pending", page_count=old.page_count if suffix == ".pdf" else None,
                artifacts={"uploaded_text_edit": meta})
            document.updated_at = func.now()
            db.add(version)
            db.flush()
            db.add(ProcessingJob(id=uuid4(), owner_id=context.user_id, version_id=version_id,
                                 stage="extract", pipeline_version="chat-upload-v1"))
            version_number = version.version_number
        return dict(status="updated", version_id=str(version_id), version_number=version_number,
                    replacement_count=count, pages=pages, file_status="ready", index_status="pending")
    except BaseException:
        if published is not None:
            cleanup_unpublished(published, version_id, factory)
        raise


def batch_snapshot(context, arguments, input_hash, factory):
    key = "uploaded-text:" + str(context.request_id)
    attachment_ids = sorted(str(ref.document_id) for ref in context.uploaded_attachments)
    with factory() as db, db.begin():
        existing = db.scalar(select(AgentRun).where(AgentRun.owner_id == context.user_id,
                                                   AgentRun.idempotency_key == key))
        if existing is None:
            documents = targets(db, context, arguments.filename)
            if not documents:
                raise ToolFailure("not_found", "현재 공고의 준비 폴더에 해당 파일명이 없습니다.")
            state = dict(input_hash=input_hash, arguments=arguments.model_dump(),
                         conversation_id=str(context.conversation_id), announcement_id=context.announcement_id,
                         attachment_document_ids=attachment_ids,
                         targets=documents, results={})
            db.execute(insert(AgentRun).values(id=uuid4(), owner_id=context.user_id, idempotency_key=key,
                current_step=STEP, status="running", locked_by=key,
                lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=15), state=state)
                .on_conflict_do_nothing(index_elements=["owner_id", "idempotency_key"]))
            existing = db.scalar(select(AgentRun).where(AgentRun.owner_id == context.user_id,
                                                       AgentRun.idempotency_key == key))
        if (existing.current_step != STEP or existing.state.get("input_hash") != input_hash or
                existing.state.get("conversation_id") != str(context.conversation_id) or
                existing.state.get("attachment_document_ids", []) != attachment_ids):
            raise ToolFailure("invalid_arguments", "같은 요청 ID의 수정 대상이나 내용이 달라졌습니다.")
        if (existing.state.get("announcement_id", context.announcement_id) != context.announcement_id or
                any(target.get("announcement_id") != context.announcement_id for target in existing.state["targets"])):
            raise ToolFailure("permission_denied", "이전 요청에 다른 준비 폴더의 문서가 포함되어 있습니다. 새 메시지로 다시 요청해 주세요.")
        return existing.id, dict(existing.state)


def record_result(run_id, context, target_id, result, factory):
    with factory() as db, db.begin():
        run = db.scalar(select(AgentRun).where(AgentRun.id == run_id,
            AgentRun.owner_id == context.user_id).with_for_update())
        state = dict(run.state)
        state["results"] = {**state["results"], target_id: result}
        run.state = state
        run.updated_at = func.now()


def replace_uploaded_document_text(context, arguments, *, session_factory=None):
    factory = session_factory or get_session_factory()
    excluded = {"field_direction"} if arguments.field_direction is None else None
    input_hash = hashlib.sha256(arguments.model_dump_json(exclude=excluded).encode()).hexdigest()
    if context.resolved_edit_targets:
        input_hash = hashlib.sha256((input_hash + json.dumps(
            [target.model_dump(mode="json") for target in context.resolved_edit_targets], sort_keys=True)).encode()).hexdigest()
    run_id, state = batch_snapshot(context, arguments, input_hash, factory)
    policy = "chat_attachments_current_preparation" if context.uploaded_attachments else "all_exact_filename_current_preparation"
    log.info("uploaded_text_targets request_id=%s run_id=%s announcement_id=%s count=%s policy=%s",
             context.request_id, run_id, context.announcement_id, len(state["targets"]), policy)
    results = []
    for target in state["targets"]:
        result = state["results"].get(target["document_id"])
        if result is None or result["status"] == "failed":
            try:
                result = edit_one(context, arguments, target, input_hash, factory)
            except ToolFailure as error:
                result = dict(status="failed", error_code=error.result.error.code,
                              message=error.result.error.message, replacement_count=0)
            except Exception:
                log.exception("Uploaded document edit failed | request=%s document=%s", context.request_id, target["document_id"])
                result = dict(status="failed", error_code="internal_error",
                              message="문서 수정 중 오류가 발생했습니다.", replacement_count=0)
            record_result(run_id, context, target["document_id"], result, factory)
        log.info("uploaded_text_result request_id=%s document_id=%s status=%s error_code=%s message=%s",
                 context.request_id, target["document_id"], result["status"], result.get("error_code"), result.get("message"))
        results.append({**target, **result, "download_url":
            f"/api/preparations/{target['preparation_id']}/files/{target['document_id']}"})
    failed = sum(r["status"] == "failed" for r in results)
    with factory() as db, db.begin():
        run = db.scalar(select(AgentRun).where(AgentRun.id == run_id,
            AgentRun.owner_id == context.user_id).with_for_update())
        run.status = "failed" if failed else "completed"
        run.finished_at = func.now()
    data = dict(run_id=str(run_id), total=len(results), updated=sum(r["status"] == "updated" for r in results),
                unchanged=sum(r["status"] == "unchanged" for r in results), failed=failed,
                replacement_count=sum(r.get("replacement_count", 0) for r in results),
                documents=results[:20], results_truncated=len(results) > 20,
                original_text=arguments.original_text, replacement_text=arguments.replacement_text)
    data["target_scope"] = "chat_attachments" if context.uploaded_attachments else "filename"
    while len(json.dumps(data, ensure_ascii=False)) > 16000 and data["documents"]:
        data["documents"].pop()
        data["results_truncated"] = True
    if failed:
        return ToolResult(status="error", data=data,
            error=ToolResult.failure("unavailable", f"전체 {len(results)}개 중 {failed}개를 수정하지 못했습니다.").error)
    return ToolResult(status="success", data=data)


def format_edit_result(result):
    data = result.data
    if "total" not in data:
        return result.error.message if result.error else "수정 결과를 확인하지 못했습니다."
    label = {"chat_attachments": "첨부 문서", "selected_files": "선택한 문서"}.get(
        data.get("target_scope"), "같은 파일명 문서"
    )
    lines = [f"{label} {data['total']}개 처리: 수정 {data['updated']}개, "
             f"변경 없음 {data['unchanged']}개, 실패 {data['failed']}개."]
    for item in data["documents"]:
        name = item["filename"].replace("`", "")
        prefix = name
        if item["status"] == "updated":
            lines.append(f"- {prefix}: {item['replacement_count']}곳 변경, 버전 {item['version_number']} "
                         f"[다운로드]({item['download_url']})")
        else:
            lines.append(f"- {prefix}: " + (item.get("message", "변경 전후 문자열이 같습니다.")))
    if data["results_truncated"]:
        lines.append(f"결과 목록은 처음 {len(data['documents'])}개만 표시했습니다. 전체 처리 내역은 실행 기록에 저장했습니다.")
    if data["updated"]:
        lines.append("원본 버전은 보존했으며 새 버전의 추출·임베딩을 등록했습니다. 회사정보는 다시 준비해 주세요.")
    return "\n\n".join(lines)
