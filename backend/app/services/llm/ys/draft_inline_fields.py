"""Discover editable form positions omitted from the stored draft sections."""
import hashlib
from pathlib import PurePosixPath
import re
from uuid import uuid5

import pymupdf as pdf
from sqlalchemy import select

from app.models import DraftSection, DocumentVersion
from app.services.llm.contracts import ToolFailure
from app.services.notice_store import storage_path
from .date_fields import DATE_HINTS, DATE_LINE
from .uploaded_hwp import edit_hwp
from .uploaded_hwpx import HP, Package, cell_geometry, cell_groups, groups, nearest, value_window
from .uploaded_pdf import pdf_date_fields, replace_pdf
from .uploaded_schemas import ReplaceUploadedTextInput


EMPTY_DATE = r"년\s+월\s+일"
_GUIDED_VALUE = re.compile(
    r"[^\n]{1,160}(?:에\s*(?:맞추어|맞춰|따라)|기준으로|\s(?:방안|계획|내용))\s*(?:작성|입력|기재)[.]?"
)


def table_guide_targets(raw, suffix):
    """Find adjacent label and guidance cells, including rows under merged headings."""
    from app.services.llm.ljh.doc_draft_hancom import native_form_tables
    from app.services.llm.ljh.form_slots import classify_cell

    for table in native_form_tables(raw, suffix)[0]:
        structure = table["structure"]
        editable = {tuple(rc) for rc in structure["editable_cells"]}
        rows = {}
        for cell in structure["cells"]:
            for row in range(cell["row"], cell["row"] + cell["row_span"]):
                rows.setdefault(row, []).append(cell)
        for row, cells in rows.items():
            if len(cells) < 2:
                continue
            *parents, label_cell, value_cell = sorted(cells, key=lambda cell: cell["column"])
            if any(c["row_span"] == 1 or classify_cell(c["text"]) != "label" for c in parents):
                continue
            label, guidance = label_cell["text"].strip(), value_cell["text"]
            column = value_cell["column"]
            if (label_cell["column"] + label_cell["column_span"] != column
                    or value_cell["row_span"] != 1 or label_cell["row_span"] != 1
                    or (row, column) not in editable or not _GUIDED_VALUE.fullmatch(guidance.strip())
                    or not label or len(label) > 80 or "\n" in label or classify_cell(label) != "label"):
                continue
            section, index = table["section_index"], table["table_index"]
            path = [structure.get("title"), *(c["text"].strip() for c in parents), label]
            yield f"{section}/{index}/{row}/{column}", dict(
                kind="table_cell", slot_kind="placeholder", label=" > ".join(filter(None, path)),
                row=row, column=column, cells=[dict(row=row, column=column, text=guidance)],
                source_locator=dict(section_index=section, table_index_in_section=index))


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
            cell = nearest(paragraph, "tc")
            if cell is not None and cell.get("protect") == "1":
                continue
            date = DATE_LINE.fullmatch(group.text)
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


def template_targets(raw, suffix):
    if suffix == ".hwpx":
        for (path, paragraph_path, label), (group, start, end, _) in inline_slots(Package(raw)):
            target = dict(kind="hwpx_inline", section_path=path, paragraph_path=paragraph_path, label=label)
            old = group.text[start:end].strip()
            if DATE_LINE.fullmatch(old):
                target["original_text"] = old
            yield path + "/" + paragraph_path, target
    elif suffix == ".pdf":
        with pdf.open(stream=raw, filetype="pdf") as document:
            if document.is_encrypted or document.get_sigflags() > 0:
                return
            for field in pdf_date_fields(document):
                rect = list(field["rect"])
                yield f"{field['page_number']}/{rect}", {**field, "rect": rect,
                          "kind": "pdf_date", "label": "년 월 일"}
    elif suffix == ".hwp":
        args = ReplaceUploadedTextInput(filename="form.hwp", field_hint="년월일", replacement_text="년 월 일")
        for field in edit_hwp(raw, args, inspect_dates=True)[3]:
            yield str(field["path"]), dict(**field, kind="hwp_date", label="년 월 일")


def template_inline_sections(db, draft, context, field_query=None):
    from .files import _draft_template

    form = db.get(DocumentVersion, draft.form_version_id) if draft.form_version_id else None
    suffix = PurePosixPath(form.storage_key).suffix.lower() if form else ""
    if suffix not in {".hwpx", ".pdf", ".hwp"}:
        return []
    include_dates = not field_query or field_query.endswith(tuple(DATE_HINTS))
    if suffix == ".pdf" and not include_dates:
        return []
    _draft_template(db, draft, context)
    raw = storage_path(form.storage_key).read_bytes()
    if hashlib.sha256(raw).hexdigest() != form.sha256:
        raise ToolFailure("revision_conflict", "신청서 양식이 저장된 버전과 다릅니다.")
    saved = db.execute(select(DraftSection.field_key, DraftSection.position, DraftSection.writing_rules).where(
        DraftSection.draft_id == draft.id)).all()
    positions = {key: pos for key, pos, _ in saved}
    occupied = set()
    for key, _, rules in saved:
        validation = (rules or {}).get("draft_validation") or {}
        target = validation.get("original_fill_target") or validation.get("fill_target") or {}
        if target.get("kind") == "table_cell" and not key.startswith("hancom_guide:"):
            locator = target.get("source_locator") or {}
            occupied.add((locator.get("section_index"), locator.get("table_index_in_section"),
                          target.get("row"), target.get("column")))
    next_position = max(positions.values(), default=-1) + 1
    sections = []
    targets = list(template_targets(raw, suffix)) if include_dates or suffix == ".hwpx" else []
    if suffix in {".hwp", ".hwpx"} and not (field_query and include_dates):
        targets.extend(table_guide_targets(raw, suffix))
    for address, target in targets:
        kind = target["kind"]
        if kind == "table_cell":
            locator = target["source_locator"]
            if (locator["section_index"], locator["table_index_in_section"], target["row"], target["column"]) in occupied:
                continue
            kind = "hancom_guide"
        key = f"{kind}:{uuid5(draft.form_version_id, address)}"
        if key not in positions:
            positions[key] = next_position
            next_position += 1
        old = target.get("original_text", "")
        content = old if re.search(r"[0-9]", old) else ""
        sections.append(DraftSection(id=uuid5(draft.id, key), draft_id=draft.id, field_key=key,
            field_label=target["label"], position=positions[key],
            content=content, status="needs_input", revision=1, missing_information=[],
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
        group, start, end, suffix = slot
        if "original_text" in target and group.text[start:end].strip() != target["original_text"]:
            raise ToolFailure("revision_conflict", "초안의 날짜 입력 위치가 변경되었습니다.")
        value = section["content"]
        if not value and re.search(r"[0-9]", target.get("original_text", "")):
            value = "년 월 일"
        if value:
            group.replace(start, end, value + suffix)
            changed.add(key[0])
    return package.save(changed) if changed else content


def fill_date_sections(content, sections, suffix):
    for section in sections:
        target, value = section["fill_target"], section["content"]
        if not value:
            # Rendering starts from the original form. Restore the printed marker.
            value = re.sub(r"[0-9]+", "", target["original_text"]).strip()
        if suffix == ".hwp":
            args = ReplaceUploadedTextInput(filename="form.hwp", field_hint="년월일", replacement_text=value)
            edited = edit_hwp(content, args, selected_dates=[target])[0]
        else:
            page = target["page_number"]
            rect = pdf.Rect(target["rect"])
            with pdf.open(stream=content, filetype="pdf") as document:
                if not any(f["original_text"] == target["original_text"] and f["rect"] == rect
                           for f in pdf_date_fields(document, page)):
                    raise ToolFailure("revision_conflict", "PDF 날짜 입력 위치가 달라졌습니다.")
            args = ReplaceUploadedTextInput(filename="form.pdf", original_text=target["original_text"],
                                            replacement_text=value, page_number=page)
            edited = replace_pdf(content, args, target_rectangles={page: [rect]})[0]
        if edited is not None:
            content = edited
    return content
