"""초안의 근거 충돌과 사업비 관계를 모델 호출 없이 검사합니다."""
import re
from decimal import Decimal, InvalidOperation


def conflicting_values(candidates):
    """정규화 키별 값과 근거 위치를 보존합니다. 중복 근거는 충돌이 아닙니다."""
    grouped = {}
    for key, value, source in candidates:
        entry = grouped.setdefault(key, {'value': value, 'sources': []})
        if source not in entry['sources']:
            entry['sources'].append(source)
    return list(grouped.values()) if len(grouped) > 1 else []


def budget_relation_errors(values):
    """같은 범위·단위로 확정한 금액만 받아 합계 관계를 검사합니다."""
    errors = []
    for total, parts in (('total', ('support', 'private')), ('private', ('cash', 'inkind'))):
        if not all(key in values for key in (total, *parts)):
            continue
        try:
            expected = sum(Decimal(str(values[key]).replace(',', '')) for key in parts)
            actual = Decimal(str(values[total]).replace(',', ''))
        except InvalidOperation:
            continue
        if actual != expected:
            errors.append((total, parts))
    return errors


def validate_budget_sections(sections):
    """같은 표·단위의 사업비 항목을 묶고 불일치한 합계만 반영에서 제외합니다."""
    import re
    groups = {}
    for section in sections:
        label = section['field_label']
        if '사업비' not in label or section.get('verification_status') != 'passed':
            continue
        unit = next((u for u in ('백만원', '천원', '원') if u in label), None)
        if unit is None or not re.fullmatch(r'[\d,]+', section.get('content', '').strip()):
            continue
        key = ('total' if '총사업비' in label else 'cash' if '현금' in label else 'inkind' if '현물' in label
               else 'private' if '총액' in label and '부담' in label else 'support' if '지원' in label else None)
        if key is None:
            continue
        target = section.get('original_fill_target') or section.get('fill_target') or {}
        locator = target.get('source_locator') or {}
        # docx는 table_index, 한글은 (구역, 구역 안 표 번호)로 표를 구분합니다.
        table = (locator.get('table_index') if locator.get('table_index') is not None
                 else (locator.get('section_index'), locator.get('table_index_in_section'))
                 if locator.get('table_index_in_section') is not None else None)
        if table is None:
            continue
        groups.setdefault((table, unit), {}).setdefault(key, []).append(section)
    for group in groups.values():
        # 반복 표제나 기관별 소계가 중복되면 자동 합산하지 않습니다.
        values = {key: items[0]['content'] for key, items in group.items() if len(items) == 1}
        for total, parts in budget_relation_errors(values):
            section = group[total][0]
            message = f"{section['field_label']}: 사업비 구성항목의 합계와 일치하지 않습니다."
            section.update(verification_status='conflict', fill_target=None, status='needs_input')
            section['missing_information'].append(message)
            section['review_items'].append({'category': 'evidence', 'message': message})


def block_repeated_sibling_values(sections: list[dict]) -> None:
    """번호만 다른 반복 칸("이체증 1 > 지급급여", "이체증 3 > 지급급여")에 같은 값이 들어가면
    어느 번호의 값인지 확인할 수 없으므로 파일에 넣지 않고 확인 필요로 남깁니다."""
    groups: dict[tuple, list[dict]] = {}
    for section in sections:
        target = section.get("fill_target") or section.get("original_fill_target") or {}
        content = (section.get("content") or "").strip()
        parts = [p.strip() for p in section["field_label"].split(">")]
        if not content or target.get("slot_kind") == "choice" or len(parts) < 2:
            continue
        if not re.search(r"\d", parts[-2]):
            continue
        key = (re.sub(r"\d+", "#", parts[-2]), parts[-1], re.sub(r"\s+", "", content))
        groups.setdefault(key, []).append(section)
    def hold(section: dict, message: str) -> None:
        section.update(verification_status="failed", fill_target=None,
                       allow_unverified=False, status="needs_input")
        section.setdefault("missing_information", []).append(message)
        section.setdefault("review_items", []).append({"category": "evidence", "message": message})

    for items in groups.values():
        if len({item["field_label"] for item in items}) < 2:
            continue
        for section in items:
            hold(section, f"{section['field_label']}: 번호가 다른 칸에 같은 값이 들어가 "
                          "어느 항목의 값인지 확인하지 못했습니다. 직접 확인해 주세요.")

    # 줄마다 반복되는 칸("사업의 종류(업태)", "사업의 종류(업태) 2", … 4): 첫 줄과 같은 값을
    # 다음 줄에 또 쓴 것은 같은 값을 복사한 것이므로 첫 줄만 남깁니다.
    rows: dict[tuple, list[tuple[int, dict]]] = {}
    for section in sections:
        target = section.get("fill_target") or {}
        content = (section.get("content") or "").strip()
        parts = [p.strip() for p in section["field_label"].split(">")]
        if not content or not target or target.get("slot_kind") == "choice":
            continue
        numbered = re.fullmatch(r"(.*\S)\s+(\d+)", parts[-1])
        name, number = (numbered.group(1), int(numbered.group(2))) if numbered else (parts[-1], 1)
        key = (tuple(parts[:-1]), name, re.sub(r"\s+", "", content))
        rows.setdefault(key, []).append((number, section))
    for items in rows.values():
        if len({number for number, _ in items}) < 2:
            continue
        first = min(number for number, _ in items)
        for number, section in items:
            if number != first:
                hold(section, f"{section['field_label']}: 앞 줄과 같은 값이라 비워 두었습니다. "
                              "줄마다 다른 값이 있으면 직접 입력해 주세요.")
