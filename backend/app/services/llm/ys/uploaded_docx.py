"""DOCX paragraph/run edits without reserializing styles, media or other parts."""
import re

from lxml import etree as XML

from .uploaded_ooxml import Package, TextRun, apply_text, fail, field_label, require_changes, validate_text, value_range

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
MAIN_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
PART = re.compile(r"word/(?:document|header\d+|footer\d+|footnotes|endnotes)\.xml$")


def groups(paragraph):
    result, nodes = [], []
    # Cached field results must not be edited as if they were authored text.
    if any(n.tag in {f"{{{W}}}fldChar", f"{{{W}}}instrText", f"{{{W}}}fldSimple"} for n in paragraph.iter()):
        return []
    for child in paragraph:
        if child.tag == f"{{{W}}}pPr":
            continue
        if child.tag == f"{{{W}}}r":
            for item in child:
                if item.tag == f"{{{W}}}t":
                    nodes.append(item)
                elif item.tag != f"{{{W}}}rPr" and nodes:
                    result.append(TextRun(nodes))
                    nodes = []
        else:
            if nodes:
                result.append(TextRun(nodes))
                nodes = []
            if child.tag == f"{{{W}}}hyperlink":
                # Keep hyperlink boundaries separate from surrounding plain text.
                result.extend(groups(child))
    if nodes:
        result.append(TextRun(nodes))
    return result


def single_group(paragraph):
    found = groups(paragraph)
    if len(found) == 1:
        return found[0]
    if found or any(n.tag not in {f"{{{W}}}p", f"{{{W}}}pPr", f"{{{W}}}r", f"{{{W}}}rPr"} and
                    not any(parent.tag in {f"{{{W}}}rPr", f"{{{W}}}pPr"} for parent in n.iterancestors()) for n in paragraph.iter()):
        fail("여러 값이나 복합 컨트롤이 있는 DOCX 항목은 수정하지 않습니다.")
    run = paragraph.find(f"{{{W}}}r")
    if run is None:
        run = XML.SubElement(paragraph, f"{{{W}}}r")
    return TextRun([XML.SubElement(run, f"{{{W}}}t")])


def field_target(paragraph, group, match):
    source = group.text
    rest = source[match.end():]
    delimiter = re.match(r"\s*[:：]", rest)
    cell = paragraph.getparent()
    if not delimiter and not rest.strip() and cell.tag == f"{{{W}}}tc":
        row = cell.getparent()
        cells = row.findall(f"{{{W}}}tc")
        index = cells.index(cell)
        if len(cell.findall(f"{{{W}}}p")) != 1 or index + 1 == len(cells):
            fail("DOCX 항목 오른쪽의 단일 입력 칸을 찾지 못했습니다.")
        target = cells[index + 1]
        if any(n.tag == f"{{{W}}}vMerge" for n in [*cell.iter(), *target.iter()]):
            fail("세로로 병합된 DOCX 입력 칸은 수정하지 않습니다.")
        paragraphs = target.findall(f"{{{W}}}p")
        if len(paragraphs) != 1 or target.find(f"{{{W}}}tbl") is not None:
            fail("여러 문단이 있는 DOCX 표 항목은 수정하지 않습니다.")
        paragraph, group = paragraphs[0], single_group(paragraphs[0])
        start = 0
    else:
        if not delimiter and not rest:
            fail("DOCX 항목 옆의 값이나 빈 입력 칸을 확인하지 못했습니다.")
        start = match.end() + (delimiter.end() if delimiter else 0)
    a, b, old = value_range(group.text, start)
    return paragraph, group, a, b, old


def edit_docx(content, arguments):
    validate_text(arguments)
    if arguments.page_number is not None:
        fail("DOCX는 현재 전체 문서 수정만 지원합니다. 페이지 번호를 빼고 요청해 주세요.")
    package = Package(content, "word/document.xml", MAIN_TYPE)
    roots = {name: package.xml(name) for name in package.data if PART.fullmatch(name)}
    if roots["word/document.xml"].tag != f"{{{W}}}document":
        fail("지원하는 DOCX 본문 형식이 아닙니다.")
    if "word/settings.xml" in package.data:
        settings = package.xml("word/settings.xml")
        protection = settings.find(f"{{{W}}}documentProtection")
        if protection is not None and protection.get(f"{{{W}}}enforcement", "1") not in {"0", "false", "off"}:
            fail("편집 보호된 DOCX는 자동 수정하지 않습니다.")
    if any(n.tag in {f"{{{W}}}ins", f"{{{W}}}del", f"{{{W}}}moveFrom", f"{{{W}}}moveTo", f"{{{W}}}dataBinding", f"{{{W}}}lock"}
           for root in roots.values() for n in root.iter()):
        fail("변경 추적·잠금·데이터 바인딩이 있는 DOCX는 자동 수정하지 않습니다.")
    label = field_label(arguments.field_hint) if arguments.field_hint else None
    changed, before, planned, count = set(), [], set(), 0
    for name, root in roots.items():
        paragraphs = list(root.iter(f"{{{W}}}p"))
        for paragraph in paragraphs:
            for group in groups(paragraph):
                target = paragraph
                bounds = None
                if label:
                    match = label.match(group.text)
                    if not match:
                        continue
                    if len(groups(paragraph)) != 1:
                        fail("DOCX 항목 값의 범위를 하나로 확정하지 못했습니다.")
                    target, group, a, b, old = field_target(paragraph, group, match)
                    bounds = (a, b)
                    before.append(dict(field=arguments.field_hint, original_text=old))
                key = (name, target, tuple(group.nodes))
                if key in planned:
                    fail("동일한 DOCX 값이 여러 항목에 걸쳐 있어 수정하지 않았습니다.")
                planned.add(key)
                n = apply_text(group, arguments, bounds)
                if n:
                    count += n
                    changed.add(name)
    require_changes(count, before, arguments)
    return (package.save({name: roots[name] for name in changed}) if count else None,
            count, [], before or [{"original_text": arguments.original_text}])
