"""Cell-scoped XLSX text edits; formulas, typed numbers and workbook parts survive."""
from copy import deepcopy
import re

from lxml import etree as XML

from app.services.llm.contracts import ToolFailure
from .uploaded_ooxml import Package, RID, TextRun, apply_text, fail, field_label, require_changes, validate_text, value_range
from .uploaded_table_cells import choose_input_cell

S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
MAIN_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
ADDRESS = re.compile(r"([A-Z]{1,3})([1-9]\d{0,6})$")


def coordinate(address):
    match = ADDRESS.fullmatch(address or "")
    if not match:
        fail("XLSX 셀 주소를 확인하지 못했습니다.")
    col = 0
    for char in match[1]:
        col = col * 26 + ord(char) - 64
    row = int(match[2])
    if col > 16384 or row > 1048576:
        fail("XLSX 셀 주소가 지원 범위를 벗어납니다.")
    return row, col


def address(row, col):
    if col > 16384:
        fail("XLSX 항목 오른쪽에 입력할 열이 없습니다.")
    result = ""
    while col:
        col, rest = divmod(col - 1, 26)
        result = chr(65 + rest) + result
    return result + str(row)


def string_nodes(root):
    return [node for node in root.iter(f"{{{S}}}t") if node.getparent().tag in {f"{{{S}}}is", f"{{{S}}}si", f"{{{S}}}r"}]


class Sheet:
    def __init__(self, name, root, shared):
        if root.tag != f"{{{S}}}worksheet":
            fail("지원하는 XLSX 워크시트 형식이 아닙니다.")
        self.name, self.root, self.shared = name, root, shared
        self.cells, self.rows = {}, {}
        data = root.find(f"{{{S}}}sheetData")
        if data is None:
            fail("XLSX 워크시트의 셀 데이터를 찾지 못했습니다.")
        self.data = data
        for row in data.findall(f"{{{S}}}row"):
            for cell in row.findall(f"{{{S}}}c"):
                key = coordinate(cell.get("r"))
                if key in self.cells or str(key[0]) != row.get("r"):
                    fail("XLSX 셀 주소가 중복되었거나 행과 일치하지 않습니다.")
                self.cells[key], self.rows[key[0]] = cell, row
        self.merges = []
        for item in root.findall(f"{{{S}}}mergeCells/{{{S}}}mergeCell"):
            endpoints = item.get("ref", "").split(":")
            if len(endpoints) != 2:
                fail("XLSX 병합 셀 범위를 확인하지 못했습니다.")
            start, end = map(coordinate, endpoints)
            if start[0] > end[0] or start[1] > end[1]:
                fail("XLSX 병합 셀 범위가 올바르지 않습니다.")
            self.merges.append((start, end))

    def rich(self, cell):
        if cell is None:
            return XML.Element(f"{{{S}}}is")
        if cell.find(f"{{{S}}}f") is not None:
            return None
        kind = cell.get("t", "n")
        if kind == "inlineStr":
            result = cell.find(f"{{{S}}}is")
            return deepcopy(result) if result is not None else XML.Element(f"{{{S}}}is")
        value = cell.findtext(f"{{{S}}}v")
        if kind == "s":
            try:
                index = int(value)
                if index < 0:
                    raise ValueError("Negative shared-string index")
                result = deepcopy(self.shared[index])
            except (ValueError, TypeError, IndexError) as error:
                raise ValueError("Invalid shared string") from error
            result.tag = f"{{{S}}}is"
            return result
        if kind == "str" or kind == "n" and value is None:
            result = XML.Element(f"{{{S}}}is")
            XML.SubElement(result, f"{{{S}}}t").text = value or ""
            return result
        # Numbers/dates/booleans/errors are typed values, not replaceable strings.
        return None

    def text(self, key):
        rich = self.rich(self.cells.get(key))
        return None if rich is None else "".join(node.text or "" for node in string_nodes(rich))

    def right_of(self, key):
        row, col = key
        for start, end in self.merges:
            if start[0] <= row <= end[0] and start[1] <= col <= end[1]:
                if key != start or start[0] != end[0]:
                    fail("세로로 병합된 XLSX 항목은 수정하지 않습니다.")
                col = end[1]
        target = row, col + 1
        if col == 16384:
            return None
        for start, end in self.merges:
            if start[0] <= target[0] <= end[0] and start[1] <= target[1] <= end[1]:
                if target != start or start[0] != end[0]:
                    fail("XLSX 항목의 단일 입력 셀을 확정하지 못했습니다.")
        return target

    def below_of(self, key):
        row, col = key
        end_col = col
        for start, end in self.merges:
            if start[0] <= row <= end[0] and start[1] <= col <= end[1]:
                if key != start or start[0] != end[0]:
                    return None
                end_col = end[1]
        if row == 1048576:
            return None
        target = row + 1, col
        for start, end in self.merges:
            if start[0] <= target[0] <= end[0] and start[1] <= col <= end[1]:
                return target if start == target and end == (row + 1, end_col) else None
        return target if end_col == col else None

    def input_cell(self, key, direction, texts):
        if direction == "below":
            target = self.below_of(key)
            if target is None:
                fail("XLSX 항목 아래의 단일 입력 셀을 확정하지 못했습니다.")
            return target
        right = self.right_of(key)
        if direction == "right":
            if right is None:
                fail("XLSX 항목 오른쪽에 입력할 열이 없습니다.")
            return right
        below = self.below_of(key)
        blank = lambda value: value is not None and not value.strip()
        if below not in texts or not blank(texts[below]):
            if right is None:
                fail("XLSX 항목에 쓸 입력 셀을 확인하지 못했습니다. 항목명과 방향을 확인해 주세요.")
            return right
        paired_headers = sum(
            target in texts and blank(texts[target]) for peer, value in texts.items()
            if peer[0] == key[0] and value and value.strip() and (target := self.below_of(peer)) is not None
        )
        # Styled blank cells are recorded in the worksheet, unlike omitted cells.
        explicit_right = right if right in texts else None
        headers = paired_headers >= 3 and bool(texts.get(right) and texts[right].strip())
        return choose_input_cell(explicit_right, below, direction, below_blank=True, column_headers=headers)

    def write(self, key, rich):
        if self.root.find(f"{{{S}}}sheetProtection") is not None:
            fail("편집 보호된 XLSX 시트는 자동 수정하지 않습니다.")
        cell = self.cells.get(key)
        if cell is None:
            row = self.rows.get(key[0])
            if row is None:
                row = XML.Element(f"{{{S}}}row", r=str(key[0]))
                next_row = min((number for number in self.rows if number > key[0]), default=None)
                if next_row is None:
                    self.data.append(row)
                else:
                    self.rows[next_row].addprevious(row)
                self.rows[key[0]] = row
            cell = XML.Element(f"{{{S}}}c", r=address(*key))
            index = next((i for i, other in enumerate(row) if other.tag != f"{{{S}}}c" or coordinate(other.get("r"))[1] > key[1]), len(row))
            row.insert(index, cell)
            self.cells[key] = cell
            dimension = self.root.find(f"{{{S}}}dimension")
            if dimension is not None:
                dimensions = dimension.get("ref", "").split(":")
                r1, c1 = coordinate(dimensions[0])
                r2, c2 = coordinate(dimensions[-1])
                first = address(min(r1, key[0]), min(c1, key[1]))
                last = address(max(r2, key[0]), max(c2, key[1]))
                dimension.set("ref", first if first == last else f"{first}:{last}")
            dimension = self.root.find(f"{{{S}}}dimension")
            if dimension is not None:
                corners = [coordinate(ref) for ref in dimension.get("ref", "A1").split(":")]
                corners.append(key)
                dimension.set("ref", address(min(r for r, _ in corners), min(c for _, c in corners)) + ":" +
                    address(max(r for r, _ in corners), max(c for _, c in corners)))
        for node in list(cell):
            if node.tag in {f"{{{S}}}v", f"{{{S}}}is"}:
                cell.remove(node)
        cell.set("t", "inlineStr")
        # extLst, if present, must remain after the cell value.
        cell.insert(0, rich)


def edit_xlsx(content, arguments):
    validate_text(arguments)
    if arguments.page_number is not None:
        fail("XLSX는 현재 전체 통합 문서 수정만 지원합니다. 페이지 번호를 빼고 요청해 주세요.")
    package = Package(content, "xl/workbook.xml", MAIN_TYPE)
    book = package.xml("xl/workbook.xml")
    if book.tag != f"{{{S}}}workbook" or book.find(f"{{{S}}}workbookProtection") is not None:
        fail("보호된 통합 문서이거나 지원하는 XLSX 형식이 아닙니다.")
    shared_paths = package.related("xl/workbook.xml", "sharedStrings")
    if len(shared_paths) > 1:
        fail("XLSX 공유 문자열 연결이 중복되었습니다.")
    shared = package.xml(next(iter(shared_paths.values()))).findall(f"{{{S}}}si") if shared_paths else []
    paths = package.related("xl/workbook.xml", "worksheet")
    sheets, used = [], set()
    try:
        for entry in book.findall(f"{{{S}}}sheets/{{{S}}}sheet"):
            path = paths.get(entry.get(f"{{{RID}}}id"))
            if path is None:
                continue  # Chart sheets remain untouched.
            if path in used:
                fail("XLSX 워크시트 연결이 중복되었습니다.")
            used.add(path)
            sheets.append((path, Sheet(entry.get("name"), package.xml(path), shared)))
        if not sheets or used != set(paths.values()):
            fail("XLSX 워크시트 연결을 확인하지 못했습니다.")
        label = field_label(arguments.field_hint) if arguments.field_hint else None
        changed, before, count = {}, [], 0
        for path, sheet in sheets:
            # Plan against immutable cell text, not text changed by an earlier label.
            texts = {key: sheet.text(key) for key in sheet.cells}
            targets = {}
            for key, text in texts.items():
                if text is None:
                    continue
                if not label and arguments.original_text not in text:
                    continue
                bounds = None
                target = key
                if label:
                    match = label.match(text)
                    if not match:
                        continue
                    rest = text[match.end():]
                    delimiter = re.match(r"\s*[:：]", rest)
                    if not delimiter and not rest.strip():
                        direction = arguments.field_direction or ("right" if arguments.original_text is not None else None)
                        target = sheet.input_cell(key, direction, texts)
                        text = texts.get(target, "")
                        if text is None:
                            fail("XLSX 항목의 값이 수식·숫자·날짜입니다. 이 도구는 텍스트 셀만 수정합니다.")
                        start = 0
                    else:
                        if arguments.field_direction:
                            fail("방향을 지정한 XLSX 항목의 입력 셀을 확인하지 못했습니다.")
                        start = match.end() + (delimiter.end() if delimiter else 0)
                    a, b, old = value_range(text, start)
                    bounds = (a, b)
                    before.append(dict(field=arguments.field_hint, original_text=old,
                        sheet=sheet.name, cell=address(*target)))
                if target in targets:
                    fail("같은 XLSX 입력 셀이 여러 항목에 연결되어 있습니다.")
                targets[target] = bounds
            for key, bounds in targets.items():
                rich = sheet.rich(sheet.cells.get(key))
                if rich is None:
                    continue
                if rich.find(f"{{{S}}}rPh") is not None or re.search(r"_x[0-9a-fA-F]{4}_", "".join(n.text or "" for n in string_nodes(rich))):
                    fail("발음 정보나 특수 이스케이프가 있는 XLSX 텍스트 셀은 수정하지 않습니다.")
                nodes = string_nodes(rich)
                if not nodes:
                    nodes = [XML.SubElement(rich, f"{{{S}}}t")]
                group = TextRun(nodes)
                n = apply_text(group, arguments, bounds)
                if n:
                    # Excel's escape sequences are data here, never formula syntax.
                    for node in nodes:
                        node.text = re.sub(r"_x[0-9a-fA-F]{4}_", lambda m: "_x005F_" + m[0][1:], node.text or "")
                    sheet.write(key, rich)
                    changed[path] = sheet.root
                    count += n
        require_changes(count, before, arguments)
        if count:
            # Dependent formula caches may be stale after text changes. Keep the
            # formulas, discard cached results and request calculation on open.
            for path, sheet in sheets:
                for cell in sheet.cells.values():
                    if cell.find(f"{{{S}}}f") is not None:
                        value = cell.find(f"{{{S}}}v")
                        if value is not None:
                            cell.remove(value)
                            changed[path] = sheet.root
            calc = book.find(f"{{{S}}}calcPr")
            if calc is None:
                calc = XML.Element(f"{{{S}}}calcPr")
                # calcPr precedes the optional trailing workbook metadata.
                trailing = {"oleSize", "customWorkbookViews", "pivotCaches", "smartTagPr", "smartTagTypes",
                    "webPublishing", "fileRecoveryPr", "webPublishObjects", "extLst"}
                index = next((i for i, node in enumerate(book) if XML.QName(node).localname in trailing), len(book))
                book.insert(index, calc)
            calc.set("fullCalcOnLoad", "1")
            calc.set("forceFullCalc", "1")
            changed["xl/workbook.xml"] = book
        return (package.save(changed) if count else None, count, [], before or [{"original_text": arguments.original_text}])
    except (ValueError, TypeError, KeyError, IndexError) as error:
        raise ToolFailure("invalid_arguments", "XLSX 셀이나 공유 문자열 구조를 확인하지 못했습니다.") from error
