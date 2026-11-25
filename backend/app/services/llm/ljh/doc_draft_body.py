"""이전 한글 초안의 번호 제목 아래 빈 문단 좌표를 재사용하는 호환 경로입니다.

새 초안은 번호 제목 규칙 대신 doc_draft_locations의 문단 위치 목록을 사용합니다.
"""

import re
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from hwpx.opc.security import guard_xml_bytes, guard_zip_file, read_member

from .doc_draft_hancom import as_hwpx, _name, _paragraph_text, _SAFE_PARAGRAPH_TAGS

_HEADING = re.compile(r"^\s*(?:\d+(?:[-.]\d+)*[.)]?|[가-하][.)])\s+\S")


def body_regions(data: bytes, suffix: str) -> list[dict]:
    """목차·기존 본문·표를 제외하고 제목 직후의 순수 빈 문단만 찾습니다."""
    regions = []
    with ZipFile(BytesIO(as_hwpx(data, suffix))) as archive:
        guard_zip_file(archive)
        for path in sorted(archive.namelist()):
            if not re.fullmatch(r"Contents/section\d+\.xml", path):
                continue
            xml = read_member(archive, path)
            guard_xml_bytes(xml, part_name=path)
            children = list(ET.fromstring(xml))
            for index, node in enumerate(children[:-1]):
                title = _paragraph_text(node).strip()
                if (_name(node) != "p" or not _HEADING.match(title)
                        or "\t" in title or re.search(r"[.…]{2,}|\s\d+\s*$", title)
                        or any(_name(e) not in _SAFE_PARAGRAPH_TAGS for e in node.iter())):
                    continue
                blank = children[index + 1]
                if (_name(blank) != "p" or _paragraph_text(blank).strip()
                        or not any(_name(e) == "run" for e in blank)
                        or any(_name(e) not in _SAFE_PARAGRAPH_TAGS for e in blank.iter())):
                    continue
                rules = []
                table_destination = False
                for following in children[index + 2:]:
                    text = _paragraph_text(following).strip()
                    if _HEADING.match(text):
                        break
                    if any(_name(e) == "tbl" for e in following.iter()):
                        # 작성요령 표는 본문 근거가 아닌 작성 지침입니다.
                        # 일정·사업비 등 입력 표 앞의 빈 간격은 본문 작성 영역이 아닙니다.
                        cells = [_paragraph_text(e).strip() for e in following.iter() if _name(e) == "tc"]
                        if any("작성요령" in re.sub(r"\s", "", cell) for cell in cells):
                            rules.extend(cell for cell in cells if cell)
                        else:
                            table_destination = True
                        break
                    if text:
                        rules.append(text)
                if table_destination:
                    continue
                regions.append({"title": title, "rules": rules[:12], "target": {
                    "kind": "hancom_body", "section_path": path,
                    "paragraph_index": index + 1, "heading_index": index,
                    "heading_text": title,
                }})
    return regions


def fill_body(data: bytes, items: list[tuple[dict, str]]) -> bytes:
    """추출한 제목과 빈 문단을 다시 확인한 뒤 글자만 넣습니다. 중복 위치는 거부합니다."""
    available = {tuple(sorted(r["target"].items())) for r in body_regions(data, ".hwpx")}
    seen = set()
    edits = {}
    for target, content in items:
        signature = tuple(sorted(target.items()))
        position = (target.get("section_path"), target.get("paragraph_index"))
        if signature not in available or position in seen:
            raise ValueError("한글 본문의 제목 또는 빈 입력 위치가 변경되었습니다.")
        seen.add(position)
        edits.setdefault(position[0], []).append((position[1], content))
    output = BytesIO()
    with ZipFile(BytesIO(data)) as archive, ZipFile(output, "w") as result:
        for info in archive.infolist():
            raw = archive.read(info.filename)
            if info.filename in edits:
                root = ET.fromstring(raw)
                for index, content in edits[info.filename]:
                    paragraph = list(root)[index]
                    runs = [e for e in paragraph if _name(e) == "run"]
                    for run in runs:
                        for child in list(run):
                            run.remove(child)
                    namespace = runs[0].tag.rsplit("}", 1)[0] + "}"
                    text = ET.SubElement(runs[0], namespace + "t")
                    lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                    text.text = lines[0]
                    for line in lines[1:]:
                        ET.SubElement(text, namespace + "lineBreak").tail = line
                    for child in list(paragraph):
                        if _name(child) == "linesegarray":
                            paragraph.remove(child)
                raw = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            result.writestr(info, raw)
    return output.getvalue()


def verify_body(data: bytes, suffix: str, items: list[tuple[dict, str]]) -> None:
    """최종 HWP/HWPX에서 제목과 본문을 재독해 저장 손실을 탐지합니다."""
    with ZipFile(BytesIO(as_hwpx(data, suffix))) as archive:
        for target, content in items:
            root = ET.fromstring(read_member(archive, target["section_path"]))
            children = list(root)
            if (_paragraph_text(children[target["heading_index"]]).strip() != target["heading_text"]
                    or _paragraph_text(children[target["paragraph_index"]]).strip()
                    != content.replace("\r\n", "\n").replace("\r", "\n").strip()):
                raise ValueError("한글 본문 내용이 완전하게 저장되지 않았습니다.")
