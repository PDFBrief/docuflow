"""Final wording pass for chat answers shown to the user.

Small local models repeat internal vocabulary from tool results (tool names, status
codes, field names) however the prompt forbids it. This pass removes that vocabulary
from the finished answer, drops a contentless closing offer ("…하시면 알려 주세요"),
and trims a sentence cut off by the output-token limit.
It only removes or relabels text; it never adds facts.
"""
import re

# Codes that are replaced by their label wherever they appear as a whole word.
CODE_LABELS = {
    "needs_review": "검토 필요",
    "need_review": "검토 필요",
    "verified": "확인 완료",
    "pending": "확인 대기",
    "rejected": "관련 없음으로 판정",
    "budget_exhausted": "시간 한도로 미확인",
    "screening_unresolved": "판정 보류",
    "validation_error": "확인 중 오류",
    "validation_incomplete": "검증 미완료",
    "verification_incomplete": "검증 미완료",
    "missing_evidence": "근거 없음",
    "not_found_in_uploaded_sources": "업로드 자료에서 찾지 못함",
    "additional_information_needed": "추가 정보 필요",
    "needs_confirmation": "추가 확인 필요",
    "needs_input": "추가 정보 필요",
    "not_checked_by_tool": "사실 여부 미확인",
}
# Ordinary English words: removed only when they stand alone in parentheses.
PARENTHESIS_ONLY_CODES = {"mixed", "unknown", "ready", "supported", "partial", "success", "error"}
# Field names of tool results. A sentence that needs one of these is not for the user.
INTERNAL_FIELDS = (
    "unit_id", "document_id", "record_index", "next_offset", "text_offset",
    "next_text_offset", "has_more", "requirement_links", "owner_id", "announcement_id",
    "request_id", "tool_calls", "summary_for_user", "include_pending",
)
EMPTY_ANSWER = "요청하신 내용을 정리하지 못했습니다. 다시 한 번 질문해 주세요."
TRUNCATION_NOTICE = "답변이 길어 여기까지만 표시했습니다. 이어지는 내용이 필요하면 말씀해 주세요."

SNAKE = r"[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+"
UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
PARENTHESIS = re.compile(r"[ \t]*[(（]([^()（）\n]*)[)）]")
BACKTICKED_NAME = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*)`")
NAMED_TOOL = re.compile(SNAKE + r"\s*(?:도구|함수|툴)")
# The user only asks; telling them to "use a tool" points at internals they cannot reach.
TOOL_ADVICE = re.compile(r"(?:툴|도구|기능)(?:을|를)?\s*(?:활용|사용|이용|실행|호출)(?:하|해)")
LINE = re.compile(r"^(\s*(?:[-*•]|\d+[.)]|#{1,6})\s+)?(.*)$")
# A closing offer: a vague condition ("필요하시면", "궁금한 점이 있으면") with a request to
# talk back, or an offer to help more. A request for a specific fact has no vague condition.
OFFER_CONDITION = re.compile(r"(?:필요|원하|궁금|추가|더\s|다른\s|(?:이|위|해당|이러한)\s*(?:정보|자료|내용))[^.!?]*?(?:면|다면)[,\s]")
OFFER_ASK = re.compile(r"(?:알려|말씀해|말해|문의해|요청해|질문해)\s*주(?:세요|십시오|시기 바랍니다)[.!~]?$")
OFFER_QUESTION = re.compile(r"(?:더|추가로|다른)\s[^.!?]*(?:도와|안내해|알려|확인해|찾아)\s*드릴(?:까요|게요)[?.!]?$")
OFFER_CAN = re.compile(r"(?:(?:안내해|알려|도와|확인해|찾아|설명해|정리해|작성해)\s*(?:드릴\s*수\s*있습니다|드리겠습니다|드릴게요)|(?:할|볼|드릴)\s*수\s*있습니다)[.!]?$")
SENTENCE_END = re.compile(r"[.!?][\"'”’)\]*_]*(?=\s|$)")


def whole_word(names):
    return re.compile(
        r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(name) for name in names) + r")(?![A-Za-z0-9_])",
        re.IGNORECASE,
    )


def is_code(token):
    token = token.lower()
    return token in CODE_LABELS or token in PARENTHESIS_ONLY_CODES or re.fullmatch(SNAKE, token) is not None


def trim_cut_sentence(text):
    """Drop the unfinished tail of an answer that hit the output limit."""
    lines = text.rstrip().split("\n")
    marker, body = LINE.match(lines[-1]).groups()
    ends = list(SENTENCE_END.finditer(body))
    if ends:
        lines[-1] = (marker or "") + body[:ends[-1].end()]
    else:
        lines.pop()
    # A heading or "다음과 같습니다:" lead-in with nothing after it is also unfinished.
    while lines and (not lines[-1].strip() or lines[-1].rstrip().endswith((":", "：")) or lines[-1].lstrip().startswith("#")):
        lines.pop()
    return "\n".join(lines)


def is_offer(sentence):
    sentence = sentence.strip()
    if not sentence or len(sentence) > 90 or re.search(r"\d", sentence):
        return False
    if OFFER_QUESTION.search(sentence):
        return True
    return bool(OFFER_CONDITION.search(sentence) and (OFFER_ASK.search(sentence) or OFFER_CAN.search(sentence)))


def drop_closing_offer(text):
    """Remove offer sentences at the very end, never the whole answer."""
    lines = text.rstrip().split("\n")
    while lines:
        if not lines[-1].strip():
            lines.pop()
            continue
        marker, body = LINE.match(lines[-1]).groups()
        sentences = re.split(r"(?<=[.!?])\s+", body.strip())
        if not is_offer(sentences[-1]):
            break
        rest = sentences[:-1]
        remaining = [line for line in lines[:-1] if line.strip()]
        if not rest and not remaining:
            break
        if rest:
            lines[-1] = (marker or "") + " ".join(rest)
        else:
            lines.pop()
    return "\n".join(lines)


def clean_answer(answer, tool_names=(), truncated=False):
    """Return the answer without internal vocabulary. `truncated`: done_reason == length."""
    internal = whole_word([*tool_names, *INTERNAL_FIELDS])

    def parenthesis(match):
        inner = match.group(1).replace("`", "")
        tokens = [token for token in re.split(r"[,/·|:\s]+", inner) if token]
        if internal.search(inner) or UUID.search(inner) or (tokens and all(is_code(token) for token in tokens)):
            return ""
        return match.group(0)

    text = PARENTHESIS.sub(parenthesis, answer.replace("\r\n", "\n"))
    text = BACKTICKED_NAME.sub(r"\1", text)

    lines = []
    for line in text.split("\n"):
        marker, body = LINE.match(line).groups()
        sentences = re.split(r"(?<=[.!?])\s+", body)
        kept = [s for s in sentences
                if not (internal.search(s) or NAMED_TOOL.search(s) or UUID.search(s) or TOOL_ADVICE.search(s))]
        if len(kept) == len(sentences):
            lines.append(line)
        elif kept:
            lines.append((marker or "") + " ".join(kept))
    text = "\n".join(lines)

    for code in sorted(CODE_LABELS, key=len, reverse=True):
        text = whole_word([code]).sub(CODE_LABELS[code], text)

    text = drop_closing_offer(text)

    if truncated:
        trimmed = trim_cut_sentence(text) if text.strip() else ""
        text = (trimmed or text).rstrip()
        if text:
            text += "\n\n" + TRUNCATION_NOTICE

    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"(?<=\S)[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text or EMPTY_ANSWER
