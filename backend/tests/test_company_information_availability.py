"""A selection policy tested locally without PostgreSQL or external services."""
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session
from app.models.company_information import CompanyInformationDocument as A
from app.services import company_information_service as svc


@pytest.fixture
def scope():
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    # Same column names and mapper; omit PostgreSQL-only constraints/defaults.
    table = sa.Table(A.__tablename__, metadata, *[
        sa.Column(c.name, sa.JSON() if isinstance(c.type, JSONB) else c.type,
                  primary_key=c.primary_key, nullable=c.nullable)
        for c in A.__table__.columns
    ])
    metadata.create_all(engine)
    prep = SimpleNamespace(id=uuid4(), owner_id=uuid4(), announcement_id="notice-current")
    with Session(engine) as db:
        def add(status, version=1, digest="current", units=1, **kwargs):
            row = A(id=uuid4(), owner_id=prep.owner_id, preparation_id=prep.id,
                    announcement_id=prep.announcement_id, version=version, status=status,
                    snapshot={}, snapshot_hash=digest, unit_count=units,
                    requirements=[], missing_information=[{"status": "validation_incomplete"}],
                    diagnostics={}, attempts=0, created_at=datetime.now(timezone.utc),
                    updated_at=datetime.now(timezone.utc))
            for key, value in kwargs.items(): setattr(row, key, value)
            db.add(row); db.flush()
            return row
        yield db, prep, add
    engine.dispose()


@pytest.mark.parametrize("status", ["ready", "needs_review"])
def test_available_accepts_usable_a_and_preserves_status(scope, status):
    db, prep, add = scope
    row = add(status)
    assert svc.available(db, prep, "current").id == row.id
    assert row.status == status


@pytest.mark.parametrize("status", ["failed", "superseded", "queued", "running"])
def test_latest_unusable_a_falls_back_to_older_usable_a_of_same_snapshot(scope, status):
    db, prep, add = scope
    older = add("ready")
    add(status, version=2)
    assert svc.available(db, prep, "current").id == older.id


@pytest.mark.parametrize("status", ["failed", "superseded", "queued", "running"])
def test_latest_unusable_a_never_falls_back_to_other_snapshot(scope, status):
    db, prep, add = scope
    add("ready", digest="old")
    add(status, version=2)
    assert svc.available(db, prep, "current") is None


def test_latest_review_is_selected_over_older_ready(scope):
    db, prep, add = scope
    add("ready")
    latest = add("needs_review", version=2)
    assert svc.available(db, prep, "current").id == latest.id


def test_old_snapshot_empty_a_and_other_scopes_are_excluded(scope):
    db, prep, add = scope
    row = add("needs_review", digest="old")
    assert svc.available(db, prep, "current") is None
    row.snapshot_hash = "current"; row.unit_count = 0; db.flush()
    assert svc.available(db, prep, "current") is None
    row.unit_count = 1; db.flush()
    for key, other in [("owner_id", uuid4()), ("id", uuid4()), ("announcement_id", "another")]:
        scope_values = vars(prep).copy(); scope_values[key] = other
        assert svc.available(db, SimpleNamespace(**scope_values), "current") is None


def _snapshot(company, notice=(("notice-doc", "notice-v1"),), recipe="recipe-1"):
    return {"company": [{"document_id": d, "version_id": v, "name": n} for d, v, n in company],
            "notice": [{"document_id": d, "version_id": v, "name": "공고문"} for d, v in notice],
            "recipe": recipe, "model": "bge-m3"}


def test_a_stays_usable_when_uploads_are_only_added(scope):
    # 초안용 양식처럼 파일이 추가되기만 했다면 기존 A를 계속 쓰고, 추가된 파일은 '반영 안 됨'으로 알린다.
    db, prep, add = scope
    built = _snapshot([("company-doc", "v1", "회사소개.pdf")])
    row = add("ready", digest="old", snapshot=built)
    current = _snapshot([("company-doc", "v1", "회사소개.pdf"), ("form-doc", "f1", "신청서.docx")])
    assert svc.available(db, prep, "new", current).id == row.id
    assert svc.unreflected_uploads(row, current) == ["신청서.docx"]
    # Without the current snapshot only an exact match is used (previous behaviour).
    assert svc.available(db, prep, "new") is None


@pytest.mark.parametrize("current", [
    _snapshot([]),                                                   # A의 파일이 삭제됨
    _snapshot([("company-doc", "v2", "회사소개.pdf")]),              # 같은 파일이 새 버전으로 교체됨
    _snapshot([("company-doc", "v1", "회사소개.pdf")], notice=(("notice-doc", "notice-v2"),)),  # 공고 첨부 변경
    _snapshot([("company-doc", "v1", "회사소개.pdf")], recipe="recipe-2"),  # 생성 방식 변경
])
def test_a_is_not_used_after_deletion_replacement_or_notice_change(scope, current):
    # 지운 자료나 예전 값이 초안 근거로 나오면 안 되므로, 추가 외의 변경은 기존처럼 다시 준비해야 한다.
    db, prep, add = scope
    add("ready", digest="old", snapshot=_snapshot([("company-doc", "v1", "회사소개.pdf")]))
    assert svc.available(db, prep, "new", current) is None


def test_status_reports_usable_but_review_required(scope):
    db, prep, add = scope
    row = add("needs_review")
    with patch.object(svc, "owned_preparation", return_value=prep), patch.object(svc, "snapshot", return_value=({}, "current")):
        state = svc.status_view(db, prep.owner_id, prep.announcement_id)
    assert state["readyForDraft"] is True
    assert state["reviewRequired"] is True
    assert state["status"] == "needs_review"
    assert state["incomplete"] is True
    assert state["availableDocumentId"] == str(row.id)


def test_common_search_preserves_review_status_and_pending_links():
    row = SimpleNamespace(id=uuid4(), status="needs_review", version=2,
                          missing_information=["검증 미완료"])
    unit = SimpleNamespace(id=uuid4(), content="원문", context="문맥", source_refs=[],
                           requirement_links=[{"verification_status": "pending"}])
    db = SimpleNamespace(scalar=lambda query: 1,
                         execute=lambda query: SimpleNamespace(all=lambda: [(unit, 0.7)]))
    with patch.object(svc, "owned_preparation", return_value=object()), \
         patch.object(svc, "snapshot", return_value=({}, "current")), \
         patch.object(svc, "available", return_value=row):
        result = svc.search_units(db, uuid4(), "notice", [1., 0.], "fixture")
    assert result["documentStatus"] == "needs_review" and result["reviewRequired"]
    assert result["missingInformation"] == ["검증 미완료"]
    assert result["items"][0]["requirementLinks"][0]["verification_status"] == "pending"


def test_draft_search_skips_form_and_duplicate_paragraphs_before_limiting():
    from unittest.mock import MagicMock

    form, other = str(uuid4()), str(uuid4())
    first, second, third = (str(uuid4()) for _ in range(3))

    def unit(refs):
        return SimpleNamespace(
            id=uuid4(), content="source", context="context",
            source_refs=refs, requirement_links=[],
        )

    def ref(version, paragraph):
        return {"version_id": version, "paragraph_id": paragraph}

    rows = [
        (unit([ref(form, str(uuid4()))]), 0.99),
        (unit([ref(other, first)]), 0.95),
        (unit([ref(other, first)]), 0.94),
        (unit([ref(form, str(uuid4())), ref(other, second), ref(other, third)]), 0.90),
        (unit([ref(other, str(uuid4()))]), 0.80),
    ]
    result_rows = MagicMock()
    result_rows.__iter__.return_value = iter(rows)
    db = SimpleNamespace(scalar=lambda query: 1, execute=lambda query: result_rows)
    job = SimpleNamespace(id=uuid4(), status="ready", version=1, missing_information=[])
    with patch.object(svc, "owned_preparation", return_value=object()), \
         patch.object(svc, "snapshot", return_value=({}, "current")), \
         patch.object(svc, "available", return_value=job):
        result = svc.search_units(db, uuid4(), "notice", [1., 0.], "fixture",
                                  limit=3, exclude_source_version_id=form)
    refs = [ref for item in result["items"] for ref in item["sourceRefs"]]
    assert [ref["paragraph_id"] for ref in refs] == [first, second, third]
    assert all(ref["version_id"] == other for ref in refs)
    result_rows.close.assert_called_once()


def test_bounded_a_is_ready_only_when_every_requirement_has_a_final_verdict():
    def payload(*records):
        return {'units': [{}], 'selection_validation': {'policy': 'bounded-v1', 'terminal': True,
                'rerank_complete': True, 'extraction_incomplete': False, 'requirements': list(records)}}
    final = [{'status': 'supported'}, {'status': 'not_applicable'}, {'status': 'invalid_requirement'},
             {'status': 'missing_evidence', 'search_complete': True}, {'status': 'partial', 'search_complete': True}]
    assert svc.coverage_publishable(payload(*final))
    for unfinished in [{'status': 'budget_exhausted'}, {'status': 'screening_unresolved'},
                       {'status': 'validation_error'}, {'status': 'partial', 'search_complete': False},
                       {'status': 'missing_evidence', 'search_complete': False}]:
        assert not svc.coverage_publishable(payload(*final, unfinished)), unfinished

