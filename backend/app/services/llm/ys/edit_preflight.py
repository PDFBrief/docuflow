"""Read-only target resolution and questions before any stored file is changed."""
from functools import cache
from pathlib import PurePosixPath
from uuid import UUID, uuid4

import pymupdf as pdf
from sqlalchemy import select

from app.models import Document, DocumentVersion, Preparation
from app.services.llm.contracts import AgentContext, AttachedUpload, ToolFailure
from .uploaded_schemas import ReplaceUploadedTextInput
from .pdf_field_selection import infer_field_aliases, select_field_labels
from .uploaded_pdf import discover_field_labels, resolve_field_values
from .date_fields import date_assignment
from .uploaded_hwp import edit_hwp
from .uploaded_hwpx import Package, hwpx_date_candidates
from . import uploaded_documents as documents


def question(kind, text, *, choices=(), extra=None):
    return dict(id=str(uuid4()), kind=kind, text=text, choices=list(choices), **(extra or {}))


def choice(label, value):
    return {"label": label, "value": value}


def filename_question(text, names):
    options = [choice(name, name) for name in names]
    if len(names) > 1:
        options.append(choice("모두 변경", "all"))
    return question("filename", text, choices=options)


def current_context(state):
    return AgentContext.model_validate(state["context"])


def pdf_candidates(content, arguments, *, infer_aliases=infer_field_aliases):
    try:
        document = pdf.open(stream=content, filetype="pdf")
    except Exception as error:
        raise ToolFailure("invalid_arguments", "PDF 원본을 읽지 못했습니다.") from error
    with document:
        if document.is_encrypted or document.get_sigflags() > 0:
            raise ToolFailure("invalid_arguments", "암호화되었거나 서명된 PDF는 자동 수정하지 않습니다.")
        if arguments.page_number and arguments.page_number > len(document):
            raise ToolFailure("invalid_arguments", "지정한 페이지가 문서에 없습니다.")
        fields = resolve_field_values(document, arguments, allow_missing=True)
        if not fields:
            labels = select_field_labels(arguments.field_hint, discover_field_labels(document, arguments.page_number),
                                         infer=infer_aliases)
            fields = [field for label in labels for field in resolve_field_values(
                document, arguments, field_label=label, allow_missing=True)]
        if not fields:
            raise ToolFailure("invalid_arguments", "지정한 항목과 현재 값을 PDF에서 찾지 못했습니다.")
        return [{**field, "rect": list(field["rect"])} for field in fields]


def inspect_plan(state, factory):
    plan, context = state["plan"], current_context(state)
    attachments = context.uploaded_attachments
    names = sorted({ref.filename for ref in attachments})
    batch_names = state.get("batch_filenames", [])
    if not batch_names and not plan.get("filename"):
        if len(names) == 1:
            plan = {**plan, "filename": names[0]}
        else:
            with factory() as db:
                available = list(db.scalars(select(Document.name).join(Preparation, Preparation.id == Document.preparation_id)
                    .where(*documents.scope(context)).distinct().order_by(Document.name).limit(30)))
            names = names or available
            return {"plan": plan, "question": filename_question(
                "어느 파일을 수정할까요? 파일명을 선택하거나 정확히 적어 주세요.", names), "phase": "ask"}
    filenames = batch_names or [plan["filename"]]
    if batch_names and names and not set(filenames).issubset(names):
        return {"phase": "failed", "answer": "선택한 파일 목록이 첨부파일과 달라졌습니다. 수정 요청을 다시 보내 주세요."}
    if names and not batch_names and plan["filename"] not in names:
        return {"question": filename_question(f"요청한 파일 ‘{plan['filename']}’과 첨부파일({', '.join(names)})이 다릅니다. "
            "첨부파일을 수정하려면 아래에서 선택해 주세요. 요청한 파일을 수정하려면 그 파일을 첨부한 뒤 이 질문에 파일명으로 답해 주세요.",
            names), "phase": "ask"}
    if not batch_names and plan["filename"].lower().endswith(".xlsx") and state.get("unsupported_selector"):
        return {"phase": "failed", "answer": "XLSX는 전체 통합 문서의 텍스트·항목 교체만 지원합니다. 시트·셀 주소 지정 수정은 지원하지 않습니다."}
    context = context.model_copy(update={"resolved_edit_targets": ()})
    with factory() as db:
        targets = []
        for filename in filenames:
            matches = documents.targets(db, context, filename)
            if not matches:
                if batch_names:
                    return {"phase": "failed", "answer": f"선택한 파일 ‘{filename}’을 현재 준비 폴더에서 찾지 못했습니다."}
                return {"plan": plan, "question": question("filename", "현재 준비 폴더에서 해당 파일을 찾지 못했습니다. 파일명을 다시 지정하거나 파일을 첨부해 주세요."), "phase": "ask"}
            targets.extend(matches)
        snapshots = []
        for target in targets:
            current = db.scalar(select(DocumentVersion).where(DocumentVersion.document_id == UUID(target["document_id"]), DocumentVersion.is_current.is_(True)))
            snapshots.append({**target, "version_id": str(current.id), "sha256": current.sha256, "regions": []})
        expected = state.get("targets", [])
        changed = any(target["version_id"] != fresh["version_id"] for target, fresh in zip(targets, snapshots))
        if expected:
            changed |= {t["document_id"]: (t["version_id"], t["sha256"]) for t in expected} != {
                t["document_id"]: (t["version_id"], t["sha256"]) for t in snapshots}
        if (changed or context.stale_attachments) and not state.get("refresh_versions"):
            return {"plan": plan, "question": question("version", "첨부 또는 질문 이후 문서가 변경됐습니다. 최신 버전에서 수정 내용을 다시 확인할까요?", choices=[
                choice("최신 버전으로 다시 확인", "latest"), choice("파일 다시 첨부", "reattach"), choice("수정 취소", "cancel")]), "phase": "ask"}
        if state.get("refresh_versions"):
            refs = tuple(AttachedUpload(document_id=UUID(t["document_id"]), version_id=UUID(t["version_id"]), filename=t["filename"]) for t in snapshots)
            context = context.model_copy(update={"uploaded_attachments": refs if attachments else (), "stale_attachments": False})
        common = {"plan": plan, "targets": snapshots, "context": context.model_dump(mode="json"), "refresh_versions": False}
        if state.get("needs_original") and not plan.get("original_text"):
            return {**common, "question": question("original", "현재 요청의 변경 전 문자열을 정확히 확인하지 못했습니다. 어떤 기존 값을 바꿀지 적어 주세요."), "phase": "ask"}
        if not plan.get("field_hint") and not plan.get("original_text"):
            subject = "선택한 파일들" if batch_names else plan["filename"]
            return {**common, "question": question("field", f"{subject}의 어느 항목을 변경할까요? 항목명이나 변경 전 문자열을 적어 주세요."), "phase": "ask"}
        if not plan.get("replacement_text"):
            return {**common, "question": question("replacement", f"‘{plan.get('field_hint') or '지정한 문자열'}’ 항목을 어떤 값으로 변경할까요?"), "phase": "ask"}
        regions = state.get("selected_regions", {})
        originals = []
        for target in snapshots:
            target["regions"] = regions.get(target["document_id"], [])
            version = db.get(DocumentVersion, UUID(target["version_id"]))
            originals.append((target, version))
    # Release the DB session before rendering or making a conversion request.
    failures = {}
    infer_aliases = cache(infer_field_aliases)
    for target, version in originals:
        arguments = ReplaceUploadedTextInput.model_validate({**plan, "filename": target["filename"]})
        suffix = PurePosixPath(arguments.filename).suffix.lower()
        try:
            if suffix not in documents.MIME_TYPES:
                raise ToolFailure("invalid_arguments", "현재 PDF, HWPX, HWP5, DOCX, XLSX 수정을 지원합니다.")
            if suffix == ".xlsx" and state.get("unsupported_selector"):
                raise ToolFailure("invalid_arguments", "XLSX는 시트·셀 주소 지정 수정을 지원하지 않습니다.")
            content = documents.read_original(version)
            if arguments.original_text is None and not target["regions"]:
                candidates = []
                if suffix == ".pdf":
                    candidates = pdf_candidates(content, arguments, infer_aliases=infer_aliases)
                elif date_assignment(arguments) and suffix == ".hwpx" and not arguments.page_number:
                    candidates = [item for item, _ in hwpx_date_candidates(Package(content), arguments)]
                elif date_assignment(arguments) and suffix == ".hwp" and not arguments.page_number:
                    candidates = edit_hwp(content, arguments, inspect_dates=True)[3]
                if suffix == ".pdf" and len(candidates) > 30:
                    return {**common, "question": question("page", "수정할 항목이 여러 페이지에 많습니다. 확인할 PDF 페이지 번호를 적어 주세요."), "phase": "ask"}
                if len(candidates) > 1 and (
                    any(c.get("field_label") or c.get("date_slot") or c.get("location") or c["original_text"] == "" for c in candidates)
                    or len({c["original_text"] for c in candidates}) > 1
                ):
                    opts = [choice(" · ".join(filter(None, (c.get("location") or f"{c['page_number']}쪽", c.get("field_label"),
                                        c["original_text"][:80] or "빈칸"))), str(index)) for index, c in enumerate(candidates)]
                    opts.append(choice("표시한 항목 모두", "all"))
                    return {**common, "question": question("location", f"{arguments.filename}에서 {arguments.field_hint}의 값이 여러 곳입니다. 어느 위치를 수정할까요?", choices=opts,
                        extra={"document_id": target["document_id"], "field_hint": arguments.field_hint, "candidates": candidates}), "phase": "ask"}
                target["regions"] = candidates
            # Verify a disposable result, with no version/job/source publication.
            documents.edit_bytes(content, suffix, arguments, target)
        except ToolFailure as error:
            message = error.result.error.message
            if batch_names:
                failures[target["document_id"]] = message
                continue
            if suffix == ".pdf" and message == "지정한 페이지가 문서에 없습니다.":
                return {**common, "question": question("page", "해당 페이지가 문서에 없습니다. 수정할 PDF 페이지 번호를 다시 적어 주세요."), "phase": "ask"}
            if error.result.error.code == "invalid_arguments" and any(s in message for s in ("기존 값", "변경 전 문자열", "현재 값", "지정한 항목과")):
                return {**common, "question": question("original", message + "\n변경 전 문자열을 적거나 수정할 항목을 다시 지정해 주세요."), "phase": "ask"}
            return {"phase": "failed", "answer": message}
    return {**common, "question": None, "phase": "execute", "preflight_failures": failures}
