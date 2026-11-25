"""Durable draft worker: runs chat draft jobs outside the chat request.

Supervised by the API lifespan like the other workers. One worker holds an
advisory lock and runs one draft at a time (drafting already saturates the
local model). The chat turn's reply message is replaced with the result.
"""
import logging
import os
import time
import uuid
from datetime import timedelta

from sqlalchemy import select, text

from app.database import get_engine, get_session_factory
from app.models import AgentConversationMessage, AgentRun
from app.services.chat_progress import progress_reporter
from app.services.llm.draft_jobs import CANCELLED, FAILED, KEY_PREFIX, now

log = logging.getLogger(__name__)
LOCK_ID = 823419720117
# A crashed draft is retried once; a second crash ends the job as failed.
MAX_ATTEMPTS = 2


def run_draft(state):
    """Run the draft tool from a stored job; returns (answer, interaction)."""
    from app.services.llm.agent import draft_result_reply
    from app.services.llm.contracts import AgentContext, ToolResult
    from app.services.llm.ljh.doc_draft_models import CreateDraftInput
    from app.services.llm.ljh.doc_draft_tool import build_create_draft_tool

    context = AgentContext.model_validate(state["context"]).model_copy(
        update={"background_drafts": False})
    arguments = CreateDraftInput.model_validate(state["arguments"])
    # execute() turns ToolFailure and unexpected errors into an error result.
    result = ToolResult.model_validate_json(build_create_draft_tool(context).execute(arguments))
    return draft_result_reply(result, context.request_id, arguments.instruction)


def save_progress(factory, run_id, token, stage, completed=None, total=None):
    with factory() as db:
        run = db.scalar(select(AgentRun).where(
            AgentRun.id == run_id, AgentRun.locked_by == token).with_for_update())
        if run is None:
            return
        run.state = {**(run.state or {}), "progress": {
            "stage": str(stage)[:200], "completed": completed, "total": total}}
        run.current_step = str(stage)[:100]
        db.commit()


def finish(factory, run_id, token, status, answer, interaction, error=None):
    """Write the result into the turn's reply and close the job."""
    with factory() as db:
        run = db.scalar(select(AgentRun).where(AgentRun.id == run_id).with_for_update())
        if run is None or (token is not None and run.locked_by != token):
            db.rollback()
            return False
        state = dict(run.state or {})
        if run.cancel_requested:
            status, answer, interaction = "cancelled", CANCELLED, None
        message = db.scalar(select(AgentConversationMessage).where(
            AgentConversationMessage.conversation_id == uuid.UUID(state["conversation_id"]),
            AgentConversationMessage.client_message_id == uuid.UUID(state["reply_message_id"]),
            AgentConversationMessage.role == "assistant",
        ).with_for_update())
        # A deleted turn has no message left; the result is simply not shown.
        if message is not None:
            message.content = (answer or FAILED)[:20000]
            message.interaction = interaction
        run.status = status
        run.locked_by = None
        run.lease_expires_at = None
        run.finished_at = now()
        run.current_step = {"completed": "완료", "cancelled": "취소"}.get(status, "실패")
        run.error_message = error
        run.state = {**state, "progress": {"stage": run.current_step}}
        db.commit()
        return True


def work_once(factory=None, runner=None):
    factory = factory or get_session_factory()
    token = f"draft-job:{os.getpid()}:{uuid.uuid4()}"
    with factory() as db:
        run = db.scalar(select(AgentRun).where(
            AgentRun.idempotency_key.startswith(KEY_PREFIX),
            AgentRun.status == "queued",
        ).order_by(AgentRun.priority.desc(), AgentRun.created_at)
            .with_for_update(skip_locked=True).limit(1))
        if run is None:
            return False
        run_id = run.id
        if run.cancel_requested:
            run.locked_by = token
            db.commit()
            finish(factory, run_id, token, "cancelled", CANCELLED, None)
            return True
        state = {**(run.state or {}), "attempts": (run.state or {}).get("attempts", 0) + 1}
        run.state = state
        run.status = "running"
        run.locked_by = token
        # The worker's advisory lock, not this lease, prevents concurrent runs.
        run.lease_expires_at = now() + timedelta(days=1)
        run.started_at = run.started_at or now()
        run.current_step = "초안 작성 시작"
        db.commit()
    reporter = progress_reporter.set(
        lambda stage, *, completed=None, total=None:
            save_progress(factory, run_id, token, stage, completed, total))
    try:
        answer, interaction = (runner or run_draft)(state)
        finish(factory, run_id, token, "completed", answer, interaction)
    except Exception as error:
        log.exception("초안 작업 실패 | run=%s", run_id)
        finish(factory, run_id, token, "failed", FAILED, None, error=type(error).__name__)
    finally:
        progress_reporter.reset(reporter)
    return True


def recover(factory):
    """Requeue drafts a crashed worker left running; only the lock holder calls this."""
    with factory() as db:
        runs = db.scalars(select(AgentRun).where(
            AgentRun.idempotency_key.startswith(KEY_PREFIX),
            AgentRun.status == "running",
        ).with_for_update()).all()
        failed = []
        for run in runs:
            if (run.state or {}).get("attempts", 0) < MAX_ATTEMPTS:
                # Saved drafts are idempotent per request, so a rerun cannot duplicate one.
                run.status = "queued"
                run.locked_by = None
                run.lease_expires_at = None
                run.current_step = "재시작 후 다시 대기 중"
            else:
                failed.append((run.id, run.locked_by))
        db.commit()
    for run_id, token in failed:
        finish(factory, run_id, token, "failed", FAILED, None, error="WorkerInterrupted")


def run():
    with get_engine().connect() as connection:
        if not connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": LOCK_ID}):
            return
        connection.commit()
        try:
            recover(get_session_factory())
            while True:
                connection.execute(text("SELECT 1"))
                connection.commit()
                if not work_once():
                    time.sleep(2)
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": LOCK_ID})
            connection.commit()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run()
