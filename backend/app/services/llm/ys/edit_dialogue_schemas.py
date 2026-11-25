"""Partial user plans and question-bound answers; no model-supplied resource IDs."""
import re
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .uploaded_schemas import AFFIRMATIVE_EDIT, FIELD_POSITION, field_position, non_editing_reason


class PartialEditPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str | None = Field(default=None, min_length=1, max_length=255)
    original_text: str | None = Field(default=None, min_length=1, max_length=200)
    replacement_text: str | None = Field(default=None, min_length=1, max_length=500)
    field_hint: str = Field(default="", max_length=100)
    page_number: int | None = Field(default=None, ge=1)
    field_direction: Literal["right", "below"] | None = None

    @model_validator(mode="after")
    def single_line(self):
        for key in ("filename", "original_text", "replacement_text", "field_hint"):
            value = getattr(self, key)
            if value is not None and (any(c in value for c in "\n\r\x00") or value and not value.strip()):
                raise ValueError("Single-line values required")
        return self


class FollowupPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["answer", "revise", "unrelated", "new_request", "unclear"]
    value: str | None = Field(default=None, max_length=500)
    field_hint: str | None = Field(default=None, max_length=100)
    original_text: str | None = Field(default=None, max_length=200)
    replacement_text: str | None = Field(default=None, max_length=500)
    page_number: int | None = Field(default=None, ge=1)


class QuestionValueAnswer(BaseModel):
    """A new-value question cannot request a new field, before value or page."""
    model_config = ConfigDict(extra="forbid")
    action: Literal["answer", "revise", "unrelated", "unclear"]
    value: str | None = Field(default=None, max_length=500)


VALUE_ANSWER_PROMPT = (
    "업로드 문서 수정 질문이 새 값 하나를 요구합니다. 현재 답변에서 넣을 새 값만 value로 반환하세요. "
    "단순 답변은 action='answer', 명시적인 값 정정은 'revise', 다른 질문은 'unrelated', "
    "값을 확인할 수 없으면 'unclear'와 value=null입니다. "
    "현재 답변에 실제로 있는 문자열만 사용하세요. 항목명·기존 값·페이지를 추측하거나 반환하지 마세요."
)


PARTIAL_PROMPT = (
    "현재 사용자의 업로드 문서 수정 요청에서 인자를 JSON으로 추출하세요. 누락된 값은 null, 항목명 없음은 빈 문자열입니다. "
    "값을 추측하거나 과거 대화에서 가져오지 마세요. 파일명·기존 값·새 값·항목명은 현재 요청에 적힌 문자열 그대로입니다. "
    "항목을 바꿔 달라고만 하고 새 값을 말하지 않았다면 replacement_text는 반드시 null입니다. "
    "예: '문서.pdf의 대표자를 바꿔줘'는 filename='문서.pdf', field_hint='대표자', "
    "original_text=null, replacement_text=null, page_number=null입니다. "
    "'문서.pdf의 성명(법인명) 칸에 김민수를 입력해줘'는 field_hint='성명(법인명)', "
    "original_text=null, replacement_text='김민수'입니다. "
    "'문서.pdf의 이름에 김민수로 바꿔'는 field_hint='이름', original_text=null, replacement_text='김민수'입니다. "
    "항목명·전체 명령문·지침의 예시를 새 값으로 넣지 마세요. 대표자란의 '란'은 기존 값이 아닙니다. "
    "'이름을 김민수에서 박민수로 바꿔줘'처럼 이름 자체를 바꾸는 요청에서는 field_hint=''입니다. "
    "'담당자 이름을'이나 '이름란을'처럼 위치를 지정하면 해당 항목명을 유지하세요. "
    "'항목명 아래 빈칸', '항목명 오른쪽 칸'에서 방향 및 '빈칸'은 field_hint에 붙이지 마세요. field_direction은 서버가 확인하므로 null입니다. "
    "명시된 기존 값이 없으면 original_text=null입니다. '내용을'만 있고 항목명이 없으면 field_hint=''입니다. "
    "서버가 준 첨부파일명 목록이 한 종류이고 사용자가 첨부파일을 가리키면 그 파일명을 사용할 수 있습니다. "
    "파일이 여러 종류이면 선택을 추측하지 말고 filename=null입니다. 페이지 지정 없으면 page_number=null입니다."
)
FOLLOWUP_PROMPT = (
    "사용자는 업로드 문서 수정 질문 카드에서 답변하고 있습니다. 현재 질문이 요구한 값만 JSON으로 추출하세요. 도구를 호출하지 마세요. "
    "action은 answer(질문 답변), revise(기존 수정 내용 정정), unrelated(관계없는 질문/인사), "
    "new_request(별도의 새 수정 요청), unclear(판단 불가) 중 하나입니다. "
    "질문에서 요구한 단일 값은 value에 넣으세요. 질문과 다른 항목의 값을 추가하거나 기존 계획을 임의로 바꾸지 마세요. "
    "사용자의 현재 답변에 실제로 적힌 문자열만 추출하세요. 누락된 값은 null이고 문서 ID는 생성하지 마세요. "
    "새 이름을 묻는 질문에 '집게사장 말고 스폰지밥'이면 replacement_text='스폰지밥'으로 정정합니다. "
    "질문에 답한 '집게사장', '대표자', '회사.pdf'는 새로운 정보 검색 요청이 아닙니다. "
    "새 초안 작성·생성된 초안 수정·다른 문서 요청은 unrelated입니다. "
    "'이 공고 신청 기간은?'처럼 다른 질문이면 unrelated입니다. '첫 번째요'의 선택 해석은 서버가 담당합니다."
)


def validated_initial(plan, content, attachment_names=()):
    if non_editing_reason(content) or not AFFIRMATIVE_EDIT.search(content):
        raise ValueError("수정 실행 요청을 확인하지 못했습니다. 변경할 항목과 값을 말씀해 주세요.")
    data = plan.model_dump()
    data["field_direction"] = None
    # An invented optional value is missing information, not authorization to
    # edit and not a reason to discard the grounded filename and field. Ask for
    # the value through the existing question card instead of copying examples.
    if data["replacement_text"] and data["replacement_text"] not in content:
        data["replacement_text"] = None
    hint = data["field_hint"].removesuffix("란").strip()
    if hint and re.search(re.escape(hint) + r"\s*(?:란|항목)?\s*(?:값)?\s*(?:을|를|은|는)?\s*" +
            AFFIRMATIVE_EDIT.pattern, content):
        data["replacement_text"] = None
        data["original_text"] = None
    assignment = False
    if hint and data["replacement_text"]:
        field = re.escape(hint) + r"['\"’”]?\s*(?:란|칸|필드|항목)?" + FIELD_POSITION
        matched = re.search(field + r"\s*(?:값)?\s*(?:을|를|은|는|에)?\s*(?:(?:모두|전부|다)\s*)?['\"‘“]?" +
                re.escape(data["replacement_text"]) + r"['\"’”]?\s*(?:으로|로)\s*(?:바꿔|바꾸|변경|수정|교체|설정)", content)
        if matched:
            data["original_text"] = None
            assignment = True
            if direction := field_position(matched):
                data["field_direction"] = direction
        named_input = (
            field + r"\s*에\s*['\"‘“]?"
            + re.escape(data["replacement_text"]) + r"['\"’”]?\s*(?:을|를|으로|로)?\s*입력"
        )
        matched_input = re.search(named_input, content)
        if matched_input and (not data["original_text"] or field_position(matched_input)):
            data["original_text"] = None
            assignment = True
            if direction := field_position(matched_input):
                data["field_direction"] = direction
    for key in ("filename", "original_text", "replacement_text", "field_hint"):
        value = data[key]
        if value and value not in content and not (key == "filename" and len(attachment_names) == 1 and value == attachment_names[0]):
            raise ValueError("현재 요청에서 수정할 파일·항목·변경 값을 확인하지 못했습니다. 정확한 문구를 적어 주세요.")
    original = data["original_text"]
    if original and not re.search(re.escape(original) + r"['\"’”]?\s*(?:에서|을|를|→|->)", content):
        raise ValueError("변경 전 문자열은 '기존 값에서 새 값으로'처럼 지정해 주세요.")
    if original and data["field_hint"] == "이름":
        generic_name_change = r"(?:^|(?:에서|전체에서|전체의)\s+|(?:문서|파일)의\s+)이름\s*(?:을|은)\s*['\"‘“]?" + re.escape(original)
        if re.search(generic_name_change + r"['\"’”]?\s*(?:에서|→|->)", content):
            data["field_hint"] = ""
    if data["page_number"] and not page_in_content(data["page_number"], content):
        raise ValueError("현재 요청에서 지정한 페이지 번호를 확인하지 못했습니다.")
    remaining = content
    if plan.filename:
        remaining = re.sub(re.escape(plan.filename) + r"\s*(?:문서|파일)?\s*(?:에서|의)?", " ", remaining)
    if data["original_text"] is None and not assignment and (
            "에서" in remaining or data["field_hint"] and data["replacement_text"]):
        # Missing from the extraction is different from omitted by the user.
        # Never weaken an explicit before-value condition into set-field.
        data["needs_original"] = True
    return data


def page_in_content(page, content):
    return re.search(rf"(?<!\d){page}\s*(?:페이지|쪽)|(?:페이지|쪽)\s*{page}(?!\d)", content) is not None


def cancellation(content):
    if re.search(r"(?m)^\s*\||^\s*>|```", content) or re.fullmatch(r"\s*['\"‘“].*['\"’”][.!\s]*", content):
        return False
    return bool(re.fullmatch(r"\s*(?:취소(?:해\s*줘|해\s*주세요|할게요|합니다)?|그만(?:해|할게요)?|하지\s*마|안\s*할래요)[.!\s]*", content) or
        non_editing_reason(content) == "prohibited")


def choose(content, choices):
    """Resolve only the question's saved ordering; never query a fresh ordering."""
    value = content.strip().strip(".!")
    aliases = {"첫": 1, "첫번째": 1, "첫 번째": 1, "두번째": 2, "두 번째": 2,
               "세번째": 3, "세 번째": 3, "네번째": 4, "네 번째": 4}
    ordinal = re.sub(r"(?:거|것|파일)?(?:요|로|으로)?$", "", value).strip()
    number = aliases.get(ordinal)
    match = re.fullmatch(r"(\d+)\s*(?:번|번째)?\s*(?:파일|거|것)?\s*(?:요|로|으로)?", value)
    if match:
        number = int(match[1])
    if number and 1 <= number <= len(choices):
        return choices[number - 1]["value"]
    if any(item["value"] == "all" for item in choices) and re.fullmatch(r"(?:(?:전부|모두)(?:\s*다)?|다)(?:요|로|\s*해\s*줘)?", value):
        return "all"
    exact = [choice["value"] for choice in choices if value == choice["label"] or
             value == choice["value"] or re.fullmatch(re.escape(choice["label"]) + r"(?:으로|로)?(?:이요|요)?", value)]
    return exact[0] if len(exact) == 1 else None


def validate_followup(answer, content):
    for key in ("value", "field_hint", "original_text", "replacement_text"):
        value = getattr(answer, key)
        if value and (value not in content or any(c in value for c in "\n\r\x00")):
            raise ValueError("답변에 적힌 수정 값만 사용할 수 있습니다.")
    if answer.page_number and not page_in_content(answer.page_number, content):
        raise ValueError("답변에서 페이지 번호를 확인하지 못했습니다.")
    if answer.action == "answer" and answer.value and not (answer.page_number and answer.value == str(answer.page_number)):
        value = re.escape(answer.value)
        if not re.fullmatch(r"\s*(?:(?:파일|항목|이름|새\s*값|값)(?:은|는)?\s*[:：]?\s*)?['\"‘“]?" + value +
                r"['\"’”]?(?:란)?\s*(?:에서|으로|로)?(?:이요|요|입니다)?\s*(?:(?:해|바꿔|변경해)\s*(?:줘|주세요))?[.!\s]*", content):
            raise ValueError("질문에 대한 값인지 확인하지 못했습니다. 값만 적거나 수정 내용을 명확히 정정해 주세요.")
    if answer.action == "revise" and not (AFFIRMATIVE_EDIT.search(content) or "말고" in content):
        raise ValueError("수정 내용의 정정 요청을 확인하지 못했습니다.")
    return answer.model_dump()


def strict_choice(content, choices):
    """Question panels submit only an ID from the persisted choice ordering."""
    if not choices:
        return None
    ids = {str(index + 1): item["value"] for index, item in enumerate(choices)}
    if content.strip() not in ids:
        raise ValueError("Answer must be one of the offered choice IDs")
    return ids[content.strip()]
