"""Background draft jobs: queued from chat, run by draft_job_worker.

A job is an agent_runs row whose idempotency key is "draft-job:<request id>".
The chat turn answers at once with a "draft_job" card; when the worker
finishes it replaces that same assistant message with the draft result, so the
turn stays one request and one answer (and deleting the turn still works).
"""
import os
import uuid
from datetime import datetime, timezone

from sqlalchemy import select, update

from app.models import AgentRun

KEY_PREFIX = "draft-job:"
ACTIVE = ("queued", "running")
STARTED = (
    "신청서 초안 작성을 시작했습니다. 진행 상황은 이 메시지에 표시되고, "
    "끝나면 이 자리에 결과가 나타납니다. 그동안 다른 질문을 해도 됩니다."
)
BUSY = "이 대화에서 작성 중인 초안이 있습니다. 끝난 뒤 다시 요청해 주세요."
FAILED = "초안 작성 중 오류가 발생해 완료하지 못했습니다. 다시 요청해 주세요."
CANCELLED = "초안 작성을 취소했습니다."


def enabled():
    return os.getenv("DRAFT_BACKGROUND_JOBS", "true").lower() in ("1", "true", "yes")


def now():
    return datetime.now(timezone.utc)


def job_key(request_id):
    return KEY_PREFIX + str(request_id)


def reply_message_id(conversation_id, request_id):
    # The chat route stores a turn's reply under this key (see routers/chat.py).
    return uuid.uuid5(conversation_id, str(request_id))


def submit_draft_job(context, arguments, factory=None):
    """Queue one draft for this chat turn. Returns (answer, interaction).

    Idempotent per request: a retried turn gets its existing job back.
    """
    from app.database import get_session_factory

    factory = factory or get_session_factory()
    key = job_key(context.request_id)
    with factory() as db, db.begin():
        run = db.scalar(select(AgentRun).where(
            AgentRun.owner_id == context.user_id, AgentRun.idempotency_key == key))
        if run is None:
            busy = db.scalar(select(AgentRun.id).where(
                AgentRun.owner_id == context.user_id,
                AgentRun.idempotency_key.startswith(KEY_PREFIX),
                AgentRun.status.in_(ACTIVE),
                AgentRun.state["conversation_id"].astext == str(context.conversation_id),
            ).limit(1))
            if busy is not None:
                return BUSY, None
            run = AgentRun(
                owner_id=context.user_id,
                idempotency_key=key,
                status="queued",
                current_step="초안 작성 대기 중",
                model_name=os.getenv("AGENT_MODEL_NAME", "qwen3:4b-instruct"),
                state={
                    "kind": "draft_job",
                    "conversation_id": str(context.conversation_id),
                    "announcement_id": context.announcement_id,
                    "reply_message_id": str(reply_message_id(context.conversation_id, context.request_id)),
                    "context": context.model_dump(mode="json"),
                    "arguments": arguments.model_dump(mode="json"),
                    "attempts": 0,
                    "progress": {"stage": "초안 작성 대기 중"},
                },
            )
            db.add(run)
            db.flush()
        return STARTED, {"type": "draft_job", "jobId": str(run.id)}


def job_progress(db, owner_id, announcement_id, job_id):
    """Progress of one job in the chat progress shape, or None if not visible."""
    run = db.scalar(select(AgentRun).where(
        AgentRun.id == job_id,
        AgentRun.owner_id == owner_id,
        AgentRun.idempotency_key.startswith(KEY_PREFIX),
    ))
    if run is None or (run.state or {}).get("announcement_id") != announcement_id:
        return None
    if run.status == "queued":
        return {"stage": "초안 작성 대기 중", "status": "running"}
    if run.status == "running":
        progress = (run.state or {}).get("progress") or {}
        value = {"stage": str(progress.get("stage") or "초안 작성 중")[:200], "status": "running"}
        completed, total = progress.get("completed"), progress.get("total")
        if isinstance(total, int) and total > 0 and isinstance(completed, int) and completed >= 0:
            value.update(completed=min(completed, total), total=total)
        return value
    if run.status == "completed":
        return {"stage": "완료", "status": "completed"}
    return {"stage": CANCELLED if run.status == "cancelled" else FAILED, "status": "failed"}


def cancel_for_request(db, owner_id, request_id):
    """Stop a queued job and keep a running one from writing its result."""
    db.execute(update(AgentRun).where(
        AgentRun.owner_id == owner_id,
        AgentRun.idempotency_key == job_key(request_id),
        AgentRun.status.in_(ACTIVE),
    ).values(cancel_requested=True))
