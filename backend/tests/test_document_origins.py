from datetime import datetime, timezone, timedelta
from uuid import uuid4
from unittest.mock import Mock
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session
from app.models import Draft
from app.services.document_origins import draft_output_ids


def test_generated_drafts_are_linked_and_scoped_not_guessed_by_title():
    engine = sa.create_engine('sqlite://')
    meta = sa.MetaData()
    sa.Table(Draft.__tablename__, meta, *[
        sa.Column(c.name, sa.JSON() if isinstance(c.type, JSONB) else c.type,
                  primary_key=c.primary_key, nullable=True) for c in Draft.__table__.columns])
    meta.create_all(engine)
    owner, prep, output, other_owner, other_prep, other_output = [uuid4() for _ in range(6)]
    with Session(engine) as db:
        now = datetime.now(timezone.utc)
        correct = Draft(id=uuid4(), owner_id=owner, preparation_id=prep, output_document_id=output, title='report.pdf', updated_at=now)
        newer = Draft(id=uuid4(), owner_id=owner, preparation_id=prep, output_document_id=output, title='report.pdf', updated_at=now + timedelta(seconds=1))
        db.add_all([correct, newer,
                    Draft(id=uuid4(), owner_id=other_owner, preparation_id=prep, output_document_id=output, title='same name', updated_at=now),
                    Draft(id=uuid4(), owner_id=owner, preparation_id=other_prep, output_document_id=output, title='same name', updated_at=now)])
        db.commit()
        result = draft_output_ids(db, owner, [prep], [output, other_output])
        assert result == {(prep, output): newer.id}
        assert (prep, other_output) not in result  # A generated file without a draft link is not a draft.
    engine.dispose()


def test_upload_only_list_needs_no_draft_lookup():
    db = Mock()
    assert draft_output_ids(db, uuid4(), [uuid4()], []) == {}
    db.scalars.assert_not_called()
