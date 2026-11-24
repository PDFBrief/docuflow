"""신청서 표에서 입력 자리(slot)를 찾고, 표 구조로 자리 이름을 붙입니다.

모델 없이 표의 칸 구조(행·열·병합)와 글자만 보고 결정적으로 동작합니다. 같은 양식은
항상 같은 자리 목록이 나옵니다. 양식 분석에서 모델이 표 좌표와 항목명을 직접 맞히던
방식을 대체하기 위한 시제품입니다(설계: claude/초안작성_칸맥락_설계안.md).

입력 형식은 hwp 원본 표(`doc_draft_hancom.native_form_tables`의 `structure["cells"]`)와
같습니다: 칸마다 {"row", "column", "row_span", "column_span", "text"}.
docx 표는 `docx_table_cells`로 같은 형식으로 바꿉니다.

칸의 역할
- blank: 빈 칸 → 입력 자리
- placeholder: 자리표시만 있는 칸(○○○, ( ), 010-, ※ 작성 안내, ㅇ 항목 틀) → 입력 자리(내용 교체)
- inline: 글자 안에 빈 괄호·빈칸이 있는 칸("신청 (    )건", "국내 매출    %") → 입력 자리(빈칸 채움)
- choice: 한 칸에 선택지가 여럿("□중소기업 □중견기업") → 선택 자리
- option: 선택지 하나만 있는 칸("□수출초보(…)") → 같은 머리글 아래 선택지끼리 묶어 선택 자리 하나
- label: 항목명 칸 → 자리 이름에 쓰임
- note: 긴 안내문 → 자리도 이름도 아님
"""
import re
from typing import Literal, TypedDict

CellKind = Literal["blank", "placeholder", "inline", "choice", "option", "label", "note"]


class Cell(TypedDict):
    row: int
    column: int
    row_span: int
    column_span: int
    text: str


class Slot(TypedDict):
    row: int
    column: int
    kind: CellKind
    label: str
    label_path: list[str]
    options: list[str]
    cells: list[list[int]]
    text: str


_CHECKBOX = re.compile(r"[□☐■☑▣◻]")
_FILL_MARKS = re.compile(r"^[\s○◯OoＯ0ㅇ·\-_()（）.:/~]*$")
_PHONE_PREFIX = re.compile(r"^\s*\d{2,4}\s*-\s*$")
_GUIDE = re.compile(r"(기입|기재|작성|삽입|입력|첨부)(하|해|할)?\s*(주십시오|주세요|바랍니다)?\s*\)?\s*$")
# 글자 안의 빈칸: "(    )", ": )", "____", 공백 여러 개 뒤의 % ) 건 등
_INLINE_BLANK = re.compile(r"\(\s+\)|（\s+）|_{2,}|[:：]\s*\)|\s{3,}(?=[%)건원명개])")
_SENTENCE_END = re.compile(r"(다|요|니다|시오|바랍니다)[.!]?\s*$")
_OUTLINE_LINE = re.compile(r"^\s*[ㅇ○◯•\-·]\s*\S")
# 숫자 칸 옆의 단위만 있는 칸은 자리 이름이 아닙니다.
_UNIT_ONLY = re.compile(r"^(원|달러|명|개|건|%|백만\s*원|천원|만원|USD|KRW)$")
_TITLE_BULLET = re.compile(r"^[\s□■◆◇○●▶▷\-•·\U000f0000-\U000fffff]+")
_MAX_LABEL_CHARS = 40
# 칸 안의 작성 안내 괄호("(표 안에 사진 삽입)")와 그 아래 비워 둔 줄들
_INNER_GUIDE = re.compile(r"\([^()]*(삽입|기입|기재|작성)[^()]*\)")
_LABEL_MARKS = re.compile(r"[*＊⁑※]+$")


def _clean(text: str) -> str:
    return " ".join((text or "").replace(" ", " ").split())


def classify_cell(text: str) -> CellKind:
    """칸 하나의 역할을 정합니다."""
    raw = (text or "").replace(" ", " ")
    value = _clean(raw)
    if not value:
        return "blank"
    marks = len(_CHECKBOX.findall(value))
    if marks >= 2:
        return "choice"
    if marks == 1 and _CHECKBOX.match(value):
        return "option"
    if _FILL_MARKS.match(value) or _PHONE_PREFIX.match(value):
        return "placeholder"
    if value.startswith(("※", "*")) or (value.startswith("(") and _GUIDE.search(value)):
        return "placeholder"
    lines = [line for line in raw.splitlines() if line.strip()]
    if len(lines) >= 2 and all(_OUTLINE_LINE.match(line) for line in lines):
        return "placeholder"  # "ㅇ단기목표 ⏎⏎ ㅇ중기목표" 같은 작성 틀
    if _INNER_GUIDE.search(value) and raw.count("\n") - len(lines) + 1 >= 2:
        return "placeholder"  # 안내 문구 + 빈 줄로 자리를 잡아 둔 칸(사진 칸 등)
    if _INLINE_BLANK.search(raw):
        return "inline"
    if len(value) <= _MAX_LABEL_CHARS and not _SENTENCE_END.search(value):
        return "label"
    return "note"


def compact_label(text: str) -> str:
    """'매 출 액'처럼 한 글자씩 띄운 부분을 붙여 씁니다('사 용 서비스 ①' → '사용 서비스 ①')."""
    out: list[str] = []
    joining = False  # 직전 토큰이 한 글자짜리 한글을 이어 붙여 만든 것인지
    for token in _clean(text).split(" "):
        single = len(token) == 1 and "가" <= token <= "힣"
        if single and out and (joining or (len(out[-1]) == 1 and "가" <= out[-1] <= "힣")):
            out[-1] += token
            joining = True
            continue
        out.append(token)
        joining = False
    return " ".join(out)


def _label_text(cell: Cell, kind: CellKind) -> str:
    text = cell["text"]
    if kind == "inline":
        # 첫 빈칸 앞의 글자가 이 자리의 이름입니다("ㅇ국내 매출   % (주요고객: )" → "국내 매출").
        # 빈칸이 하나면 빈칸만 지웁니다("신청 (   )건" → "신청 건").
        if len(_INLINE_BLANK.findall(text)) > 1:
            text = _INLINE_BLANK.split(text, 1)[0].rstrip(" (（")
        text = re.sub(r"^[\sㅇ○◯•\-·]+", "", _INLINE_BLANK.sub(" ", text))
    if kind == "option":
        text = _CHECKBOX.sub("", text)
    return _LABEL_MARKS.sub("", compact_label(text).strip(" :")).strip()


def choice_options(text: str) -> list[str]:
    """'□중소기업 □중견기업 □대기업 □기타' → ['중소기업', '중견기업', '대기업', '기타']"""
    pieces = _CHECKBOX.split(_clean(text))
    return [piece.strip(" ,/") for piece in pieces[1:] if piece.strip(" ,/")]


def clean_title(text: str | None) -> str | None:
    """표 위 제목에서 글머리표(□, 󰏅 등)를 뺍니다."""
    if not text:
        return None
    value = _TITLE_BULLET.sub("", _clean(text))
    return value or None


def _grid(cells: list[Cell]) -> dict[tuple[int, int], Cell]:
    grid = {}
    for cell in cells:
        for r in range(cell["row"], cell["row"] + cell["row_span"]):
            for c in range(cell["column"], cell["column"] + cell["column_span"]):
                grid[(r, c)] = cell
    return grid


def _key(cell: Cell) -> tuple[int, int]:
    return cell["row"], cell["column"]


def _rows(cell: Cell) -> range:
    return range(cell["row"], cell["row"] + cell["row_span"])


def _left_labels(cell: Cell, grid, kinds, header_row: int | None = None) -> list[str]:
    """같은 행 왼쪽의 머리글들(먼 것부터).

    가까운 머리글은 다른 입력 자리를 만나기 전까지만 모읍니다. 그 너머에서는 묶음
    머리글만 이 자리의 것으로 봅니다("주소", "기업정보", "사용 서비스 ①"). 묶음 머리글은
    - 이 자리의 행을 모두 덮고(세로 병합),
    - 이미 모은 머리글보다 더 많은 행을 덮고('대표자' 옆의 '담당자'는 서로 별개),
    - 열 머리글이 있으면 그 행까지 덮어야 합니다('주요 고객' 열의 칸은 '기능 및 용도'가 아님).
    """
    near: list[str] = []
    groups: list[str] = []
    blocked = False
    widest = 1
    column, seen = cell["column"] - 1, set()
    while column >= 0:
        other = grid.get((cell["row"], column))
        if other is None:
            break
        if _key(other) not in seen:
            seen.add(_key(other))
            kind = kinds[_key(other)]
            text = _label_text(other, kind)
            if kind == "label" and not _UNIT_ONLY.match(text):
                rows = _rows(other)
                if not blocked:
                    near.append(text)
                    widest = max(widest, len(rows))
                elif (len(rows) > widest and all(r in rows for r in _rows(cell))
                      and (header_row is None or header_row in rows)):
                    groups.append(text)
                    widest = len(rows)
            elif kind == "option" and kinds[_key(cell)] == "option":
                pass  # 같은 줄의 이웃 선택지("□개발중 □개발완료"가 칸마다 나뉜 경우)
            elif kind != "note":
                blocked = True  # 다른 입력 자리(선택지 포함) 너머의 가까운 머리글은 남의 것
        column = other["column"] - 1
    return list(reversed(groups)) + list(reversed(near))


def _header_above(cell: Cell, grid, kinds) -> tuple[str, int] | None:
    """같은 열 위쪽의 가장 가까운 머리글과 그 행.

    사이에는 안내문이나 같은 종류의 자리만 있어야 합니다(머리글 아래 줄줄이 놓인 칸들).
    """
    own = kinds[_key(cell)]
    row = cell["row"] - 1
    while row >= 0:
        other = grid.get((row, cell["column"]))
        if other is None:
            return None
        kind = kinds[_key(other)]
        if kind == "label":
            text = _label_text(other, kind)
            return None if _UNIT_ONLY.match(text) else (text, other["row"])
        if kind != "note" and kind != own:
            return None
        row = other["row"] - 1
    return None


def find_slots(cells: list[Cell], title: str | None = None) -> list[Slot]:
    """표의 입력 자리와 그 이름 경로를 찾습니다. title은 표 바로 위 제목 문단입니다."""
    grid = _grid(cells)
    kinds = {_key(c): classify_cell(c["text"]) for c in cells}
    heading = clean_title(title)
    slots: list[Slot] = []
    option_groups: dict[tuple[str, ...], Slot] = {}
    for cell in sorted(cells, key=lambda c: (c["row"], c["column"])):
        kind = kinds[_key(cell)]
        if kind in ("label", "note"):
            continue
        left = grid.get((cell["row"], cell["column"] - 1))
        left_kind = kinds[_key(left)] if left is not None else None
        if kind == "blank" and left_kind == "option":
            continue  # 선택지 줄 끝의 남는 빈 칸
        header = None if left_kind == "label" else _header_above(cell, grid, kinds)
        path = _left_labels(cell, grid, kinds, header[1] if header else None)
        if header and header[0] not in path:
            path.append(header[0])
        if kind == "inline":
            path.append(_label_text(cell, kind))
        if kind == "placeholder" and _PHONE_PREFIX.match(cell["text"] or ""):
            path.append("전화번호")
        if heading:
            path.insert(0, heading)
        path = list(dict.fromkeys(p for p in path if p))
        if kind == "option":
            # 같은 머리글 아래 흩어진 선택지 칸들을 선택 자리 하나로 묶습니다.
            group_key = tuple(path)
            group = option_groups.get(group_key)
            option = _label_text(cell, kind)
            if group is None:
                group = {"row": cell["row"], "column": cell["column"], "kind": "choice",
                         "label": "", "label_path": path, "options": [], "cells": [], "text": ""}
                option_groups[group_key] = group
                slots.append(group)
            group["options"].append(option)
            group["cells"].append([cell["row"], cell["column"]])
            continue
        if len(path) <= (1 if heading else 0):
            continue  # 이름을 붙일 수 없는 자리(장식용 빈 칸 등)
        slots.append({
            "row": cell["row"], "column": cell["column"], "kind": kind, "label": "",
            "label_path": path,
            "options": choice_options(cell["text"]) if kind == "choice" else [],
            "cells": [[cell["row"], cell["column"]]],
            "text": _clean(cell["text"]),
        })
    # 같은 이름 경로가 여러 번 나오면 순번을 붙여 구분합니다("(영문)", "(영문) 2").
    counts: dict[tuple[str, ...], int] = {}
    for slot in slots:
        key = tuple(slot["label_path"])
        counts[key] = counts.get(key, 0) + 1
        if counts[key] > 1:
            slot["label_path"] = [*slot["label_path"][:-1], f"{slot['label_path'][-1]} {counts[key]}"]
        slot["label"] = " > ".join(slot["label_path"])
    return slots


def docx_table_cells(table) -> list[Cell]:
    """python-docx 표를 칸 목록으로 바꿉니다(gridSpan, vMerge 반영)."""
    from docx.oxml.ns import qn

    cells: list[Cell] = []
    open_merges: dict[int, Cell] = {}
    for r, tr in enumerate(table._tbl.tr_lst):
        column = 0
        for tc in tr.tc_lst:
            pr = tc.tcPr
            span, merge = 1, None
            if pr is not None:
                grid_span = pr.find(qn("w:gridSpan"))
                if grid_span is not None:
                    span = int(grid_span.get(qn("w:val")))
                v_merge = pr.find(qn("w:vMerge"))
                if v_merge is not None:
                    merge = v_merge.get(qn("w:val")) or "continue"
            text = "\n".join(
                "".join(t.text or "" for t in p.iter(qn("w:t"))) for p in tc.iter(qn("w:p"))
            )
            if merge == "continue" and column in open_merges:
                open_merges[column]["row_span"] += 1
            else:
                cell: Cell = {"row": r, "column": column, "row_span": 1,
                              "column_span": span, "text": text}
                cells.append(cell)
                if merge == "restart":
                    open_merges[column] = cell
                else:
                    open_merges.pop(column, None)
            column += span
    return cells
