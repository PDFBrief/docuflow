"""Registry adapters for editing all of the user's exact-name uploaded PDFs."""
from app.services.llm.tools import AgentTool
from .uploaded_schemas import FindUploadedDocumentsInput, ReplaceUploadedTextInput
from .uploaded_documents import find_uploaded_documents, replace_uploaded_document_text


def uploaded_document_tools(context):
    return (
        AgentTool("find_uploaded_documents",
            "현재 사용자가 대화 중인 공고의 준비 폴더 안에서 파일명이 정확히 같은 업로드 원본을 조회한다. "
            "채팅 첨부가 연결된 요청은 해당 첨부 문서만 조회한다. 다른 공고의 준비 폴더는 조회하지 않는다. "
            "대상 범위 안에 동일 파일명이 여러 개이면 모두 대상이다.",
            FindUploadedDocumentsInput, find_uploaded_documents, context),
        AgentTool("replace_uploaded_document_text",
            "사용자가 명시적으로 요청한 업로드 PDF의 문자열을 교체한다. 현재 대화 중인 공고의 준비 폴더 안에서 "
            "파일명이 정확히 같은 문서 전부를 선택 질문 없이 처리한다. 다른 준비 폴더는 수정하지 않는다. "
            "채팅 첨부가 연결된 요청은 서버가 확인한 첨부 문서 ID로 범위를 제한한다. "
            "field_hint가 있으면 그 항목의 일치 문자열만, "
            "original_text가 null이면 PDF에서 해당 항목의 현재 값을 읽어 새 값으로 지정한다. 이때 field_hint는 필수다. "
            "page_number가 있으면 그 페이지만 처리한다. 대상 범위 안의 일치 문자열은 모두 바꾼다. "
            "원본을 보존하고 새 버전과 후속 추출·임베딩을 등록하며 문서별 성공·실패를 반환한다. "
            "생성된 초안 수정은 edit_draft를 사용한다. 현재 텍스트 PDF만 지원한다.",
            ReplaceUploadedTextInput, replace_uploaded_document_text, context),
    )
