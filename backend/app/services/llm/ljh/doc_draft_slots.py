"""표 입력 자리(form_slots)를 초안 항목과 파일 입력으로 연결합니다.

HWP/HWPX/DOCX 표의 입력 위치는 이 모듈(form_slots 규칙)이 정합니다. 위치 ID 경로
(doc_draft_locations, doc_draft_semantic)는 한글 누름틀에만 씁니다. 편집 가능한 모든 셀을
모델에게 고르게 하면 항목명·제목·안내문 셀이 덮어쓰였기 때문입니다.

예전에는 표도 모델이 읽고 항목명과 칸 좌표를 직접 맞혔습니다. 모델이 칸 좌표를 틀리거나
"(영문)"처럼 어느 칸인지 모를 이름을 붙여 다른 칸 값이 들어가는 문제가 많았습니다.
이제 원본 칸 구조를 아는 표(hwp 원본 표, docx 표)는 form_slots가 자리와 이름 경로를
정하고, 모델은 표 밖 문단만 읽습니다. 끄려면 환경변수 DRAFT_FORM_SLOTS=0.

자리 종류(fill_target["slot_kind"])별 파일 입력
- blank: 빈 칸에 값을 넣습니다(예전과 같음).
- placeholder: "010-", "ㅇ" 같은 자리표시 글자를 값으로 바꿉니다.
- inline: 칸 글자 속 빈칸("(   )건", "   %")에만 값을 넣습니다.
- choice: 고른 선택지 앞의 □를 ■로 바꿉니다. "[ | (빈 칸) | ]"로 나뉜 선택 칸은 빈 칸에 ○를 씁니다.
자리표시·빈칸·선택 칸은 원본 칸 글자가 분석 때와 같을 때만 바꿉니다.
"""
import logging
import os
from io import BytesIO
import re
from pathlib import Path

from app.services.llm.contracts import ToolSource
from .form_slots import (
    BRACKET_MARK,
    cell_context,
    chosen_options,
    docx_table_cells,
    fill_inline,
    find_slots,
    mark_options,
    pick_title,
)

log = logging.getLogger(__name__)

SLOT_KINDS_WITH_TEXT = ("placeholder", "inline", "choice")
# 칸 안의 작성 안내 줄: 괄호로 감싼 안내, ※ 주석, "~ 기재/작성/입력" 문구
_GUIDE_LINE = re.compile(r"^\s*[(（].*[)）]\s*$|^\s*[※*]|(기재|작성|입력|기입)\s*(하|해)?\s*(주십시오|주세요|바랍니다)?\s*[)）]?\s*$")


def form_slots_enabled() -> bool:
    return os.environ.get("DRAFT_FORM_SLOTS", "1") != "0"


def docx_slot_structures(path: Path | BytesIO) -> dict[int, dict]:
    """docx 최상위 표마다 칸 목록과 표 위 제목 문단을 만듭니다. {표 번호: structure}"""
    from docx import Document as DocxDocument
    from docx.oxml.ns import qn
    from docx.table import Table

    document = DocxDocument(str(path) if isinstance(path, Path) else path)
    structures: dict[int, dict] = {}
    before: list[str] = []
    table_index = 0
    for element in document.element.body.iterchildren():
        if element.tag == qn("w:p"):
            text = " ".join("".join(t.text or "" for t in element.iter(qn("w:t"))).split())
            if text:
                before = [*before[-2:], text]
        elif element.tag == qn("w:tbl"):
            table = Table(element, document)
            structures[table_index] = {
                "cells": docx_table_cells(table),
                "title": pick_title(before),
                "rows": [[cell.text for cell in row.cells] for row in table.rows],
            }
            table_index += 1
    return structures


_MONEY_UNIT = re.compile(r"단위\s*[:：]?\s*(백만\s*원|천\s*원|만\s*원|억\s*원|원)")


def money_unit(label: str) -> str | None:
    """자리 이름에 적힌 금액 단위("사업비 (단위 : 천원)" → "천원")."""
    found = _MONEY_UNIT.search(label or "")
    return re.sub(r"\s+", "", found.group(1)) if found else None


def _rules(slot: dict) -> list[str]:
    rules: list[str] = []
    if slot["kind"] == "choice":
        rules.append(
            "항목명이 아니라 아래 선택지 중 해당하는 것을 선택지 글자 그대로 쓰세요. "
            "여러 개면 쉼표로 구분하세요: " + " / ".join(slot["options"])
        )
    elif slot["kind"] == "inline":
        rules.append("칸 속 빈칸에 들어갈 값만 쓰세요. 양식에 이미 있는 단위와 글자는 빼세요.")
    elif slot["kind"] == "placeholder" and re.search(r"[가-힣A-Za-z]{2,}", slot["text"]):
        # 칸에 적힌 작성 안내("※ 한글 기재", "대표자 직통 메일")를 모델에게 전합니다.
        rules.append(f"작성 안내: {slot['text'][:200]}")
    elif slot["kind"] == "placeholder" and re.search(r"0{2,}", slot["text"]):
        # "0000. 00. 00.", "000-00-00000" 같은 형식 견본
        rules.append(f"칸에 적힌 형식에 맞춰 쓰세요: {slot['text'].strip()}")
    if slot.get("unit"):
        rules.append(f"양식에 단위({slot['unit']})가 이미 있으니 숫자만 쓰세요.")
    unit = money_unit(slot["label"])
    if unit:
        rules.append(f"금액은 {unit} 단위 숫자만 쓰세요(예: 근거가 70백만원이고 단위가 천원이면 70,000).")
    return rules


def slot_form_fields(blocks: list[dict], selected: dict) -> tuple[list[dict], set[int]]:
    """칸 구조를 아는 표에서 초안 항목을 만듭니다. (항목 목록, 처리한 블록 번호)

    항목에는 field_key와 position이 없습니다. 호출한 쪽에서 순서대로 붙입니다.
    """
    name = selected["name"].lower()
    hancom = name.endswith((".hwp", ".hwpx"))
    docx = name.endswith(".docx")
    if not (hancom or docx):
        return [], set()

    def structure_of(block: dict) -> dict | None:
        return block.get("native_structure") if hancom else block.get("slot_structure")

    by_location = {
        (block["source_locator"].get("section_index"),
         block["source_locator"].get("table_index_in_section")): block
        for block in blocks if hancom and block.get("native_structure")
    }
    # 칸 속에 다른 표가 든 칸은 빈 칸처럼 보여도 입력 자리가 아닙니다.
    nested_parent_cells: dict[int, set[tuple[int, int]]] = {}
    for block in blocks:
        parent = (structure_of(block) or {}).get("parent")
        if parent:
            owner = by_location.get((block["source_locator"].get("section_index"), parent["table_index"]))
            if owner is not None:
                nested_parent_cells.setdefault(owner["block_index"], set()).add(
                    (parent["row"], parent["column"])
                )

    prefixes: dict[int, list[str]] = {}

    def prefix_of(block: dict, depth: int = 0) -> list[str] | str | None:
        """표 이름 경로의 첫 부분. 중첩 표는 바깥 표에서 그 칸이 놓인 자리의 경로입니다."""
        structure = structure_of(block) or {}
        parent = structure.get("parent")
        if not parent or depth > 8:
            return structure.get("title")
        if block["block_index"] not in prefixes:
            owner = by_location.get((block["source_locator"].get("section_index"), parent["table_index"]))
            if owner is None:
                return None
            prefixes[block["block_index"]] = cell_context(
                structure_of(owner)["cells"], parent["row"], parent["column"],
                prefix_of(owner, depth + 1),
            )
        return prefixes[block["block_index"]]

    fields: list[dict] = []
    handled: set[int] = set()
    for block in sorted(blocks, key=lambda item: item["block_index"]):
        structure = structure_of(block)
        if block["block_type"] != "table" or not structure or not structure.get("cells"):
            continue
        handled.add(block["block_index"])
        table_data = block.get("table_data") if isinstance(block.get("table_data"), dict) else {}
        rows = table_data.get("rows", [])
        writable = table_data.get("writable_cells", [])
        texts = {(cell["row"], cell["column"]): cell["text"] for cell in structure["cells"]}
        source = ToolSource(
            document_id=selected["document_id"],
            version_id=selected["version_id"],
            block_id=None if block.get("native_block_id") else block["block_id"],
            native_block_id=block.get("native_block_id"),
            page_number=block["page_number"],
            excerpt=block["content"][:500],
            source_type="template",
        )
        slots = find_slots(
            structure["cells"], prefix_of(block),
            nested_parent_cells.get(block["block_index"], set()),
        )
        for slot in slots:
            target_cells = [
                {"row": row, "column": column, "text": texts[(row, column)]}
                for row, column in slot["cells"]
            ]
            if hancom:
                # 한글은 원본 표에서 안전하게 다시 쓸 수 있는 칸만 고릅니다.
                usable = (
                    [slot["row"], slot["column"]] in writable
                    if slot["kind"] == "blank"
                    else all(
                        cell["row"] < len(rows) and cell["column"] < len(rows[cell["row"]])
                        and rows[cell["row"]][cell["column"]] == cell["text"]
                        for cell in target_cells
                    )
                )
            else:
                usable = block["source_locator"].get("table_index") is not None
            fill_target = None
            if usable:
                fill_target = {
                    "kind": "table_cell",
                    "block_index": block["block_index"],
                    "row": slot["row"],
                    "column": slot["column"],
                    "source_locator": block["source_locator"],
                    "slot_kind": slot["kind"],
                }
                if slot.get("unit"):
                    fill_target["unit"] = slot["unit"]
                if slot["kind"] in SLOT_KINDS_WITH_TEXT:
                    fill_target.update(
                        cells=target_cells, options=slot["options"],
                        blank_index=slot["blank_index"], cell_options=slot["cell_options"],
                    )
            fields.append({
                "field_label": slot["label"],
                "label_path": slot["label_path"],
                "writing_rules": _rules(slot),
                "required": None,
                "value_status": "blank",
                "existing_value": None,
                "fill_target": fill_target,
                "sources": [source],
            })
    return fields, handled


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


# 칸 이름으로 값의 형식이 분명한 경우만 검사합니다. (이름 패턴, 값 패턴, 안내)
_FORMAT_RULES = (
    (re.compile(r"사업자\s*등록\s*번호|사업자\s*번호"), re.compile(r"\d{3}-?\d{2}-?\d{5}"),
     "사업자등록번호 형식(000-00-00000)이 아닌 값입니다"),
    (re.compile(r"법인\s*등록\s*번호"), re.compile(r"\d{6}-?\d{7}"),
     "법인등록번호 형식(000000-0000000)이 아닌 값입니다"),
    (re.compile(r"연락처|전화|휴대|핸드폰|팩스|fax", re.I),
     re.compile(r"\(?\d{2,4}\)?[-\s.]?\d{3,4}[-\s.]?\d{4}"), "전화번호 형식이 아닌 값입니다"),
    (re.compile(r"e-?mail|이메일|전자\s*우편", re.I), re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+"),
     "이메일 형식이 아닌 값입니다"),
    (re.compile(r"계좌\s*번호"), re.compile(r"\d[\d\s-]{5,}\d"), "계좌번호 형식이 아닌 값입니다"),
)
_MONEY_VALUE = re.compile(r"\d[\d,.]*\s*(원|만\s*원|천\s*원|백만\s*원|억\s*원)")


def format_problem(label: str, value: str) -> str | None:
    """칸 이름이 요구하는 형식과 값이 맞지 않으면 안내 문구를 돌려줍니다."""
    name = re.sub(r"\s+", " ", label or "")
    for pattern, expected, message in _FORMAT_RULES:
        if pattern.search(name):
            return None if expected.search(value) else message
    if re.search(r"등록\s*번호|인증\s*번호|번호$", name) and _MONEY_VALUE.search(value):
        return "번호 칸에 금액이 들어갔습니다"
    if re.search(r"주\s*소|소재지", name) and (
        _MONEY_VALUE.fullmatch(value.strip()) or re.fullmatch(r"[\d\s()-]{9,}", value.strip())
    ):
        return "주소 칸에 주소가 아닌 값이 들어갔습니다"
    return None


# 날짜·시간을 조각으로 나눈 칸의 이름("월", "시작 일", "인턴 기간 > 종료 > 월", "오전 > 시")
_DATE_PART = re.compile(r"(?:(시작|종료)\s*)?(년|월|일|시|분)")
_DATE_VALUE = re.compile(
    r"(\d{4})\s*(?:[-./]|년)\s*(\d{1,2})\s*(?:(?:[-./]|월)\s*(\d{1,2})\s*일?)?"
)
_TIME_VALUE = re.compile(r"(\d{1,2})\s*(?::|시)\s*(\d{1,2})?\s*분?")


def date_part(field: dict) -> tuple[str, bool] | None:
    """날짜·시간 조각 칸이면 (단위, 범위의 끝 쪽인지)를 돌려줍니다."""
    path = field.get("label_path") or [
        part.strip() for part in (field.get("field_label") or "").split(">")
    ]
    found = _DATE_PART.fullmatch(re.sub(r"\s+", " ", (path[-1] if path else "")).strip())
    if not found:
        return None
    end = found.group(1) == "종료" or any(
        part.strip() in ("종료", "오후") for part in path[:-1]
    )
    return found.group(2), end


def _date_part_value(part: str, end: bool, value: str) -> str | None:
    """"2026-09-02", "2026년 10월 1일 ~ 2026년 12월 31일", "09:00~18:00"에서 칸의 조각을 꺼냅니다."""
    if part in ("년", "월", "일"):
        dates = list(_DATE_VALUE.finditer(value))
        if not dates:
            return None
        date = dates[-1] if end and len(dates) > 1 else dates[0]
        piece = date.group({"년": 1, "월": 2, "일": 3}[part])
    else:
        times = list(_TIME_VALUE.finditer(value))
        if not times:
            return None
        time = times[-1] if end and len(times) > 1 else times[0]
        piece = time.group(1 if part == "시" else 2)
    return str(int(piece)).zfill(2) if piece else None


_TEMPLATE_PREFIX = re.compile(r"^\s*(\d{2,4})\s*-\s*$")
_FULL_PHONE = re.compile(r"\(?0\d{1,2}\)?[-\s.]?\d{3,4}[-\s.]?\d{4}")


def complete_template_value(field: dict, content: str) -> str:
    """견본 앞자리("010-")만 적힌 칸에 뒷자리만 쓴 값이면 앞자리를 붙입니다.

    "1234-5678" → "010-1234-5678". 붙여도 전화번호 형식이 아니면 그대로 둡니다.
    """
    target = field.get("fill_target") or {}
    part = date_part(field) if target.get("slot_kind") else None
    value = (content or "").strip()
    if part and value and not re.fullmatch(r"\d{1,4}", value):
        # 나뉜 날짜·시간 칸에 날짜 전체를 쓴 값: 그 칸의 조각만 넣습니다("2026-09-02" → 월 "09").
        piece = _date_part_value(part[0], part[1], value)
        if piece:
            return piece if part[0] != "년" else str(int(piece))
    unit = target.get("unit")
    if unit:
        # 양식 칸 오른쪽에 단위가 있으면 값 끝의 같은 단위를 뺍니다("8시간" → "8").
        found = re.fullmatch(rf"\s*(\d[\d,.]*)\s*{re.escape(unit)}\s*", content or "")
        if found:
            return found.group(1)
    cells = target.get("cells") or []
    if target.get("slot_kind") != "placeholder" or not cells:
        return content
    found = _TEMPLATE_PREFIX.match(cells[0].get("text") or "")
    value = content.strip()
    if not found or not value or re.sub(r"\D", "", value).startswith(found.group(1)):
        return content
    completed = f"{found.group(1)}-{value.lstrip('-').strip()}"
    return completed if _FULL_PHONE.fullmatch(completed) else content


def slot_content_problem(field: dict, content: str, sources: list | None = None) -> str | None:
    """표 자리에 쓴 값이 자리에 맞지 않을 때의 안내 문구입니다(없으면 None).

    - 선택 자리: 선택지에 없는 값
    - 양식의 견본 글자("(00000)", "0000. 00. 00.")를 그대로 다시 쓴 값
    - 근거 문단을 줄바꿈까지 통째로 옮긴 값(과제명 칸에 PDF 문단 전체 등)
    """
    target = field.get("fill_target") or {}
    kind = target.get("slot_kind")
    value = content.strip()
    if not kind or not value:
        return None
    if kind == "choice":
        if chosen_options(value, target.get("options") or []) is None:
            return "선택지에 없는 값을 썼습니다. 선택지 중에서 직접 골라 주세요"
        return None
    path = field.get("label_path") or [field.get("field_label", "")]
    if date_part(field) and not re.fullmatch(r"\d{1,4}", value):
        return "날짜·시간을 나눈 칸에 숫자가 아닌 값이 들어갔습니다"
    problem = format_problem(path[-1], value)
    if problem:
        return problem
    template = _TEMPLATE_PREFIX.match((target.get("cells") or [{}])[0].get("text") or "")
    if kind == "placeholder" and template and not re.sub(r"\D", "", value).startswith(template.group(1)):
        return f"칸에 적힌 번호 앞자리({template.group(1)}-)와 다른 번호입니다"
    originals = {_squash(cell["text"]) for cell in target.get("cells") or []}
    if _squash(value) in originals or re.fullmatch(r"[\s0○◯()\-.,/:]+", value):
        return "양식의 견본 글자를 그대로 썼습니다. 직접 작성해 주세요"
    if "\n" in value and len(value) >= 40 and any(
        _squash(value) in _squash(source.excerpt)
        for source in sources or []
        if source.source_type in ("applicant", "company")
    ):
        return "근거 문단을 그대로 옮겼습니다. 이 칸에 맞는 내용으로 직접 작성해 주세요"
    return None


def plan_slot_edits(
    items: list[tuple[dict, str]], current_text, table_key
) -> tuple[dict[tuple, tuple[str, bool]], list[set[tuple]]]:
    """자리표시·빈칸·선택 자리의 새 칸 글자를 계산합니다.

    items: (fill_target, 내용) 목록.
    current_text(target, row, column): 지금 파일의 칸 글자(없으면 None).
    table_key(target): 파일 형식별 표 위치(docx 표 번호, 한글 (구역, 표 번호)).
    반환: ({(표 위치, 행, 열): (새 글자, 칸 전체 교체 여부)}, 적용할 항목마다 바꾸는 칸들).
    칸 전체 교체(자리표시)는 첫 문단에 값을 넣고 나머지 문단을 비웁니다. 아니면(빈칸·선택)
    문단 구성을 그대로 두고 줄마다 글자만 바꿉니다. 칸 글자가 분석 때와 다르면 건너뜁니다.
    """
    edits: dict[tuple, tuple[str, bool]] = {}
    originals: dict[tuple, str] = {}
    inline_values: dict[tuple, dict[int, str]] = {}
    section_cells: list[set[tuple]] = []

    def key(target: dict, row: int, column: int) -> tuple:
        return (table_key(target), row, column)

    for target, content in items:
        cells = target.get("cells") or []
        if not cells or any(current_text(target, c["row"], c["column"]) != c["text"] for c in cells):
            continue
        kind = target.get("slot_kind")
        if kind == "placeholder":
            cell = cells[0]
            lines = cell["text"].split("\n")
            empty = [i for i, line in enumerate(lines) if not line.strip()]
            guides = [line for line in lines if line.strip()]
            if (
                empty and guides and "\n" not in content.strip()
                and all(_GUIDE_LINE.search(line) for line in guides)
            ):
                # 빈 줄 + "(적격통보 수신 가능한 번호로 기재)" 같은 안내: 빈 줄에 값을 쓰고 안내는 남깁니다.
                lines[empty[0]] = content.strip()
                edits[key(target, cell["row"], cell["column"])] = ("\n".join(lines), False)
            else:
                edits[key(target, cell["row"], cell["column"])] = (content, True)
            section_cells.append({key(target, cell["row"], cell["column"])})
        elif kind == "inline" and isinstance(target.get("blank_index"), int):
            cell = cells[0]
            cell_key = key(target, cell["row"], cell["column"])
            originals[cell_key] = cell["text"]
            inline_values.setdefault(cell_key, {})[target["blank_index"]] = content
            section_cells.append({cell_key})
        elif kind == "choice":
            chosen = chosen_options(content, target.get("options") or [])
            if not chosen:
                continue
            marked_cells = {}
            total = 0
            cell_options = target.get("cell_options") or [None] * len(cells)
            for cell, own_option in zip(cells, cell_options):
                if own_option is not None:
                    # 칸마다 선택지 하나: 고른 선택지의 칸이면 그 칸의 상자를 표시합니다.
                    if own_option not in chosen:
                        continue
                    if not cell["text"].strip():
                        # "[ | (빈 칸) | ]"로 나뉜 선택 칸: 가운데 빈 칸에 ○를 씁니다.
                        new_text, count = BRACKET_MARK, 1
                    else:
                        new_text, count = mark_options(cell["text"], [""])
                else:
                    new_text, count = mark_options(cell["text"], chosen)
                total += count
                if count:
                    marked_cells[key(target, cell["row"], cell["column"])] = (new_text, False)
            if total == len(chosen):
                edits.update(marked_cells)
                section_cells.append(set(marked_cells))
    for cell_key, values in inline_values.items():
        edits[cell_key] = (fill_inline(originals[cell_key], values), False)
    return edits, section_cells
