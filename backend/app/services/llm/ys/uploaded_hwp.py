"""Native HWP edits are executed by the dedicated conversion service."""
import base64
import binascii
import hashlib
import json
import os

import httpx

from app.services.llm.contracts import ToolFailure

HWP_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def edit_hwp(content, arguments, *, inspect_dates=False, selected_dates=None):
    if arguments.page_number is not None:
        raise ToolFailure("invalid_arguments", "HWP는 현재 전체 문서 수정만 지원합니다. 페이지 번호를 빼고 요청해 주세요.")
    if not content.startswith(HWP_MAGIC):
        raise ToolFailure("invalid_arguments", "HWP5 원본 파일 형식을 확인하지 못했습니다.")
    base_url = os.getenv("HWP_CONVERSION_SERVICE_URL", "").strip().rstrip("/")
    if not base_url:
        raise ToolFailure("unavailable", "HWP 변환 서버 주소가 설정되지 않았습니다.")
    excluded = {"filename"} if arguments.field_direction else {"filename", "field_direction"}
    request = arguments.model_dump(exclude=excluded)
    if inspect_dates:
        request["inspect_dates"] = True
    if selected_dates:
        request["date_targets"] = [{k: item[k] for k in ("path", "original_text")} for item in selected_dates]
    try:
        response = httpx.post(base_url + "/edit/hwp",
            files={"file": ("source.hwp", content, "application/x-hwp")},
            data={"edit": json.dumps(request, ensure_ascii=False)},
            timeout=int(os.getenv("HWP_CONVERSION_TIMEOUT_SECONDS", "120")), trust_env=False)
    except httpx.HTTPError as error:
        raise ToolFailure("unavailable", "HWP 편집 서버에 연결하지 못했습니다. 8001 변환 서버를 확인해 주세요.", retryable=True) from error
    if response.status_code == 404:
        raise ToolFailure("unavailable", "HWP 수정 경로를 찾지 못했습니다. 8001 변환 서버를 새 코드로 다시 실행해 주세요.")
    if response.is_error:
        message = "HWP 편집 서버가 수정을 완료하지 못했습니다."
        try:
            detail = response.json().get("detail")
            if isinstance(detail, str) and len(detail) < 500:
                message = detail
        except ValueError:
            pass
        raise ToolFailure("invalid_arguments" if response.status_code in {400, 409, 413, 415, 422} else "unavailable", message)
    try:
        result = response.json()
        if result["format"] != "hwp" or result["source_sha256"] != hashlib.sha256(content).hexdigest():
            raise ValueError("Source mismatch")
        count, before = result["replacement_count"], result["before_values"]
        if type(count) is not int or count < 0 or not isinstance(before, list):
            raise ValueError("Invalid edit report")
        if result["content"] is None:
            if count != 0:
                raise ValueError("Missing edited document")
            return None, 0, [], before
        edited = base64.b64decode(result["content"], validate=True)
        if not count or not edited.startswith(HWP_MAGIC) or result["output_sha256"] != hashlib.sha256(edited).hexdigest():
            raise ValueError("Invalid HWP output")
    except (ValueError, KeyError, TypeError, binascii.Error) as error:
        raise ToolFailure("unavailable", "HWP 편집 결과의 파일 형식과 무결성을 확인하지 못했습니다.") from error
    return edited, count, [], before
