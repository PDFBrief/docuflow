"""신청서 표에서 입력 자리(slot)를 찾고, 표 구조로 자리 이름을 붙입니다.

모델 없이 표의 칸 구조(행·열·병합)와 글자만 보고 결정적으로 동작합니다. 같은 양식은
항상 같은 자리 목록이 나옵니다. 양식 분석에서 모델이 표 좌표와 항목명을 직접 맞히던
방식을 대체합니다(연결: doc_draft_slots.py, 설계: claude/초안작성_칸맥락_설계안.md).

입력 형식은 hwp 원본 표(`doc_draft_hancom.native_form_tables`의 `structure["cells"]`)와
같습니다: 칸마다 {"row", "column", "row_span", "column_span", "text"}.
docx 표는 `docx_table_cells`로 같은 형식으로 바꿉니다.

칸의 역할
- blank: 빈 칸 → 입력 자리
- placeholder: 자리표시만 있는 칸(○○○, ( ), 010-, ※ 작성 안내, ㅇ 항목 틀) → 입력 자리(내용 교체)
- inline: 글자 안에 빈 괄호·빈칸이 있는 칸("신청 (    )건", "국내 매출    %") → 빈칸마다 입력 자리 하나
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
    blank_index: int | None
    # 선택지가 칸마다 나뉜 선택 자리: cells와 같은 순서의 선택지 이름
    cell_options: list[str] | None
    # 칸 오른쪽에 양식이 이미 적어 둔 단위("시간", "월"). 값에서는 뺍니다.
    unit: str | None


# 빈 상자만 선택 표시로 봅니다(■ ▣는 양식에서 대개 글머리표). U+F03C5는 한글 기호 글꼴 상자.
_CHECKBOX = re.compile("[□☐◻\U000f03c5]")
_MAX_OPTION_CHARS = 40
_CHECKED = "■"
_FILL_MARKS = re.compile(r"^[\s○◯OoＯ0ㅇ·\-_()（）.:/~]*$")
_PHONE_PREFIX = re.compile(r"^\s*\d{2,4}\s*-\s*$")
_GUIDE = re.compile(r"(기입|기재|작성|삽입|입력|첨부)(하|해|할)?\s*(주십시오|주세요|바랍니다)?\s*\)?\s*$")
# 글자 안의 빈칸: "(    )", ": )", "____", 공백 여러 개 뒤의 % ) 건 등
# 빈칸 모양: "(   )", "____", "(주요고객 :   )", "   %", "예금주 :      계좌번호 :"(콜론 뒤 공백·줄 끝)
# 대괄호 빈칸: 단위 앞의 "[   ]일", "[세전      ]원", "[  직접기입  ]"
# (단위가 없는 "정책지정 [  ] 품목공모 [  ]"는 선택 표시라 빈칸이 아닙니다.)
_INLINE_BLANK = re.compile(
    r"[\[［][ \t\u00a0]+[\]］](?=[ \t\u00a0]*(?:%|건|원|명|개|년|월|일|시간|시|분|세|달러|만원|천원|백만원)(?![가-힣]))"
    r"|[\[［][ \t\u00a0]*직접[ \t\u00a0]*기입[ \t\u00a0]*[\]］]"
    r"|[\[［][가-힣A-Za-z]{1,6}[ \t\u00a0]{3,}[\]］]|"
    r"\(\s+\)|（\s+）|_{2,}|[:：]\s*\)|\s{3,}(?=[%)건원명개]|[월일시분](?![가-힣]))|(?<=년)[ \t\u00a0]{2}(?=월(?![가-힣]))|[:：][ \t\u00a0]{3,}|[:：][ \t\u00a0]*(?=\n|$)"
)
# "개요", "주요", "필요"처럼 '요'로 끝나는 낱말은 문장 끝이 아닙니다.
_SENTENCE_END = re.compile(r"(다|[세어아해]요|니다|시오|바랍니다)[.!]?\s*$")
_OUTLINE_LINE = re.compile(r"^\s*[ㅇ○◯•\-·]\s*\S")
# 숫자 칸 옆의 단위만 있는 칸은 자리 이름이 아닙니다.
_UNIT_ONLY = re.compile(r"^(원|달러|명|개|건|%|백만\s*원|천원|만원|USD|KRW)$")
_TITLE_BULLET = re.compile(r"^[\s□■◆◇○●▶▷\-•·\U000f0000-\U000fffff]+")
_MAX_LABEL_CHARS = 40
# 칸 안의 작성 안내 괄호("(표 안에 사진 삽입)")와 그 아래 비워 둔 줄들
_INNER_GUIDE = re.compile(r"\([^()]*(삽입|기입|기재|작성)[^()]*\)")
_LABEL_MARKS = re.compile(r"[*＊⁑※]+$")
# 빈칸 바로 뒤의 단위("(   )건", "    %")
_UNIT_AFTER = re.compile(r"[ \t]*(%|건|원|명|개|년|월|일|세|달러|만원|천원|백만원)")
# 표 머리의 서식 번호 칸("서식 1", "붙임2", "별지 제3호")
_FORM_NUMBER = re.compile(r"^(서식|붙임|별지|별첨|참고|양식)\s*(제?\s*\d+\s*호?)?$")
# 사진·사본을 붙이는 자리(값을 쓰는 칸이 아님)
_ATTACHMENT_AREA = re.compile(r"사본|사진|이미지|스캔")
# 칸으로 나뉜 대괄호 "[ | (빈 칸) | ]". 여는 칸이 "["뿐이면 선택 칸, 앞에 글자가 있으면 값 칸
# ("▪ 1일 기준 :[ | (빈 칸) | ]시간").
_OPEN_BRACKET = re.compile(r"^\s*(?P<name>.*?)\s*[\[［]\s*$", re.S)
_CLOSE_BRACKET = re.compile(r"^\s*[\]］]\s*(?P<rest>.*)$", re.S)
# 선택 칸에 이미 찍혀 있는 표시(필수 항목). 이 칸은 건드리지 않습니다.
_CHECK_MARK = re.compile(r"^[○◯●OoＯVv✓✔■☑]$")
# 대괄호 선택 칸에 쓰는 표시("[ ] 에는 ○ 기입")
BRACKET_MARK = "○"
# 칸 바로 오른쪽의 단위("월", "일 ~ 2026년", "분 (▸휴게시간…)", "]시간")
_UNIT_LEAD = re.compile(r"^(시간|개월|년|월|일|시|분)(?![가-힣])")
# 숫자·단위·물결만 있는 칸("2026년", "월", "일 ~ 2026년", "분 ~"): 날짜·시간 조각이라 자리 이름이 아님
_UNIT_FRAGMENT = re.compile(r"^[\d\s~∼]*(?:(?:시간|개월|년|월|일|시|분)[\d\s~∼]*)+$")
_BULLETS = " \t▪•·-/"
# "항목 | 내용" 표의 내용 열 머리글
_CONTENT_HEADERS = ("내용", "작성내용", "기재내용", "세부내용")


def _clean(text: str) -> str:
    return " ".join((text or "").replace(" ", " ").split())


def classify_cell(text: str) -> CellKind:
    """칸 하나의 역할을 정합니다."""
    raw = (text or "").replace(" ", " ")
    value = _clean(raw)
    if not value:
        return "blank"
    marks = len(_CHECKBOX.findall(value))
    pieces = _CHECKBOX.split(value)
    # 선택지는 짧아야 합니다. 상자 앞에 긴 글이 있거나 선택지가 긴 칸은 안내문입니다.
    short_options = len(pieces[0]) <= 20 and all(
        len(piece.strip()) <= _MAX_OPTION_CHARS for piece in pieces[1:]
    )
    if marks >= 2 and short_options:
        return "choice"
    if marks == 1 and _CHECKBOX.match(value) and short_options and "\n" not in raw.strip():
        return "option"
    if _FILL_MARKS.match(value) or _PHONE_PREFIX.match(value):
        return "placeholder"
    if value.startswith(("※", "*")) and "\n" in raw.strip() and len(value) > _MAX_LABEL_CHARS:
        return "note"
    if value.startswith(("※", "*")) or (value.startswith("(") and _GUIDE.search(value)):
        return "placeholder"
    lines = [line for line in raw.splitlines() if line.strip()]
    if len(lines) >= 2 and all(_OUTLINE_LINE.match(line) for line in lines):
        return "placeholder"  # "ㅇ단기목표 ⏎⏎ ㅇ중기목표" 같은 작성 틀
    if _INNER_GUIDE.search(value) and raw.count("\n") - len(lines) + 1 >= 2:
        return "placeholder"  # 안내 문구 + 빈 줄로 자리를 잡아 둔 칸(사진 칸 등)
    if re.fullmatch(r"[가-힣](\s+[가-힣])+", value):
        return "label"  # "성    명"처럼 글자 사이를 띄운 항목명(빈칸이 아님)
    blanks = [m.group().strip(" \t\u00a0") for m in _INLINE_BLANK.finditer(raw)]
    # "대표자 :"처럼 콜론으로 끝나는 항목명 하나만 있는 칸은 빈칸이 아니라 항목명입니다.
    if blanks and blanks not in ([":"], ["："]):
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
        text = _INLINE_BLANK.sub(" ", text)
    if kind == "option":
        text = _CHECKBOX.sub("", text)
    return _LABEL_MARKS.sub("", compact_label(text).strip(" :")).strip()


def inline_blank_labels(text: str) -> list[str]:
    """칸 안 빈칸마다 이름을 붙입니다.

    "ㅇ국내 매출      % (주요고객 :       )" → ["국내 매출 (%)", "주요고객"]
    "신청 (    )건" → ["신청 (건)"]
    """
    labels = []
    previous_end = 0
    for match in _INLINE_BLANK.finditer(text):
        line_start = text.rfind("\n", 0, match.start()) + 1
        before = text[max(line_start, previous_end):match.start()]
        before = re.sub(r"^[\]］][^\s/]*\s*/?", "", before)  # 앞 대괄호의 닫는 글자("]일 / ")
        before = re.sub(r"^[\sㅇ○◯•▪\-·(（]+", "", before).rstrip(" \t(（:：[［")
        # 넓은 공백 앞은 앞 항목의 글자입니다("(   )은행    계좌번호 :" → "계좌번호").
        before = re.split(r"[ \t\u00a0]{2,}", before)[-1].lstrip(" ▪•·-/")
        label = compact_label(before).strip(" :")
        if not label and match.group()[0] in "[［":
            # "[세전      ]원": 대괄호 안 글자가 이름입니다.
            label = re.sub(r"[\[\]［］\s]|직접\s*기입", "", match.group())
        unit = None
        if not match.group().endswith((")", "）")) or match.group().startswith(("(", "（")):
            found = _UNIT_AFTER.match(text, match.end())
            unit = found.group(1) if found else None
        previous_end = match.end()
        if unit in ("년", "월", "일") and (not label or _UNIT_FRAGMENT.match(label)):
            # "2026년   월   일 ~ 2026년  월   일": 앞 글자는 날짜 조각이므로 시작/종료 + 단위로 부릅니다.
            tilde = re.search("[~∼]", text)
            prefix = ("종료" if tilde.start() < match.start() else "시작") if tilde else ""
            label, unit = f"{prefix} {unit}".strip(), None
            previous_end = found.end()
        if unit:
            label = f"{label} ({unit})" if label else unit
            previous_end = found.end()  # 단위는 다음 빈칸 이름에 넣지 않습니다.
        if not label:
            after = text[match.end():].split("\n", 1)[0]
            after = _INLINE_BLANK.split(after, 1)[0]
            # "(   )은행    계좌번호 :"에서 첫 빈칸 이름은 "은행"입니다(넓은 공백 뒤는 다른 항목).
            after = re.split(r"\s{2,}", after.strip(" :()"), maxsplit=1)[0]
            label = compact_label(after).strip(" :()")
        labels.append(_LABEL_MARKS.sub("", label).strip() or f"빈칸 {len(labels) + 1}")
    return labels


def fill_inline(text: str, values: dict[int, str]) -> str:
    """빈칸 번호별 값을 칸 글자 안의 빈칸에 넣습니다. 나머지 글자는 그대로 둡니다."""
    pieces = []
    last = 0
    for index, match in enumerate(_INLINE_BLANK.finditer(text)):
        if index not in values:
            continue
        blank = match.group()
        value = values[index].replace("\n", " ").strip()
        # 빈칸 바로 뒤 글자("(   )은행", "(   )건")를 값이 다시 쓰면 뺍니다("하나은행" → "하나").
        suffix = re.match(r"[)）\]］]?\s*([가-힣A-Za-z%]+)", text[match.end() - (blank[-1] in ")）]］"):])
        if suffix and value.endswith(suffix.group(1)) and len(value) > len(suffix.group(1)):
            value = value[: -len(suffix.group(1))].strip()
        if blank[0] in "[［":
            inner = re.sub(r"[\[\]［］]|직접\s*기입", "", blank).strip()
            filled = f"{blank[0]}{inner} {value} {blank[-1]}" if inner else f"{blank[0]} {value} {blank[-1]}"
        elif blank[0] in "(（":
            filled = f"{blank[0]} {value} {blank[-1]}"
        elif blank[0] in ":：" and blank.rstrip().endswith(")"):
            filled = f"{blank[0]} {value} )"
        elif blank[0] in ":：":
            # 콜론 뒤 공백 빈칸: 다음 항목과의 간격은 남깁니다.
            filled = f"{blank[0]} {value}" + ("   " if len(blank) > 1 and text[match.end():match.end() + 1] not in ("", "\n") else "")
        elif blank.startswith("_"):
            filled = value
        else:
            filled = f" {value} "
        pieces.append(text[last:match.start()])
        pieces.append(filled)
        last = match.end()
    pieces.append(text[last:])
    return "".join(pieces)


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "").casefold()


def chosen_options(content: str, options: list[str]) -> list[str] | None:
    """모델이 쓴 선택 결과를 선택지 목록과 맞춥니다. 선택지에 없는 말이 있으면 None.

    "수출초보"처럼 괄호 설명을 뺀 이름도 같은 선택지로 봅니다.
    """
    def match(piece: str) -> str | None:
        key = _compact(_CHECKBOX.sub("", piece)).strip("■☑✔✓v")
        if not key:
            return None
        exact = [option for option in options if _compact(option) == key]
        if len(exact) == 1:
            return exact[0]
        short = [option for option in options if _compact(re.sub(r"\(.*", "", option)) == key]
        return short[0] if len(short) == 1 else None

    pieces = []
    start = depth = 0
    for index, character in enumerate(content or ""):
        if character in "(（":
            depth += 1
        elif character in ")）" and depth:
            depth -= 1
        elif character in ",，\n" and not depth:
            pieces.append(content[start:index])
            start = index + 1
    pieces.append((content or "")[start:])
    chosen = []
    for piece in pieces:
        if not piece.strip():
            continue
        option = match(piece)
        if option is None:
            parts = [part for part in re.split(r"[/\s]+", piece) if part]
            matched = [match(part) for part in parts]
            if not parts or None in matched:
                return None
            chosen.extend(matched)
        else:
            chosen.append(option)
    return list(dict.fromkeys(chosen)) or None


def mark_options(text: str, chosen: list[str]) -> tuple[str, int]:
    """칸 글자에서 고른 선택지 앞의 상자를 ■로 바꿉니다. (새 글자, 표시한 개수)"""
    marked = 0
    for option in chosen:
        letters = [re.escape(char) for char in option if not char.isspace()]
        pattern = re.compile(_CHECKBOX.pattern + r"(?=\s*" + r"\s*".join(letters) + ")")
        text, count = pattern.subn(_CHECKED, text, count=1)
        marked += count
    return text, marked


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


# 표 위 문단 중 제목이 아니라 작성 안내인 것("※ …", "○ 모집공고문 필독사항 … 제출시 해당 페이지 삭제")
_GUIDE_TITLE = re.compile(r"^[※*<(（]|필독|삭제|작성\s*요령|유의\s*사항|작성\s*시|기재\s*요령|제출\s*시|단위\s*[:：]|이내로\s*작성|(있음|없음|바람|할\s*것|합니다|됩니다)\.?$")
_MAX_TITLE_CHARS = 40


def pick_title(previous: list[str]) -> str | None:
    """표 바로 위 문단들(가까운 것이 마지막) 중 제목으로 쓸 것을 고릅니다.

    안내 문구와 긴 문장은 건너뛰고 가까운 3개 문단까지만 봅니다. 못 고르면 None.
    제목에 안내 문구가 붙으면 자리 이름이 길어지고 근거 검색어가 흐려집니다.
    """
    for text in list(reversed([item for item in previous if item and item.strip()]))[:3]:
        value = clean_title(text)
        if value and len(value) <= _MAX_TITLE_CHARS and not _GUIDE_TITLE.search(value):
            return value
    return None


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
                elif other["column"] == 0 and _right_is_label(other, grid, kinds):
                    # 줄 맨 앞의 줄 제목("기술표준분류 | 대분류 | … | 중분류 | …")
                    groups.append(text)
            elif kind == "option" and kinds[_key(cell)] == "option":
                pass  # 같은 줄의 이웃 선택지("□개발중 □개발완료"가 칸마다 나뉜 경우)
            elif kind != "note":
                blocked = True  # 다른 입력 자리(선택지 포함) 너머의 가까운 머리글은 남의 것
        column = other["column"] - 1
    return list(reversed(groups)) + list(reversed(near))


def _right_is_label(cell: Cell, grid, kinds) -> bool:
    right = grid.get((cell["row"], cell["column"] + cell["column_span"]))
    return right is not None and kinds[_key(right)] == "label"


def _covers(upper: Cell, cell: Cell) -> bool:
    return (upper["column"] <= cell["column"]
            and upper["column"] + upper["column_span"] >= cell["column"] + cell["column_span"])


def _header_above(cell: Cell, grid, kinds) -> tuple[list[str], int] | None:
    """같은 열 위쪽의 머리글들(두 줄까지, 위쪽부터)과 가장 위 머리글의 행.

    사이에는 안내문이나 같은 종류의 자리만 있어야 합니다(머리글 아래 줄줄이 놓인 칸들).
    머리글이 두 줄로 쌓인 표("민간 부담금액 / 총액(다) · 현금(라)")는 두 줄을 다 씁니다.
    """
    own = kinds[_key(cell)]
    row = cell["row"] - 1
    while row >= 0:
        other = grid.get((row, cell["column"]))
        if other is None:
            return None
        kind = kinds[_key(other)]
        if kind == "label":
            # 열 머리글은 이 칸의 폭을 다 덮어야 합니다(좁은 머리글 아래 표 폭 전체의 빈 줄은 제외).
            if not _covers(other, cell):
                return None
            text = _label_text(other, kind)
            if _UNIT_ONLY.match(text):
                return None
            headers, top = [text], other["row"]
            upper = grid.get((other["row"] - 1, other["column"]))
            upper_row = [c for c in grid.values() if upper is not None and c["row"] == upper["row"]]
            if (upper is not None and kinds[_key(upper)] == "label" and _covers(upper, other)
                    and upper["row"] + upper["row_span"] == other["row"]
                    and all(kinds[_key(c)] in ("label", "note") for c in upper_row)):
                headers.insert(0, _label_text(upper, "label"))
                top = upper["row"]
            return headers, top
        if kind != "note" and kind != own:
            return None
        row = other["row"] - 1
    return None


def _cell_path(cell: Cell, grid, kinds) -> list[str]:
    """칸 하나의 이름 경로(표 제목 제외): 왼쪽 머리글들 + 위쪽 열 머리글."""
    left = grid.get((cell["row"], cell["column"] - 1))
    left_kind = kinds[_key(left)] if left is not None else None
    # 바로 왼쪽이 항목명이면 열 머리글은 보지 않습니다. 단, 왼쪽이 여러 줄을 묶는 머리글
    # ("사업비" 아래 "총사업비(가) / (나)+(다)" 줄)이면 열 머리글도 씁니다.
    left_is_group = (
        left_kind == "label" and left["row"] < cell["row"]
        and left["row_span"] > cell["row_span"]
    )
    header = None if left_kind == "label" and not left_is_group else _header_above(cell, grid, kinds)
    if header and left_kind == "label":
        # 묶음 머리글 옆에서는 머리글만 있는 줄의 열 머리글만 씁니다.
        header_cells = [c for c in grid.values() if c["row"] == header[1]]
        if not all(kinds[_key(c)] in ("label", "note") for c in header_cells):
            header = None
    path = _left_labels(cell, grid, kinds, header[1] if header else None)
    for text in header[0] if header else []:
        if text not in path:
            path.append(text)
    return path


def _heading_path(title: str | list[str] | None) -> list[str]:
    if isinstance(title, list):
        return [part for part in title if part]
    heading = clean_title(title)
    return [heading] if heading else []


_SLOT_KINDS = ("blank", "placeholder", "inline")


def _mark_hint_cells(cells: list[Cell], grid, kinds) -> None:
    """항목명처럼 짧지만 실제로는 입력 칸에 적힌 작성 안내("대표자 직통 메일")를 찾아
    자리표시(placeholder)로 바꿉니다. kinds를 고칩니다.

    1) 항목명 바로 오른쪽 칸인데, 바로 위 줄의 같은 자리가 "항목명 | 입력 칸" 짝이면
       그 칸도 입력 칸입니다. 오른쪽은 비었거나 다른 항목명 열이어야 합니다.
       ("대표자 e-mail | 대표자 직통 메일", 바로 위 줄은 "대표자 성명 | (빈칸)")
    2) 입력 칸이 대부분인 줄에서 바로 위가 열 머리글이면 입력 칸입니다.
       (머리글 "휴대전화" 아래의 "책임자명의 번호")
    두 경우 모두 오른쪽이 입력 칸이면 항목명으로 둡니다("이메일 | (빈칸)").
    3) "항목 | 내용" 표의 내용 열에 적힌 안내("주소", "총 인원 / R&D 인력 비중 등")는 입력 칸입니다.
    """
    original = dict(kinds)

    def same_start(row: int, cell: Cell) -> Cell | None:
        other = grid.get((row, cell["column"]))
        if other is None or other["column"] != cell["column"] or other["row"] != row:
            return None
        return other

    def key_column(cell: Cell | None) -> bool:
        """위아래 줄의 같은 자리도 항목명인 칸(항목명 열)."""
        if cell is None:
            return False
        neighbours = [n for n in (same_start(cell["row"] - 1, cell),
                                  same_start(cell["row"] + cell["row_span"], cell)) if n]
        return bool(neighbours) and all(original[_key(n)] == "label" for n in neighbours)

    rows: dict[int, list[Cell]] = {}
    for cell in cells:
        rows.setdefault(cell["row"], []).append(cell)
    def header_row(row: int) -> bool:
        """머리글만 있는 줄(입력 칸이 없음)."""
        return bool(rows.get(row)) and all(original[_key(c)] in ("label", "note") for c in rows[row])

    def content_column(cell: Cell) -> bool:
        """'항목 | 내용' 표의 내용 열 칸(왼쪽은 항목명, 위쪽 머리글은 '내용', 줄의 오른쪽 끝)."""
        left = grid.get((cell["row"], cell["column"] - 1))
        if left is None or left["row"] != cell["row"] or original[_key(left)] != "label":
            return False
        if grid.get((cell["row"], cell["column"] + cell["column_span"])) is not None:
            return False  # 내용 열 안의 하위 머리글("담당자 | 소속 | 이름 …")은 입력 칸이 아님
        row = cell["row"] - 1
        while row >= 0:
            upper = grid.get((row, cell["column"]))
            if upper is None:
                return False
            if (header_row(upper["row"]) and original[_key(upper)] == "label"
                    and re.sub(r"\s+", "", upper["text"]) in _CONTENT_HEADERS):
                # 두 칸짜리 머리글("항목 | 내용")만 봅니다. "항목 | 점수 | 내용"의 내용 열은 고정 문항입니다.
                item = grid.get((upper["row"], left["column"]))
                return (_covers(upper, cell) and len(rows[upper["row"]]) == 2
                        and item is not None and original[_key(item)] == "label")
            row = upper["row"] - 1
        return False

    def guide_beside_label(cell: Cell) -> bool:
        """'운영 계획 | *월별 … 기술⏎*실제로 … 기입', '상장 여부 | 예: 비상장 / 코스닥 상장'처럼
        항목명 오른쪽 끝 칸의 작성 안내(* ※ 예:). 표 중간의 '예)' 견본 줄은 건드리지 않습니다."""
        left = grid.get((cell["row"], cell["column"] - 1))
        right = grid.get((cell["row"], cell["column"] + cell["column_span"]))
        text = _clean(cell["text"])
        return ((text.startswith(("※", "*")) or re.match(r"^예\s*[:：)）]", text)) and right is None
                and left is not None and left["row"] == cell["row"] and original[_key(left)] == "label")

    for cell in cells:
        if original[_key(cell)] in ("label", "note") and (content_column(cell) or guide_beside_label(cell)):
            kinds[_key(cell)] = "placeholder"
            continue
        if original[_key(cell)] != "label":
            continue
        right = grid.get((cell["row"], cell["column"] + cell["column_span"]))
        above = same_start(cell["row"] - 1, cell)
        if right is not None and original[_key(right)] in _SLOT_KINDS:
            # 오른쪽이 입력 칸이면 대개 "항목명 | 입력 칸"입니다. 다만 바로 위가 머리글만 있는
            # 줄이고 이 칸이 그 머리글 아래 있으면 입력 칸입니다("총액(다)" 아래 "시작품: (라)100%").
            row_cells = rows[cell["row"]]
            if (above is not None and original[_key(above)] == "label" and _covers(above, cell)
                    and header_row(above["row"])
                    and sum(original[_key(c)] in _SLOT_KINDS for c in row_cells) * 2 > len(row_cells)):
                kinds[_key(cell)] = "placeholder"
            continue
        left = grid.get((cell["row"], cell["column"] - 1))
        if (left is not None and original[_key(left)] == "label" and left["row"] == cell["row"]
                and (right is None or (original[_key(right)] == "label" and key_column(right)))):
            for row in (cell["row"] - 1,):  # 바로 위 줄만 봅니다(아래만 보면 머리글 줄과 헷갈림)
                key, value = same_start(row, left), same_start(row, cell)
                if (key is not None and value is not None
                        and original[_key(key)] == "label" and original[_key(value)] in _SLOT_KINDS):
                    kinds[_key(cell)] = "placeholder"
                    break
            if kinds[_key(cell)] == "placeholder":
                continue
        row_cells = rows[cell["row"]]
        slot_count = sum(original[_key(c)] in _SLOT_KINDS for c in row_cells)
        if (slot_count * 2 > len(row_cells) and above is not None
                and original[_key(above)] == "label" and _covers(above, cell)):
            kinds[_key(cell)] = "placeholder"


def _brackets(cells: list[Cell], grid) -> dict[tuple[int, int], dict]:
    """같은 줄에서 "[ | 칸 | ]"로 나뉜 대괄호를 찾습니다. {가운데 칸: 정보}

    - 선택 칸: 여는 칸이 "["뿐이고 이름은 그 왼쪽 칸(" 대기업 | [ | | ]"). 가운데에 ○ 등이
      이미 있으면 checked(필수 항목에 미리 찍힌 표시)입니다.
    - 값 칸: 여는 칸 앞에 이름이 있음("▪ 1일 기준 :[ | | ]시간"). 닫는 칸의 단위를 함께 둡니다.
    """
    found: dict[tuple[int, int], dict] = {}
    for cell in cells:
        opening = _OPEN_BRACKET.match(cell["text"] or "")
        if not opening:
            continue
        middle = grid.get((cell["row"], cell["column"] + cell["column_span"]))
        if middle is None or middle["row"] != cell["row"]:
            continue
        close = grid.get((cell["row"], middle["column"] + middle["column_span"]))
        closing = _CLOSE_BRACKET.match(close["text"] or "") if close is not None else None
        mark = _clean(middle["text"])
        if closing is None or close["row"] != cell["row"] or (mark and not _CHECK_MARK.match(mark)):
            continue
        info = {"open": _key(cell), "close": _key(close), "name": "", "name_cell": None,
                "checkbox": not _clean(opening.group("name")), "checked": bool(mark), "unit": None}
        if info["checkbox"]:
            left = grid.get((cell["row"], cell["column"] - 1))
            name = _clean(left["text"]).strip(_BULLETS) if left is not None and left["row"] == cell["row"] else ""
            if not name or len(name) > _MAX_OPTION_CHARS or _OPEN_BRACKET.match(left["text"]):
                continue
            info["name"], info["name_cell"] = compact_label(name), _key(left)
        else:
            if mark:
                continue
            info["name"] = compact_label(_clean(opening.group("name")).strip(_BULLETS + ":："))
            unit = _UNIT_LEAD.match(_clean(closing.group("rest")))
            info["unit"] = unit.group(1) if unit else None
        found[_key(middle)] = info
    return found


def _cell_kinds(cells: list[Cell]) -> tuple[list[Cell], dict, dict, dict]:
    """칸 역할을 정합니다. (이름을 고친 칸 목록, grid, kinds, 대괄호 정보)

    대괄호 값 칸의 여는 칸은 이름만 남깁니다("▪ 1일 기준 :[" → "1일 기준").
    """
    grid = _grid(cells)
    kinds = {_key(c): classify_cell(c["text"]) for c in cells}
    brackets = _brackets(cells, grid)
    renamed: dict[tuple[int, int], str] = {}
    for middle, info in brackets.items():
        if kinds[info["close"]] != "inline":  # "]일 / ▪ 근무요일 : [  직접기입  ]"은 자기 빈칸이 있음
            kinds[info["close"]] = "note"
        if info["checkbox"]:
            kinds[info["open"]] = "note"
            kinds[info["name_cell"]] = "note"
            kinds[middle] = "note" if info["checked"] else "option"
        else:
            kinds[info["open"]] = "label"
            kinds[middle] = "blank"
            renamed[info["open"]] = info["name"]
    if renamed:
        cells = [dict(c, text=renamed[_key(c)]) if _key(c) in renamed else c for c in cells]
        grid = _grid(cells)
    _mark_hint_cells(cells, grid, kinds)
    return cells, grid, kinds, brackets


def _split_unit(cell: Cell, grid, kinds) -> tuple[str | None, str] | None:
    """칸으로 나뉜 날짜·시간 줄("2026년 | 00 | 월 | 00 | 일 ~ 2026년 | …", "오전 | | 시 | | 분 ~")
    에서 이 칸의 (앞 이름, 단위). 단위는 칸 오른쪽 글자입니다. 해당 없으면 None.

    앞 이름: 왼쪽의 의미 있는 글자("오전", "오후"). 없고 줄에 "~"가 있으면 "시작"/"종료".
    """
    def right_unit(c: Cell):
        right = grid.get((c["row"], c["column"] + c["column_span"]))
        if right is None or right["row"] != c["row"] or kinds[_key(right)] not in ("label", "note"):
            return None
        return _UNIT_LEAD.match(_clean(right["text"]))

    unit = right_unit(cell)
    if unit is None:
        return None
    row = sorted({_key(c): c for c in grid.values() if c["row"] == cell["row"]}.values(),
                 key=lambda c: c["column"])
    left = grid.get((cell["row"], cell["column"] - 1))
    left_fragment = (left is not None and kinds[_key(left)] == "label"
                     and _UNIT_FRAGMENT.match(_clean(left["text"])))
    unit_cells = [c for c in row if kinds[_key(c)] in ("blank", "placeholder") and right_unit(c)]
    if not left_fragment and len(unit_cells) < 2:
        return None  # "기간 | (빈칸) | 개월"처럼 단위 칸 하나는 그대로 둡니다.
    labels = [c for c in row if kinds[_key(c)] == "label"]
    prefix, after_tilde = None, False
    for other in reversed([c for c in labels if c["column"] < cell["column"]]):
        text = _clean(other["text"])
        if _UNIT_FRAGMENT.match(text):
            after_tilde = after_tilde or bool(re.search("[~∼]", text))
            continue
        if other is not labels[0]:
            prefix = compact_label(text.strip(_BULLETS))
        break
    if prefix is None and any(re.search("[~∼]", _clean(c["text"])) for c in labels):
        prefix = "종료" if after_tilde else "시작"
    return prefix, unit.group(1)


def cell_context(cells: list[Cell], row: int, column: int,
                 title: str | list[str] | None = None) -> list[str]:
    """표 안의 한 칸이 놓인 자리의 이름 경로. 칸 속 표(중첩 표)의 상위 경로로 씁니다."""
    cells, grid, kinds, _ = _cell_kinds(cells)
    cell = grid.get((row, column))
    if cell is None:
        return _heading_path(title)
    return list(dict.fromkeys([*_heading_path(title), *_cell_path(cell, grid, kinds)]))


def find_slots(cells: list[Cell], title: str | list[str] | None = None,
               skip: set[tuple[int, int]] | frozenset = frozenset()) -> list[Slot]:
    """표의 입력 자리와 그 이름 경로를 찾습니다.

    title은 표 바로 위 제목 문단(글자) 또는 이미 정해진 상위 경로(목록)입니다.
    skip은 자리로 보지 않을 칸(속에 다른 표가 든 칸 등)의 (행, 열)입니다.
    """
    cells, grid, kinds, brackets = _cell_kinds(cells)
    # "□ | 동의함 | □ | 동의하지 않음"처럼 상자만 있는 칸은 오른쪽 칸 글자가 선택지 이름입니다.
    # 그 이름 칸은 다른 자리의 머리글로 쓰지 않습니다.
    # "동의함 | □ | 동의하지 않음 | □"처럼 이름이 왼쪽에 있는 줄도 있습니다. 줄마다 모든 빈 상자에
    # 오른쪽 이름이 있으면 오른쪽, 아니면 모든 빈 상자에 왼쪽 이름이 있을 때 왼쪽을 씁니다.
    option_names: dict[tuple[int, int], str] = {}
    empty_boxes: dict[int, list[Cell]] = {}
    for cell in cells:
        if kinds[_key(cell)] == "option" and not _label_text(cell, "option"):
            empty_boxes.setdefault(cell["row"], []).append(cell)

    def neighbour_label(cell: Cell, side: int) -> Cell | None:
        column = cell["column"] + cell["column_span"] if side > 0 else cell["column"] - 1
        other = grid.get((cell["row"], column))
        return other if other is not None and kinds[_key(other)] == "label" else None

    for boxes in empty_boxes.values():
        for side in (1, -1):
            names = [neighbour_label(box, side) for box in boxes]
            if all(names):
                for box, name in zip(boxes, names):
                    option_names[_key(box)] = _label_text(name, "label")
                    kinds[_key(name)] = "note"
                break
    # "대기업 | [ | | ]" 선택 칸의 이름은 "[" 왼쪽 칸입니다.
    bracket_parts: set[tuple[int, int]] = set()
    for middle, info in brackets.items():
        bracket_parts.update({middle, info["open"], info["close"]})
        if info["checkbox"]:
            bracket_parts.add(info["name_cell"])
            option_names[middle] = info["name"]
    heading = _heading_path(title)
    slots: list[Slot] = []
    option_groups: dict[tuple[str, ...], Slot] = {}

    def add(cell: Cell, kind: CellKind, path: list[str], blank_index: int | None = None) -> None:
        slots.append({
            "row": cell["row"], "column": cell["column"], "kind": kind, "label": "",
            "label_path": path,
            "options": choice_options(cell["text"]) if kind == "choice" else [],
            "cells": [[cell["row"], cell["column"]]],
            "text": _clean(cell["text"]),
            "blank_index": blank_index,
            "cell_options": None,
            "unit": None,
        })

    for cell in sorted(cells, key=lambda c: (c["row"], c["column"])):
        kind = kinds[_key(cell)]
        if kind in ("label", "note") or _key(cell) in skip:
            continue
        left = grid.get((cell["row"], cell["column"] - 1))
        if kind == "blank" and left is not None and kinds[_key(left)] == "option":
            continue  # 선택지 줄 끝의 남는 빈 칸
        above = grid.get((cell["row"] - 1, cell["column"]))
        if kind == "blank" and _key(cell) not in bracket_parts and above is not None and _key(above) in bracket_parts:
            continue  # 대괄호 선택 칸 줄 아래의 장식용 빈 칸
        right = grid.get((cell["row"], cell["column"] + cell["column_span"]))
        if (
            kind == "blank" and left is not None and right is not None
            and _FORM_NUMBER.fullmatch(re.sub(r"\s+", "", _clean(left["text"])))
            and _clean(right["text"])
            and len({_key(c) for c in cells if c["row"] == cell["row"]}) == 3
            and len({c["row"] for c in cells}) == 1
        ):
            continue
        path = [*heading, *_cell_path(cell, grid, kinds)]
        if kind == "placeholder" and _PHONE_PREFIX.match(cell["text"] or ""):
            path.append("전화번호")
        unit = None
        bracket = brackets.get(_key(cell))
        split = _split_unit(cell, grid, kinds) if kind in ("blank", "placeholder") and not bracket else None
        if bracket and not bracket["checkbox"]:
            # 값 칸("1일 기준 :[ | | ]시간"): 이름 뒤에 단위를 붙입니다("1일 기준 (시간)").
            unit = bracket["unit"]
            if unit:
                named = f"{bracket['name']} ({unit})"
                path = [named if p == bracket["name"] else p for p in path]
                if named not in path:
                    path.append(named)
        elif bracket and _key(cell) in option_names:
            # 대괄호 선택 칸은 위 줄이 머리글만 있는 줄일 때만 열 머리글을 씁니다
            # ("구분 | 상장여부" 아래는 쓰고, "오전 | 시 | 분" 아래 요일 칸은 쓰지 않음).
            header = _header_above(cell, grid, kinds)
            if header and not all(kinds[_key(c)] in ("label", "note")
                                  for c in grid.values() if c["row"] == header[1]):
                path = [*heading, *_left_labels(cell, grid, kinds)]
        elif split:
            # 날짜·시간 조각 칸: 왼쪽 조각 글자("2026년", "월") 대신 오른쪽 단위로 이름을 붙입니다.
            prefix, unit = split
            path = [p for i, p in enumerate(path) if i < len(heading) or not _UNIT_FRAGMENT.match(p)]
            path += [part for part in (prefix, unit) if part]
        path = list(dict.fromkeys(p for p in path if p))
        if kind == "option":
            # 같은 머리글 아래 흩어진 선택지 칸들을 선택 자리 하나로 묶습니다.
            group_key = tuple(path)
            group = option_groups.get(group_key)
            if group is None:
                group = {"row": cell["row"], "column": cell["column"], "kind": "choice",
                         "label": "", "label_path": path, "options": [], "cells": [],
                         "text": "", "blank_index": None, "cell_options": [], "unit": None}
                option_groups[group_key] = group
                slots.append(group)
            name = option_names.get(_key(cell)) or _label_text(cell, kind)
            if not name:
                continue
            group["options"].append(name)
            group["cell_options"].append(name)
            group["cells"].append([cell["row"], cell["column"]])
            continue
        if kind == "inline":
            # 빈칸마다 자리 하나("국내 매출 (%)", "주요고객")
            # 뒤쪽 빈칸은 첫 빈칸의 이름 아래에 둡니다("해외 매출 > 주요고객").
            names = inline_blank_labels(cell["text"])
            first = re.sub(r"\s*\([^()]*\)$", "", names[0]) if names else ""
            # 괄호 속 하위 빈칸("(주요고객 :   )")만 첫 빈칸 이름 아래에 둡니다.
            nested = [m.group().rstrip().endswith((")", "）")) and m.group()[0] in ":："
                      for m in _INLINE_BLANK.finditer(cell["text"])]
            for index, name in enumerate(names):
                prefix = [first] if index and nested[index] and first and first != name else []
                add(cell, kind, list(dict.fromkeys([*path, *prefix, name])), index)
            continue
        if len(path) <= len(heading):
            continue  # 이름을 붙일 수 없는 자리(장식용 빈 칸 등)
        if kind == "blank" and _ATTACHMENT_AREA.search(path[-1]):
            continue  # "통장사본", "사업장 사진" 아래 빈 칸은 사진·사본을 붙이는 자리입니다.
        if any(re.search(r"작성\s*요령|삭제할\s*것", part) for part in path[len(heading):]):
            continue  # "작성요령(제출시 삭제할 것)" 같은 안내 칸
        add(cell, kind, path)
        slots[-1]["unit"] = unit
    # 선택지가 하나도 없는 선택 자리는 뺍니다.
    slots = [slot for slot in slots if slot["kind"] != "choice" or slot["options"]]
    for slot in slots:
        if slot["kind"] == "choice" and len(slot["label_path"]) <= len(heading):
            # 머리글이 없는 선택 줄은 선택지로 이름을 붙입니다("동의함 / 동의하지 않음").
            slot["label_path"] = [*slot["label_path"], " / ".join(slot["options"])]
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
