"""Blank, labelled HWPX body fields omitted from a draft's stored table sections."""
import hashlib
import re
from uuid import uuid5

from sqlalchemy import select

from app.models import DraftSection, DocumentVersion
from app.services.llm.contracts import ToolFailure
from app.services.notice_store import storage_path
from .uploaded_hwpx import HP, Package, cell_geometry, cell_groups, groups, nearest, value_window


EMPTY_DATE = r"년\s+월\s+일"


def preceding_row_heading(paragraph):
    cell = nearest(paragraph, "tc")
    row = nearest(paragraph, "tr")
    previous = row.getprevious() if row is not None else None
    if cell is None or previous is None or previous.tag != f"{{{HP}}}tr":
        return ""
    above = previous.findall(f"{{{HP}}}tc")
    if len(above) != 1:
        return ""
    here, header = cell_geometry(cell), cell_geometry(above[0])
    if not here or not header:
        return ""
    row, col, _, width = here
    upper_row, upper_col, height, upper_width = header
    if upper_row + height != row or upper_col != col or upper_width != width:
        return ""
    lines = [g.text.strip() for g in cell_groups(above[0]) if g.text.strip()]
    return lines[0] if len(lines) == 1 and len(lines[0]) <= 250 else ""


def inline_slots(package):
    for path, root in package.sections:
        tree = root.getroottree()
        for paragraph in root.iter(f"{{{HP}}}p"):
            runs = groups(paragraph)
            if len(runs) != 1:
                continue
            group = runs[0]
            # Only a standalone empty date format qualifies. Preserve the
            # paragraph's alignment padding and leave dates in prose alone.
            date = re.fullmatch(rf"\s*({EMPTY_DATE})\s*", group.text)
            if date:
                heading = preceding_row_heading(paragraph)
                label = f"{heading} > 년 월 일" if heading else "년 월 일"
                yield (path, tree.getelementpath(paragraph), label), (group, date.start(1), date.end(1), "")
                continue
            match = re.fullmatch(r"\s*([^:\n：]{1,300}?)\s*[:：]([^\n]*)", group.text)
            if not match:
                continue
            try:
                start, end, old, suffix = value_window(group.text, match.start(2))
            except ToolFailure:
                continue
            if end > start and (not old or re.fullmatch(EMPTY_DATE, old)):
                label = match[1].strip()
                if label:
                    yield (path, tree.getelementpath(paragraph), label), (group, start, end, suffix)


def template_inline_sections(db, draft, context):
    from .files import _draft_template

    form = db.get(DocumentVersion, draft.form_version_id) if draft.form_version_id else None
    if not form or not form.storage_key.lower().endswith(".hwpx"):
        return []
    _draft_template(db, draft, context)
    raw = storage_path(form.storage_key).read_bytes()
    if hashlib.sha256(raw).hexdigest() != form.sha256:
        raise ToolFailure("revision_conflict", "신청서 양식이 저장된 버전과 다릅니다.")
    positions = dict(db.execute(select(DraftSection.field_key, DraftSection.position).where(
        DraftSection.draft_id == draft.id)).all())
    next_position = max(positions.values(), default=-1) + 1
    sections = []
    for (path, paragraph_path, label), _ in inline_slots(Package(raw)):
        key = f"hwpx_inline:{uuid5(draft.form_version_id, path + '/' + paragraph_path)}"
        if key not in positions:
            positions[key] = next_position
            next_position += 1
        target = dict(kind="hwpx_inline", section_path=path, paragraph_path=paragraph_path, label=label)
        sections.append(DraftSection(id=uuid5(draft.id, key), draft_id=draft.id, field_key=key,
            field_label=label, position=positions[key],
            content="", status="needs_input", revision=1, missing_information=[],
            writing_rules={"draft_validation": {"original_fill_target": target}}))
    return sections


def fill_inline_sections(content, sections):
    package = Package(content)
    slots = dict(inline_slots(package))
    changed = set()
    for section in sections:
        target = section["fill_target"]
        key = target["section_path"], target["paragraph_path"], target["label"]
        slot = slots.pop(key, None)
        if not slot:
            raise ToolFailure("revision_conflict", "본문의 항목명과 입력 위치를 다시 확인해 주세요.")
        value = section["content"]
        if value:
            group, start, end, suffix = slot
            group.replace(start, end, value + suffix)
            changed.add(key[0])
    return package.save(changed) if changed else content
