"""Find equivalent field labels from the user's wording."""

import json
import re
import unicodedata

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.services.llm.contracts import ToolFailure
from app.services.model_concurrency import inference_slot


_PROMPT = (
    "입력 JSON의 requested_field를 양식에서 같은 값을 받는 항목의 다른 표기로 바꾸세요. "
    "aliases에는 의미가 같은 짧은 명사구만 넣으세요. 관련 항목, 사람의 역할명, 값의 예시를 넣지 마세요. "
    "예를 들어 사람의 역할명 자체는 그 사람의 이름을 받는 항목명과 동의어가 아닙니다. "
    "값의 대상이 특정된 항목은 그 대상의 뜻을 유지하세요. "
    "동의어를 확신하지 못하면 aliases를 빈 배열로 반환하세요. JSON 외에는 반환하지 마세요."
)


class FieldAliases(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    aliases: list[str] = Field(max_length=8)


def infer_field_aliases(requested_field):
    from app.services.llm.agent import get_agent_llm

    llm = get_agent_llm()
    payload = json.dumps({"requested_field": requested_field}, ensure_ascii=False)
    try:
        with inference_slot("LLM_MAX_CONCURRENCY", 5), httpx.Client(
            base_url=llm.base_url, timeout=llm.timeout, trust_env=False
        ) as client:
            response = client.post("/api/chat", json={
                "model": llm.model,
                "messages": [{"role": "system", "content": _PROMPT}, {"role": "user", "content": payload}],
                "format": FieldAliases.model_json_schema(),
                "stream": False,
                "think": False,
                "options": {"num_ctx": llm.context, "num_gpu": llm.gpu_layers,
                            "num_predict": min(llm.max_output_tokens, 192), "temperature": 0},
            })
            response.raise_for_status()
            body = response.json()
        if not isinstance(body, dict) or body.get("done") is not True or body.get("done_reason") == "length":
            raise ValueError("Incomplete PDF field selection")
        message = body.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant" or message.get("tool_calls"):
            raise ValueError("Invalid PDF field selection message")
        return FieldAliases.model_validate_json(message.get("content", ""))
    except (httpx.HTTPError, ValueError, TypeError) as error:
        raise ToolFailure("unavailable", "PDF 항목을 비교하지 못했습니다. 다시 시도하거나 정확한 항목명을 지정해 주세요.", retryable=True) from error


def select_field_labels(requested_field, labels, *, infer=infer_field_aliases):
    if not labels:
        return []
    inferred = infer(requested_field)
    aliases = {
        "".join(unicodedata.normalize("NFKC", term).split())
        for term in [requested_field, *inferred.aliases]
        if re.fullmatch(r"[\w ()]{2,40}", term) and term.strip()
    }
    matches = []
    for label in labels:
        normalized = unicodedata.normalize("NFKC", label).strip()
        variants = {"".join(normalized.split())}
        if len(requested_field.split()) == 1:
            words = re.sub(r"\s*\([^()]{1,24}\)$", "", normalized).split()
            variants.update("".join(words[index:]) for index in range(len(words)))
        if aliases.intersection(variants):
            matches.append(label)
    return matches
