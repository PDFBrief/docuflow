"""확인된 입력 위치를 채우며 신청서 형식을 보존하는 렌더러입니다."""

import json
import logging
import re
from pathlib import Path

from app.services.llm.contracts import ToolFailure
from .doc_draft_models import _is_blank_slot
from .doc_draft_slots import SLOT_KINDS_WITH_TEXT, plan_slot_edits

log = logging.getLogger(__name__)


def _slot_items(sections: list[dict]) -> list[tuple[dict, str]]:
    """자리표시·빈칸·선택 자리(form_slots)로 채울 항목들입니다."""
    return [
        (section["fill_target"], section.get("content", "").strip())
        for section in sections
        if (section.get("fill_target") or {}).get("slot_kind") in SLOT_KINDS_WITH_TEXT
        and section.get("content", "").strip()
        and section.get("value_status") != "filled"
    ]


def _set_paragraph_text(paragraph, text: str) -> None:
    """문단 글자를 바꿉니다. 첫 글자 조각(run)의 서식을 씁니다."""
    runs = paragraph.runs
    if runs:
        runs[0].text = text
        for run in runs[1:]:
            run.text = ""
    elif text:
        paragraph.add_run(text)


def _draft_section_lines(sections: list[dict]) -> tuple[list[str], str]:
    """파일 형식별 저장 기능이 함께 쓰는 초안 설명 문자열을 만듭니다."""
    lines: list[str] = []
    plain: list[str] = []
    for section in sections:
        label = section["field_label"]
        content = (
            section.get("content", "").strip() or "[작성할 정보가 확인되지 않았습니다.]"
        )
        lines.extend([label, content])
        plain.extend([label, content])
        missing = section.get("missing_information", [])
        if missing:
            lines.append("확인 및 보완 필요")
            plain.append("확인 및 보완 필요")
            for item in missing:
                lines.append(f"• {item}")
                plain.append(f"- {item}")
        sources = section.get("sources", [])
        if sources:
            citations = []
            for source in sources:
                page = source.get("page_number")
                location = f", p. {page}" if page else ""
                citations.append(
                    f"{source.get('source_type') or '자료'}: "
                    f"{source.get('document_id')}{location}"
                )
            citation_line = "근거: " + "; ".join(citations)
            lines.append(citation_line)
            plain.append(citation_line)
        lines.append("")
        plain.append("")
    return lines, "\n".join(plain).strip()


def _black_runs(paragraph) -> None:
    """작성한 문단의 글자색을 검은색으로 맞춥니다(docx). 견본의 파란 글씨 서식을 남기지 않습니다."""
    from docx.shared import RGBColor

    for run in paragraph.runs:
        if run.text:
            run.font.color.rgb = RGBColor(0, 0, 0)


def _replace_paragraph_text(paragraph, value: str, marker: str | None = None) -> bool:
    """확인된 빈칸 표식을 바꾸거나 내용이 없는 문단을 채웁니다."""
    runs = paragraph.runs
    current = "".join(run.text for run in runs)
    if marker:
        start = current.find(marker)
        if start < 0 or current.find(marker, start + 1) >= 0:
            return False
        replacement = current.replace(marker, value, 1)
        if runs:
            runs[0].text = replacement
            for run in runs[1:]:
                run.text = ""
        else:
            paragraph.add_run(replacement)
        return True
    if current.strip():
        return False
    if runs:
        runs[0].text = value
    else:
        paragraph.add_run(value)
    return True


def _render_docx_filled(
    template_path: Path, sections: list[dict]
) -> tuple[bytes, str, int]:
    from io import BytesIO
    from docx import Document as DocxDocument

    document = DocxDocument(str(template_path))

    def docx_cell(target, row, column):
        try:
            return document.tables[int(target["source_locator"]["table_index"])].cell(row, column)
        except (KeyError, IndexError, TypeError, ValueError):
            return None

    def docx_text(target, row, column):
        cell = docx_cell(target, row, column)
        return None if cell is None else cell.text

    edits, section_cells = plan_slot_edits(
        _slot_items(sections), docx_text,
        lambda target: int(target["source_locator"]["table_index"]),
    )
    choice_keys = {
        (int(target["source_locator"]["table_index"]), cell["row"], cell["column"])
        for target, _ in _slot_items(sections) if target.get("slot_kind") == "choice"
        for cell in target.get("cells") or []
    }
    skipped_cells = set()
    for cell_key, (text, whole) in edits.items():
        table_index, row, column = cell_key
        cell = document.tables[table_index].cell(row, column)
        paragraphs = cell.paragraphs
        lines = [text] if whole else text.split("\n")
        if not whole and len(lines) != len(paragraphs):
            skipped_cells.add(cell_key)
            continue
        for index, paragraph in enumerate(paragraphs):
            line = lines[index] if index < len(lines) else ""
            if paragraph.text != line:
                _set_paragraph_text(paragraph, line)
                if cell_key not in choice_keys:
                    _black_runs(paragraph)
    applied = sum(not (keys & skipped_cells) for keys in section_cells)
    for section in sections:
        target = section.get("fill_target")
        content = section.get("content", "").strip()
        if not target or not content or section.get("value_status") == "filled":
            continue
        if target.get("slot_kind") in SLOT_KINDS_WITH_TEXT:
            continue  # 위에서 처리했습니다.
        locator = target.get("source_locator") or {}
        if target.get("kind") == "table_cell":
            try:
                cell = document.tables[int(locator["table_index"])].cell(
                    int(target["row"]), int(target["column"])
                )
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            if not _is_blank_slot(cell.text):
                continue
            paragraph = cell.paragraphs[0] if cell.paragraphs else cell.add_paragraph()
            marker = (
                paragraph.text
                if paragraph.text and _is_blank_slot(paragraph.text)
                else None
            )
            if _replace_paragraph_text(paragraph, content, marker=marker):
                applied += 1
                _black_runs(paragraph)
        elif target.get("kind") == "paragraph_marker":
            index = locator.get("paragraph_index")
            marker = target.get("marker")
            if index is None or not marker or not _is_blank_slot(marker):
                continue
            try:
                paragraph = document.paragraphs[int(index)]
            except (IndexError, TypeError, ValueError):
                continue
            applied += _replace_paragraph_text(paragraph, content, marker=marker)
    output = BytesIO()
    document.save(output)
    _, text = _draft_section_lines(sections)
    return output.getvalue(), text, applied


def _render_xlsx_filled(
    template_path: Path, sections: list[dict]
) -> tuple[bytes, str, int]:
    from io import BytesIO
    from openpyxl import load_workbook

    workbook = load_workbook(template_path)
    applied = 0
    for section in sections:
        target = section.get("fill_target")
        content = section.get("content", "").strip()
        if not target or not content or section.get("value_status") == "filled":
            continue
        locator = target.get("source_locator") or {}
        if target.get("kind") == "table_cell":
            path = locator.get("paragraph_path", "")
            match = re.fullmatch(r"xlsx/sheet/(.+)", path)
            if not match or match.group(1) not in workbook.sheetnames:
                continue
            try:
                cell = workbook[match.group(1)].cell(
                    row=int(target["row"]) + 1,
                    column=int(target["column"]) + 1,
                )
            except (KeyError, TypeError, ValueError):
                continue
            if not _is_blank_slot(cell.value):
                continue
            cell.value = content
            applied += 1
        elif target.get("kind") == "paragraph_marker":
            # 추출 단계에서 스프레드시트 블록은 표로 표현됩니다.
            continue
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    _, text = _draft_section_lines(sections)
    return output.getvalue(), text, applied


def _render_xls_filled(
    template_path: Path, sections: list[dict]
) -> tuple[bytes, str, int]:
    """기존 통합 문서와 셀 서식을 복사한 뒤 XLS의 빈 셀을 채웁니다."""
    import xlrd
    from xlutils.copy import copy as copy_workbook
    from io import BytesIO

    source = xlrd.open_workbook(
        str(template_path), formatting_info=True, on_demand=True
    )
    source_sheets = source.sheets()
    workbook = copy_workbook(source)
    applied = 0
    for section in sections:
        target = section.get("fill_target")
        content = section.get("content", "").strip()
        if not target or not content or section.get("value_status") == "filled":
            continue
        locator = target.get("source_locator") or {}
        match = re.fullmatch(r"xls/sheet/(.+)", locator.get("paragraph_path", ""))
        if target.get("kind") != "table_cell" or not match:
            continue
        sheet_index = next(
            (
                i
                for i, source_sheet in enumerate(source_sheets)
                if source_sheet.name == match.group(1)
            ),
            None,
        )
        if sheet_index is None:
            continue
        row, column = int(target["row"]), int(target["column"])
        original_sheet = source_sheets[sheet_index]
        current = (
            original_sheet.cell_value(row, column)
            if row < original_sheet.nrows and column < original_sheet.ncols
            else ""
        )
        if not _is_blank_slot(current):
            continue
        # xlutils가 원본 XF 서식 목록을 복사합니다. xlwt.write()는 새 값에
        # 기본 서식을 적용하므로 값을 쓴 뒤 해당 셀의 원래 XF 번호를 복원합니다.
        try:
            style_index = original_sheet.cell_xf_index(row, column)
        except IndexError:
            style_index = 15  # Excel 기본 셀 서식 번호입니다.
        output_sheet = workbook.get_sheet(sheet_index)
        output_sheet.write(row, column, content)
        output_cell = output_sheet._Worksheet__rows[row]._Row__cells[column]
        output_cell.xf_idx = style_index
        applied += 1
    source.release_resources()
    output = BytesIO()
    workbook.save(output)
    _, text = _draft_section_lines(sections)
    return output.getvalue(), text, applied


def _render_hwpx_filled(
    template_path: Path, sections: list[dict], suffix: str
) -> tuple[bytes, str, int]:
    from io import BytesIO
    from hwpx import HwpxDocument
    from hwpx.table_patch import fill_cells
    from .doc_draft_hancom import as_hwpx, black_text, native_form_tables
    from .doc_draft_body import fill_body, verify_body

    original = template_path.read_bytes()
    semantic = [(s['fill_target'], s.get('content', '').strip()) for s in sections
                if (s.get('fill_target') or {}).get('kind') == 'hancom_location' and s.get('content', '').strip()]

    def apply_semantic(content: bytes, applied: int) -> tuple[bytes, str, int]:
        # 위치 ID 경로는 한글 누름틀에만 쓰며, 표·본문 입력을 마친 파일 위에 반영합니다.
        if not semantic:
            return content, _draft_section_lines(sections)[1], applied
        from .doc_draft_locations import apply_locations
        versions = {t['version_id'] for t, _ in semantic}
        if len(versions) != 1:
            raise ToolFailure('unavailable', '서로 다른 양식 버전의 입력 위치를 섞어 반영할 수 없습니다.')
        try:
            content = apply_locations(content, suffix, semantic, versions.pop())
        except ValueError as exc:
            raise ToolFailure('unavailable', str(exc)) from exc
        return content, _draft_section_lines(sections)[1], applied + len(semantic)
    targets = [
        (section["fill_target"], section.get("content", "").strip())
        for section in sections
        if section.get("fill_target")
        and section["fill_target"].get("kind") == "table_cell"
        and section["fill_target"].get("slot_kind") not in SLOT_KINDS_WITH_TEXT
        and section.get("content", "").strip()
        and section.get("value_status") != "filled"
    ]
    slot_items = _slot_items(sections)
    body_items = [
        (section["fill_target"], section.get("content", "").strip())
        for section in sections
        if (section.get("fill_target") or {}).get("kind") == "hancom_body"
        and section.get("content", "").strip()
        and section.get("value_status") != "filled"
    ]
    if not targets and not slot_items and not body_items:
        return apply_semantic(original, 0)
    source = as_hwpx(original, suffix)
    if body_items:
        try:
            source = fill_body(source, body_items)
        except ValueError as exc:
            raise ToolFailure("unavailable", str(exc)) from exc
    tables, _ = native_form_tables(source, ".hwpx")
    by_position = {(t["section_index"], t["table_index"]): t for t in tables}
    cells = []
    expected_cells = []
    seen = set()

    def table_key(target):
        locator = target.get("source_locator") or {}
        return int(locator["section_index"]), int(locator["table_index_in_section"])

    def hancom_text(target, row, column):
        # 원본 표에서 안전하게 다시 쓸 수 있는 칸만 글자가 그대로 나옵니다.
        try:
            rows = by_position[table_key(target)]["table_data"]["rows"]
            return rows[row][column]
        except (KeyError, IndexError, TypeError, ValueError):
            return None

    slot_edits, slot_section_cells = plan_slot_edits(slot_items, hancom_text, table_key)
    choice_positions = {
        (*table_key(target), cell["row"], cell["column"])
        for target, _ in slot_items if target.get("slot_kind") == "choice"
        for cell in target.get("cells") or []
    }
    body_positions = {(target.get("section_path"), target.get("paragraph_index")) for target, _ in body_items}
    slot_positions = set()
    for ((section_index, table_index), row, column), (text, whole) in slot_edits.items():
        slot_positions.add((section_index, table_index, row, column))
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        paragraph_counts = by_position[(section_index, table_index)]["structure"].get("paragraph_counts", {})
        # 한 문단 안의 줄바꿈도 LF로 읽힙니다. 실제 문단 수보다 줄이 많으면
        # fill_cells가 뒷줄을 버리지 않도록 첫 문단의 명시적 줄바꿈으로 저장합니다.
        line_breaks = len(text.split("\n")) > paragraph_counts.get(f"{row},{column}", len(text.split("\n")))
        seen.add((section_index, table_index, row, column))
        expected_cells.append(((section_index, table_index, row, column), text))
        cells.append({
            "section_path": f"Contents/section{section_index}.xml",
            "table_index": table_index,
            "row": row,
            "col": column,
            # 칸 전체 교체는 첫 문단에 줄바꿈(\r)으로, 아니면 문단(\n)을 그대로 둡니다.
            "text": text.replace("\n", "\r") if whole or line_breaks else text,
        })
    for target, content in targets:
        locator = target.get("source_locator") or {}
        try:
            section_index = int(locator["section_index"])
            table_index = int(locator["table_index_in_section"])
            row, column = int(target["row"]), int(target["column"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ToolFailure("unavailable", "한글 신청서의 원본 입력 위치를 확인하지 못했습니다.") from exc
        table = by_position.get((section_index, table_index))
        position = (section_index, table_index, row, column)
        if (
            table is None
            or [row, column] not in table["table_data"]["writable_cells"]
            or position in seen
        ):
            raise ToolFailure("unavailable", "한글 신청서의 빈 셀을 안전하게 확인하지 못했습니다.")
        seen.add(position)
        # fill_cells splits on LF by existing paragraph count; CR is emitted as
        # an HWP line break without dropping lines when the cell has one paragraph.
        normalized_content = content.replace("\r\n", "\n").replace("\r", "\n")
        expected_cells.append((position, normalized_content))
        cells.append({
            "section_path": f"Contents/section{section_index}.xml",
            "table_index": table_index,
            "row": row,
            "col": column,
            "text": normalized_content.replace("\n", "\r"),
        })
    def position(cell: dict) -> tuple:
        section_index = int(cell["section_path"].removeprefix("Contents/section").removesuffix(".xml"))
        return section_index, cell["table_index"], cell["row"], cell["col"]

    # 빈 칸(blank)은 하나라도 실패하면 예전처럼 파일 만들기를 멈춥니다. 자리표시·빈칸·선택
    # 칸(form_slots)은 실패한 칸만 빼고 다시 만듭니다(원본 칸 모양이 특이한 경우).
    dropped: set[tuple] = set()
    for _attempt in range(3):
        active = [cell for cell in cells if position(cell) not in dropped]
        result = fill_cells(source, active)
        failed = {position(cell) for cell in active} - {
            position({"section_path": item.section_path, "table_index": item.table_index,
                      "row": item.row, "col": item.col})
            for item in result.applied
        }
        if failed - slot_positions:
            raise ToolFailure("unavailable", "한글 신청서의 일부 입력 위치를 파일에 적용하지 못했습니다.")
        if failed:
            dropped |= failed
            continue
        # 작성한 칸·문단의 글자는 검은색으로 맞춥니다(양식 견본의 파란 글씨 서식이 남지 않게).
        # 선택 표시(□→■)만 바꾼 칸은 원래 색을 둡니다.
        filled = black_text(
            result.data, {position(cell) for cell in active} - choice_positions, body_positions
        )
        if suffix == ".hwp":
            output = BytesIO()
            HwpxDocument.open(filled).save_to_stream(output, format="hwp", fallback="error")
            content_bytes = output.getvalue()
        else:
            content_bytes = filled
        verified, _ = native_form_tables(content_bytes, suffix)
        verified_tables = {(t["section_index"], t["table_index"]): t for t in verified}
        mismatched = set()
        for (section_index, table_index, row, column), expected in expected_cells:
            if (section_index, table_index, row, column) in dropped:
                continue
            table = verified_tables.get((section_index, table_index))
            if (
                table is None
                or row >= len(table["table_data"]["rows"])
                or column >= len(table["table_data"]["rows"][row])
                or table["table_data"]["rows"][row][column].rstrip("\n") != expected.rstrip("\n")
            ):
                mismatched.add((section_index, table_index, row, column))
        if mismatched - slot_positions:
            raise ToolFailure("unavailable", "한글 파일에 입력한 내용이 완전하게 저장되지 않았습니다.")
        if not mismatched:
            # 쓰기로 정한 칸 밖의 셀이나 표 구조가 바뀌었으면 파일을 만들지 않습니다.
            written = {position(cell) for cell in active}
            changed = _unexpected_cell_changes(tables, verified, written)
            if changed:
                log.warning("draft_render_unexpected_changes count=%d positions=%s",
                            len(changed), json.dumps(changed[:20]))
                raise ToolFailure(
                    "unavailable", "입력하지 않기로 한 원본 칸이 바뀌어 한글 파일을 만들지 않았습니다."
                )
            break
        dropped |= mismatched
    else:
        raise ToolFailure("unavailable", "한글 신청서의 일부 입력 위치를 파일에 적용하지 못했습니다.")
    slot_applied = sum(
        not any((*table, row, column) in dropped for table, row, column in keys)
        for keys in slot_section_cells
    )
    if dropped:
        log.warning("draft_render_slot_cells_dropped count=%d positions=%s",
                    len(dropped), json.dumps(sorted(dropped)[:20]))
    if body_items:
        try:
            verify_body(content_bytes, suffix, body_items)
        except ValueError as exc:
            raise ToolFailure("unavailable", str(exc)) from exc
    return apply_semantic(content_bytes, len(targets) + slot_applied + len(body_items))


def _unexpected_cell_changes(before: list[dict], after: list[dict], written: set[tuple]) -> list:
    """입력한 칸 외에 글자가 바뀐 셀과 표 구조(표·셀 수, 병합)가 달라진 표의 위치입니다."""
    def cells(table):
        return {(c["row"], c["column"]): c for c in table["structure"]["cells"]}

    after_tables = {(t["section_index"], t["table_index"]): t for t in after}
    changed = []
    if len(after_tables) != len(before):
        changed.append(["table_count", len(before), len(after_tables)])
    for table in before:
        key = (table["section_index"], table["table_index"])
        other = after_tables.get(key)
        if other is None:
            changed.append([*key, "missing"])
            continue
        old, new = cells(table), cells(other)
        if {k: (c["row_span"], c["column_span"]) for k, c in old.items()} != {
            k: (c["row_span"], c["column_span"]) for k, c in new.items()
        }:
            changed.append([*key, "structure"])
            continue
        for (row, column), cell in old.items():
            if (*key, row, column) in written:
                continue
            if cell["text"].rstrip("\n") != new[(row, column)]["text"].rstrip("\n"):
                changed.append([*key, row, column])
    return changed


def _render_pptx_filled(
    template_path: Path, sections: list[dict]
) -> tuple[bytes, str, int]:
    from io import BytesIO
    from pptx import Presentation

    presentation = Presentation(str(template_path))
    applied = 0
    for section in sections:
        target = section.get("fill_target")
        content = section.get("content", "").strip()
        if not target or not content or section.get("value_status") == "filled":
            continue
        locator = target.get("source_locator") or {}
        match = re.fullmatch(
            r"pptx/slide/(\d+)/shape/(\d+)", locator.get("paragraph_path", "")
        )
        if not match:
            continue
        slide_index, shape_index = int(match.group(1)) - 1, int(match.group(2)) - 1
        try:
            shape = presentation.slides[slide_index].shapes[shape_index]
        except IndexError:
            continue
        if target.get("kind") == "table_cell" and shape.has_table:
            row, column = int(target["row"]), int(target["column"])
            if row < len(shape.table.rows) and column < len(shape.table.columns):
                cell = shape.table.cell(row, column)
                if _is_blank_slot(cell.text):
                    cell.text = content
                    applied += 1
        elif target.get("kind") == "paragraph_marker" and shape.has_text_frame:
            marker = target.get("marker")
            start = shape.text.find(marker) if marker else -1
            if (
                marker and start >= 0 and _is_blank_slot(marker)
                and shape.text.find(marker, start + 1) < 0
            ):
                shape.text = shape.text.replace(marker, content, 1)
                applied += 1
    output = BytesIO()
    presentation.save(output)
    return output.getvalue(), _draft_section_lines(sections)[1], applied


def _render_pdf_filled(
    template_path: Path, sections: list[dict]
) -> tuple[bytes, str, int]:
    from io import BytesIO
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(str(template_path))
    fields = reader.get_fields() or {}
    values = {
        section["fill_target"]["name"]: section.get("content", "").strip()
        for section in sections
        if (section.get("fill_target") or {}).get("kind") == "pdf_acro_field"
        and section.get("content", "").strip()
        and section.get("value_status") != "filled"
    }
    values = {name: value for name, value in values.items() if name in fields}
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    if values:
        for page in writer.pages:
            writer.update_page_form_field_values(page, values, auto_regenerate=False)
    output = BytesIO()
    writer.write(output)
    return output.getvalue(), _draft_section_lines(sections)[1], len(values)


def render_draft_file(template_path: Path, title: str, sections: list[dict]):
    """원본 양식에서 확인된 빈칸만 채웁니다. 뒤에 새 페이지를 덧붙이지 않습니다."""
    # 미검증 입력은 생성 시 명시적으로 허용된 항목만 적용합니다.
    sections = [section if section.get('status') == 'user_edited' or section.get('verification_status') in (None, 'passed', 'user_edited')
                or section.get('allow_unverified') is True
                else {**section, 'fill_target': None} for section in sections]
    suffix = template_path.suffix.lower()
    renderers = {
        ".docx": _render_docx_filled,
        ".xlsx": _render_xlsx_filled,
        ".xls": _render_xls_filled,
        ".pptx": _render_pptx_filled,
        ".pdf": _render_pdf_filled,
    }
    if suffix in renderers:
        content, full_text, applied = renderers[suffix](template_path, sections)
    elif suffix in {".hwp", ".hwpx"}:
        content, full_text, applied = _render_hwpx_filled(
            template_path, sections, suffix
        )
    else:
        raise ToolFailure(
            "invalid_arguments",
            f"지원하지 않는 신청서 형식입니다: {suffix or '확장자 없음'}",
        )
    mime_type = {
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xls": "application/vnd.ms-excel",
        ".hwp": "application/x-hwp",
        ".hwpx": "application/vnd.hancom.hwpx",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".pdf": "application/pdf",
    }[suffix]
    return content, full_text, suffix, mime_type, applied
