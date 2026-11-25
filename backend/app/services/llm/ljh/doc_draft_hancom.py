"""한글 원본 표의 논리 좌표와 실제 빈 셀을 읽습니다."""

import re
from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile

from hwpx.hwp5.package import convert, to_hwpx_bytes
from hwpx.opc.security import guard_xml_bytes, guard_zip_file, read_member

from .doc_draft_models import _is_blank_slot
from .form_slots import pick_title

_SECTION = re.compile(r"Contents/section(\d+)\.xml")
_SAFE_PARAGRAPH_TAGS = {
    "subList", "p", "run", "t", "linesegarray", "lineseg", "fwSpace",
    "lineBreak", "tab",
}
_MAX_GRID_CELLS = 10000
_UNWRITABLE = "[입력 위치 확인 불가]"
_MERGED = "[병합 셀]"


def _name(element):
    return element.tag.rsplit("}", 1)[-1]


def _paragraph_text(element):
    if _name(element) == "tbl":
        return ""
    if _name(element) == "t":
        parts = [element.text or ""]
        for child in element:
            parts.append("\n" if _name(child) == "lineBreak" else "\t" if _name(child) == "tab" else "")
            parts.append(child.tail or "")
        return "".join(parts)
    return "".join(_paragraph_text(child) for child in element)


def as_hwpx(data: bytes, suffix: str) -> bytes:
    if suffix == ".hwp":
        return to_hwpx_bytes(convert(data).files)
    if suffix == ".hwpx":
        return data
    raise ValueError("Unsupported Hancom document format")


def native_form_tables(data: bytes, suffix: str) -> tuple[list[dict], int]:
    tables = []
    skipped = 0
    with ZipFile(BytesIO(as_hwpx(data, suffix))) as archive:
        guard_zip_file(archive)
        sections = []
        for path in archive.namelist():
            match = _SECTION.fullmatch(path)
            if match:
                sections.append((int(match.group(1)), path))
        for section_index, path in sorted(sections):
            xml = read_member(archive, path)
            guard_xml_bytes(xml, part_name=path)
            root = ElementTree.fromstring(xml)
            parents = {child: parent for parent in root.iter() for child in parent}
            section_tables = [node for node in root.iter() if _name(node) == "tbl"]
            table_indexes = {table: index for index, table in enumerate(section_tables)}
            # 표 바로 위의 제목 문단을 찾기 위해 구역 최상위 문단 순서를 기억합니다.
            top_level = list(root)
            top_position = {child: index for index, child in enumerate(top_level)}
            validated_tables = {}
            for table_index, table in enumerate(section_tables):
                try:
                    row_count = int(table.attrib["rowCnt"])
                    col_count = int(table.attrib["colCnt"])
                    if (
                        row_count <= 0 or col_count <= 0
                        or row_count * col_count > _MAX_GRID_CELLS
                    ):
                        raise ValueError("Invalid table dimensions")
                    rows = [[_UNWRITABLE] * col_count for _ in range(row_count)]
                    occupied = set()
                    writable = []
                    editable = []
                    cells = []
                    paragraph_counts = {}
                    for row in (node for node in table if _name(node) == "tr"):
                        for cell in (node for node in row if _name(node) == "tc"):
                            address = next(node for node in cell if _name(node) == "cellAddr")
                            span = next(node for node in cell if _name(node) == "cellSpan")
                            r, c = int(address.attrib["rowAddr"]), int(address.attrib["colAddr"])
                            rs, cs = int(span.attrib["rowSpan"]), int(span.attrib["colSpan"])
                            if r < 0 or c < 0 or rs <= 0 or cs <= 0 or r + rs > row_count or c + cs > col_count:
                                raise ValueError("Invalid cell coordinates")
                            sub = next((node for node in cell if _name(node) == "subList"), None)
                            paragraphs = [node for node in sub if _name(node) == "p"] if sub is not None else []
                            text = "\n".join(_paragraph_text(p) for p in paragraphs)
                            paragraph_counts[f"{r},{c}"] = len(paragraphs)
                            safe = sub is not None and bool(paragraphs) and all(
                                _name(node) in _SAFE_PARAGRAPH_TAGS for node in sub.iter()
                            )
                            for rr in range(r, r + rs):
                                for cc in range(c, c + cs):
                                    if (rr, cc) in occupied:
                                        raise ValueError("Overlapping cells")
                                    occupied.add((rr, cc))
                                    rows[rr][cc] = _MERGED
                            rows[r][c] = text if safe or not _is_blank_slot(text) else _UNWRITABLE
                            cells.append({
                                "row": r, "column": c, "row_span": rs,
                                "column_span": cs, "text": text,
                            })
                            if safe and _is_blank_slot(text):
                                writable.append([r, c])
                            if safe:
                                editable.append([r, c])
                    if len(occupied) != row_count * col_count:
                        raise ValueError("Incomplete table grid")
                    ancestor = parents.get(table)
                    parent_cell = None
                    while ancestor is not None and _name(ancestor) != "tbl":
                        if _name(ancestor) == "tc":
                            parent_cell = ancestor
                        ancestor = parents.get(ancestor)
                    parent = None
                    if ancestor is not None:
                        if parent_cell is None:
                            raise ValueError("Nested table has no parent cell")
                        address = next(
                            node for node in parent_cell if _name(node) == "cellAddr"
                        )
                        parent = {
                            "table_index": table_indexes[ancestor],
                            "row": int(address.attrib["rowAddr"]),
                            "column": int(address.attrib["colAddr"]),
                        }
                        parent_structure = validated_tables.get(parent["table_index"])
                        if parent_structure is None or not any(
                            cell["row"] == parent["row"] and cell["column"] == parent["column"]
                            for cell in parent_structure["cells"]
                        ):
                            raise ValueError("Invalid parent table or cell")
                except (KeyError, StopIteration, TypeError, ValueError):
                    skipped += 1
                    continue
                title = None
                if parent is None:
                    node = table
                    while node is not None and node not in top_position:
                        node = parents.get(node)
                    if node is not None:
                        before = []
                        for child in reversed(top_level[:top_position[node]]):
                            text = " ".join(_paragraph_text(child).split())
                            if text:
                                before.insert(0, text)
                                if len(before) == 3:
                                    break
                        title = pick_title(before)
                # title: 표 위 제목 문단(form_slots가 입력 자리 이름의 첫 단계로 씁니다).
                structure = {"parent": parent, "cells": cells, "title": title,
                             "paragraph_counts": paragraph_counts, "editable_cells": editable}
                validated_tables[table_index] = structure
                tables.append({
                    "section_index": section_index,
                    "table_index": table_index,
                    "content": "\n".join(" | ".join(row) for row in rows),
                    "table_data": {"rows": rows, "writable_cells": writable},
                    "structure": structure,
                })
    return tables, skipped
