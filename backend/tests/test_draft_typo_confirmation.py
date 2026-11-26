import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.services.llm.contracts import ToolResult
from app.services.llm.ys import draft_batch, draft_choices, draft_requests, service


def section(label, position):
    return SimpleNamespace(id=uuid4(), field_label=label, position=position, content="기존 값",
                           writing_rules={}, field_key=f"field_{position}", revision=1, status="generated")


@pytest.fixture
def chat(monkeypatch):
    stored = [section("주관기관 > 대표이사", 0)]
    inline = []
    draft = SimpleNamespace(id=uuid4(), revision=3, title="신청서", status="editing")
    context = SimpleNamespace(selected_draft_id=draft.id, request_id=uuid4(), edit_dialogue_enabled=True)
    db = Mock()
    db.scalars.side_effect = lambda _: list(stored)
    factory = lambda: nullcontext(db)
    monkeypatch.setattr(service, "scoped_draft", lambda *_: draft)
    monkeypatch.setattr(service, "template_inline_sections", lambda *_: inline)
    monkeypatch.setattr(draft_choices, "scoped_draft", service.scoped_draft)
    store = Mock(factory=factory)
    store.recorded.return_value = None
    store.save.side_effect = lambda state, reply: reply
    monkeypatch.setattr(draft_choices, "DialogueStore", lambda _: store)
    result = ToolResult(status="success", data={"changed": True})
    write = Mock(return_value=result)
    monkeypatch.setattr(draft_choices, "handle_edit_draft", write)
    direct = AsyncMock(return_value=result.model_dump_json())

    async def lookup(args):
        return service.get_draft(context, args, session_factory=factory).model_dump_json()

    def request(typed, planned, heading=None, *, instruction=None, plan=None):
        if plan is None:
            plan = draft_requests.DraftEditPlan(action="set_value", field_label=planned, replacement="스폰지밥",
                                                section_heading=heading)
        return asyncio.run(draft_requests.edit_requested_draft(
            SimpleNamespace(aexecute=lookup), SimpleNamespace(context=context, aexecute=direct),
            instruction or f"{typed}란을 스폰지밥으로 바꿔줘", AsyncMock(return_value=plan.model_dump_json())))

    def answer(text):
        state = store.save.call_args.args[0]
        return draft_choices.answer_draft_choice(SimpleNamespace(store=store, context=context), state, text)

    return SimpleNamespace(stored=stored, inline=inline, store=store, write=write, direct=direct,
                           request=request, answer=answer)


@pytest.mark.parametrize("planned", ["대포이사", "대표이사", "대포이사란"])
def test_typo_requires_confirmation_even_when_planner_corrects_it(chat, planned):
    text, card = chat.request("대포이사", planned)
    assert "대표이사" in text and "스폰지밥" in text
    assert card["type"] == "edit_question" and len(card["choices"]) == 1
    chat.direct.assert_not_awaited()
    chat.write.assert_not_called()

    assert chat.answer("네").interaction["type"] == "draft_edit"
    args = chat.write.call_args.args[1]
    assert args.section_ids == (chat.stored[0].id,)
    assert args.expected_revision == 3 and args.replacement == "스폰지밥"


@pytest.mark.parametrize("changed", [True, False])
def test_batch_reply_uses_chosen_fuzzy_matches_in_request_order(chat, monkeypatch, changed):
    chat.stored[:] = [section("제품 기술력 > 추후 확장성", 0), section("제품 기술력 > 향후 확장성", 1),
                      section("신청 기업 정보 > 사업자번호 (법인번호)", 2)]
    monkeypatch.setattr(draft_batch, "DialogueStore", lambda _: chat.store)
    chat.write.return_value = ToolResult(status="success", data={"changed": changed})
    plan = draft_requests.DraftEditPlan(action="set_value", edits=[
        draft_batch.FieldAssignment(field_label="후 확장성", replacement="추가 생산"),
        draft_batch.FieldAssignment(field_label="사업자번호", replacement="123"),
    ])
    _, card = chat.request("후 확장성", "후 확장성", plan=plan,
                           instruction="후 확장성은 추가 생산으로 바꾸고 사업자번호는 123으로 바꿔")
    assert "향후 확장성" in card["choices"][1]["label"]
    next_card = chat.answer("2").interaction
    assert "사업자번호 (법인번호)" in next_card["choices"][0]["label"]
    reply = chat.answer("1")
    names = "‘향후 확장성’, ‘사업자번호 (법인번호)’"
    assert reply == (f"초안의 {names} 항목에 요청한 값을 반영했습니다." if changed
                     else f"{names} 항목에 이미 요청한 값이 있습니다.")
    assert chat.write.call_args.args[1].values == {chat.stored[1].id: "추가 생산", chat.stored[2].id: "123"}


def test_tied_candidates_require_one_specific_selection(chat):
    chat.inline.append(section("참여기관 > 대표이사", 1))
    _, card = chat.request("대포이사", "대포이사")
    assert [c["label"].split(" (")[0] for c in card["choices"]] == ["주관기관 > 대표이사", "참여기관 > 대표이사"]
    for reply in ("네", "모두", "3"):
        assert chat.answer(reply).interaction["type"] == "edit_question"
    chat.write.assert_not_called()
    chat.answer("2")
    assert chat.write.call_args.args[1].section_ids == (chat.inline[0].id,)


def test_scope_and_cancellation(chat):
    chat.inline.append(section("참여기관 > 대표이사", 1))
    _, card = chat.request("참여기관 대포이사", "대포이사", heading="참여기관")
    assert len(card["choices"]) == 1 and "참여기관" in card["choices"][0]["label"]
    assert chat.answer("취소").interaction["status"] == "cancelled"
    chat.write.assert_not_called()


def test_no_close_match_and_unique_exact_match(chat):
    assert chat.request("계좌번호", "계좌번호")[1] is None
    chat.direct.assert_not_awaited()
    chat.store.save.assert_not_called()
    _, result = chat.request("대표이사", "대표이사")
    assert result["type"] == "draft_edit"
    assert chat.direct.await_args.args[0].target.section_id == chat.stored[0].id
    chat.store.save.assert_not_called()


@pytest.mark.parametrize("planner_heading", [None, "개인정보 동의서", "개인정보 동의서란"])
def test_abbreviated_consent_heading_requires_confirmation(chat, planner_heading):
    label = "개인정보의 수집·이용 목적동의서 > 성명"
    chat.stored[:] = [section("참가신청서 > 성명", 0), section(label, 1),
                      section("개인정보의 수집·이용 목적동의서 > 연락처", 2)]
    _, card = chat.request("성명", "성명", planner_heading, instruction="개인정보 동의서란 성명 스폰지밥으로 바꿔줘")
    assert card["type"] == "edit_question"
    assert [c["label"].split(" (")[0] for c in card["choices"]] == [label]
    chat.direct.assert_not_awaited()
    chat.write.assert_not_called()
    chat.answer("네")
    assert chat.write.call_args.args[1].section_ids == (chat.stored[1].id,)


def test_abbreviated_heading_with_field_typo_and_two_consent_forms(chat):
    headings = ["개인정보의 수집·이용 목적동의서", "개인정보 제3자 제공 동의서"]
    chat.stored[:] = [section(f"{heading} > 성명", pos) for pos, heading in enumerate(headings)]
    _, card = chat.request("개인정보 동의서 셩명", "셩명", heading="개인정보 동의서")
    assert {c["label"].split(" > ")[0] for c in card["choices"]} == set(headings)
    assert chat.answer("네").interaction["type"] == "edit_question"
    chat.write.assert_not_called()


def test_partial_overlap_or_missing_heading_never_falls_back_to_the_name_alone(chat):
    chat.stored[:] = [section("개인정보 보관 기간 > 성명", 0), section("성명", 1)]
    _, card = chat.request("성명", "성명", instruction="개인정보 동의서란 성명 스폰지밥으로 바꿔줘")
    assert card is None
    chat.direct.assert_not_awaited()
    chat.write.assert_not_called()


def test_exact_field_in_two_abbreviated_headings_is_not_applied_to_first_match(chat):
    headings = ["개인정보 제3자 제공 동의서", "개인정보의 수집·이용 목적동의서"]
    chat.stored[:] = [section(f"{h} > 성명", i) for i, h in enumerate(headings)]
    _, card = chat.request("성명", "성명", instruction="개인정보 동의서란 성명 스폰지밥으로 바꿔줘")
    assert len(card["choices"]) == 2
    chat.direct.assert_not_awaited()

    _, result = chat.request("성명", "성명", instruction=f"{headings[0]}란 성명 스폰지밥으로 바꿔줘")
    assert result["type"] == "draft_edit"
    assert chat.direct.await_args.args[0].target.section_id == chat.stored[0].id


@pytest.mark.parametrize(("heading", "field", "actual_heading", "actual_field"), [
    ("신청기언", "성명", "신청기업", "성명"),  # heading typo
    ("신청기업", "담당연락처", "신청기업", "담당자 비상 연락처"),  # field abbreviation
    ("개인정도 동의서", "담당연락쳐", "개인정보의 수집·이용 목적동의서", "담당자 비상 연락처"),
])
def test_hybrid_match_checks_both_labels_before_offering_a_change(chat, heading, field, actual_heading, actual_field):
    target = f"{actual_heading} > {actual_field}"
    chat.stored[:] = [section(f"지급기준 > {actual_field}", 0), section(target, 1),
                      section(f"{actual_heading} > 사업자등록번호", 2)]
    _, card = chat.request(field, field, instruction=f"{heading}란 {field} 스폰지밥으로 바꿔줘")
    assert [c["label"].split(" (")[0] for c in card["choices"]] == [target]
    chat.direct.assert_not_awaited()
    chat.write.assert_not_called()
    chat.answer("네")
    assert chat.write.call_args.args[1].section_ids == (chat.stored[1].id,)


def test_hybrid_field_candidates_rank_shorter_match_first_and_wait_for_selection(chat):
    long = section("회사정보 > 담당자 비상 연락처", 0)
    close = section("회사정보 > 담당자 연락처", 1)
    chat.stored[:] = [long, close]
    _, card = chat.request("담당연락처", "담당연락처")
    assert [c["label"].split(" (")[0] for c in card["choices"]] == [close.field_label, long.field_label]
    assert chat.answer("네").interaction["type"] == "edit_question"
    chat.write.assert_not_called()
    chat.answer("2")
    assert chat.write.call_args.args[1].section_ids == (long.id,)


@pytest.mark.parametrize("planned", ["신청내용 상세설명", "상세설명"])
def test_spoken_heading_without_separator_selects_only_the_relevant_table(chat, planned):
    chat.stored[:] = [section("사업예산 > 상세설명", 0), section("◈ 신청내용 > 상세설명", 1)]
    value = "집게리아에서 만든 싱싱한버거"
    phrase = value + "로 바꿔"
    plan = draft_requests.DraftEditPlan(action="set_value", field_label=planned, replacement=value)
    if planned == "신청내용 상세설명":
        plan = plan.model_copy(update={"action": "replace", "original_text": phrase, "replacement": phrase})
    _, card = chat.request("", planned, instruction="신청내용 상세설명 " + phrase, plan=plan)
    assert len(card["choices"]) == 1 and "◈ 신청내용 > 상세설명" in card["prompt"]
    assert f"‘{value}’" in card["prompt"]
    chat.direct.assert_not_awaited()
    chat.write.assert_not_called()
    chat.answer("1")
    args = chat.write.call_args.args[1]
    assert args.section_ids == (chat.stored[1].id,) and args.replacement == value


def test_combined_selector_with_typos_compares_both_halves(chat):
    chat.stored[:] = [section("신청내용 > 상세설명", 0), section("제품정보 > 상세설명", 1)]
    _, card = chat.request("", "신청내욤 상세설몀", instruction="신청내욤 상세설몀 스폰지밥으로 바꿔")
    assert len(card["choices"]) == 1 and "신청내용 > 상세설명" in card["prompt"]
    chat.direct.assert_not_awaited()


@pytest.mark.parametrize("duplicate", [None, "rendered", "native"])
def test_native_table_uses_heading_from_matching_original_page(monkeypatch, duplicate):
    from app.services.llm.ys import files
    from app.services.llm.ys.draft_source_headings import resolve_source_headings

    def block(index, page, content, rows=None):
        return SimpleNamespace(block_index=index, page_number=page, content=content,
                               block_type="paragraph" if rows is None else "table", table_data={"rows": rows})

    grid = [["상세설명", "", "설명을 작성"]]
    blocks = [block(0, 2, "◈ 희망 지원 분야"), block(1, 2, "", [["분야", "금액"]]),
              block(2, 3, "◈ 신청내용 (최대 10페이지 이내로 작성)"), block(3, 3, "* 작성 안내"),
              block(4, 3, "", grid)]
    native = [SimpleNamespace(section_index=0, table_index=8, table_data={"rows": [["상세설명", "[병합 셀]", "설명을 작성"]]})]
    if duplicate == "rendered":
        blocks.append(block(5, 4, "", grid))
    if duplicate == "native":
        native.append(SimpleNamespace(section_index=1, table_index=8, table_data={"rows": grid}))
    item = section("◈ 희망 지원 분야 > 상세설명", 1)
    item.writing_rules["draft_validation"] = {"original_fill_target": {
        "kind": "table_cell", "block_index": 44, "source_locator": {"section_index": 0, "table_index_in_section": 8}}}
    draft = SimpleNamespace(form_version_id=uuid4())
    monkeypatch.setattr(files, "_draft_template", lambda *_: SimpleNamespace(id=draft.form_version_id))
    db = Mock()
    db.scalars.side_effect = [blocks, native]
    resolve_source_headings(db, draft, None, [item])
    if duplicate:
        assert item.field_label == "◈ 희망 지원 분야 > 상세설명"
        db.expunge.assert_not_called()
    else:
        assert item.field_label == "◈ 신청내용 > 상세설명"
        db.expunge.assert_called_once_with(item)
