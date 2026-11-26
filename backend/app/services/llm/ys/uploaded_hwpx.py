"""Native HWPX text edits; preserve styles, tables, media and ZIP membership."""
from copy import copy
from dataclasses import dataclass
from io import BytesIO
import posixpath
import re
import zipfile

from lxml import etree as XML

from app.services.llm.contracts import ToolFailure
from .date_fields import DATE_LINE, date_assignment
from .uploaded_table_cells import choose_input_cell

HP = "http://www.hancom.co.kr/hwpml/2011/paragraph"
SECTION = re.compile(r"Contents/section\d+\.xml")
MAX_UNPACKED = 100 * 1024 * 1024


def fail(message):
    raise ToolFailure("invalid_arguments", message)


def local(node):
    return XML.QName(node).localname if isinstance(node.tag, str) else ""


def parse(data):
    try:
        root = XML.fromstring(data, XML.XMLParser(resolve_entities=False, no_network=True,
            load_dtd=False, remove_blank_text=False, strip_cdata=False))
    except XML.XMLSyntaxError as error:
        raise ToolFailure("invalid_arguments", "HWPX 내부 XML을 읽지 못했습니다.") from error
    if root.getroottree().docinfo.doctype:
        fail("외부 엔터티 또는 DTD가 있는 HWPX는 수정하지 않습니다.")
    return root


def serialize(root):
    return XML.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True)


def part_path(href, names):
    if href in names:
        return href
    return posixpath.normpath(posixpath.join("Contents", href))


class Package:
    def __init__(self, content):
        try:
            with zipfile.ZipFile(BytesIO(content)) as archive:
                self.infos = archive.infolist()
                names = [info.filename for info in self.infos]
                if (len(names) != len(set(names)) or len(names) > 2000 or
                        sum(info.file_size for info in self.infos) > MAX_UNPACKED or
                        any(info.flag_bits & 1 for info in self.infos) or
                        any(name.startswith(("/", "\\")) or ".." in name.replace("\\", "/").split("/") for name in names)):
                    fail("HWPX 패키지 구조나 압축 크기가 지원 범위를 벗어납니다.")
                self.data = {info.filename: archive.read(info) for info in self.infos}
                self.comment = archive.comment
        except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError) as error:
            raise ToolFailure("invalid_arguments", "정상적인 HWPX 원본을 열지 못했습니다.") from error
        if (self.data.get("mimetype", b"").strip() != b"application/hwp+zip" or
                not {"Contents/header.xml", "Contents/content.hpf"}.issubset(self.data)):
            fail("HWPX 파일 형식과 필수 구성요소를 확인하지 못했습니다.")
        if any(name.lower().startswith(("meta-inf/signature", "_xmlsignatures/")) for name in self.data):
            fail("전자 서명된 HWPX는 자동 수정하지 않습니다.")
        manifest = parse(self.data.get("META-INF/manifest.xml", b"<manifest/>"))
        if any(local(n).lower() in {"encryption-data", "encrypteddata", "signature"} for n in manifest.iter()):
            fail("암호화되었거나 서명된 HWPX는 자동 수정하지 않습니다.")
        parse(self.data["Contents/header.xml"])
        package = parse(self.data["Contents/content.hpf"])
        items = {n.get("id"): part_path(n.get("href", ""), self.data)
                 for n in package.iter() if local(n) == "item"}
        sections = [items.get(n.get("idref")) for n in package.iter() if local(n) == "itemref"]
        sections = [name for name in sections if name and SECTION.fullmatch(name)]
        actual = {name for name in self.data if SECTION.fullmatch(name)}
        if not actual or set(sections) != actual or len(sections) != len(actual):
            fail("HWPX 본문 구역의 읽기 순서를 확인하지 못했습니다.")
        self.sections = [(name, parse(self.data[name])) for name in sections]

    def save(self, changed):
        updates = {name: serialize(root) for name, root in self.sections if name in changed}
        preview = "\n".join(paragraph_text(p) for _, root in self.sections
                              for p in root.iter(f"{{{HP}}}p"))
        if "Preview/PrvText.txt" in self.data:
            original = self.data["Preview/PrvText.txt"]
            encoding = "utf-16" if original.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf-8"
            updates["Preview/PrvText.txt"] = preview.encode(encoding)
        # A stale thumbnail would still display the old value in file explorers.
        removed = {name for name in self.data if re.fullmatch(r"Preview/PrvImage\.(?:png|jpg|jpeg|bmp)", name, re.I)}
        for name in ("META-INF/manifest.xml", "Contents/content.hpf"):
            if name not in self.data:
                continue
            root = parse(self.data[name])
            dirty = False
            for node in list(root.iter()):
                paths = [value.lstrip("/") for key, value in node.attrib.items()
                         if XML.QName(key).localname in {"href", "full-path"}]
                if any(part_path(path, self.data) in removed for path in paths):
                    parent = node.getparent()
                    if parent is not None:
                        parent.remove(node)
                        dirty = True
            if dirty:
                updates[name] = serialize(root)
        output = BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.comment = self.comment
            ordered = sorted(self.infos, key=lambda info: info.filename != "mimetype")
            for info in ordered:
                if info.filename in removed:
                    continue
                info = copy(info)
                if info.filename == "mimetype":
                    info.compress_type = zipfile.ZIP_STORED
                archive.writestr(info, updates.get(info.filename, self.data[info.filename]))
        result = output.getvalue()
        Package(result)  # Require a readable, well-formed native package before publication.
        return result


@dataclass(eq=False)
class Group:
    paragraph: object
    nodes: list

    @property
    def text(self):
        return "".join(node.text or "" for node in self.nodes)

    def replace(self, start, end, value):
        """Edit from right to left; keep unmatched run text and char styles."""
        # Preserve the saved geometry used by HWPX renderers. Update later line
        # offsets rather than discarding the paragraph's position/width cache.
        paragraph_groups = groups(self.paragraph)
        preceding = ""
        for group in paragraph_groups:
            if group.nodes[0] is self.nodes[0]:
                break
            preceding += group.text
        old = self.text
        a = len((preceding + old[:start]).encode("utf-16-le")) // 2
        b = len((preceding + old[:end]).encode("utf-16-le")) // 2
        delta = len(value.encode("utf-16-le")) // 2 - (b - a)
        lines = [line for cache in self.paragraph if local(cache) == "linesegarray" for line in cache]
        if len(lines) > 1 and len(paragraph_groups) != 1:
            fail("복합 컨트롤이 있는 여러 줄 문단은 수정 위치를 확정하지 못했습니다.")
        if any(a < int(line.get("textpos", "0")) < b for line in lines):
            fail("여러 줄에 걸친 문자열은 한 번에 교체할 수 없습니다. 한 줄 안의 문구를 지정해 주세요.")
        for line in lines:
            offset = int(line.get("textpos", "0"))
            if offset > 0 and offset >= b:
                line.set("textpos", str(max(0, offset + delta)))
        position = 0
        inserted = False
        for index, node in enumerate(self.nodes):
            old = node.text or ""
            following = position + len(old)
            if end > position and start < following:
                a, b = max(0, start - position), min(len(old), end - position)
                node.text = old[:a] + (value if not inserted else "") + old[b:]
                inserted = True
            elif start == end and not inserted and (start < following or index == len(self.nodes) - 1):
                offset = min(len(old), max(0, start - position))
                node.text = old[:offset] + value + old[offset:]
                inserted = True
            position = following
        if not inserted:
            fail("HWPX의 변경 위치를 확인하지 못했습니다.")


def groups(paragraph):
    """Do not match through a table, tab, field or line-break control."""
    result, nodes = [], []
    for child in paragraph:
        if child.tag != f"{{{HP}}}run":
            continue
        for item in child:
            if item.tag == f"{{{HP}}}t" and len(item) == 0:
                nodes.append(item)
            elif nodes:
                result.append(Group(paragraph, nodes))
                nodes = []
    if nodes:
        result.append(Group(paragraph, nodes))
    return result


def paragraph_text(paragraph):
    return "\t".join(group.text for group in groups(paragraph))


def nearest(node, tag):
    return next((parent for parent in node.iterancestors() if parent.tag == f"{{{HP}}}{tag}"), None)


def cell_groups(cell):
    return [group for para in cell.iter(f"{{{HP}}}p") if nearest(para, "tc") is cell for group in groups(para)]


def empty_cell_group(cell):
    paragraphs = [p for p in cell.iter(f"{{{HP}}}p") if nearest(p, "tc") is cell]
    if not paragraphs or any(n.tag in {f"{{{HP}}}pic", f"{{{HP}}}tbl"} for n in cell.iter()):
        fail("빈 항목의 입력 위치를 하나로 확인하지 못했습니다.")
    paragraph = paragraphs[0]
    run = next((n for n in paragraph if n.tag == f"{{{HP}}}run" and len(n) == 0), None)
    if run is None:
        run = XML.SubElement(paragraph, f"{{{HP}}}run", charPrIDRef="0")
    text = XML.SubElement(run, f"{{{HP}}}t")
    return Group(paragraph, [text])


def value_window(text, start):
    """Keep a signature marker and separators; fill blank padding safely."""
    end = len(text)
    signature = re.search(r"\((?:인|서명|서명\s*또는\s*인)\)\s*$", text[start:])
    if signature:
        end = start + signature.start()
    region = text[start:end]
    inspected = re.sub(r"\b[A-Za-z][A-Za-z0-9+.-]*://", "", region)
    if ":" in inspected or "：" in inspected or "|" in region or re.fullmatch(r"\s*\(.+\)\s*", region):
        fail("여러 항목 또는 안내 문구가 섞여 있습니다. 세부 항목이나 변경 전 문자열을 지정해 주세요.")
    value = region.strip()
    if value:
        left = start + len(region) - len(region.lstrip())
        return left, left + len(value), value, ""
    # Retain one separator before the new value and one before '(인)'.
    left = min(end, start + (1 if region else 0))
    right = max(left, end - (1 if signature and region else 0))
    suffix = " " if signature and right == end else ""
    return left, right, "", suffix


def cell_geometry(cell):
    addr, span = cell.find(f"{{{HP}}}cellAddr"), cell.find(f"{{{HP}}}cellSpan")
    if addr is None or span is None:
        return None
    try:
        row, col = int(addr.get("rowAddr")), int(addr.get("colAddr"))
        height, width = int(span.get("rowSpan")), int(span.get("colSpan"))
    except (TypeError, ValueError):
        return None
    return (row, col, height, width) if min(row, col) >= 0 and min(height, width) > 0 else None


def input_cell(cell, direction, allow_below):
    row = nearest(cell, "tr")
    cells = row.findall(f"{{{HP}}}tc") if row is not None else []
    index = cells.index(cell) if cell in cells else -1
    right = cells[index + 1] if 0 <= index < len(cells) - 1 else None
    below = None
    column_headers = False
    geometry = cell_geometry(cell)
    table = nearest(cell, "tbl")
    blank = lambda target: not any(group.text.strip() for group in cell_groups(target))
    if (direction == "below" or direction is None and allow_below) and geometry and table is not None:
        label_row, col, height, width = geometry
        candidates = [(item, cell_geometry(item)) for item in table.findall(f"{{{HP}}}tr/{{{HP}}}tc")]
        next_row = [(item, position) for item, position in candidates if position and position[0] == label_row + height]
        aligned = [item for item, (_, start, _, length) in next_row if (start, length) == (col, width)]
        if len(aligned) == 1:
            below = aligned[0]
            blank_columns = {(start, length) for item, (_, start, _, length) in next_row if blank(item)}
            paired_headers = sum(
                pos is not None and pos[2] == height and (pos[1], pos[3]) in blank_columns and not blank(item)
                for item, pos in ((item, cell_geometry(item)) for item in cells)
            )
            column_headers = (cell.get("header") == "1" or paired_headers >= 3) and (right is None or not blank(right))
    return choose_input_cell(right, below, direction, below_blank=below is not None and blank(below),
                             column_headers=column_headers)


def fields(root, hint, direction=None, *, allow_below=True):
    hint = re.sub(r"\s+", "", hint.strip().removesuffix("란").strip())
    if not hint:
        fail("HWPX 항목명을 지정해 주세요.")
    label = re.compile(r"^\s*" + r"\s*".join(re.escape(c) for c in hint) + r"(?=$|\s|[:：(])")
    found = []
    for paragraph in root.iter(f"{{{HP}}}p"):
        for group in groups(paragraph):
            text = group.text
            match = label.match(text)
            if not match:
                continue
            rest = text[match.end():]
            delimiter = re.match(r"\s*[:：]", rest)
            cell = nearest(paragraph, "tc")
            if delimiter or rest.strip() or cell is None:
                if direction:
                    fail("방향을 지정한 HWPX 항목의 표 입력 칸을 확인하지 못했습니다.")
                begin = match.end() + (delimiter.end() if delimiter else 0)
                a, b, old, suffix = value_window(text, begin)
                found.append((group, a, b, old, suffix))
                continue
            target = input_cell(cell, direction, allow_below)
            if target is None or target.get("protect") == "1":
                fail("HWPX 항목에 쓸 입력 칸을 확인하지 못했습니다. 항목명과 방향을 확인해 주세요.")
            candidates = cell_groups(target)
            nonempty = [candidate for candidate in candidates if candidate.text.strip()]
            if len(nonempty) > 1:
                fail("항목 값이 여러 문단입니다. 변경 전 문자열을 함께 지정해 주세요.")
            if nonempty:
                candidate = nonempty[0]
                a, b, old, suffix = value_window(candidate.text, 0)
            else:
                candidate = candidates[0] if candidates else empty_cell_group(target)
                a, b, old, suffix = 0, len(candidate.text), "", ""
            found.append((candidate, a, b, old, suffix))
    return found


def date_slots(package):
    for section_index, (section, root) in enumerate(package.sections, 1):
        tree = root.getroottree()
        for index, paragraph in enumerate(root.iter(f"{{{HP}}}p"), 1):
            runs = groups(paragraph)
            if len(runs) != 1:
                continue
            cell = nearest(paragraph, "tc")
            if cell is not None and cell.get("protect") == "1":
                continue
            match = DATE_LINE.fullmatch(runs[0].text)
            if match:
                yield dict(section_path=section, paragraph_path=tree.getelementpath(paragraph),
                           location=f"{section_index}구역 {index}번째 문단", original_text=match[1]), (
                               runs[0], match.start(1), match.end(1))


def hwpx_date_candidates(package, arguments):
    hint = "".join(arguments.field_hint.split()).removesuffix("란")
    if hint != "년월일" and any(fields(root, hint) for _, root in package.sections):
        return []
    return list(date_slots(package))


def edit_hwpx(content, arguments, *, selected_dates=None):
    """Return native bytes, count, PDF-style page list, and grounded old values."""
    if arguments.page_number is not None:
        fail("HWPX는 구역과 페이지가 일치하지 않아 현재 전체 문서 수정만 지원합니다. 페이지 번호를 빼고 요청해 주세요.")
    package = Package(content)
    if date_assignment(arguments):
        slots = hwpx_date_candidates(package, arguments)
        if selected_dates:
            slots = [(region, slot) for region, slot in slots if region in selected_dates]
            if len(slots) != len(selected_dates):
                fail("선택한 날짜 칸이 변경되었습니다. 위치를 다시 확인해 주세요.")
        elif len(slots) > 1:
            fail("날짜 입력 칸이 여러 곳입니다. 수정할 위치를 선택해 주세요.")
        if not slots and "".join(arguments.field_hint.split()).removesuffix("란") == "년월일":
            fail("지정한 날짜 입력 칸을 찾지 못했습니다.")
        if slots:
            changed, count = set(), 0
            for region, (group, start, end) in slots:
                if arguments.replacement_text != region["original_text"]:
                    group.replace(start, end, arguments.replacement_text)
                    changed.add(region["section_path"])
                    count += 1
            return package.save(changed) if changed else None, count, [], [region for region, _ in slots]
    if arguments.original_text == arguments.replacement_text:
        return None, 0, [], [{"original_text": arguments.original_text}]
    count, changed, before = 0, set(), []
    for section, root in package.sections:
        changes = []
        if arguments.field_hint:
            candidates = fields(root, arguments.field_hint, arguments.field_direction,
                                allow_below=arguments.original_text is None)
            for group, a, b, old, suffix in candidates:
                before.append(dict(section=section, field=arguments.field_hint, original_text=old))
                if arguments.original_text is None:
                    if old != arguments.replacement_text:
                        changes.append((group, a, b, arguments.replacement_text + suffix))
                else:
                    for match in re.finditer(re.escape(arguments.original_text), group.text[a:b]):
                        changes.append((group, a + match.start(), a + match.end(), arguments.replacement_text))
        else:
            for para in root.iter(f"{{{HP}}}p"):
                for group in groups(para):
                    for match in re.finditer(re.escape(arguments.original_text), group.text):
                        changes.append((group, match.start(), match.end(), arguments.replacement_text))
        # Groups are recreated by field lookups, so key them by their text nodes.
        unique = {}
        for group, a, b, value in changes:
            key = (tuple(group.nodes), a, b)
            unique[key] = (group, a, b, value)
        for group, a, b, value in sorted(unique.values(), key=lambda change: change[1], reverse=True):
            group.replace(a, b, value)
            count += 1
        if unique:
            changed.add(section)
    if not count:
        if arguments.original_text == arguments.replacement_text or (
                arguments.original_text is None and before and all(v["original_text"] == arguments.replacement_text for v in before)):
            return None, 0, [], before
        fail("HWPX에서 지정한 항목 또는 변경 전 문자열을 찾지 못했습니다. 정확한 문구를 확인해 주세요.")
    return package.save(changed), count, [], before or [{"original_text": arguments.original_text}]
