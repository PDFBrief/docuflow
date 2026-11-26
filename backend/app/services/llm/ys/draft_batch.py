"""Resolve all field assignments before issuing one revision-checked edit."""
import asyncio
import re
from collections import Counter

from pydantic import BaseModel, ConfigDict, Field

from app.services.llm.contracts import ToolResult
from .edit_dialogue import public_question
from .edit_dialogue_store import DialogueReply, DialogueStore
from .edit_preflight import choice, question
from .schemas import DraftFieldValues, GetDraftInput
from .service import compact_field_label, matches_exact_field_label
from .uploaded_schemas import AFFIRMATIVE_EDIT, non_editing_reason


class FieldAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    field_label: str = Field(min_length=1, max_length=300)
    replacement: str = Field(min_length=1, max_length=8000)


_QUOTES = re.compile(r"""'[^'\n]*'|"[^"\n]*"|‘[^’\n]*’|“[^”\n]*”""")
_JOIN = re.compile(
    r"(?:바꾸고|바꿔\s*주고|고치고|(?:수정|변경|입력|설정|교체)하고)\s*[,，]?\s*(?:그리고\s+)?"
    r"|(?<=로)\s*하고\s+"
    r"|(?:바꿔|고쳐|(?:수정|변경|입력)해)\s*(?:줘|주세요)[.!\s]*(?:[,，]\s*|그리고\s+|(?=\S))(?=[\w‘“])"
    r"|(?<=로)(?:\s*[,，]\s*|\s+(?:그리고|또한)\s+|\s*\n\s*)"
    r"|(?<=로)\s+(?=[\w·-]+(?:은|는|을|를)\s+)"
    r"|[,，]\s*(?=[\w·-]+(?:은|는|을|를)\s+)"
)
_FIELD = re.compile(r"(?P<label>[\w·() /-]+?)(?:란|항목)?(?:은|는|을|를|에)\s+(?P<value>.+)", re.S)
_DATE_VALUE = re.compile(r"(?P<label>[\w·() /-]+?)\s+(?P<value>[0-9]{4}\s*년\s*[0-9]{1,2}\s*월\s*[0-9]{1,2}\s*일)")
_SIMPLE = re.compile(r"(?P<label>[\w·-]+)\s+(?P<value>.+)", re.S)


def assignments_from_message(content, proposals):
    """Account for whole clauses, including a pair omitted by the model."""
    masked = _QUOTES.sub(lambda m: "_" * len(m[0]), content)
    joins = list(_JOIN.finditer(masked))
    if not joins and len(proposals) >= 2:
        # A list may omit particles and repeat the command only at the end.
        joins = list(re.finditer(r"[,，;\n]", masked))
    if not joins and len(proposals) < 2:
        return None
    end = AFFIRMATIVE_EDIT.search(masked)
    if not joins or not end or non_editing_reason(content):
        return []
    starts = [0] + [m.end() for m in joins]
    ends = [m.start() for m in joins] + [end.start()]
    assignments = []
    for start, stop in zip(starts, ends):
        clause = content[start:stop].strip()
        body = re.sub(r"(?:으로|로)$", "", clause).rstrip()
        separator = masked[stop:]
        if not body or (body == clause and not separator.startswith(("입력", ",", "，", ";", "\n"))):
            return []
        # Model-provided boundaries also support a field name containing spaces.
        for pair in proposals:
            pattern = (re.escape(pair.field_label) + r"(?:란|항목)?(?:은|는|을|를|에)?\s*"
                       + r"""(?:['"‘“])?""" + re.escape(pair.replacement) + r"""(?:['"’”])?""")
            if re.fullmatch(pattern, body):
                assignments.append(pair)
                break
        else:
            match = _FIELD.fullmatch(body) or _DATE_VALUE.fullmatch(body) or _SIMPLE.fullmatch(body)
            if not match:
                return []
            label, value = match["label"].strip(), match["value"].strip()
            if _QUOTES.fullmatch(value):
                value = value[1:-1]
            if not value.strip() or len(label) > 300 or len(value) > 8000:
                return []
            assignments.append(FieldAssignment(field_label=label, replacement=value))
    return assignments


def batch_arguments(state):
    values = {}
    for item in state["assignments"]:
        section_id = item["section_id"]
        if section_id in values:
            return None
        values[section_id] = item["replacement"]
    return DraftFieldValues(draft_id=state["draft_id"], expected_revision=state["revision"], values=values)


def batch_result(result, state):
    if result.error or result.missing_information:
        message = result.error.message if result.error else "\n".join(result.missing_information)
        return DialogueReply(message, {"type": "edit_result", "status": "failed"})
    options = {s["section_id"]: s for item in state["assignments"] for s in item["options"]}
    paths = Counter(s["field_label"] for s in options.values())
    leaves = Counter(s["field_label"].rsplit(" > ", 1)[-1] for s in options.values())
    names = []
    for item in state["assignments"]:
        selected = options[item["section_id"]]
        path = selected["field_label"]
        name = path.rsplit(" > ", 1)[-1]
        if paths[path] > 1:
            name = f"{path} (양식 {selected['position'] + 1}번째 항목)"
        elif leaves[name] > 1:
            name = path
        names.append(f"‘{name}’")
    fields = ", ".join(names)
    text = f"초안의 {fields} 항목에 요청한 값을 반영했습니다." if result.data["changed"] else f"{fields} 항목에 이미 요청한 값이 있습니다."
    return DialogueReply(text, {"type": "draft_edit", "_draft_id": state["draft_id"],
                                "draftTitle": state["title"], "downloadUrl": result.data.get("download_url")})


def next_choice(state):
    for item in state["assignments"]:
        if "section_id" not in item:
            prompt = f"‘{item['field_label']}’에 ‘{item['replacement']}’을 입력할 위치를 선택해 주세요."
            return question("draft_section", prompt, choices=[
                choice(f"{s['field_label']} (양식 {s['position'] + 1}번째 항목)", s["section_id"])
                for s in item["options"]])
    return None


async def edit_assignments(get_tool, edit_tool, assignments, plan, title):
    context = edit_tool.context
    draft_id = context.selected_draft_id
    if not draft_id and (plan.target == "recent" or context.follows_draft and not title):
        draft_id = context.recent_draft_id
    if plan.target == "named" and not title:
        return "수정할 초안 제목을 확인해 주세요.", None
    state = {"workflow": "draft_edit", "task_id": str(context.request_id), "assignments": []}
    for pair in assignments:
        query = GetDraftInput(draft_id=draft_id, draft_title=title or "", latest_created=not draft_id and plan.target == "recent",
                              field_label=pair.field_label)
        result = ToolResult.model_validate_json(await get_tool.aexecute(query))
        data = result.data
        if result.error:
            return result.error.message, None
        if not data.get("draft_id"):
            return "\n".join(result.missing_information or ["수정할 초안을 선택해 주세요."]), None
        if title and not all(word.casefold() in data["title"].casefold() for word in title.split()):
            return "선택한 초안과 요청한 제목이 다릅니다. 수정할 초안을 확인해 주세요.", None
        draft_id = data["draft_id"]
        if state.get("revision", data["revision"]) != data["revision"]:
            return "조회 중 초안이 변경됐습니다. 다시 요청해 주세요.", None
        state.update(draft_id=draft_id, revision=data["revision"], title=data["title"])
        sections = data.get("sections", [])
        confirm_candidate = not sections
        if context.edit_dialogue_enabled and sections:
            confirm_candidate = len(sections) > 1 or (" " in pair.field_label and not matches_exact_field_label(
                sections[0]["field_label"], compact_field_label(pair.field_label)))
        if confirm_candidate and context.edit_dialogue_enabled:
            retry = query.model_copy(update={"draft_id": draft_id})
            date_retry = not sections and pair.field_label.endswith(("날짜", "일자"))
            if date_retry:
                # A qualified date may refer to an unlabelled signature date.
                date_query = retry.model_copy(update={"field_label": "년 월 일"})
                result = ToolResult.model_validate_json(await get_tool.aexecute(date_query))
            if not date_retry or not (result.error or result.data.get("sections")):
                retry._suggest_typos = True
                result = ToolResult.model_validate_json(await get_tool.aexecute(retry))
            if result.error:
                return result.error.message, None
            data = result.data
            if data.get("revision") != state["revision"]:
                return "조회 중 초안이 변경됐습니다. 다시 요청해 주세요.", None
        sections = data.get("sections", [])
        if not sections or data.get("has_more_sections"):
            return f"‘{pair.field_label}’의 위치를 확인할 수 없습니다. 구역명과 항목명을 포함해 다시 요청해 주세요. 초안은 그대로입니다.", None
        item = pair.model_dump()
        item["options"] = [{k: s[k] for k in ("section_id", "field_label", "position")} for s in sections]
        if len(sections) == 1 and not confirm_candidate:
            item["section_id"] = sections[0]["section_id"]
        state["assignments"].append(item)
    pending = next_choice(state)
    if pending:
        if not context.edit_dialogue_enabled:
            return pending["text"] + " 구역명을 포함해 다시 요청해 주세요.", None
        store = DialogueStore(context)
        recorded = await asyncio.to_thread(store.recorded)
        if recorded and recorded.get("reply"):
            previous = recorded["reply"]
            return previous["content"], previous["interaction"]
        reply = await asyncio.to_thread(store.save, {**state, "question": pending, "phase": "ask"},
                                        DialogueReply(pending["text"], public_question(pending)))
    else:
        args = batch_arguments(state)
        if args is None:
            return "같은 칸이 두 번 지정되었습니다. 각 칸에 넣을 값을 하나씩 적어 주세요.", None
        result = ToolResult.model_validate_json(await edit_tool.aexecute(args))
        reply = batch_result(result, state)
    return str(reply), reply.interaction
