"""Company information APIs for preparation UI and downstream draft agents."""

import logging

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, ConfigDict
from sqlalchemy.orm import Session
from uuid import UUID
from fastapi.responses import PlainTextResponse
from app.core.auth import validate_auth_origin
from app.dependencies import get_current_user, get_db
from app.services import company_information_service as service

router = APIRouter(prefix="/api/preparations", tags=["company-information"])
log = logging.getLogger("uvicorn.error")


def private(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Cookie"


@router.post(
    "/{announcement_id}/company-information",
    status_code=202,
    dependencies=[Depends(validate_auth_origin)],
)
def prepare(
    announcement_id: str,
    response: Response,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    private(response)
    log.info("company_information_prepare_requested")
    try:
        job = service.enqueue(db, user.id, announcement_id)
    except HTTPException as error:
        log.warning("company_information_prepare_rejected status_code=%d", error.status_code)
        raise
    db.commit()
    log.info("company_information_prepare_enqueued job_id=%s status=%s", job.id, job.status)
    return service.status_view(db, user.id, announcement_id)


@router.get("/{announcement_id}/company-information")
def status(
    announcement_id: str,
    response: Response,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    private(response)
    return service.status_view(db, user.id, announcement_id)


class SearchRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    embedding: list[float] = Field(min_length=1, max_length=16000)
    model: str = Field(min_length=1, max_length=100)
    limit: int = Field(default=5, ge=1, le=20)


@router.post(
    "/{announcement_id}/company-information/search",
    dependencies=[Depends(validate_auth_origin)],
)
def search(
    announcement_id: str,
    request: SearchRequest,
    response: Response,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    private(response)
    return service.search_units(
        db, user.id, announcement_id, request.embedding, request.model, request.limit
    )


@router.get('/{announcement_id}/company-information/{document_id}/result')
def result(announcement_id:str,document_id:UUID,response:Response,user=Depends(get_current_user),db:Session=Depends(get_db)):
    private(response)
    return service.result_view(db,user.id,announcement_id,document_id)


@router.get('/{announcement_id}/company-information/{document_id}/result.md')
def download_result(announcement_id:str,document_id:UUID,user=Depends(get_current_user),db:Session=Depends(get_db)):
    value=service.result_view(db,user.id,announcement_id,document_id)
    return PlainTextResponse(value['content'],media_type='text/markdown',headers={
        'Content-Disposition':'attachment; filename="company-information-'+('incomplete' if value['incomplete'] else 'complete')+'.md"',
        'Cache-Control':'no-store','Vary':'Cookie','X-Content-Type-Options':'nosniff'})
