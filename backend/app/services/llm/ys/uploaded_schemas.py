"""Arguments for exact-name, owner-scoped edits of uploaded originals."""
import re
from typing import Literal
from pydantic import Field, model_validator
from app.services.llm.contracts import ToolInput


CHANGE_WORDS = re.compile(r"수정|변경|교체|편집|입력|바꾸|바꿔|고치|고쳐|건드리|손대|replace|modify|edit|update", re.IGNORECASE)
NO_WRITE = re.compile(
    r"(?:수정|변경|교체|편집|입력|저장|실행|적용|작성|생성)\s*(?:은|는|을|를)?\s*"
    r"(?:(?:하|해\s*주|해)지\s*(?:마|말|않|못)|금지|없이|안\s*(?:해|함|하|했|할)|[:：]?\s*[xX×](?!\w))"
    r"|(?:바꾸|바꿔\s*주|고치|고쳐\s*주|건드리|손대)\s*지\s*(?:마|말|않|못)"
    r"|(?:안|못)\s*(?:바꿔|바꾸|고쳐|수정|변경|교체|편집|입력)"
    r"|(?:do\s+not|don['’]t|never)\s+(?:actually\s+)?(?:change|modify|edit|replace|update|write|save)",
    re.IGNORECASE,
)
GUIDANCE = re.compile(
    r"(?:수정|변경|교체|편집|입력|바꾸는|바꿀)\s*(?:방법|절차)|(?:방법|절차).*?(?:알려|설명)"
    r"|(?:방법|절차)만|설명만|(?:예시|예제|테스트)\s*(?:문장|질문|케이스)|실행\s*하지\s*말고.*설명"
    r"|\b(?:explain|how\s+to|example|test\s+case)\b", re.IGNORECASE,
)
AFFIRMATIVE_EDIT = re.compile(
    r"(?:바꿔(?:\s*(?:줘|주세요|주십시오))?|바꾸(?:어)?\s*(?:줘|주세요|세요)|고쳐\s*(?:줘|주세요)"
    r"|(?:변경|수정|교체|편집|설정|통일|입력)(?:해\s*(?:줘|주세요|주십시오)|하세요|해라|해|\s*부탁(?:드립니다|드려요)))"
    r"[.!?。\s]*$",
)
FIELD_POSITION = r"(?:\s*(?P<direction>바로\s*아래|아래쪽?|아랫칸|밑|오른쪽|우측)\s*(?:빈\s*칸|입력\s*칸|칸)?)?"


def field_position(match):
    direction = match["direction"] if match else None
    if direction:
        return "right" if direction in {"오른쪽", "우측"} else "below"
    return None


def non_editing_reason(content):
    """Explicit denials and explanation/example inputs cannot authorize writes."""
    if not CHANGE_WORDS.search(content):
        return None
    # Quoted replacement values are data when an affirmative edit command follows.
    # A quoted whole instruction remains an example and never becomes executable.
    quoted = r"'[^'\n]*'|\"[^\"\n]*\"|‘[^’\n]*’|“[^”\n]*”|`[^`\n]*`"
    masked = re.sub(quoted, " <값> ", content)
    affirmative_end = re.search(
        r"(?:바꿔\s*줘|바꿔\s*주세요|바꾸어\s*줘|변경해\s*줘|수정해\s*줘|교체해\s*줘|변경해\s*주세요|수정해\s*주세요|입력해\s*(?:줘|주세요|주십시오))[.!\s]*$", masked)
    instructions = masked if affirmative_end else content
    guidance = bool(GUIDANCE.search(instructions))
    if NO_WRITE.search(instructions):
        return "guidance" if guidance else "prohibited"
    if guidance:
        return "guidance"
    if re.search(r"(?m)^\s*\|.*\|\s*$|^\s*>|```", content):
        return "example"
    if re.fullmatch(r"\s*(?:" + quoted + r")[.!\s]*", content):
        return "example"
    return None


def non_editing_response(reason):
    if reason == "prohibited":
        return "수정 금지 요청으로 확인했습니다. 파일을 변경하지 않았습니다."
    return (
        "설명·예시 요청으로 처리했으며 실제 파일은 변경하지 않았습니다.\n\n"
        "수정을 실행하려면 아래처럼 파일명과 변경할 값을 한 문장으로 요청해 주세요.\n\n"
        "- 항목 지정: 파일명.pdf의 항목명을 새 값으로 바꿔줘\n"
        "- 문자열 교체: 파일명.pdf에서 기존 값을 새 값으로 바꿔줘\n\n"
        "현재 공고의 준비 폴더 안에서 처리하며, 원본을 보존하고 새 버전을 저장합니다. "
        "예시·테스트 표·수정 금지 문장은 실행하지 않습니다."
    )


class FindUploadedDocumentsInput(ToolInput):
    filename: str = Field(min_length=1, max_length=255, description="사용자가 지정한 파일명 그대로. 확장자를 포함한다.")


class ReplaceUploadedTextInput(FindUploadedDocumentsInput):
    original_text: str | None = Field(default=None, min_length=1, max_length=200,
        description="사용자가 명시한 기존 값만. 기존 값을 말하지 않고 항목 값만 지정했으면 null. 항목명·조사를 붙이지 않는다.")
    replacement_text: str = Field(min_length=1, max_length=500, description="넣을 새 값만. 항목명이나 문장의 조사를 덧붙이지 않는다.")
    field_hint: str = Field(default="", max_length=100, description="대표자·담당자 등 사용자가 지정한 항목명. 없으면 빈 문자열.")
    page_number: int | None = Field(default=None, ge=1, description="사용자가 지정한 페이지 번호. 전체 페이지이면 null.")
    field_direction: Literal["right", "below"] | None = Field(default=None,
        description="항목명 옆에 명시된 방향. 오른쪽은 right, 아래쪽은 below, 생략하면 null.")

    @model_validator(mode="after")
    def single_line(self):
        for value in (self.filename, self.original_text, self.replacement_text, self.field_hint):
            if value is not None and ("\n" in value or "\r" in value or "\x00" in value):
                raise ValueError("Specify single-line strings.")
        if (not self.filename.strip() or not self.replacement_text.strip() or
                (self.original_text is not None and not self.original_text.strip())):
            raise ValueError("Specify a filename and nonblank before/after text.")
        if self.original_text is None and not self.field_hint.strip():
            raise ValueError("A field name is required when no before text is supplied.")
        if self.field_direction and not self.field_hint.strip():
            raise ValueError("An input direction requires a field name.")
        if self.field_direction and self.original_text is not None:
            raise ValueError("Use a field assignment when specifying an input direction.")
        return self


def field_assignment_pattern(hint, replacement):
    # A missing hint captures the literal field in a simple one-label command.
    label = r"(?P<label>[\w·-]{1,300}?)" if hint is None else re.escape(hint)
    return re.compile(
        r"(?<!\w)" + label + r"['\"’”]?\s*(?:란|칸|필드|항목)?" + FIELD_POSITION + r"\s*(?:값)?\s*(?:을|를|은|는|에)?\s*"
        r"(?:(?:모두|전부|다)\s*)?['\"‘“]?" + re.escape(replacement) +
        r"['\"’”]?\s*(?:(?:으로|로)\s*(?:바꿔|바꾸|변경|수정|교체|설정|통일)|(?:을|를|으로|로)?\s*입력)")


def validate_current_request(edit, content, *, attachment_filenames=()):
    """Distinguish setting a field from replacing an explicitly supplied value."""
    reason = non_editing_reason(content)
    if reason:
        raise ValueError(non_editing_response(reason))
    if not AFFIRMATIVE_EDIT.search(content):
        raise ValueError("실제 수정 명령을 확인하지 못해 파일을 변경하지 않았습니다. 실행하려면 변경할 항목과 값을 한 문장으로 요청해 주세요.")
    if edit.filename.lower().endswith(".xlsx"):
        selectors = content
        for value in (edit.filename, edit.original_text, edit.replacement_text, edit.field_hint):
            if value:
                selectors = selectors.replace(value, " ")
        if re.search(r"시트|탭|\b(?:sheet\d*|tab|cell)(?![A-Za-z0-9_])|\b[A-Za-z]{1,3}[1-9]\d{0,6}(?![A-Za-z0-9_])|셀\s*(?:주소|범위)", selectors, re.IGNORECASE):
            raise ValueError("XLSX는 현재 전체 통합 문서의 문자열·항목 교체만 지원합니다. 시트나 셀 주소를 지정한 요청은 아직 실행하지 않습니다.")
    hint = edit.field_hint.removesuffix("란").strip()
    assignment = field_assignment_pattern(hint, edit.replacement_text).search(content) if hint else None
    if assignment:
        # '대표자란을 새이름으로' contains no before value, even if a model emits '란'.
        edit = edit.model_copy(update={"original_text": None, "field_direction": field_position(assignment)})
    elif edit.original_text is None:
        raise ValueError("현재 요청에서 기존 값 또는 항목 값 지정 표현을 확인하지 못했습니다.")
    elif edit.field_direction is not None:
        raise ValueError("입력 방향과 새 값만 지정해 주세요. 예: 항목 아래 칸에 630,000을 입력해줘.")
    if attachment_filenames:
        from app.services.llm.chat_attachments import mentioned_attachment_names
        mentioned = mentioned_attachment_names(content, attachment_filenames)
        permitted = mentioned or list(attachment_filenames)
        if edit.filename not in permitted or (not mentioned and len(set(permitted)) != 1):
            raise ValueError("첨부한 파일 중 수정할 파일명을 정확히 적어 주세요.")
    elif edit.filename not in content:
        raise ValueError("현재 요청에서 수정할 파일명을 확인하지 못했습니다.")
    values = (edit.original_text, edit.replacement_text, edit.field_hint)
    if any(value is not None and value not in content for value in values):
        raise ValueError("현재 요청에서 파일명과 변경 전·후 문자열 또는 항목명을 확인하지 못했습니다. 정확한 문구를 함께 적어 주세요.")
    if edit.original_text and not re.search(
        r"(?<!\w)" + re.escape(edit.original_text) + r"['\"’”]?\s*(?:에서|을|를|→|->|\bwith\b)", content
    ):
        raise ValueError("변경 전 문자열을 독립된 기존 값으로 확인하지 못했습니다. ‘기존 값에서 새 값으로’처럼 적어 주세요.")
    return edit
