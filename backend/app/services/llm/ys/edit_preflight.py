"""Read-only target resolution and questions before any stored file is changed."""
from pathlib import PurePosixPath
import re
from uuid import UUID, uuid4

import pymupdf as pdf
from sqlalchemy import select

from app.models import Document, DocumentVersion, Preparation
from app.services.llm.contracts import AgentContext, AttachedUpload, ToolFailure
from .uploaded_schemas import ReplaceUploadedTextInput
from .uploaded_pdf import char_bounds, lines_on, reformat_hint, resolve_field_values
from . import uploaded_documents as documents


def question(kind, text, *, choices=(), extra=None):
    return dict(id=str(uuid4()), kind=kind, text=text, choices=list(choices), **(extra or {}))


def choice(label, value):
    return {"label": label, "value": value}


def current_context(state):
    return AgentContext.model_validate(state["context"])


def pdf_candidates(content, arguments):
    try:
        document = pdf.open(stream=content, filetype="pdf")
    except Exception as error:
        raise ToolFailure("invalid_arguments", "PDF 원본을 읽지 못했습니다.") from error
    with document:
        if document.is_encrypted or document.get_sigflags() > 0:
            raise ToolFailure("invalid_arguments", "암호화되었거나 서명된 PDF는 자동 수정하지 않습니다.")
        try:
            return [{**field, "rect": list(field["rect"])} for field in resolve_field_values(document, arguments)]
        except ToolFailure:
            # A label in one table cell may have several possible values to its
            # right. Surface their exact geometry rather than guessing one.
            hint = reformat_hint(arguments.field_hint)
            label = re.compile(r"^\s*" + r"\s*".join(re.escape(c) for c in hint) + r"\s*[:：|]?\s*$")
            found = []
            for page in document:
                if arguments.page_number and arguments.page_number != page.number + 1:
                    continue
                lines = lines_on(page)
                for direction, chars in lines:
                    if not chars or not label.fullmatch("".join(c["c"] for c in chars)) or abs(direction[0] - 1) > .001:
                        continue
                    bounds, baseline = char_bounds(chars), chars[0]["origin"][1]
                    for _, other in lines:
                        if not other or other[0]["origin"][0] < bounds.x1 or abs(other[0]["origin"][1] - baseline) > 2:
                            continue
                        value = "".join(c["c"] for c in other).strip()
                        if value and len(value) <= 200 and not any(c in value for c in ":：|"):
                            found.append(dict(page_number=page.number + 1, original_text=value, rect=list(char_bounds(other))))
            return found


def inspect_plan(state, factory):
    plan, context = state["plan"], current_context(state)
    attachments = context.uploaded_attachments
    names = sorted({ref.filename for ref in attachments})
    if not plan.get("filename"):
        if len(names) == 1:
            plan = {**plan, "filename": names[0]}
        else:
            with factory() as db:
                available = list(db.scalars(select(Document.name).join(Preparation, Preparation.id == Document.preparation_id)
                    .where(*documents.scope(context)).distinct().order_by(Document.name).limit(30)))
            names = names or available
            return {"plan": plan, "question": question("filename", "어느 파일을 수정할까요? 파일명을 선택하거나 정확히 적어 주세요.",
                choices=[choice(name, name) for name in names]), "phase": "ask"}
    if names and plan["filename"] not in names:
        return {"question": question("filename", f"요청한 파일 ‘{plan['filename']}’과 첨부파일({', '.join(names)})이 다릅니다. "
            "첨부파일을 수정하려면 아래에서 선택해 주세요. 요청한 파일을 수정하려면 그 파일을 첨부한 뒤 이 질문에 파일명으로 답해 주세요.",
            choices=[choice(name, name) for name in names]), "phase": "ask"}
    if plan["filename"].lower().endswith(".xlsx") and state.get("unsupported_selector"):
        return {"phase": "failed", "answer": "XLSX는 전체 통합 문서의 텍스트·항목 교체만 지원합니다. 시트·셀 주소 지정 수정은 지원하지 않습니다."}
    context = context.model_copy(update={"resolved_edit_targets": ()})
    with factory() as db:
        targets = documents.targets(db, context, plan["filename"])
        if not targets:
            return {"plan": plan, "question": question("filename", "현재 준비 폴더에서 해당 파일을 찾지 못했습니다. 파일명을 다시 지정하거나 파일을 첨부해 주세요."), "phase": "ask"}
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
            return {**common, "question": question("field", f"{plan['filename']}의 어느 항목을 변경할까요? 항목명이나 변경 전 문자열을 적어 주세요."), "phase": "ask"}
        if not plan.get("replacement_text"):
            return {**common, "question": question("replacement", f"‘{plan.get('field_hint') or '지정한 문자열'}’ 항목을 어떤 값으로 변경할까요?"), "phase": "ask"}
        arguments = ReplaceUploadedTextInput.model_validate(plan)
        regions = state.get("selected_regions", {})
        originals = []
        for target in snapshots:
            target["regions"] = regions.get(target["document_id"], [])
            version = db.get(DocumentVersion, UUID(target["version_id"]))
            originals.append((target, version))
    # Release the DB session before rendering or making a conversion request.
    suffix = PurePosixPath(arguments.filename).suffix.lower()
    if suffix not in documents.MIME_TYPES:
        return {"phase": "failed", "answer": "현재 PDF, HWPX, HWP5, DOCX, XLSX 수정을 지원합니다."}
    for target, version in originals:
        content = documents.read_original(version)
        if suffix == ".pdf" and arguments.original_text is None and not target["regions"]:
            candidates = pdf_candidates(content, arguments)
            if len(candidates) > 30:
                return {**common, "question": question("page", "수정할 항목이 여러 페이지에 많습니다. 확인할 PDF 페이지 번호를 적어 주세요."), "phase": "ask"}
            if len(candidates) > 1 and len({c["original_text"] for c in candidates}) > 1:
                opts = [choice(f"{c['page_number']}쪽 · {c['original_text'][:80]}", str(index)) for index, c in enumerate(candidates)]
                opts.append(choice("표시한 항목 모두", "all"))
                return {**common, "question": question("location", f"{arguments.filename}에서 {arguments.field_hint}의 값이 여러 곳입니다. 어느 위치를 수정할까요?", choices=opts,
                    extra={"document_id": target["document_id"], "field_hint": arguments.field_hint, "candidates": candidates}), "phase": "ask"}
        try:
            # Verify a disposable result, with no version/job/source publication.
            documents.edit_bytes(content, suffix, arguments, target)
        except ToolFailure as error:
            message = error.result.error.message
            if suffix == ".pdf" and message == "지정한 페이지가 문서에 없습니다.":
                return {**common, "question": question("page", "해당 페이지가 문서에 없습니다. 수정할 PDF 페이지 번호를 다시 적어 주세요."), "phase": "ask"}
            if error.result.error.code == "invalid_arguments" and any(s in message for s in ("기존 값", "변경 전 문자열", "현재 값", "지정한 항목과")):
                return {**common, "question": question("original", message + "\n변경 전 문자열을 적거나 수정할 항목을 다시 지정해 주세요."), "phase": "ask"}
            return {"phase": "failed", "answer": message}
    return {**common, "question": None, "phase": "execute"}
