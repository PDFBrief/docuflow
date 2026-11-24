"""문서가 어디서 왔는지(사용자가 자료로 올렸는지, 에이전트를 통해 들어왔는지) 구분합니다.

에이전트 채팅에 첨부한 파일과 에이전트가 고친 파일은 처리 작업이 "chat-upload-v1"로
만들어집니다(services/preparations.upload_document의 defer_processing,
llm/ys/uploaded_documents의 문서 수정). 준비 건 화면에서 올린 회사 자료는 "document-v1"입니다.

회사정보 A와 초안 근거는 회사 자료만 써야 합니다. 채팅에 올린 신청서 양식(빈 양식, 예시가
적힌 양식)이 근거로 쓰이면 양식 글자나 예시 값이 초안에 들어가기 때문입니다.
"""
from sqlalchemy import select

from app.models import ProcessingJob

CHAT_UPLOAD_PIPELINE = "chat-upload-v1"


def agent_version_ids():
    """에이전트를 통해 들어온 문서 버전 ID(서브쿼리). `.not_in(...)`으로 제외합니다."""
    return select(ProcessingJob.version_id).where(
        ProcessingJob.pipeline_version == CHAT_UPLOAD_PIPELINE
    )
