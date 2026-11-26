"""Replace real horizontal PDF text and verify the surrounding document."""
import math
import re
from collections import Counter
from itertools import groupby

import pymupdf as pdf

from app.services.llm.contracts import ToolFailure
from .date_fields import DATE_LINE, date_assignment


FIELD_MATCH_VERSION = 3
NAME_FIELD_ALIASES = {"이름": "성명", "성명": "이름"}


def fail(message):
    raise ToolFailure("invalid_arguments", message)


def lines_on(page):
    lines = []
    for block in page.get_text("rawdict")["blocks"]:
        for line in block.get("lines", []):
            chars = []
            for span in line["spans"]:
                chars.extend({**char, "size": span["size"], "color": span["color"]}
                             for char in span["chars"])
            lines.append((line["dir"], chars))
    return lines


def matches_on(page, original, field_hint):
    lines, matches = lines_on(page), []
    hint = reformat_hint(field_hint)
    for line_index, (direction, chars) in enumerate(lines):
        text = "".join(c["c"] for c in chars)
        previous = "".join(c["c"] for c in lines[line_index - 1][1]) if line_index else ""
        field_matches = (not hint or hint in reformat_hint(text) or
                         (text.strip() == original and hint in reformat_hint(previous)))
        if not field_matches:
            continue
        start = text.find(original)
        while start >= 0:
            if abs(direction[0] - 1) > .001 or abs(direction[1]) > .001:
                fail("회전된 문자열은 수정하지 못했습니다.")
            selected = chars[start:start + len(original)]
            rect = pdf.Rect(selected[0]["bbox"])
            for char in selected[1:]:
                rect |= pdf.Rect(char["bbox"])
            matches.append(dict(rect=rect, chars=selected, line=line_index, start=start,
                                page_number=page.number + 1))
            start = text.find(original, start + len(original))
    return lines, matches


def reformat_hint(value):
    return "".join(value.split()).removesuffix("란")


def field_label_pattern(labels):
    return "(?:" + "|".join(r"\s*".join(re.escape(char) for char in label) for label in labels) + ")"


def outside_pixels_equal(before, after, rectangles):
    scale = 1.5
    left = before.get_pixmap(matrix=pdf.Matrix(scale, scale), alpha=False)
    right = after.get_pixmap(matrix=pdf.Matrix(scale, scale), alpha=False)
    if (left.width, left.height, left.n) != (right.width, right.height, right.n):
        return False
    areas = [(max(0, math.floor(r.x0 * scale) - 4), max(0, math.floor(r.y0 * scale) - 4),
              min(left.width, math.ceil(r.x1 * scale) + 4), min(left.height, math.ceil(r.y1 * scale) + 4))
             for r in rectangles]
    a, b, stride, channels = left.samples, right.samples, left.stride, left.n
    for y in range(left.height):
        cursor = 0
        for x0, y0, x1, y1 in sorted(areas):
            if y0 <= y < y1:
                if x0 > cursor and a[y * stride + cursor * channels:y * stride + x0 * channels] != b[y * stride + cursor * channels:y * stride + x0 * channels]:
                    return False
                cursor = max(cursor, x1)
        if a[y * stride + cursor * channels:(y + 1) * stride] != b[y * stride + cursor * channels:(y + 1) * stride]:
            return False
    return True


def character_counts(page):
    return Counter(c["c"] for _, chars in lines_on(page) for c in chars if not c["c"].isspace())


def replace_pdf(content, arguments, *, target_rectangles=None):
    """Return (new bytes, occurrence count, affected pages); never alter input."""
    if arguments.original_text == arguments.replacement_text:
        return None, 0, []
    try:
        document = pdf.open(stream=content, filetype="pdf")
    except Exception as error:
        raise ToolFailure("invalid_arguments", "PDF 원본을 열지 못했습니다.") from error
    with document:
        if document.is_encrypted or document.get_sigflags() > 0:
            fail("암호화되었거나 서명된 PDF는 자동 수정하지 않습니다.")
        if arguments.page_number and arguments.page_number > len(document):
            fail("지정한 페이지가 문서에 없습니다.")
        font = pdf.Font("korea")
        if any(not c.isspace() and not font.has_glyph(ord(c)) for c in arguments.replacement_text):
            fail("새 문자열에 지원하지 않는 글자가 있습니다.")
        changes = {}
        for page in document:
            if arguments.page_number and page.number + 1 != arguments.page_number:
                continue
            lines, matches = matches_on(page, arguments.original_text,
                                       "" if target_rectangles is not None else arguments.field_hint)
            if target_rectangles is not None:
                matches = [match for match in matches if any(
                    (rect + (-.1, -.1, .1, .1)).contains(match["rect"])
                    for rect in target_rectangles.get(page.number + 1, []))]
            if not matches:
                continue
            if page.rotation or list(page.widgets()):
                fail("회전되었거나 입력 필드가 있는 페이지는 자동 수정하지 않습니다.")
            if any(annot.type[0] == pdf.PDF_ANNOT_REDACT for annot in page.annots() or []):
                fail("기존 삭제 표시가 있는 페이지는 자동 수정하지 않습니다.")
            excluded = {(m["line"], i) for m in matches
                        for i in range(m["start"], m["start"] + len(arguments.original_text))}
            regions = []
            for match in matches:
                first = match["chars"][0]
                size = first["size"]
                x, y = first["origin"]
                replacement_rect = pdf.Rect(x, y - font.ascender * size,
                    x + font.text_length(arguments.replacement_text, fontsize=size), y - font.descender * size)
                region = match["rect"] | replacement_rect
                if not page.rect.contains(region):
                    fail("새 문자열이 페이지 영역을 넘어서 수정하지 않았습니다.")
                for line_index, (_, chars) in enumerate(lines):
                    for char_index, char in enumerate(chars):
                        if (line_index, char_index) not in excluded and not char["c"].isspace() and replacement_rect.intersects(pdf.Rect(char["bbox"])):
                            fail("새 문자열이 주변 글자와 겹쳐 수정하지 않았습니다.")
                if any(replacement_rect.intersects(other) for other in regions):
                    fail("교체할 문자열들이 서로 겹쳐 수정하지 않았습니다.")
                for image in page.get_images(full=True):
                    if any(region.intersects(rect) for rect in page.get_image_rects(image[0])):
                        fail("이미지와 겹친 문자열은 수정하지 않습니다. 스캔 PDF는 지원하지 않습니다.")
                regions.append(region)
                match.update(size=size, origin=(x, y), color=pdf.sRGB_to_pdf(first["color"]), region=region)
            # Remove only selected characters; preserve images, borders and fills.
            for match in matches:
                page.add_redact_annot(match["rect"], fill=False, cross_out=False)
            page.apply_redactions(images=0, graphics=0, text=0)
            font_name = "UploadEdit" + str(page.number)
            while font_name in {f[4] for f in page.get_fonts()}:
                font_name += "x"
            page.insert_font(fontname=font_name, fontbuffer=font.buffer)
            for match in matches:
                page.insert_text(match["origin"], arguments.replacement_text, fontname=font_name,
                                 fontsize=match["size"], color=match["color"])
            changes[page.number] = matches
        if not changes:
            detail = "지정한 항목에서 " if arguments.field_hint else ""
            fail(detail + "변경 전 문자열을 찾지 못했습니다. 파일 내용과 페이지를 확인해 주세요.")
        edited = document.tobytes(garbage=3, deflate=True)
    with pdf.open(stream=content, filetype="pdf") as before, pdf.open(stream=edited, filetype="pdf") as after:
        if len(before) != len(after):
            fail("수정 후 페이지 수 검증에 실패했습니다.")
        for index in range(len(before)):
            if before[index].rect != after[index].rect:
                fail("수정 후 페이지 크기 검증에 실패했습니다.")
            if index not in changes:
                if before[index].get_text() != after[index].get_text() or [before.xref_stream(x) for x in before[index].get_contents()] != [after.xref_stream(x) for x in after[index].get_contents()]:
                    fail("수정 대상 외 페이지가 변경되어 저장하지 않았습니다.")
                continue
            matches = changes[index]
            expected = character_counts(before[index])
            for _ in matches:
                expected.subtract(c for c in arguments.original_text if not c.isspace())
                expected.update(c for c in arguments.replacement_text if not c.isspace())
            if +expected != character_counts(after[index]):
                fail("수정 후 원문 보존 검증에 실패했습니다.")
            for match in matches:
                if arguments.replacement_text not in after[index].get_textbox(match["region"] + (-1, -1, 1, 1)):
                    fail("새 문자열 위치 검증에 실패했습니다.")
            if not outside_pixels_equal(before[index], after[index], [m["region"] for m in matches]):
                fail("수정 영역 밖의 화면이 변경되어 저장하지 않았습니다.")
    return edited, sum(len(m) for m in changes.values()), [index + 1 for index in changes]


def char_bounds(chars):
    rect = pdf.Rect(chars[0]["bbox"])
    for char in chars[1:]:
        rect |= pdf.Rect(char["bbox"])
    return rect


def table_cell_pairs(page, field_direction=None, text_bounds=()):
    fills = [(item[1], drawing["fill"]) for drawing in page.get_drawings() if drawing.get("fill") is not None
             for item in drawing["items"] if item[0] == "re"]

    def background(cell):
        interior = pdf.Rect(cell) + (.3, .3, -.3, -.3)
        return {color for rect, color in fills if rect.contains(interior)}

    def columns(cells):
        return tuple((cell[0], cell[2]) for cell in cells)

    def has_text(cell):
        return any(pdf.Rect(cell).contains(bounds) for bounds in text_bounds)

    def below(labels, values):
        for label, value in zip(labels, values):
            if abs(label[3] - value[1]) <= 1:
                yield pdf.Rect(label), pdf.Rect(value), True

    for table in page.find_tables().tables:
        rows = [sorted({tuple(cell) for cell in row.cells if cell}, key=lambda cell: cell[0]) for row in table.rows]
        for _, group in groupby(rows, key=columns):
            section = list(group)
            headers = section[0]
            if field_direction == "below":
                for current, following in zip(section, section[1:]):
                    yield from below(current, following)
                continue
            header_style = set.intersection(*(background(cell) for cell in headers)) if len(headers) > 1 else set()
            has_header = len(section) > 1 and bool(header_style) and not any(
                header_style & background(cell) for cell in section[1]
            )
            if field_direction is None and (has_header or (len(section) > 1 and len(headers) > 2)):
                # Record grids can occur inside an otherwise horizontal form.
                # Block same-row fallback on every cell in a record section.
                for cells in section:
                    for cell in cells:
                        yield pdf.Rect(cell), None, False
                if has_header:
                    for cells in section[1:]:
                        if any(header_style & background(cell) for cell in cells):
                            break
                        for heading, cell in zip(headers, cells):
                            yield pdf.Rect(heading), pdf.Rect(cell), True
                elif sum(has_text(cell) for cell in headers) >= 3 and not any(has_text(cell) for cell in section[1]):
                    yield from below(headers, section[1])
                continue
            if field_direction is None and len(section) > 1 and len(headers) == 1:
                for current, following in zip(section, section[1:]):
                    if has_text(current[0]) and not has_text(following[0]):
                        yield from below(current, following)
            for cells in section:
                for left, right in zip(cells, cells[1:]):
                    label, value = pdf.Rect(left), pdf.Rect(right)
                    if (abs(label.x1 - value.x0) <= 1
                            and abs(label.y0 - value.y0) <= 1 and abs(label.y1 - value.y1) <= 1):
                        yield label, value, False


def discover_field_labels(document, page_number):
    """Collect labels from verified pairs of adjacent form cells."""
    labels = {}
    for page in document:
        if page_number and page.number + 1 != page_number:
            continue
        for cell, value, _ in table_cell_pairs(page):
            if value is None:
                continue
            label = page.get_textbox(cell).strip()
            if len(label) <= 48 and "\n" not in label and any(c.isalpha() for c in label):
                label = label.rstrip(":：").strip()
                labels.setdefault(reformat_hint(label), label)
    return list(labels.values())


def table_field_values(page, lines, labels, field_direction=None):
    label_set = set(labels)
    label_lines = [chars for direction, chars in lines if chars and direction == (1.0, 0.0)
                   and reformat_hint("".join(c["c"] for c in chars)) in label_set]
    if not label_lines:
        return {}
    fields = {}
    text_bounds = [char_bounds(chars) for _, chars in lines if any(not char["c"].isspace() for char in chars)]
    for label_cell, value_cell, vertical in table_cell_pairs(page, field_direction, text_bounds):
        for label in label_lines:
            if not label_cell.contains(char_bounds(label)):
                continue
            key = tuple(char_bounds(label))
            matches = fields.setdefault(key, [])
            if value_cell is None:
                continue
            interior = value_cell + (2, 1, -2, -1)
            cell_chars = sorted(
                ((c["bbox"][0], index, offset, c)
                 for index, (_, chars) in enumerate(lines) for offset, c in enumerate(chars)
                 if not c["c"].isspace() and value_cell.intersects(pdf.Rect(c["bbox"]))),
                key=lambda item: item[0],
            )
            if any(not value_cell.contains(pdf.Rect(c["bbox"])) for _, _, _, c in cell_chars):
                fail("표의 항목 값이 셀 경계를 넘어 위치를 확인하지 못했습니다.")
            if len(cell_chars) >= 2:
                opening, closing = cell_chars[0][3], cell_chars[-1][3]
                if (opening["c"], closing["c"]) in {("(", ")"), ("（", "）")}:
                    if abs(opening["origin"][1] - closing["origin"][1]) > 1:
                        fail("표의 괄호 안 값을 한 줄로 확인하지 못했습니다.")
                    interior.x0 = max(interior.x0, opening["bbox"][2] + 2)
                    interior.x1 = min(interior.x1, closing["bbox"][0] - 2)
                    cell_chars = cell_chars[1:-1]
            if cell_chars:
                _, first_line, start, _ = cell_chars[0]
                _, last_line, end, _ = cell_chars[-1]
                direction, chars = lines[first_line]
                if (first_line != last_line or any(line != first_line for _, line, _, _ in cell_chars)
                        or direction != (1.0, 0.0) or start > end):
                    fail("표의 항목 값을 한 줄로 확인하지 못했습니다.")
                selected = chars[start:end + 1]
                value = "".join(c["c"] for c in selected)
                if len(value) > 200 or any(c in value for c in ":：|"):
                    fail("표의 항목 값을 확인하지 못했습니다.")
                slot = dict(page_number=page.number + 1, original_text=value, rect=char_bounds(selected))
            elif not interior.is_empty:
                slot = dict(page_number=page.number + 1, original_text="", rect=interior,
                            baseline=label[0]["origin"][1] + value_cell.y0 - label_cell.y0, size=label[0]["size"],
                            color=label[0]["color"])
            else:
                fail("같은 항목에 입력할 빈칸을 확인하지 못했습니다.")
            if slot not in matches:
                if matches and not vertical:
                    fail("같은 항목의 입력 칸을 하나로 확인하지 못했습니다.")
                matches.append(slot)
    return fields


def pdf_date_fields(document, page_number=None):
    for page in document:
        if page_number and page.number + 1 != page_number:
            continue
        for line, (direction, chars) in enumerate(lines_on(page), 1):
            if abs(direction[0] - 1) > .001 or abs(direction[1]) > .001:
                continue
            match = DATE_LINE.fullmatch("".join(c["c"] for c in chars))
            if match and len(match[1]) <= 200:
                yield dict(page_number=page.number + 1, original_text=match[1], date_slot=True,
                           location=f"{page.number + 1}쪽 {line}번째 줄",
                           rect=char_bounds(chars[match.start(1):match.end(1)]))


def resolve_field_values(document, arguments, *, field_label=None, allow_missing=False):
    """Resolve inline values or table cells to the right of or below a label."""
    requested = reformat_hint(arguments.field_hint)
    hint = reformat_hint(field_label) if field_label is not None else requested
    if not hint:
        fail("현재 값을 읽을 항목명을 지정해 주세요.")
    name_alias = NAME_FIELD_ALIASES.get(requested)
    labels = (hint,)
    label = re.compile(r"^\s*" + field_label_pattern(labels) + r"(?=$|\s|[:：|])\s*(?P<separator>[:：|])?\s*")
    fields = []
    date_request = date_assignment(arguments) and field_label is None
    for page in document:
        if arguments.page_number and page.number + 1 != arguments.page_number:
            continue
        lines = lines_on(page)
        table_fields = table_field_values(page, lines, labels, arguments.field_direction)
        for direction, chars in lines:
            source = "".join(c["c"] for c in chars)
            if date_request and (requested == "년월일" or DATE_LINE.fullmatch(source)):
                continue
            match = label.match(source)
            if not match:
                continue
            if abs(direction[0] - 1) > .001 or abs(direction[1]) > .001:
                fail("회전된 항목은 현재 값을 확인하지 못했습니다.")
            allow_inline = arguments.field_direction is None and (
                field_label is None or (hint == name_alias and match["separator"] is not None)
            )
            start, end = match.end(), len(source.rstrip())
            selected = chars[start:end]
            if not selected:
                label_rect = char_bounds(chars)
                if tuple(label_rect) in table_fields:
                    fields.extend(table_fields[tuple(label_rect)])
                    continue
                if not allow_inline:
                    continue
                baseline = chars[0]["origin"][1]
                neighbors = [other for _, other in lines if other and
                    other[0]["origin"][0] >= label_rect.x1 and
                    abs(other[0]["origin"][1] - baseline) <= max(2, chars[0]["size"] * .25)]
                if len(neighbors) != 1:
                    fail("항목 오른쪽의 값을 하나로 확인하지 못했습니다. 기존 값이나 페이지를 함께 지정해 주세요.")
                selected = neighbors[0]
            elif not allow_inline:
                continue
            value = "".join(c["c"] for c in selected).strip()
            if not value or len(value) > 200 or ":" in value or "：" in value or "|" in value:
                fail("한 줄의 항목 값을 확인하지 못했습니다. 기존 값을 함께 지정해 주세요.")
            while selected and selected[0]["c"].isspace():
                selected = selected[1:]
            while selected and selected[-1]["c"].isspace():
                selected = selected[:-1]
            fields.append(dict(page_number=page.number + 1, original_text=value, rect=char_bounds(selected)))
    if not fields and date_request:
        fields = list(pdf_date_fields(document, arguments.page_number))
    if field_label is not None:
        # An inferred field can update one value, not a cell containing several values.
        fields = [{**field, "field_label": field_label, "field_match_version": FIELD_MATCH_VERSION}
                  for field in fields
                  if not re.search(r"[/／|｜]|\s·\s", field["original_text"])]
    elif not fields and name_alias:
        # Resolve the known equivalent with the same candidate checks used at publication.
        return resolve_field_values(document, arguments, field_label=name_alias, allow_missing=allow_missing)
    if not fields and not allow_missing:
        fail("지정한 항목과 현재 값을 PDF에서 찾지 못했습니다.")
    return fields


def fill_pdf_blank(content, field, value):
    number = field["page_number"] - 1
    bounds = pdf.Rect(field["rect"])
    font = pdf.Font("korea")
    if any(not char.isspace() and not font.has_glyph(ord(char)) for char in value):
        fail("새 문자열에 지원하지 않는 글자가 있습니다.")
    size, y = field["size"], field["baseline"]
    width = font.text_length(value, fontsize=size)
    x = bounds.x0 + (bounds.width - width) / 2
    region = pdf.Rect(x, y - font.ascender * size, x + width, y - font.descender * size)
    with pdf.open(stream=content, filetype="pdf") as document:
        page = document[number]
        if (page.rotation or list(page.widgets()) or not bounds.contains(region)
                or any(region.intersects(pdf.Rect(char["bbox"]))
                       for _, chars in lines_on(page) for char in chars if not char["c"].isspace())
                or any(region.intersects(rect) for image in page.get_images(full=True) for rect in page.get_image_rects(image[0]))):
            fail("빈칸 안에 주변 내용과 겹치지 않게 입력할 수 없습니다.")
        font_name = "UploadEditBlank"
        while font_name in {f[4] for f in page.get_fonts()}:
            font_name += "x"
        page.insert_font(fontname=font_name, fontbuffer=font.buffer)
        page.insert_text((x, y), value, fontname=font_name, fontsize=size, color=pdf.sRGB_to_pdf(field["color"]))
        edited = document.tobytes(deflate=True)
    with pdf.open(stream=content, filetype="pdf") as before, pdf.open(stream=edited, filetype="pdf") as after:
        expected = character_counts(before[number]) + Counter(char for char in value if not char.isspace())
        if (character_counts(after[number]) != expected
                or value not in after[number].get_textbox(bounds)
                or not outside_pixels_equal(before[number], after[number], [region])):
            fail("빈칸 입력 후 원문과 입력 위치를 검증하지 못했습니다.")
    return edited


def assign_pdf_field(content, arguments, *, selected_fields=None):
    """Assign values only to verified text regions or empty table cells."""
    try:
        document = pdf.open(stream=content, filetype="pdf")
    except Exception as error:
        raise ToolFailure("invalid_arguments", "PDF 원본을 열지 못했습니다.") from error
    with document:
        if document.is_encrypted or document.get_sigflags() > 0:
            fail("암호화되었거나 서명된 PDF는 자동 수정하지 않습니다.")
        if arguments.page_number and arguments.page_number > len(document):
            fail("지정한 페이지가 문서에 없습니다.")
        if selected_fields is None:
            fields = resolve_field_values(document, arguments)
            if len(fields) > 1 and any(f.get("date_slot") for f in fields):
                fail("날짜 입력 칸이 여러 곳입니다. 수정할 위치를 선택해 주세요.")
        else:
            if any(field.get("field_label") and field.get("field_match_version") != FIELD_MATCH_VERSION
                   for field in selected_fields):
                fail("이 카드의 후보 위치를 다시 확인해야 합니다. 수정 요청을 다시 보내 주세요.")
            labels = dict.fromkeys(field.get("field_label") for field in selected_fields)
            fields = [field for label in labels for field in resolve_field_values(
                document, arguments, field_label=label, allow_missing=True)]

            def region_key(field):
                return (field.get("field_label"), field["page_number"], field["original_text"], tuple(field["rect"]))

            verified = {region_key(field): field for field in fields}
            keys = [region_key(field) for field in selected_fields]
            if any(key not in verified for key in keys):
                fail("이전 선택지의 입력 위치를 다시 확인하지 못했습니다. 수정 요청을 다시 보내 주세요.")
            fields = [verified[key] for key in keys]
    edited, count, pages = content, 0, set()
    for field in fields:
        if field["original_text"] == arguments.replacement_text:
            continue
        if field["original_text"] == "":
            edited = fill_pdf_blank(edited, field, arguments.replacement_text)
            count += 1
            pages.add(field["page_number"])
            continue
        exact = arguments.model_copy(update={"original_text": field["original_text"],
                                            "page_number": field["page_number"]})
        edited, replacements, affected = replace_pdf(edited, exact,
            target_rectangles={field["page_number"]: [field["rect"]]})
        count += replacements
        pages.update(affected)
    before = [{k: v for k, v in field.items() if k != "rect"} for field in fields]
    return edited if count else None, count, sorted(pages), before
