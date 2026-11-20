"""한글 원본 표의 논리 좌표와 실제 빈 셀을 읽습니다."""

import re
from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile

from hwpx.hwp5.package import convert, to_hwpx_bytes
from hwpx.opc.security import guard_xml_bytes, guard_zip_file, read_member

from .doc_draft_models import _is_blank_slot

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
            for table_index, table in enumerate(
                node for node in root.iter() if _name(node) == "tbl"
            ):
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
                            if safe and _is_blank_slot(text):
                                writable.append([r, c])
                    if len(occupied) != row_count * col_count:
                        raise ValueError("Incomplete table grid")
                except (KeyError, StopIteration, TypeError, ValueError):
                    skipped += 1
                    continue
                tables.append({
                    "section_index": section_index,
                    "table_index": table_index,
                    "content": "\n".join(" | ".join(row) for row in rows),
                    "table_data": {"rows": rows, "writable_cells": writable},
                })
    return tables, skipped
