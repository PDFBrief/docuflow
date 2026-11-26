import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from app.services.llm.contracts import ToolResult
from app.services.llm.ys import draft_batch, draft_choices, service
from app.services.llm.ys.draft_requests import DraftEditPlan, edit_requested_draft
from app.services.llm.ys.schemas import DraftFieldValues


COMMAND = "시험기관명은  한국산업기술시험원으로 바꾸고 신청날짜는 2026년 11월 1일로 바꿔"
PAIRS = [draft_batch.FieldAssignment(field_label=k, replacement=v) for k, v in
         [("시험기관명", "한국산업기술시험원"), ("신청날짜", "2026년 11월 1일")]]


@pytest.mark.parametrize("proposals", [[], PAIRS[:1], PAIRS])
def test_every_clause_is_grounded_even_if_the_planner_omits_one(proposals):
    assert draft_batch.assignments_from_message(COMMAND, proposals) == PAIRS


def test_quoted_conjunction_is_part_of_the_value():
    pairs = draft_batch.assignments_from_message("제목은 ‘읽고 바꾸고 쓰기’로, 날짜는 내일로 수정해줘", [])
    assert [p.replacement for p in pairs] == ["읽고 바꾸고 쓰기", "내일"]
    assert draft_batch.assignments_from_message("제목은 ‘읽고 바꾸고 쓰기’로 수정해줘", []) is None


@pytest.mark.parametrize("with_pair", [True, False])
def test_particle_free_multiword_date_label(with_pair):
    pair = draft_batch.FieldAssignment(field_label="신청서 날짜", replacement="2026년 11월 26일")
    pairs = draft_batch.assignments_from_message("신청서 날짜 2026년 11월 26일로 바꾸고 품목명은 햄버거로 바꿔",
                                                [pair] if with_pair else [])
    assert pairs == [pair, draft_batch.FieldAssignment(field_label="품목명", replacement="햄버거")]


def test_only_editable_adjacent_instruction_is_a_guide_target(monkeypatch):
    from app.services.llm.ljh import doc_draft_hancom
    from app.services.llm.ys.draft_inline_fields import table_guide_targets

    cells = []
    for row, value in enumerate(["식약처 품목 분류에 맞추어 작성", "기존 품목", "분류에 따라 작성"]):
        cells.extend([dict(row=row, column=0, row_span=1, column_span=2, text="품목명"),
                      dict(row=row, column=2, row_span=1, column_span=1, text=value)])
    table = dict(section_index=0, table_index=4,
                 structure=dict(cells=cells, title="지원 분야", editable_cells=[[0, 2], [1, 2]]))
    monkeypatch.setattr(doc_draft_hancom, "native_form_tables", lambda *_: ([table], 0))
    [(address, target)] = table_guide_targets(b"", ".hwp")
    assert address == "0/4/0/2" and target["label"] == "지원 분야 > 품목명"
    assert target["cells"] == [dict(row=0, column=2, text="식약처 품목 분류에 맞추어 작성")]


def test_guide_under_a_vertical_heading_uses_the_leafs_own_row(monkeypatch):
    from app.services.llm.ljh import doc_draft_hancom
    from app.services.llm.ys.draft_inline_fields import table_guide_targets

    cells = [dict(row=0, column=0, row_span=2, column_span=1, text="제품 기술력")]
    for row, (label, value) in enumerate([("지적재산권", "등록 특허 2건"),
                                          ("향후 확장성", "의료기기 사업화 촉진 사업에 따른 중장기적 사업 확대 방안 작성")]):
        cells.extend([dict(row=row, column=1, row_span=1, column_span=1, text=label),
                      dict(row=row, column=2, row_span=1, column_span=1, text=value)])
    table = dict(section_index=0, table_index=4,
                 structure=dict(cells=cells, title="희망 지원 분야", editable_cells=[[0, 2], [1, 2]]))
    monkeypatch.setattr(doc_draft_hancom, "native_form_tables", lambda *_: ([table], 0))
    [(address, target)] = table_guide_targets(b"", ".hwp")
    assert address == "0/4/1/2" and target["label"] == "희망 지원 분야 > 제품 기술력 > 향후 확장성"
    assert target["cells"][0]["text"] == cells[-1]["text"]


@pytest.mark.parametrize("command", [
    "기관은 A로 바꾸고 날짜는 바꿔줘",
    "기관은 A로 바꾸고 날짜는 B로 바꾸지 말고 설명해줘",
])
def test_incomplete_or_prohibited_request_has_no_assignments(command):
    assert draft_batch.assignments_from_message(command, []) == []


def run_chat(monkeypatch, *, date_label="신청날짜", second_revision=4):
    draft_id, first, second = map(str, (uuid4(), uuid4(), uuid4()))
    context = SimpleNamespace(selected_draft_id=draft_id, request_id=uuid4(), edit_dialogue_enabled=True)
    async def lookup(args):
        found = {"시험기관명": first, date_label: second}.get(args.field_label)
        label = "지원 분야 > 시험 기관 명" if found == first else date_label
        sections = [dict(section_id=found, field_label=label, position=2)] if found else []
        data = dict(draft_id=draft_id, title="신청서", revision=4 if args.field_label == "시험기관명" else second_revision,
                    sections=sections)
        return ToolResult(status="success" if found else "needs_input", data=data,
                          missing_information=[] if found else ["항목을 찾지 못했습니다."]).model_dump_json()
    result = ToolResult(status="success", data={"changed": True, "download_url": "/edited"})
    edit = AsyncMock(return_value=result.model_dump_json())
    store = Mock()
    store.recorded.return_value = None
    store.save.side_effect = lambda state, reply: reply
    monkeypatch.setattr(draft_batch, "DialogueStore", lambda _: store)
    plan = DraftEditPlan(action="replace", field_label="시험기관명", original_text="시험기관명",
                         replacement="한국산업기술시험원", target="recent")
    reply = asyncio.run(edit_requested_draft(SimpleNamespace(aexecute=lookup), SimpleNamespace(context=context, aexecute=edit),
                                             COMMAND, AsyncMock(return_value=plan.model_dump_json())))
    return reply, edit, store, context, result, {UUID(first): PAIRS[0].replacement, UUID(second): PAIRS[1].replacement}


def test_one_write_receives_both_resolved_values(monkeypatch):
    (text, card), edit, _, _, _, expected = run_chat(monkeypatch)
    edit.assert_awaited_once()
    args, = edit.await_args.args
    assert isinstance(args, DraftFieldValues) and args.expected_revision == 4 and args.values == expected
    assert card["downloadUrl"] == "/edited"
    assert text == "초안의 ‘시험 기관 명’, ‘신청날짜’ 항목에 요청한 값을 반영했습니다."


@pytest.mark.parametrize(("other_label", "display"), [
    ("신청서 > 성명", "동의서 > 성명"),
    ("동의서 > 성명", "동의서 > 성명 (양식 5번째 항목)"),
])
def test_reply_identifies_the_selected_location_when_form_labels_repeat(other_label, display):
    first, selected, phone = (str(uuid4()) for _ in range(3))
    options = [dict(section_id=first, field_label=other_label, position=0),
               dict(section_id=selected, field_label="동의서 > 성명", position=4)]
    state = dict(draft_id=str(uuid4()), title="양식", assignments=[
        dict(field_label="셩명", section_id=selected, options=options),
        dict(field_label="연락처", section_id=phone, options=[dict(section_id=phone, field_label="전화번호", position=6)]),
    ])
    result = draft_batch.batch_result(ToolResult(status="success", data={"changed": True}), state)
    assert result == f"초안의 ‘{display}’, ‘전화번호’ 항목에 요청한 값을 반영했습니다."


@pytest.mark.parametrize("legacy_card", [False, True])
def test_unlabelled_date_confirmation_retains_the_other_assignment(monkeypatch, legacy_card):
    (_, card), edit, store, context, result, expected = run_chat(monkeypatch, date_label="년 월 일")
    edit.assert_not_awaited()
    assert card["kind"] == "draft_section"
    saved_state, _ = store.save.call_args.args
    if legacy_card:
        first = saved_state["assignments"][0]
        del first["options"]
        section = SimpleNamespace(id=UUID(first["section_id"]), field_label="지원 분야 > 시험 기관 명", position=2)
        store.factory = lambda: nullcontext(Mock())
        monkeypatch.setattr(draft_choices, "scoped_draft", lambda *_: Mock())
        def by_id(db, draft, query, context):
            assert query.section_id == section.id and not query.field_label
            return [section]
        monkeypatch.setattr(draft_choices, "matching_sections", by_id)
    apply = Mock(return_value=result)
    monkeypatch.setattr(draft_choices, "handle_edit_draft", apply)
    reply = draft_choices.answer_draft_choice(SimpleNamespace(context=context, store=store), saved_state, "1")
    _, args = apply.call_args.args
    assert args.values == expected and args.expected_revision == 4
    assert reply.interaction["downloadUrl"] == "/edited"
    assert reply == "초안의 ‘시험 기관 명’, ‘년 월 일’ 항목에 요청한 값을 반영했습니다."


@pytest.mark.parametrize("kwargs", [{"date_label": "다른 항목"}, {"second_revision": 5}])
def test_missing_field_or_changed_revision_prevents_partial_writes(monkeypatch, kwargs):
    (_, card), edit, *_ = run_chat(monkeypatch, **kwargs)
    edit.assert_not_awaited()
    assert card is None


@pytest.mark.parametrize("limit", [20, 2])
def test_service_validates_all_field_values_before_one_commit(monkeypatch, limit):
    draft = SimpleNamespace(id=uuid4(), revision=4, status="editing")
    first, second = uuid4(), uuid4()
    args = DraftFieldValues(draft_id=draft.id, expected_revision=4, values={first: "새 기관", second: "새 날짜"})
    sections = [SimpleNamespace(id=key, field_label="항목", writing_rules={"max_characters": cap}, revision=1,
                                content="기존 값", status="generated") for key, cap in ((first, 20), (second, limit))]
    db = Mock()
    db.scalar.return_value = None
    db.scalars.return_value = sections
    monkeypatch.setattr(service, "scoped_draft", lambda *_: draft)
    commit = Mock()
    monkeypatch.setattr(service, "commit_edits", commit)
    result = service.edit_draft(SimpleNamespace(request_id=uuid4()), args, session_factory=lambda: nullcontext(db))
    if limit == 2:
        assert result.status == "needs_input"
        commit.assert_not_called()
    else:
        commit.assert_called_once()
        assert commit.call_args.args[4] == {first: ("기존 값", 1, "새 기관"), second: ("기존 값", 1, "새 날짜")}
