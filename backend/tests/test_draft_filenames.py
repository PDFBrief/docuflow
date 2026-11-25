from datetime import datetime, timezone
from uuid import uuid4
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session
from app.models import Document
from app.services.llm.draft_filenames import reserve_name


def test_original_name_suffix_collisions_and_owner_scope():
    engine = sa.create_engine('sqlite://')
    meta = sa.MetaData()
    sa.Table(Document.__tablename__, meta, *[
        sa.Column(c.name, sa.JSON() if isinstance(c.type, JSONB) else c.type,
                  primary_key=c.primary_key, nullable=True) for c in Document.__table__.columns])
    meta.create_all(engine)
    owner, prep = uuid4(), uuid4()
    with Session(engine) as db:
        def add(name, source='generated', **extra):
            row = Document(id=uuid4(), owner_id=owner, preparation_id=prep, name=name, source_type=source,
                           created_at=datetime.now(timezone.utc), **extra)
            db.add(row); db.flush()
            return row
        original = '지원금 지급 신청서.hwp'
        add(original, 'user_upload')
        assert reserve_name(db, owner, prep, original, '.hwp') == '지원금 지급 신청서_초안.hwp'
        first = add('지원금 지급 신청서_초안.hwp')
        assert reserve_name(db, owner, prep, original, '.hwp') == '지원금 지급 신청서_초안 (1).hwp'
        assert reserve_name(db, owner, prep, original, '.hwp', edited=True, exclude_id=first.id) == '지원금 지급 신청서_수정.hwp'
        edited = add('지원금 지급 신청서_수정.hwp')
        assert reserve_name(db, owner, prep, original, '.hwp', edited=True) == '지원금 지급 신청서_수정 (1).hwp'
        assert reserve_name(db, owner, prep, original, '.hwp', edited=True, exclude_id=edited.id) == edited.name
        assert reserve_name(db, uuid4(), prep, original, '.hwp') == '지원금 지급 신청서_초안.hwp'
        assert reserve_name(db, owner, uuid4(), original, '.hwp') == '지원금 지급 신청서_초안.hwp'
        assert reserve_name(db, owner, prep, r'C:\folder\양식.docx', '.pdf') == '양식_초안.pdf'
    engine.dispose()
