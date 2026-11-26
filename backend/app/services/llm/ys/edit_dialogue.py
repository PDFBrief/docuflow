"""Explicit upload-edit question replies backed by existing chat records."""
from app.services.chat_progress import report_progress
from datetime import datetime, timedelta, timezone
import json
import os
import re
from uuid import UUID, uuid4, uuid5

from app.services.llm.contracts import AgentContext, ResolvedEditTarget, ToolFailure, ToolResult
from .edit_dialogue_store import DialogueReply, DialogueStore
from .edit_dialogue_schemas import (FOLLOWUP_PROMPT, VALUE_ANSWER_PROMPT, FollowupPlan, QuestionValueAnswer, PartialEditPlan,
    cancellation, strict_choice, validate_followup)
from .edit_preflight import inspect_plan, question, choice
from .uploaded_schemas import AFFIRMATIVE_EDIT, ReplaceUploadedTextInput, non_editing_reason
from .uploaded_documents import format_edit_result, replace_uploaded_document_text
from .uploaded_pdf import FIELD_MATCH_VERSION


def public_question(value):
    workflow = "draft_edit" if value["kind"] == "draft_section" else "uploaded_document_edit"
    return {"type": "edit_question", "workflow": workflow, "questionId": value["id"], "kind": value["kind"], "prompt": value["text"],
        "inputMode": "choice" if value["choices"] else "text",
        "choices": [{"label": item["label"], "answer": str(index + 1)} for index, item in enumerate(value["choices"])]}


def question_text(value):
    lines = [value["text"]]
    lines += [f"{index + 1}. {item['label']}" for index, item in enumerate(value["choices"])]
    return "\n\n".join(lines)


def apply_answer(state, answer):
    pending = state["question"]
    if answer.get("question_id") != pending["id"]:
        return {"phase": "ask", "question": {**pending, "id": str(uuid4()), "text": "이전 질문의 답변은 적용하지 않았습니다.\n" + pending["text"]}}
    plan, context = dict(state["plan"]), dict(state["context"])
    provenance = dict(state.get("provenance", {}))
    data = answer.get("patch", {})
    selected = answer.get("selection")
    kind = pending["kind"]
    if answer.get("action") == "cancel" or kind == "version" and selected == "cancel":
        return {"phase": "cancelled", "answer": "대기 중인 문서 수정을 취소했습니다. 파일은 변경하지 않았습니다."}
    if kind == "version":
        if selected == "latest":
            return {"phase": "inspect", "refresh_versions": True, "targets": [], "selected_regions": {}}
        return {"phase": "ask", "question": question("reattach", "최신 파일을 첨부해 주세요. 기존 항목과 변경할 값은 유지하고 있습니다.")}
    if kind == "reattach":
        if not answer.get("fresh_attachments"):
            return {"phase": "ask", "question": {**pending, "id": str(uuid4())}}
        context.update(uploaded_attachments=answer["fresh_attachments"], stale_attachments=answer.get("fresh_attachments_stale", False))
        return {"phase": "inspect", "context": context, "targets": [], "selected_regions": {}, "refresh_versions": False}
    if kind == "filename" and selected == "all" and any(item["value"] == "all" for item in pending["choices"]):
        filenames = [item["value"] for item in pending["choices"] if item["value"] != "all"]
        return {"phase": "inspect", "plan": {**plan, "filename": None},
            "batch_filenames": filenames, "targets": [], "selected_regions": {},
            "revision": state.get("revision", 0) + 1}
    if kind == "location":
        if any(candidate.get("field_label") and candidate.get("field_match_version") != FIELD_MATCH_VERSION
               for candidate in pending["candidates"]):
            return {"phase": "failed", "answer": "이 카드의 후보 위치를 다시 확인해야 합니다. 수정 요청을 다시 보내 주세요."}
        if selected is None and data.get("page_number"):
            candidates = [c for c in pending["candidates"] if c.get("page_number") == data["page_number"]]
        elif selected == "all":
            candidates = pending["candidates"]
        elif selected is not None and str(selected).isdigit() and int(selected) < len(pending["candidates"]):
            candidates = [pending["candidates"][int(selected)]]
        else:
            candidates = []
        if not candidates or len(candidates) > 1 and selected != "all":
            return {"phase": "ask", "question": {**pending, "id": str(uuid4()), "text": "위치를 하나로 확정하지 못했습니다. 목록의 번호를 선택해 주세요.\n" + pending["text"]}}
        return {"phase": "inspect", "selected_regions": {**state.get("selected_regions", {}), pending["document_id"]: candidates},
            "revision": state.get("revision", 0) + 1}
    allowed = {"filename": (), "field": ("field_hint", "original_text"), "replacement": ("replacement_text",),
               "original": ("original_text", "field_hint", "page_number"), "page": ("page_number",)}
    keys = ("field_hint", "original_text", "replacement_text", "page_number") if answer.get("action") == "revise" else allowed.get(kind, ())
    fields = {key: data[key] for key in keys if data.get(key) is not None}
    value = selected if selected is not None else data.get("value")
    if answer.get("action") == "revise":
        value = None
    if kind == "filename" and value:
        fields["filename"] = value
        if answer.get("fresh_attachments"):
            context.update(uploaded_attachments=answer["fresh_attachments"], stale_attachments=False)
    elif kind == "replacement" and value:
        fields["replacement_text"] = value
    elif kind == "field" and value and not fields.get("original_text"):
        fields["field_hint"] = value.removesuffix("란").strip()
    elif kind == "original" and value and not fields.get("field_hint"):
        fields["original_text"] = value
    # Merely naming a new field cannot silently remove an explicit before-value
    # condition. A new assignment must be expressed by the user, not inferred.
    if data.get("field_hint") and data.get("replacement_text") and answer.get("assignment"):
        fields["original_text"] = None
    if not fields:
        return {"phase": "ask", "question": {**pending, "id": str(uuid4()), "text": "답변을 확인하지 못했습니다.\n" + pending["text"]}}
    if fields.get("original_text") or ("field_hint" in fields and fields["field_hint"] != plan.get("field_hint")):
        fields["field_direction"] = None
    updated = PartialEditPlan.model_validate({**plan, **fields}).model_dump()
    for key, value in fields.items():
        provenance[key] = {"message_id": answer["message_id"], "value": value}
    clear_regions = any(key in fields for key in ("filename", "field_hint", "original_text", "page_number"))
    return {"plan": updated, "context": context, "provenance": provenance, "phase": "inspect",
        "needs_original": False if fields.get("original_text") or answer.get("assignment") else state.get("needs_original", False),
        "selected_regions": {} if clear_regions else state.get("selected_regions", {}),
        "targets": [] if "filename" in fields else state.get("targets", []), "revision": state.get("revision", 0) + 1}



class EditDialogue:
    def __init__(self, context, *, session_factory=None):
        self.context = context
        self.store = DialogueStore(context, session_factory)

    def recover(self, recorded):
        cached = recorded.get("reply")
        if cached:
            return DialogueReply(cached["content"], cached.get("interaction"))
        return self.run(recorded["state"])

    def execute_batch(self, state, context, frozen):
        failures = state["preflight_failures"]
        results = [dict(target, status="failed", message=failures[target["document_id"]])
                   for target in state["targets"] if target["document_id"] in failures]
        failed = len(results)
        total, updated, unchanged, truncated = failed, 0, 0, False
        filenames_by_id = {UUID(target["document_id"]): target["filename"] for target in state["targets"]}
        for filename in state["batch_filenames"]:
            selected = tuple(target for target in frozen if filenames_by_id[target.document_id] == filename
                             and str(target.document_id) not in failures)
            if not selected:
                continue
            selected_ids = {target.document_id for target in selected}
            file_context = context.model_copy(update={
                "request_id": uuid5(context.request_id, filename),
                "resolved_edit_targets": selected,
                "uploaded_attachments": tuple(ref for ref in context.uploaded_attachments if ref.document_id in selected_ids),
            })
            try:
                result = replace_uploaded_document_text(file_context,
                    ReplaceUploadedTextInput.model_validate({**state["plan"], "filename": filename}),
                    session_factory=self.store.factory)
            except ToolFailure as error:
                for _ in selected:
                    results.append(dict(filename=filename, status="failed", message=error.result.error.message))
                total += len(selected)
                failed += len(selected)
                continue
            data = result.data
            total += data["total"]
            updated += data["updated"]
            unchanged += data["unchanged"]
            failed += data["failed"]
            results.extend(data["documents"])
            truncated |= data["results_truncated"]
        data = dict(total=total, updated=updated, unchanged=unchanged, failed=failed,
                    documents=results[:20], results_truncated=truncated or len(results) > 20,
                    target_scope="selected_files")
        if failed:
            error = ToolResult.failure("unavailable", "일부 파일을 수정하지 못했습니다.").error
            return ToolResult(status="error", data=data, error=error)
        return ToolResult(status="success", data=data)

    def run(self, state):
        state = dict(state)
        if state["phase"] == "inspect":
            report_progress("수정할 위치 확인 중")
            try:
                state.update(inspect_plan(state, self.store.factory))
            except ToolFailure as error:
                state.update(phase="failed", answer=error.result.error.message)
        if state["phase"] == "ask":
            reply = DialogueReply(question_text(state["question"]), public_question(state["question"]))
        elif state["phase"] == "execute":
            report_progress("수정 내용을 문서에 반영 중")
            # Persist the exact frozen plan before publishing a new file. A retry
            # uses the existing writer's deterministic request key and result.
            self.store.save(state)
            context = AgentContext.model_validate(state["context"])
            frozen = tuple(ResolvedEditTarget.model_validate({key: target[key]
                for key in ("document_id", "version_id", "sha256", "regions")}) for target in state["targets"])
            context = context.model_copy(update={
                "request_id": uuid5(UUID(state["task_id"]), "plan:" + str(state.get("revision", 0))),
                "resolved_edit_targets": frozen})
            try:
                if state.get("batch_filenames"):
                    result = self.execute_batch(state, context, frozen)
                else:
                    result = replace_uploaded_document_text(context, ReplaceUploadedTextInput.model_validate(state["plan"]),
                        session_factory=self.store.factory)
                state.update(phase="completed" if result.status == "success" else "failed", answer=format_edit_result(result))
            except ToolFailure as error:
                state.update(phase="failed", answer=error.result.error.message)
            state["question"] = None
            reply = DialogueReply(state["answer"], {"type": "edit_result", "status": state["phase"]})
        else:
            state["question"] = None
            reply = DialogueReply(state.get("answer", "수정 질문을 종료했습니다."),
                {"type": "edit_result", "status": state["phase"]})
        return self.store.save(state, reply)

    def start(self, plan, content):
        recorded = self.store.recorded()
        if recorded:
            return self.recover(recorded)
        plan = dict(plan)
        needs_original = plan.pop("needs_original", False)
        selectors = content
        for value in plan.values():
            if isinstance(value, str) and value:
                selectors = selectors.replace(value, " ")
        state = dict(task_id=str(self.context.request_id), context=self.context.model_dump(mode="json"), plan=plan,
            provenance={key: {"message_id": str(self.context.request_id), "value": value} for key, value in plan.items() if value is not None},
            participants=[str(self.context.request_id)], phase="inspect", targets=[], selected_regions={},
            revision=0, refresh_versions=False, needs_original=needs_original,
            expires_at=(datetime.now(timezone.utc) + timedelta(seconds=int(os.getenv("EDIT_DIALOGUE_TTL_SECONDS", "28800")))).isoformat(),
            unsupported_selector=bool(re.search(r"시트|탭|\b(?:sheet\d*|cell)(?![A-Za-z0-9_])|\b[A-Za-z]{1,3}\d+(?![A-Za-z0-9_])", selectors, re.I)))
        return self.run(state)

    def answer(self, state, patch, *, selection=None, action="answer"):
        if state.get("expires_at", "") < datetime.now(timezone.utc).isoformat():
            return self.run({**state, "phase": "cancelled", "answer": "수정 질문의 유효기간이 지났습니다. 새 수정 요청을 보내 주세요."})
        response = dict(question_id=str(self.context.reply_to_question_id), message_id=str(self.context.request_id),
            patch=patch, selection=selection, action=action, assignment=False)
        if self.context.current_attachments:
            response.update(fresh_attachments=[ref.model_dump(mode="json") for ref in self.context.uploaded_attachments],
                fresh_attachments_stale=self.context.stale_attachments)
        return self.run({**state, **apply_answer(state, response)})

    def repeat(self, state, notice):
        return self.store.save(state, DialogueReply(notice + "\n\n" + question_text(state["question"]),
            public_question(state["question"])))


def different_edit_target(content, filename):
    # Plain values such as "초안" and filenames such as "초안.pdf" remain valid.
    instruction = content.replace(filename, " ") if filename else content
    instruction = re.sub(r"'[^'\n]*'|\"[^\"\n]*\"|‘[^’\n]*’|“[^”\n]*”", " ", instruction)
    draft_target = re.search(r"(?:생성|작성)(?:한|된)\s*초안|(?:^|\s)초안(?:\s|의|을|를|에서|$)", instruction)
    if draft_target and re.search(r"작성|생성|만들어|보여|수정|바꿔|변경|고쳐|편집", instruction):
        return True
    names = re.findall(r"""[^\s"'‘’“”<>]+\.(?:pdf|hwpx?|docx|xlsx)""", content, re.I)
    return any(name != filename for name in names)


def literal_question_value(content, kind):
    """The dedicated card already identifies the slot for a plain value."""
    limits = {"replacement": 500, "original": 200, "field": 100, "filename": 255}
    value = content.strip()
    if kind not in limits or len(value) > limits[kind] or not re.fullmatch(r"[\w./@:+(),-]+", value):
        return None
    if AFFIRMATIVE_EDIT.search(value) or non_editing_reason(value):
        return None
    # Sentence-like replies still go through bounded extraction; do not store
    # grammatical suffixes or a fresh instruction as the literal replacement.
    if re.search(r"(?:으로|로|이요|요|입니다|해줘|알려줘)$|방법|절차|어떻게|무엇", value):
        return None
    return value


async def handle_followup(dialogue, content, ask_json):
    """Called only for an explicit question-card reply, never normal chat."""
    import asyncio
    recorded = await asyncio.to_thread(dialogue.store.recorded)
    if recorded:
        return await asyncio.to_thread(dialogue.recover, recorded)
    try:
        state = await asyncio.to_thread(dialogue.store.load_question, dialogue.context.reply_to_question_id)
    except ToolFailure as error:
        return DialogueReply(error.result.error.message, {"type": "edit_result", "status": "stale"})
    pending = state["question"]
    if state.get("workflow") == "draft_edit":
        from .draft_choices import answer_draft_choice
        return await asyncio.to_thread(answer_draft_choice, dialogue, state, content)
    if cancellation(content):
        return await asyncio.to_thread(dialogue.answer, state, {}, action="cancel")
    if different_edit_target(content, state["plan"].get("filename")) and pending["kind"] != "filename":
        return await asyncio.to_thread(dialogue.repeat, state, "새 초안이나 다른 문서의 요청은 아래 일반 채팅 입력창에서 보내 주세요. 이 질문의 파일은 변경하지 않았습니다.")
    try:
        selection = strict_choice(content, pending["choices"])
    except ValueError:
        return await asyncio.to_thread(dialogue.repeat, state, "제공된 선택지에서 선택해 주세요.")
    if selection is not None or pending["kind"] == "reattach" and dialogue.context.current_attachments:
        return await asyncio.to_thread(dialogue.answer, state, {}, selection=selection)
    literal = literal_question_value(content, pending["kind"])
    if literal is not None:
        return await asyncio.to_thread(dialogue.answer, state, {"value": literal})
    if pending["kind"] == "page":
        page = re.fullmatch(r"\s*(\d+)\s*(?:페이지|쪽)?\s*(?:이요|요)?[.!\s]*", content)
        if page and int(page[1]) > 0:
            return await asyncio.to_thread(dialogue.answer, state, {"page_number": int(page[1])})
    if pending["kind"] in ("page", "location"):
        hint = pending.get("field_hint", "").removesuffix("란").strip()
        label = r"\s*".join(re.escape(char) for char in hint if not char.isspace())
        page = re.fullmatch(r"\s*(\d+)\s*(?:페이지|쪽)(?:\s*의)?(?:\s*" + label +
            r"(?:란|항목)?)?\s*(?:으로|로)?\s*(?:해\s*줘|이요|요)?[.!\s]*", content)
        if page and int(page[1]) > 0:
            return await asyncio.to_thread(dialogue.answer, state, {"page_number": int(page[1])})
    try:
        prompt = VALUE_ANSWER_PROMPT if pending["kind"] == "replacement" else FOLLOWUP_PROMPT
        schema = QuestionValueAnswer if pending["kind"] == "replacement" else FollowupPlan
        raw = await ask_json(prompt + "\n현재 질문(JSON): " +
            json.dumps({"kind": pending["kind"], "text": pending["text"]}, ensure_ascii=False),
            content, schema, "uploaded_edit_followup")
        if pending["kind"] == "replacement":
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("Expected a value answer")
            candidates = [payload[key] for key in ("value", "replacement_text") if payload.get(key) is not None]
            if len(candidates) == 2 and candidates[0] != candidates[1]:
                raise ValueError("Conflicting new values")
            # Whitelist the requested slot before source validation. Fields
            # invented by the model cannot change or invalidate the old plan.
            value_answer = QuestionValueAnswer.model_validate({"action": payload.get("action"),
                "value": candidates[0] if candidates else None}, strict=True)
            answer = FollowupPlan(action=value_answer.action, value=value_answer.value)
        else:
            answer = FollowupPlan.model_validate_json(raw, strict=True)
        data = validate_followup(answer, content)
        if answer.action not in ("answer", "revise"):
            raise ValueError("Not a question answer")
        allowed = {"filename": {"value"}, "field": {"value", "field_hint", "original_text"},
            "replacement": {"value", "replacement_text"}, "original": {"value", "original_text", "field_hint", "page_number"},
            "page": {"page_number"}, "location": {"page_number"}}
        supplied = {key for key, value in data.items() if key != "action" and value is not None}
        if not supplied or not supplied <= allowed.get(pending["kind"], set()):
            raise ValueError("Answer must only fill the requested slot")
        return await asyncio.to_thread(dialogue.answer, state, data)
    except (ValueError, TypeError):
        return await asyncio.to_thread(dialogue.repeat, state, "질문에 필요한 답변만 입력해 주세요. 새 요청은 아래 일반 채팅 입력창을 이용해 주세요.")
