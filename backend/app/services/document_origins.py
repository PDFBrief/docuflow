"""Resolve generated draft files by persisted links, never by file names."""
from sqlalchemy import select
from app.models import Draft


def draft_output_ids(db, owner_id, preparation_ids, document_ids):
    if not document_ids:
        return {}
    result = {}
    for draft in db.scalars(select(Draft).where(
        Draft.owner_id == owner_id, Draft.preparation_id.in_(preparation_ids),
        Draft.output_document_id.in_(document_ids),
    ).order_by(Draft.updated_at.desc(), Draft.id)):
        result.setdefault((draft.preparation_id, draft.output_document_id), draft.id)
    return result
