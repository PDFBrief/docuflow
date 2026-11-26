"""Resolve structured draft edits against server-owned draft and section data."""

import asyncio
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from app.database import get_session_factory
from app.models import DraftSection
from app.services.llm.chat_attachments import FILENAME
from app.services.llm.contracts import ToolFailure, ToolResult
from app.services.llm.tools import AgentTool
from .draft_batch import FieldAssignment, assignments_from_message, edit_assignments
from .schemas import EditDraftInput, EditTarget, GetDraftInput
from .service import compact_field_label, scoped_draft
from .uploaded_schemas import AFFIRMATIVE_EDIT, field_assignment_pattern


class DraftEditPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: Literal["set_value", "replace", "delete", "rewrite", "insert_after"] | None = None
    target: Literal["recent", "named", "unspecified"] = "unspecified"
    draft_title: str | None = Field(default=None, max_length=500)
    section_heading: str | None = Field(default=None, max_length=250)
    field_label: str | None = Field(default=None, max_length=300)
    original_text: str | None = Field(default=None, max_length=8000)
    replacement: str | None = Field(default=None, max_length=8000)
    edits: list[FieldAssignment] | None = None


DRAFT_EDIT_PROMPT = (
    "현재 요청에서 기존 신청서 초안을 실제로 수정하라는 지시만 구조화하세요. "
    "조회, 방법 질문, 예시, 인용, 수정 금지, 새 초안 생성, 업로드 원본 수정은 action=null, edits=null입니다. "
    "같은 초안의 여러 항목에 각각 다른 값을 넣으면 action=set_value, edits에 모든 field_label과 replacement 쌍을 순서대로 넣으세요. "
    "여러 항목일 때 최상위 field_label, replacement는 null입니다. 단일 수정은 기존 필드에 넣고 edits=null입니다. "
    "항목 값 전체를 채우거나 바꾸면 set_value, 특정 원문 교체는 replace, 삭제는 delete, "
    "지시에 따른 재작성은 rewrite, 특정 원문 뒤 추가는 insert_after입니다. "
    "항목명과 새 값만 있는 지시는 set_value이며 original_text는 null입니다. 항목명을 기존 값에 복사하지 마세요. "
    "'작성일 2026년 11월 25일로 바꿔줘'에서 field_label은 '작성일', replacement는 '2026년 11월 25일'입니다. "
    "같은 이름의 여러 항목에 동일한 값을 넣으라는 요청도 하나의 set_value입니다. 범위 표현은 항목명에서 제외하세요. "
    "방금 작성한 초안을 가리키면 target=recent, 별도 제목으로 지정하면 named, 나머지는 unspecified로 반환하세요. "
    "선택한 파일 안에서 가리키는 표나 별지 제목은 section_heading에 원문 그대로 넣고 draft_title은 null로 두세요. "
    "구역명을 줄여 말해도 사용자가 지정한 구역 표현을 그대로 유지하세요. "
    "'구역명란 성명 새값으로 바꿔줘'에서는 section_heading에 구역명, field_label에 성명을 넣으세요. "
    "항목명은 오타까지 사용자의 표기 그대로 복사하세요. 번역하거나 맞춤법을 고치지 마세요. 파일명은 변경 전 값이 아닙니다. "
    "제목과 항목명은 요청에서 확인한 이름만 적으세요. 원문 일부를 바꿀 때 사용자가 지정한 기존 문구를 original_text에 적고, "
    "새 값이나 추가 문구는 사용자의 표현을 그대로 replacement에 적으세요. 인용부호는 값에서 제외하세요. "
    "빠진 내용은 null로 두세요. 첨부파일, 링크, 문서 ID, 초안 ID, 버전, 항목 ID를 선택하거나 추측하지 마세요."
)


def direct_assignment(instruction, labels, replacement):
    command = compact_field_label(instruction)
    ending = AFFIRMATIVE_EDIT.search(command)
    if not ending:
        return None
    matches = {}
    for label in labels:
        normalized = compact_field_label(label)
        if normalized and command.startswith(normalized):
            match = field_assignment_pattern(normalized, compact_field_label(replacement)).match(command)
            if match and match.end() > ending.start():
                matches[normalized] = label
    return next(iter(matches.values())) if len(matches) == 1 else None


def check_draft_selectors(context, draft_id, content, plan):
    """Recover a simple assignment only if it accounts for the entire instruction."""
    from .draft_inline_fields import template_inline_sections

    with get_session_factory()() as db:
        draft = scoped_draft(db, context, draft_id)
        instruction = content.strip()
        name = draft.title.removesuffix(" 초안")
        if name and instruction.startswith(name):
            instruction = instruction[len(name):].lstrip().removeprefix("에서").strip()
        if plan.action in {"replace", "set_value"} and plan.replacement and plan.replacement in instruction:
            labels = list(db.scalars(select(DraftSection.field_label).where(DraftSection.draft_id == draft.id)))
            leaves = [label.rsplit(" > ", 1)[-1] for label in labels]
            if plan.field_label:
                leaves.append(plan.field_label)
            label = direct_assignment(instruction, leaves, plan.replacement)
            if not label:
                label = direct_assignment(instruction, [s.field_label for s in template_inline_sections(
                    db, draft, context, compact_field_label(plan.field_label or instruction))],
                                          plan.replacement)
            if label:
                return plan.model_copy(update={"field_label": label, "original_text": None, "action": "set_value"})
        if ((not plan.field_label or compact_field_label(plan.field_label) in compact_field_label(instruction))
                and (not plan.original_text or plan.original_text in instruction)):
            return plan
    return None


def recover_assignment(content, plan):
    """Recover a literal assignment if the planner duplicated its new value as the old text."""
    if plan.action != "replace" or not plan.field_label or not plan.replacement or plan.original_text != plan.replacement:
        return plan
    command = content.strip()
    ending = AFFIRMATIVE_EDIT.search(command)
    if not ending:
        return plan
    match = re.fullmatch(re.escape(plan.field_label) + r"(?:란|항목)?(?:을|를|에)?\s+(.+?)(?:으로|로)\s*",
                         command[:ending.start()])
    if not match:
        return plan
    value = match[1].strip()
    if value.startswith(('"', "'", "‘", "“")) or re.search(r"→|->", value):
        return plan
    if plan.replacement not in (value, command[match.start(1):]) or not direct_assignment(command, [plan.field_label], value):
        return plan
    return plan.model_copy(update={"action": "set_value", "original_text": None, "replacement": value})


async def edit_requested_draft(get_tool: AgentTool, edit_tool: AgentTool, content: str, edit_json):
    context = edit_tool.context
    prompt = DRAFT_EDIT_PROMPT
    if context.selected_draft_id:
        prompt += " 사용자가 초안 카드에서 대상을 선택했습니다. 현재 요청이 다른 문서를 대상으로 삼으면 action=null입니다."
    try:
        plan = DraftEditPlan.model_validate_json(
            await edit_json(prompt, content, DraftEditPlan, "draft_edit_plan"), strict=True,
        )
    except (ValidationError, ValueError, TypeError):
        plan = DraftEditPlan()
    title = plan.draft_title if plan.draft_title and plan.draft_title in content else None
    command = content.strip()
    if title and command.startswith(title):
        command = command[len(title):].lstrip().removeprefix("에서").lstrip()
    proposals = list(plan.edits or [])
    if plan.action in {"set_value", "replace"} and plan.field_label and plan.replacement:
        pair = FieldAssignment(field_label=plan.field_label, replacement=plan.replacement)
        if pair not in proposals:
            proposals.append(pair)
    assignments = assignments_from_message(command, proposals)
    if assignments is not None:
        if not assignments:
            return "각 항목과 새 값을 ‘항목은 새 값으로 바꾸고 다음 항목은 새 값으로 바꿔줘’처럼 적어 주세요.", None
        return await edit_assignments(get_tool, edit_tool, assignments, plan, title)
    if plan.edits and len(plan.edits) == 1 and plan.action == "set_value" and not plan.field_label:
        plan = plan.model_copy(update=plan.edits[0].model_dump())
    if not plan.action or not (plan.field_label or plan.original_text):
        return "초안에서 수정할 항목명이나 원문과 변경할 내용을 함께 적어 주세요.", None

    parsed_plan = recover_assignment(content, plan)
    recovered_assignment = parsed_plan is not plan
    plan = parsed_plan
    if recovered_assignment and not context.edit_dialogue_enabled:
        return "수정할 항목과 새 값을 확인할 수 있도록 요청을 다시 입력해 주세요.", None
    action = plan.action
    if action == "set_value" and not plan.field_label:
        return "값을 입력할 항목명을 적어 주세요.", None
    replacement = plan.replacement if action in {"set_value", "replace", "insert_after"} else None
    if action in {"set_value", "replace", "insert_after"} and (not replacement or replacement not in content):
        return "초안에 넣을 새 값을 메시지에 정확히 적어 주세요.", None
    if action == "set_value" and replacement.startswith(plan.field_label + " "):
        # Some planners return the whole field/value phrase as the new value.
        # Strip the label only when the user's full command assigns the shorter value.
        value = replacement[len(plan.field_label):].lstrip()
        if direct_assignment(content, [plan.field_label], value):
            replacement = value
    typed_label = None
    if action == "set_value":
        assignment = field_assignment_pattern(None, replacement).match(content.strip())
        if assignment and direct_assignment(content, [assignment["label"]], replacement):
            typed_label = assignment["label"]
            if not direct_assignment(content, [plan.field_label], replacement):
                # A planner may silently correct a typo. Look up what the user actually typed.
                plan = plan.model_copy(update={"field_label": typed_label})
        elif not plan.draft_title:
            # Keep the explicitly named section even if the planner only returned the leaf.
            scoped = re.fullmatch(r"(?P<heading>[^\n]{1,250}?)란(?:의|에서|에)?\s+(?P<assignment>.+)", content.strip())
            if scoped:
                command = scoped["assignment"]
                field = field_assignment_pattern(None, replacement).match(command)
                if field and direct_assignment(command, [field["label"]], replacement):
                    plan = plan.model_copy(update={"section_heading": scoped["heading"].strip(),
                                                   "field_label": field["label"]})
            elif not plan.section_heading:
                # Preserve a spoken qualifier even when the model kept only the leaf.
                prefix, separator, _ = content.strip().partition(plan.field_label)
                if (separator and prefix.strip() and len(prefix + separator) <= 300
                        and prefix[-1].isspace() and direct_assignment(content, [prefix + separator], replacement)):
                    plan = plan.model_copy(update={"field_label": (prefix + separator).strip()})
    if action in {"replace", "insert_after"} and not plan.original_text:
        return "초안에서 바꾸거나 뒤에 내용을 추가할 기존 문구를 적어 주세요.", None
    if action == "rewrite" and len(content) > 2000:
        return "초안 재작성 요청을 2000자 이내로 줄여 주세요.", None

    draft_id = context.selected_draft_id
    title = plan.draft_title if plan.draft_title and plan.draft_title in content else None
    if draft_id is None and (plan.target == "recent" or (
        context.follows_draft and plan.target == "unspecified" and not title
    )):
        draft_id = context.recent_draft_id
    if draft_id is None and plan.target == "named" and not title:
        return "수정할 초안 카드에서 ‘이 초안 수정’을 누르거나 제목을 적어 주세요.", None
    old_text = plan.original_text if action != "set_value" else None
    invented = ((plan.field_label and compact_field_label(plan.field_label) not in compact_field_label(content))
                or (old_text and old_text not in content))
    lookup_title = (title or "") if plan.target != "recent" else ""
    if invented or (draft_id and old_text and FILENAME.search(content)):
        if not draft_id:
            scope = ToolResult.model_validate_json(await get_tool.aexecute(GetDraftInput(
                draft_title=lookup_title, latest_created=plan.target == "recent")))
            if scope.error:
                return scope.error.message, None
            if scope.missing_information:
                titles = [item["title"] for item in scope.data.get("drafts", [])]
                return "\n".join([*scope.missing_information, *titles]), None
            draft_id = scope.data["draft_id"]
        try:
            plan = await asyncio.to_thread(check_draft_selectors, context, draft_id, content, plan)
        except ToolFailure as error:
            return error.result.error.message, None
        if plan is None:
            return "요청에서 항목명이나 변경 전 문구를 확인할 수 없습니다. 양식의 항목명과 새 값을 적어 주세요.", None
        action = plan.action
    original = plan.original_text if action != "set_value" else None
    field_label = plan.field_label or ""
    heading = plan.section_heading
    if heading:
        if compact_field_label(heading) not in compact_field_label(content) or not field_label:
            return "초안에서 수정할 구역 제목과 항목명을 함께 적어 주세요.", None
        field_label = f"{heading} > {field_label}"
    draft = ToolResult.model_validate_json(await get_tool.aexecute(GetDraftInput(
        draft_id=draft_id, draft_title=lookup_title,
        latest_created=plan.target == "recent" and draft_id is None,
        field_label=field_label, text=original or "",
    )))
    resolved_draft_id = draft.data.get("draft_id")
    label = compact_field_label(plan.field_label or "")
    if (draft.status == "needs_input" and resolved_draft_id and action == "replace" and label
            and label == compact_field_label(original or "") and compact_field_label(content).count(label) == 1):
        # A single field reference may be duplicated by the planner as the old
        # value. Reuse the resolved draft and verify the exact stored field.
        draft = ToolResult.model_validate_json(await get_tool.aexecute(GetDraftInput(
            draft_id=resolved_draft_id, field_label=field_label,
        )))
        action, original = "set_value", None
    # A planner can put a real subsection heading in draft_title. Honor it
    # only if the selected draft contains that exact qualified field.
    if (title and draft_id and draft.data.get("title") and
            not all(word in draft.data["title"].casefold() for word in title.casefold().split())):
        if not field_label or (heading and compact_field_label(heading) != compact_field_label(title)):
            return "선택된 초안에서 요청하신 제목과 항목을 확인하지 못했습니다.", None
        field_label = f"{title} > {plan.field_label}"
        draft = ToolResult.model_validate_json(await get_tool.aexecute(GetDraftInput(
            draft_id=draft_id, field_label=field_label, text=original or "",
        )))
        title = None
    if draft.error:
        return draft.error.message, None
    sections = draft.data.get("sections", [])
    short_heading = sections and (" > " in field_label or " " in field_label.strip()) and not any(
        compact_field_label(field_label) in (compact_field_label(s["field_label"]),
                                            compact_field_label(s["field_label"].rsplit(" > ", 1)[-1])) for s in sections)
    suggest_typos = bool((draft.missing_information or short_heading or recovered_assignment) and draft.data.get("draft_id")
                         and action == "set_value" and field_label and context.edit_dialogue_enabled)
    if draft.missing_information and not suggest_typos:
        answer = "\n".join(draft.missing_information)
        if candidates := draft.data.get("drafts"):
            answer += "\n\n" + "\n".join(f"- {candidate['title']}" for candidate in candidates)
        return answer, None
    if title and not all(word in draft.data["title"].casefold() for word in title.casefold().split()):
        return "선택된 초안의 제목이 요청과 다릅니다. 수정할 초안 카드를 선택해 주세요.", None
    needs_choice = suggest_typos or draft.data["matched_sections"] != 1 or (
        original and (len(sections[0].get("matches", [])) > 1 or sections[0].get("has_more_matches"))
    )
    if needs_choice and context.edit_dialogue_enabled:
        from .draft_choices import ask_draft_choice
        choice_label = field_label
        if suggest_typos and typed_label and field_label == plan.field_label:
            choice_label = typed_label
        try:
            return await asyncio.to_thread(ask_draft_choice, context, draft.data, action, choice_label,
                                           original, replacement, content if action == "rewrite" else None,
                                           suggest_typos=suggest_typos)
        except ToolFailure as error:
            return error.result.error.message, None
    if needs_choice:
        return "초안에 같은 항목이나 문구가 여러 곳 있습니다. 상위 항목명까지 적어 주세요.", None

    section = draft.data["sections"][0]
    start_offset = None
    if original:
        matches = section.get("matches", [])
        if len(matches) != 1 or section.get("has_more_matches"):
            return "초안에서 해당 원문을 한 곳으로 특정하지 못했습니다. 정확한 문구를 적어 주세요.", None
        start_offset = matches[0]["start_offset"]
    else:
        if section["content_truncated"]:
            return "항목이 길어 한 번에 바꿀 수 없습니다. 수정할 원문을 지정해 주세요.", None
        original = section["content"]
        if not original.strip() and action != "set_value":
            return "이 항목은 비어 있습니다. 입력할 값을 지정해 주세요.", None

    arguments = EditDraftInput(
        draft_id=draft.data["draft_id"], expected_revision=draft.data["revision"],
        action=action, replacement=replacement,
        instruction=content if action == "rewrite" else None,
        target=EditTarget(section_id=section["section_id"], original_text=original, start_offset=start_offset),
    )
    arguments._single_edit_per_request = True
    result = ToolResult.model_validate_json(await edit_tool.aexecute(arguments))
    if result.error:
        return result.error.message, None
    if result.missing_information:
        return "\n".join(result.missing_information), None
    label = section["field_label"]
    answer = (f"초안의 ‘{label}’ 항목을 수정했습니다." if result.data["changed"]
              else f"초안의 ‘{label}’ 항목에 이미 요청한 값이 들어 있습니다.")
    return answer, {
        "type": "draft_edit", "_draft_id": draft.data["draft_id"],
        "draftTitle": draft.data["title"], "downloadUrl": result.data.get("download_url"),
    }
