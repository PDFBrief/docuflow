import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from lxml import etree

from app.services.llm.contracts import ToolResult
from app.services.llm.ys.draft_inline_fields import inline_slots
from app.services.llm.ys.draft_requests import DraftEditPlan, edit_requested_draft
from app.services.llm.ys.uploaded_hwpx import HP


def test_only_blank_labeled_date_is_an_inline_slot():
    root = etree.Element("section")
    for text in ("작성일 :      년   월    일", "접수일 : 2025년 1월 3일", "안내 : 년 월 일 순으로 입력"):
        paragraph = etree.SubElement(root, f"{{{HP}}}p")
        run = etree.SubElement(paragraph, f"{{{HP}}}run")
        etree.SubElement(run, f"{{{HP}}}t").text = text

    [(key, (group, start, end, suffix))] = inline_slots(SimpleNamespace(sections=[("section.xml", root)]))
    assert key[-1] == "작성일"
    group.replace(start, end, "2026년 11월 25일" + suffix)
    assert group.text == "작성일 :      2026년 11월 25일"


@pytest.mark.parametrize(("instruction", "expected"), [
    ("작성일 2026년 11월 25일로 바꿔줘", "2026년 11월 25일"),
    ("작성일을 '작성일 2026년 11월 25일'로 바꿔줘", "작성일 2026년 11월 25일"),
])
def test_draft_edit_uses_the_value_from_the_assignment(instruction, expected):
    draft_id = uuid4()
    section = dict(section_id=str(uuid4()), field_label="작성일", content="", content_truncated=False)
    lookup = AsyncMock(return_value=ToolResult(status="success", data=dict(
        draft_id=str(draft_id), title="신청서", revision=1, sections=[section], matched_sections=1,
    )).model_dump_json())
    save = AsyncMock(return_value=ToolResult(status="success", data={"changed": True}).model_dump_json())
    phrase = "작성일 2026년 11월 25일"
    plan = DraftEditPlan(action="set_value", field_label="작성일", original_text=phrase, replacement=phrase)
    asyncio.run(edit_requested_draft(
        SimpleNamespace(aexecute=lookup),
        SimpleNamespace(context=SimpleNamespace(selected_draft_id=draft_id), aexecute=save),
        instruction, AsyncMock(return_value=plan.model_dump_json()),
    ))
    query, = lookup.await_args.args
    assert (query.field_label, query.text) == ("작성일", "")
    edit, = save.await_args.args
    assert edit.replacement == expected
    assert edit.target.original_text == ""
