"""Human-readable download names; storage keys remain UUID/version based."""
import re
from pathlib import PurePosixPath
from sqlalchemy import select, text
from app.models import Document


def reserve_name(db, owner_id, preparation_id, original_name, suffix, *, edited=False, exclude_id=None):
    # Hold until the new name is committed, across distinct drafts of the same preparation.
    if db.get_bind().dialect.name == 'postgresql':
        db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key,0))'),
                   {'key': f'draft-filenames:{owner_id}:{preparation_id}'})
    source = PurePosixPath(str(original_name).replace('\\', '/')).stem
    source = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', '_', source).strip(' .')[:120] or '신청서'
    stem = source + ('_수정' if edited else '_초안')
    query = select(Document.name).where(Document.owner_id == owner_id,
        Document.preparation_id == preparation_id, Document.source_type == 'generated', Document.deleted_at.is_(None))
    if exclude_id is not None:
        query = query.where(Document.id != exclude_id)
    used = {name.casefold() for name in db.scalars(query)}
    number = 0
    while True:
        name = stem + (f' ({number})' if number else '') + suffix
        if name.casefold() not in used:
            return name
        number += 1
