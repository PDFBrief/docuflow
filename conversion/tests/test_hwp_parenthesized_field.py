from types import SimpleNamespace

import pytest

from conversion.app.hwp_editing import HwpEditFailure, HwpEditInput, Paragraph, plan_edits


def plan(text, runs=((0, 1),)):
    paragraph = Paragraph((0, 0), {"chars": [{"Text": text}], "char_shape_runs": runs}, None, "p1")
    view = SimpleNamespace(paragraphs={paragraph.path: paragraph}, texts={paragraph.path: text})
    request = HwpEditInput(field_hint="시험기관명", replacement_text="한국산업기술시험원")
    return plan_edits(view, request)


def test_inline_parenthesized_blank_replaces_only_the_marker():
    label = "  시험 기관 명 : "
    ops, expected, count, before = plan(label + "(     )  (인)", ((0, 1), (2, 4)))
    assert count == 1 and before[0]["original_text"] == ""
    assert ops[0]["from"] == "(     )" and ops[0]["to"] == "(한국산업기술시험원)"
    assert expected[(0, 0)] == label + "(한국산업기술시험원)  (인)"
    assert plan(expected[(0, 0)])[2] == 0


@pytest.mark.parametrize("value", ["(작성 안내)", "(  ) | (  )", "(\t)"])
def test_ambiguous_or_nonblank_parentheses_are_protected(value):
    with pytest.raises(HwpEditFailure):
        plan("시험기관명 : " + value)


def test_marker_crossing_a_style_boundary_is_protected():
    text = "시험기관명 : (      )"
    with pytest.raises(HwpEditFailure):
        plan(text, ((0, 1), (text.index("(") + 2, 4)))
