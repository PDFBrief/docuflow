"""Source-bound native HWP5 edits through hwp-cli's typed edit protocol."""
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

log = logging.getLogger(__name__)
HWP_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class HwpEditFailure(Exception):
    def __init__(self, message, status_code=400):
        self.status_code = status_code
        super().__init__(message)


class DateTarget(BaseModel):
    path: list[int] = Field(min_length=2, max_length=100)
    original_text: str = Field(min_length=1, max_length=200)


class HwpEditInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    original_text: str | None = Field(default=None, min_length=1, max_length=200)
    replacement_text: str = Field(min_length=1, max_length=500)
    field_hint: str = Field(default="", max_length=100)
    page_number: int | None = Field(default=None, ge=1)
    field_direction: Literal["right", "below"] | None = None
    inspect_dates: bool = False
    date_targets: list[DateTarget] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def bounded_text(self):
        for value in (self.original_text, self.replacement_text, self.field_hint):
            if value is not None and (not value.strip() or any(c in value for c in "\n\r\x00")):
                if value != "":
                    raise ValueError("Single-line text is required")
        if not self.replacement_text.strip() or (self.original_text is None and not self.field_hint.strip()):
            raise ValueError("Before text or a field name is required")
        if self.original_text is not None and not self.original_text.strip():
            raise ValueError("Before text must not be blank")
        if self.field_direction and not self.field_hint.strip():
            raise ValueError("An input direction requires a field name")
        return self


def converter_binary():
    return os.getenv("HWP_CONVERTER_BIN", "").strip() or shutil.which("hwp") or shutil.which("ahwp") or "hwp"


def cli(*arguments):
    binary = converter_binary()
    try:
        result = subprocess.run([binary, *map(str, arguments)], capture_output=True,
            text=True, encoding="utf-8", timeout=300)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise HwpEditFailure("HWP 편집 실행파일이나 응답 시간을 확인해 주세요.", 503) from error
    if result.returncode != 0:
        log.warning("native_hwp_command_failed command=%s exit_code=%s", arguments[0], result.returncode)
        raise HwpEditFailure("HWP 편집 도구가 이 문서의 처리를 거부했습니다. 파일 보호 또는 지원하지 않는 구조인지 확인해 주세요.")
    return result.stdout


def read_snapshot(path):
    try:
        result = json.loads(cli("cat", path, "--format", "json", "--with-segments", "--segments", "v2", "--with-header-footer"))
        if result["document"]["meta"]["source_format"] != "hwp5":
            raise ValueError("Not HWP5")
        return View(result)
    except (ValueError, KeyError, TypeError) as error:
        raise HwpEditFailure("HWP5 문서의 본문과 수정 위치를 확인하지 못했습니다.") from error


def text_of(paragraph):
    parts = []
    for item in paragraph.get("chars", []):
        if "Text" in item:
            parts.append(item["Text"])
        elif item.get("CharCtrl") == 9:
            parts.append("\t")
        elif item.get("CharCtrl") == 10:
            parts.append("\n")
        elif item.get("CharCtrl") != 13:
            parts.append("\ufffc")
    return "".join(parts)


@dataclass
class Paragraph:
    path: tuple
    data: dict
    cell: tuple | None
    identifier: str | None = None

    @property
    def text(self):
        return text_of(self.data)


class View:
    def __init__(self, snapshot):
        self.document = snapshot["document"]
        self.paragraphs, self.tables = {}, []
        for section, data in enumerate(self.document["sections"]):
            self.walk(data["paragraphs"], (section,))
        for segment in snapshot["segments"]:
            if segment["kind"] == "para":
                path = (segment["path"]["section"], *segment["path"]["indices"])
                if path not in self.paragraphs:
                    raise HwpEditFailure("HWP의 복합 컨트롤 수정 위치를 확정하지 못했습니다.")
                self.paragraphs[path].identifier = segment["id"]

    def walk(self, paragraphs, base, cell=None):
        for index, data in enumerate(paragraphs):
            path = (*base, index)
            self.paragraphs[path] = Paragraph(path, data, cell)
            for control_index, wrapped in enumerate(data.get("controls", [])):
                for kind, control in wrapped.items():
                    if not isinstance(control, dict):
                        continue
                    if kind == "Table":
                        table_index = len(self.tables)
                        self.tables.append(control)
                        for cell_index, item in enumerate(control["cells"]):
                            self.walk(item["paragraphs"], (*path, control_index, cell_index), (table_index, cell_index))
                    else:
                        for list_index, nested in enumerate(control.get("paragraph_lists", [])):
                            self.walk(nested, (*path, control_index, list_index))

    @property
    def texts(self):
        return {path: p.text for path, p in self.paragraphs.items()}

    @property
    def geometry(self):
        # Text, glyph runs and line caches legitimately change; table layout must not.
        return [{**{k: v for k, v in table.items() if k != "cells"},
                 "cells": [{k: v for k, v in cell.items() if k != "paragraphs"} for cell in table["cells"]]}
                for table in self.tables]


def value_window(text, start, *, replacement=None):
    end = len(text)
    signature = re.search(r"\((?:인|서명|서명\s*또는\s*인)\)\s*$", text[start:])
    if signature:
        end = start + signature.start()
    region = text[start:end]
    if replacement is not None:
        # A parenthesized blank is common in HWP forms. Also recognize the
        # requested value on a retry without treating guidance as an input.
        wrapped = re.fullmatch(r" *\(([^()\r\n\t\ufffc]*)\) *", region)
        if wrapped and (not wrapped[1].strip(" ") or wrapped[1] == replacement):
            old = wrapped[1] if wrapped[1] == replacement else ""
            return start + wrapped.start(1), start + wrapped.end(1), old, ""
    checked = re.sub(r"\b[A-Za-z][A-Za-z0-9+.-]*://", "", region)
    if any(c in checked for c in (":", "：", "|", "\n", "\t", "\ufffc")) or re.fullmatch(r"\s*\(.+\)\s*", region):
        raise HwpEditFailure("여러 값이나 안내 문구가 섞인 항목입니다. 세부 항목을 지정해 주세요.")
    old = region.strip()
    if old:
        left = start + len(region) - len(region.lstrip())
        return left, left + len(old), old, ""
    left = min(end, start + (1 if region else 0))
    right = max(left, end - (1 if signature and region else 0))
    return left, right, "", " " if signature and right == end else ""


def input_cell(table, cell, request):
    cells = table["cells"]
    right = [item for item in cells if item["row"] == cell["row"] and item["col"] == cell["col"] + cell["col_span"]]
    direction = request.field_direction
    if direction == "right" or direction is None and request.original_text is not None:
        return right[0] if len(right) == 1 else None
    row = cell["row"] + cell.get("row_span", 1)
    following = [item for item in cells if item["row"] == row]
    below = [item for item in following if (item["col"], item["col_span"]) == (cell["col"], cell["col_span"])]
    if direction == "below":
        return below[0] if len(below) == 1 else None
    blank = lambda item: len(item["paragraphs"]) == 1 and not text_of(item["paragraphs"][0]).strip()
    if len(below) == 1 and blank(below[0]):
        blank_columns = {(item["col"], item["col_span"]) for item in following if blank(item)}
        headers = sum(
            item["row"] == cell["row"] and item.get("row_span", 1) == cell.get("row_span", 1)
            and (item["col"], item["col_span"]) in blank_columns and not blank(item) for item in cells
        )
        if not right or len(right) == 1 and headers >= 3 and not blank(right[0]):
            return below[0]
    return right[0] if len(right) == 1 else None


def date_fields(view, label):
    marker = re.compile(r"\s*((?:[0-9]{4}\s*)?년\s*(?:[0-9]{1,2}\s*)?월\s*(?:[0-9]{1,2}\s*)?일)\s*")
    found = []
    for p in view.paragraphs.values():
        match = marker.fullmatch(p.text)
        if not match:
            if label and label.match(p.text):
                return []  # An explicit field uses the normal label or table lookup.
            continue
        if p.identifier and len(match[1]) <= 200:
            location = f"{p.path[0] + 1}구역 {p.path[1] + 1}번째 문단"
            if p.cell is not None:
                table, index = p.cell
                cell = view.tables[table]["cells"][index]
                location += f" · 표 {table + 1}, {cell['row'] + 1}행 {cell['col'] + 1}열"
            found.append(dict(path=list(p.path), original_text=match[1], location=location))
    return found


def plan_edits(view, request):
    expected = view.texts.copy()
    ops, before, count, planned = [], [], 0, set()
    hint = re.sub(r"\s+", "", request.field_hint.strip().removesuffix("란"))
    if request.original_text is None and not hint:
        raise HwpEditFailure("수정할 HWP 항목명을 확인하지 못했습니다.")
    label = re.compile(r"^\s*" + r"\s*".join(re.escape(c) for c in hint) + r"(?=$|\s|[:：(])") if hint else None
    if request.original_text is None and not request.field_direction and hint in {"날짜", "일자", "년월일", "작성일"}:
        dates = date_fields(view, label if hint != "년월일" else None)
        if request.inspect_dates:
            return [], expected, 0, dates
        if request.date_targets:
            wanted = {(tuple(t.path), t.original_text) for t in request.date_targets}
            dates = [d for d in dates if (tuple(d["path"]), d["original_text"]) in wanted]
            if len(dates) != len(request.date_targets):
                raise HwpEditFailure("선택한 날짜 칸이 변경되었습니다. 위치를 다시 확인해 주세요.")
        elif len(dates) > 1:
            raise HwpEditFailure("날짜 입력 칸이 여러 곳입니다. 수정할 위치를 선택해 주세요.")
        if not dates and hint == "년월일":
            raise HwpEditFailure("지정한 날짜 입력 칸을 찾지 못했습니다.")
        if dates:
            for item in dates:
                path, old = tuple(item["path"]), item["original_text"]
                if old != request.replacement_text:
                    ops.append(dict(op="replace", address={"id": view.paragraphs[path].identifier},
                                    **{"from": old, "to": request.replacement_text}))
                    expected[path] = expected[path].replace(old, request.replacement_text, 1)
            return ops, expected, len(ops), dates
    elif request.inspect_dates or request.date_targets:
        raise HwpEditFailure("날짜 입력 칸을 다시 지정해 주세요.")
    for paragraph in view.paragraphs.values():
        source = paragraph.text
        cell_op = None
        if label:
            match = label.match(source)
            if not match:
                continue
            rest = source[match.end():]
            delimiter = re.match(r"\s*[:：]", rest)
            assignment = request.replacement_text if request.original_text is None else None
            if not delimiter and not rest.strip() and paragraph.cell is not None:
                table_index, cell_index = paragraph.cell
                table = view.tables[table_index]
                cell = table["cells"][cell_index]
                target = input_cell(table, cell, request)
                if target is None or len(target["paragraphs"]) != 1:
                    raise HwpEditFailure("HWP 항목에 쓸 단일 입력 칸을 확인하지 못했습니다. 항목명과 방향을 확인해 주세요.")
                paragraph = next(p for p in view.paragraphs.values() if p.data is target["paragraphs"][0])
                source = paragraph.text
                a, b, old, suffix = value_window(source, 0, replacement=assignment)
                cell_op = dict(op="set_cell", table=table_index, row=target["row"], col=target["col"])
            else:
                if request.field_direction:
                    raise HwpEditFailure("방향을 지정한 HWP 항목의 표 입력 칸을 확인하지 못했습니다.")
                a, b, old, suffix = value_window(source, match.end() + (delimiter.end() if delimiter else 0),
                                                 replacement=assignment)
            if len(old) > 200:
                raise HwpEditFailure("항목 값이 너무 깁니다. 변경 전 문자열을 함께 지정해 주세요.")
            before.append(dict(field=request.field_hint, original_text=old))
            if request.original_text is None:
                occurrences = 0 if old == request.replacement_text else 1
                changed = source[:a] + request.replacement_text + suffix + source[b:]
                find, replace = (old, request.replacement_text) if old else (source, changed)
                if not old and a > 0 and source[a - 1] == "(" and source[b:b + 1] == ")":
                    find, replace = source[a - 1:b + 1], "(" + request.replacement_text + ")"
                    # Replace just the marker within its original character style.
                    offset = len(source[:a - 1].encode("utf-16-le")) // 2
                    if any(offset < pos < offset + len(find) for pos, _ in paragraph.data.get("char_shape_runs", [])):
                        raise HwpEditFailure("빈 항목의 복합 글자 서식은 현재 자동 입력하지 않습니다.")
                    if paragraph.identifier:
                        cell_op = None
            else:
                occurrences = source[a:b].count(request.original_text)
                changed = source[:a] + source[a:b].replace(request.original_text, request.replacement_text) + source[b:]
                find, replace = request.original_text, request.replacement_text
        else:
            occurrences = source.count(request.original_text)
            changed = source.replace(request.original_text, request.replacement_text)
            find, replace = request.original_text, request.replacement_text
        if not occurrences or changed == source:
            continue
        if paragraph.path in planned:
            raise HwpEditFailure("동일한 입력 칸이 여러 항목과 겹쳐 수정하지 않았습니다.")
        if cell_op:
            ops.append({**cell_op, "text": changed})
        else:
            if not paragraph.identifier or not find or source.count(find) != occurrences:
                raise HwpEditFailure("해당 항목 안의 변경 위치를 하나로 확정하지 못했습니다.")
            if request.original_text is None and not old and find == source and len(paragraph.data.get("char_shape_runs", [])) > 1:
                raise HwpEditFailure("빈 항목의 복합 글자 서식은 현재 자동 입력하지 않습니다.")
            ops.append(dict(op="replace", address={"id": paragraph.identifier}, **{"from": find, "to": replace}))
        expected[paragraph.path] = changed
        planned.add(paragraph.path)
        count += occurrences
    if not ops and not (request.original_text == request.replacement_text or
            request.original_text is None and before and all(item["original_text"] == request.replacement_text for item in before)):
        raise HwpEditFailure("HWP에서 지정한 항목 또는 변경 전 문자열을 찾지 못했습니다.")
    return ops, expected, count, before or [{"original_text": request.original_text}]


def edit_native_hwp(source: Path, request: HwpEditInput, work_dir: Path):
    if request.page_number is not None:
        raise HwpEditFailure("HWP는 현재 전체 문서 수정만 지원합니다. 페이지 번호를 빼고 요청해 주세요.")
    original = source.read_bytes()
    if not original.startswith(HWP_MAGIC):
        raise HwpEditFailure("HWP5 원본 파일 형식을 확인하지 못했습니다.")
    try:
        info = json.loads(cli("info", source, "--json"))
        attributes = "".join(info.get("attributes", [])).replace(" ", "").lower()
        streams = [item.get("path", "").lower() for item in info.get("streams", [])]
        if info.get("format") != "hwp5":
            raise ValueError("Not HWP5")
        if (info.get("encrypted") or info.get("distribution") or
                any(word in attributes for word in ("서명", "인증서", "signature", "certificate")) or
                any("/docoptions/cert" in path or "/docoptions/_sign" in path for path in streams)):
            raise HwpEditFailure("암호화·배포용·전자 서명 HWP는 자동 수정하지 않습니다.")
    except (ValueError, KeyError, TypeError) as error:
        raise HwpEditFailure("HWP 파일 보호 상태를 확인하지 못했습니다.") from error
    source_hash = hashlib.sha256(original).hexdigest()
    before = read_snapshot(source)
    ops, expected, count, values = plan_edits(before, request)
    if not ops:
        return None, 0, values, source_hash
    ops_path, report_path, output = work_dir / "ops.json", work_dir / "report.json", work_dir / "edited.hwp"
    ops_path.write_text(json.dumps(ops, ensure_ascii=False), encoding="utf-8")
    cli("edit", source, "-o", output, "--ops", ops_path, "--verify", "--report", report_path)
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if report["failed_count"] or len(report["ops"]) != len(ops) or any(item["status"] != "applied" for item in report["ops"]):
            raise ValueError("Unapplied edit")
        edited = output.read_bytes()
        if not edited.startswith(HWP_MAGIC):
            raise ValueError("Not a native HWP result")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise HwpEditFailure("HWP 수정 결과와 완료 보고서를 확인하지 못했습니다.", 502) from error
    after = read_snapshot(output)
    styles_preserved = all(
        path in after.paragraphs and
        before_paragraph.data.get("para_shape") == after.paragraphs[path].data.get("para_shape") and
        before_paragraph.data.get("style") == after.paragraphs[path].data.get("style") and
        (expected[path] != before_paragraph.text or
         before_paragraph.data.get("char_shape_runs") == after.paragraphs[path].data.get("char_shape_runs"))
        for path, before_paragraph in before.paragraphs.items())
    if (after.texts != expected or after.geometry != before.geometry or
            not styles_preserved or
            after.document["header"] != before.document["header"] or
            after.document.get("bin_streams") != before.document.get("bin_streams")):
        raise HwpEditFailure("요청 범위 밖의 내용이나 서식이 바뀌어 HWP 수정본을 저장하지 않았습니다.")
    if hashlib.sha256(source.read_bytes()).hexdigest() != source_hash:
        raise HwpEditFailure("처리 중 HWP 원본이 변경됐습니다.", 409)
    return edited, count, values, source_hash
