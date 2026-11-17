"""Replace real horizontal PDF text and verify the surrounding document."""
import math
import re
from collections import Counter

import pymupdf as pdf

from app.services.llm.contracts import ToolFailure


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


def resolve_field_values(document, arguments):
    """Resolve inline label:value or a single value to the right on the same row."""
    hint = reformat_hint(arguments.field_hint)
    if not hint:
        fail("현재 값을 읽을 항목명을 지정해 주세요.")
    label = re.compile(r"^\s*" + r"\s*".join(re.escape(c) for c in hint) + r"(?=$|\s|[:：|])\s*[:：|]?\s*")
    fields = []
    for page in document:
        if arguments.page_number and page.number + 1 != arguments.page_number:
            continue
        lines = lines_on(page)
        for direction, chars in lines:
            source = "".join(c["c"] for c in chars)
            match = label.match(source)
            if not match:
                continue
            if abs(direction[0] - 1) > .001 or abs(direction[1]) > .001:
                fail("회전된 항목은 현재 값을 확인하지 못했습니다.")
            start, end = match.end(), len(source.rstrip())
            selected = chars[start:end]
            if not selected:
                label_rect = char_bounds(chars)
                baseline = chars[0]["origin"][1]
                neighbors = [other for _, other in lines if other and
                    other[0]["origin"][0] >= label_rect.x1 and
                    abs(other[0]["origin"][1] - baseline) <= max(2, chars[0]["size"] * .25)]
                if len(neighbors) != 1:
                    fail("항목 오른쪽의 값을 하나로 확인하지 못했습니다. 기존 값이나 페이지를 함께 지정해 주세요.")
                selected = neighbors[0]
            value = "".join(c["c"] for c in selected).strip()
            if not value or len(value) > 200 or ":" in value or "：" in value or "|" in value:
                fail("한 줄의 항목 값을 확인하지 못했습니다. 기존 값을 함께 지정해 주세요.")
            while selected and selected[0]["c"].isspace():
                selected = selected[1:]
            while selected and selected[-1]["c"].isspace():
                selected = selected[:-1]
            fields.append(dict(page_number=page.number + 1, original_text=value, rect=char_bounds(selected)))
    if not fields:
        fail("지정한 항목과 현재 값을 PDF에서 찾지 못했습니다.")
    return fields


def assign_pdf_field(content, arguments):
    """Read existing values from PDF geometry; never let the model guess them."""
    try:
        document = pdf.open(stream=content, filetype="pdf")
    except Exception as error:
        raise ToolFailure("invalid_arguments", "PDF 원본을 열지 못했습니다.") from error
    with document:
        if document.is_encrypted or document.get_sigflags() > 0:
            fail("암호화되었거나 서명된 PDF는 자동 수정하지 않습니다.")
        if arguments.page_number and arguments.page_number > len(document):
            fail("지정한 페이지가 문서에 없습니다.")
        fields = resolve_field_values(document, arguments)
    edited, count, pages = content, 0, set()
    for field in fields:
        if field["original_text"] == arguments.replacement_text:
            continue
        exact = arguments.model_copy(update={"original_text": field["original_text"],
                                            "page_number": field["page_number"]})
        edited, replacements, affected = replace_pdf(edited, exact,
            target_rectangles={field["page_number"]: [field["rect"]]})
        count += replacements
        pages.update(affected)
    before = [{k: v for k, v in field.items() if k != "rect"} for field in fields]
    return edited if count else None, count, sorted(pages), before
