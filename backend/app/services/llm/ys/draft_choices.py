"""Resolve ambiguous draft edits with the chat's persistent question cards."""
from uuid import UUID

from app.services.llm.contracts import ToolFailure
from .edit_dialogue import public_question
from .edit_dialogue_schemas import cancellation, choose
from .edit_dialogue_store import DialogueReply, DialogueStore
from .edit_preflight import choice, question
from .schemas import EditDraftInput, EditTarget, GetDraftInput, SelectedDraftFields
from .service import matching_sections, scoped_draft
from .tools import handle_edit_draft


def section_location(section):
    validation = (section.writing_rules or {}).get("draft_validation", {})
    target = validation.get("original_fill_target") or validation.get("fill_target") or {}
    locator = target.get("source_locator") or {}
    table = locator.get("table_index_in_section", locator.get("table_index"))
    parts = [f"양식 {section.position + 1}번째 항목"]
    if target.get("location"):
        parts.append(target["location"])
    elif target.get("page_number"):
        parts.append(f"{target['page_number']}쪽")
    if all(isinstance(n, int) for n in (table, target.get("row"), target.get("column"))):
        parts.append(f"표 {table + 1}, {target['row'] + 1}행 {target['column'] + 1}열")
    return f"{section.field_label} ({' · '.join(parts)})"


def ask_draft_choice(context, data, action, field_label, original, replacement, instruction, *, suggest_typos=False):
    store = DialogueStore(context)
    recorded = store.recorded()
    if recorded and recorded.get("reply"):
        saved = recorded["reply"]
        return saved["content"], saved["interaction"]
    with store.factory() as db:
        draft = scoped_draft(db, context, UUID(data["draft_id"]))
        if draft.revision != data["revision"]:
            return "질문을 준비하는 동안 초안이 변경되었습니다. 수정 요청을 다시 보내 주세요.", None
        ambiguous_fields = action == "set_value" and data.get("matched_sections", 0) > 1
        sections = matching_sections(db, draft, GetDraftInput(field_label=field_label or "", text=original or ""),
                                     context, suggest_typos=suggest_typos or ambiguous_fields)
        options, targets = [], {}
        for section in sections:
            label = section_location(section)
            offsets = [None]
            if original:
                offsets = []
                start = section.content.find(original)
                while start >= 0:
                    offsets.append(start)
                    start = section.content.find(original, start + 1)
            for offset in offsets:
                key = str(len(options) + 1)
                location = f"{label} · {offset + 1}번째 글자" if len(offsets) > 1 else label
                options.append(choice(location, key))
                targets[key] = {"section_id": str(section.id), "start_offset": offset}
        if not options:
            if suggest_typos:
                return f"‘{field_label}’과 비슷한 항목을 찾지 못했습니다. 양식에 적힌 항목명을 확인해 주세요.", None
            return "요청한 원문이 들어 있는 항목을 찾지 못했습니다.", None
        prompt = "어떤 항목을 수정할까요?"
        if suggest_typos:
            if len(options) == 1:
                prompt = f"‘{sections[0].field_label}’ 값을 ‘{replacement}’으로 바꿀까요?"
            else:
                prompt = f"‘{field_label}’과 비슷한 항목이 여러 곳 있습니다. 어느 항목을 ‘{replacement}’으로 바꿀까요?"
        elif action == "set_value" and len(options) > 1:
            options.append(choice("모두 변경", "all"))
        pending = question("draft_section", prompt, choices=options)
        state = dict(task_id=str(context.request_id), workflow="draft_edit", phase="ask", question=pending,
                     draft_id=str(draft.id), title=draft.title, revision=draft.revision, targets=targets,
                     action=action, original=original, replacement=replacement, instruction=instruction,
                     typo_confirmation=suggest_typos)
    reply = store.save(state, DialogueReply(pending["text"], public_question(pending)))
    return str(reply), reply.interaction


def restore_batch_options(dialogue, state):
    """Older pending cards saved just the section ID for an unambiguous match."""
    missing = [item for item in state["assignments"] if "options" not in item]
    if not missing:
        return
    with dialogue.store.factory() as db:
        draft = scoped_draft(db, dialogue.context, UUID(state["draft_id"]))
        for item in missing:
            sections = matching_sections(db, draft, GetDraftInput(section_id=item["section_id"]), dialogue.context)
            if not sections:
                raise ToolFailure("revision_conflict", "선택한 항목이 변경되었습니다. 다시 요청해 주세요.")
            section = sections[0]
            item["options"] = [dict(section_id=str(section.id), field_label=section.field_label, position=section.position)]


def answer_draft_choice(dialogue, state, content):
    store = dialogue.store
    pending = state["question"]
    response = content.strip().rstrip(".!").strip()
    if cancellation(content) or (state.get("typo_confirmation") and response in {"아니요", "아니오"}):
        reply = DialogueReply("초안 수정을 취소했습니다.", {"type": "edit_result", "status": "cancelled"})
    else:
        key = choose(content, pending["choices"])
        if state.get("typo_confirmation") and len(pending["choices"]) == 1 and response in {"네", "예", "확인"}:
            key = pending["choices"][0]["value"]
        if key is None:
            return store.save(state, DialogueReply("수정할 항목을 목록에서 선택해 주세요.", public_question(pending)))
        if "assignments" in state:
            from .draft_batch import batch_arguments, batch_result, next_choice
            item = next(item for item in state["assignments"] if "section_id" not in item)
            item["section_id"] = key
            pending = next_choice(state)
            if pending:
                return store.save({**state, "question": pending}, DialogueReply(pending["text"], public_question(pending)))
            args = batch_arguments(state)
            if args is None:
                reply = DialogueReply("같은 칸이 두 번 지정되었습니다. 각 칸에 넣을 값을 하나씩 적어 주세요.",
                                      {"type": "edit_result", "status": "failed"})
            else:
                try:
                    restore_batch_options(dialogue, state)
                    reply = batch_result(handle_edit_draft(dialogue.context, args), state)
                except ToolFailure as error:
                    reply = DialogueReply(error.result.error.message, {"type": "edit_result", "status": "failed"})
            return store.save({**state, "phase": reply.interaction.get("status", "completed"), "question": None}, reply)
        targets = state["targets"]
        selected = list(targets.values()) if key == "all" else [targets[key]]
        common = dict(draft_id=state["draft_id"], expected_revision=state["revision"])
        try:
            if state["action"] == "set_value":
                args = SelectedDraftFields(**common, section_ids=[s["section_id"] for s in selected],
                                           replacement=state["replacement"])
            else:
                target = selected[0]
                original = state["original"]
                if original is None:
                    with store.factory() as db:
                        draft = scoped_draft(db, dialogue.context, UUID(state["draft_id"]))
                        matches = matching_sections(db, draft, GetDraftInput(section_id=target["section_id"]), dialogue.context)
                        if not matches or not matches[0].content.strip() or len(matches[0].content) > 8000:
                            raise ToolFailure("invalid_arguments", "해당 항목에서 수정할 원문을 지정해 주세요.")
                        original = matches[0].content
                args = EditDraftInput(**common, action=state["action"], target=EditTarget(**target, original_text=original),
                                      replacement=state["replacement"], instruction=state["instruction"])
                args._single_edit_per_request = True
            result = handle_edit_draft(dialogue.context, args)
            if result.error:
                raise ToolFailure(result.error.code, result.error.message)
            if result.missing_information:
                reply = DialogueReply("\n".join(result.missing_information), {"type": "edit_result", "status": "failed"})
            else:
                label = (f"선택한 항목 {len(selected)}곳" if key == "all"
                         else next(c["label"] for c in pending["choices"] if c["value"] == key))
                text = f"{label}에 요청한 내용을 반영했습니다." if result.data["changed"] else f"{label}에 이미 요청한 값이 있습니다."
                reply = DialogueReply(text, {"type": "draft_edit", "_draft_id": state["draft_id"],
                                             "draftTitle": state["title"], "downloadUrl": result.data.get("download_url")})
        except ToolFailure as error:
            reply = DialogueReply(error.result.error.message, {"type": "edit_result", "status": "failed"})
    return store.save({**state, "phase": reply.interaction.get("status", "completed"), "question": None}, reply)
