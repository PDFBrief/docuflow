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


def _safe_cell_content(sub) -> bool:
    """칸 속이 글자 문단뿐인지. 단 설정 컨트롤(ctrl > colPr)만 있는 문단도 글자를 써도 안전합니다
    (구미 신청서의 "[ | 칸 | ]" 선택 칸 등). 그 컨트롤은 그대로 남고 글자는 새 run에 들어갑니다."""
    for node in sub.iter():
        name = _name(node)
        if name in _SAFE_PARAGRAPH_TAGS or name == "colPr":
            continue
        if name == "ctrl" and len(node) and all(_name(child) == "colPr" for child in node):
            continue
        return False
    return True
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
                            safe = sub is not None and bool(paragraphs) and _safe_cell_content(sub)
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


def black_text(data: bytes, cells: set[tuple[int, int, int, int]],
               paragraphs: set[tuple[str, int]] = frozenset()) -> bytes:
    """초안이 쓴 셀·문단의 글자색을 검은색으로 맞춥니다(hwpx).

    양식의 견본 글자가 파란색이면 그 서식이 남아 작성한 값도 파랗게 보입니다.
    글자 모양(charPr)을 복제해 색만 검은색으로 바꾸고, 해당 칸의 run이 복제본을 쓰게 합니다.
    cells: (구역, 구역 안 표 번호, 행, 열). paragraphs: (구역 파일 경로, 최상위 문단 번호).
    표 번호는 native_form_tables와 같은 순서(구역 안 모든 표, 문서 순서)입니다.
    """
    from lxml import etree

    if not cells and not paragraphs:
        return data
    with ZipFile(BytesIO(data)) as archive:
        members = {info.filename: archive.read(info.filename) for info in archive.infolist()}
        infos = archive.infolist()
    header_path = "Contents/header.xml"
    if header_path not in members:
        return data
    parser = etree.XMLParser(remove_blank_text=False, resolve_entities=False, no_network=True)
    header = etree.fromstring(members[header_path], parser)
    char_props = next((e for e in header.iter() if etree.QName(e).localname == "charProperties"), None)
    if char_props is None:
        return data
    styles = {e.get("id"): e for e in char_props if etree.QName(e).localname == "charPr"}
    black: dict[str, str] = {}

    def black_id(ref: str | None) -> str | None:
        style = styles.get(ref)
        if style is None or (style.get("textColor") or "#000000").upper() == "#000000":
            return ref
        if ref not in black:
            clone = etree.fromstring(etree.tostring(style))
            new_id = str(max(int(i) for i in styles) + 1)
            clone.set("id", new_id)
            clone.set("textColor", "#000000")
            char_props.append(clone)
            styles[new_id] = clone
            black[ref] = new_id
        return black[ref]

    def recolor(node) -> int:
        count = 0
        for run in node.iter():
            if etree.QName(run).localname == "run" and run.get("charPrIDRef") is not None:
                new = black_id(run.get("charPrIDRef"))
                if new != run.get("charPrIDRef"):
                    run.set("charPrIDRef", new)
                    count += 1
        return count

    changed = {}
    for path, raw in members.items():
        match = _SECTION.fullmatch(path)
        if not match:
            continue
        section_index = int(match.group(1))
        wanted = {(t, r, c) for s, t, r, c in cells if s == section_index}
        wanted_paragraphs = {i for p, i in paragraphs if p == path}
        if not wanted and not wanted_paragraphs:
            continue
        guard_xml_bytes(raw, part_name=path)
        root = etree.fromstring(raw, parser)
        modified = 0
        tables = [e for e in root.iter() if etree.QName(e).localname == "tbl"]
        for table_index, table in enumerate(tables):
            for cell in table.iter():
                if etree.QName(cell).localname != "tc":
                    continue
                address = next((e for e in cell if etree.QName(e).localname == "cellAddr"), None)
                if address is None:
                    continue
                key = (table_index, int(address.get("rowAddr")), int(address.get("colAddr")))
                if key in wanted:
                    sub = next((e for e in cell if etree.QName(e).localname == "subList"), None)
                    if sub is not None:
                        for paragraph in sub:
                            if etree.QName(paragraph).localname == "p":
                                modified += recolor(paragraph)
        top = list(root)
        for index in wanted_paragraphs:
            if 0 <= index < len(top):
                modified += recolor(top[index])
        if modified:
            changed[path] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    if not changed:
        return data
    char_props.set("itemCnt", str(len(styles)))
    changed[header_path] = etree.tostring(header, xml_declaration=True, encoding="UTF-8", standalone=True)
    output = BytesIO()
    with ZipFile(output, "w") as result:
        for info in infos:
            result.writestr(info, changed.get(info.filename, members[info.filename]))
    return output.getvalue()
