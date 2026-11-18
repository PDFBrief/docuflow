"""Bounded native Office packages and text-run edits shared by DOCX and XLSX."""
from copy import copy
from dataclasses import dataclass
from io import BytesIO
import posixpath
import re
import zipfile

from lxml import etree as XML

from app.services.llm.contracts import ToolFailure

SPACE = "{http://www.w3.org/XML/1998/namespace}space"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"
REL = "http://schemas.openxmlformats.org/package/2006/relationships"
RID = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def fail(message):
    raise ToolFailure("invalid_arguments", message)


def validate_text(arguments):
    for value in (arguments.original_text, arguments.replacement_text, arguments.field_hint):
        if value and re.search(r"[\x00-\x1f\ud800-\udfff\ufffe\uffff]", value):
            fail("Office 문자열 교체는 제어문자 없는 한 줄 텍스트만 지원합니다.")


def parse(content):
    try:
        root = XML.fromstring(content, XML.XMLParser(resolve_entities=False, no_network=True,
            load_dtd=False, remove_blank_text=False, strip_cdata=False))
    except XML.XMLSyntaxError as error:
        raise ToolFailure("invalid_arguments", "Office 파일의 내부 XML을 읽지 못했습니다.") from error
    if root.getroottree().docinfo.doctype:
        fail("DTD가 포함된 Office 파일은 수정하지 않습니다.")
    return root


def serialize(root):
    return XML.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True)


class Package:
    def __init__(self, content, main, content_type):
        try:
            with zipfile.ZipFile(BytesIO(content)) as archive:
                self.infos = archive.infolist()
                names = [info.filename for info in self.infos]
                if (len(names) != len(set(names)) or len(names) > 5000 or
                        sum(info.file_size for info in self.infos) > 100 * 1024 * 1024 or
                        any(info.flag_bits & 1 for info in self.infos) or
                        any(name.startswith(("/", "\\")) or "\\" in name or ".." in name.split("/") for name in names)):
                    fail("Office 패키지 구조나 압축 크기가 지원 범위를 벗어납니다.")
                self.data = {info.filename: archive.read(info) for info in self.infos}
                self.comment = archive.comment
        except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError) as error:
            raise ToolFailure("invalid_arguments", "정상적인 DOCX/XLSX 원본을 열지 못했습니다. 암호화 여부도 확인해 주세요.") from error
        if not {"[Content_Types].xml", "_rels/.rels", main}.issubset(self.data):
            fail("Office 파일의 필수 구성요소를 확인하지 못했습니다.")
        types = parse(self.data["[Content_Types].xml"])
        overrides = [n for n in types.findall(f"{{{CT}}}Override") if n.get("PartName") == "/" + main]
        defaults = [n for n in types.findall(f"{{{CT}}}Default") if n.get("Extension") == "xml"]
        candidates = overrides or defaults
        if len(candidates) != 1 or candidates[0].get("ContentType") != content_type:
            fail("확장자와 Office 문서 형식이 일치하지 않습니다.")
        if (any(name.lower().startswith("_xmlsignatures/") or "vbaproject" in name.lower() for name in self.data) or
                any("signature" in n.get("ContentType", "").lower() or "macroenabled" in n.get("ContentType", "").lower() for n in types)):
            fail("전자 서명 또는 매크로가 포함된 Office 파일은 수정하지 않습니다.")
        relationships = parse(self.data["_rels/.rels"])
        office = [n for n in relationships if n.get("Type") == RID + "/officeDocument"]
        if len(office) != 1 or office[0].get("TargetMode") == "External" or office[0].get("Target", "").lstrip("/") != main:
            fail("Office 본문 연결 경로를 확인하지 못했습니다.")

    def xml(self, name):
        if name not in self.data:
            fail("Office 파일의 내부 연결 대상이 없습니다.")
        return parse(self.data[name])

    def save(self, roots):
        updates = {name: serialize(root) for name, root in roots.items()}
        output = BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.comment = self.comment
            for info in self.infos:
                archive.writestr(copy(info), updates.get(info.filename, self.data[info.filename]))
        result = output.getvalue()
        with zipfile.ZipFile(BytesIO(result)) as archive:
            if archive.testzip() is not None:
                fail("수정한 Office 패키지의 무결성 검증에 실패했습니다.")
            for name in roots:
                parse(archive.read(name))
        return result

    def related(self, owner, kind):
        folder, filename = posixpath.split(owner)
        rels = self.xml(posixpath.join(folder, "_rels", filename + ".rels"))
        result = {}
        for node in rels:
            if node.get("Type") != RID + "/" + kind:
                continue
            target = node.get("Target", "")
            path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
            if node.get("TargetMode") == "External" or path not in self.data or path.startswith("../"):
                fail("Office 내부 연결 경로가 올바르지 않습니다.")
            if node.get("Id") in result:
                fail("Office 내부 연결 식별자가 중복되었습니다.")
            result[node.get("Id")] = path
        return result


@dataclass(eq=False)
class TextRun:
    nodes: list

    @property
    def text(self):
        return "".join(node.text or "" for node in self.nodes)

    def replace(self, start, end, value):
        position, inserted = 0, False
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
            if node.text != old and node.text and (node.text[0].isspace() or node.text[-1].isspace()):
                node.set(SPACE, "preserve")
            position = following
        if not inserted:
            fail("Office 문서의 변경 위치를 확정하지 못했습니다.")


def field_label(hint):
    hint = re.sub(r"\s+", "", hint.strip().removesuffix("란"))
    return re.compile(r"^\s*" + r"\s*".join(re.escape(c) for c in hint) + r"(?=$|\s|[:：])")


def value_range(text, start=0):
    suffix = re.search(r"\((?:인|서명|서명\s*또는\s*인)\)\s*$", text[start:])
    end = start + suffix.start() if suffix else len(text)
    value = text[start:end]
    checked = re.sub(r"\b[A-Za-z][A-Za-z0-9+.-]*://", "", value)
    if any(c in checked for c in (":", "：", "|", "\t", "\n", "\ufffc")) or re.fullmatch(r"\s*\(.+\)\s*", value):
        fail("여러 값이나 안내 문구가 섞인 항목입니다. 단일 항목을 지정해 주세요.")
    old = value.strip()
    if len(old) > 200:
        fail("항목 값이 너무 깁니다. 변경 전 문자열을 함께 지정해 주세요.")
    left = start + len(value) - len(value.lstrip()) if old else min(end, start + (1 if value else 0))
    return left, left + len(old), old


def apply_text(group, arguments, bounds=None):
    source = group.text
    a, b = bounds if bounds is not None else (0, len(source))
    old = source[a:b]
    if arguments.original_text is None:
        edits = [] if old == arguments.replacement_text else [(a, b, arguments.replacement_text)]
    else:
        edits = [(a + match.start(), a + match.end(), arguments.replacement_text)
                 for match in re.finditer(re.escape(arguments.original_text), old)]
        if arguments.original_text == arguments.replacement_text:
            edits = []
    expected = source
    for start, end, replacement in reversed(edits):
        expected = expected[:start] + replacement + expected[end:]
        group.replace(start, end, replacement)
    if group.text != expected:
        fail("Office 문서의 수정 범위 검증에 실패했습니다.")
    return len(edits)


def require_changes(count, before, arguments):
    if not count and not (arguments.original_text == arguments.replacement_text or
            arguments.original_text is None and before and all(v["original_text"] == arguments.replacement_text for v in before)):
        fail("지정한 항목에서 변경 전 문자열을 찾지 못했습니다. 파일 내용을 확인해 주세요.")
