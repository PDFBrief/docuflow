"""Resolve editable tables against the ordered extraction of the draft's own template."""
import re
from collections import defaultdict

from sqlalchemy import select

from app.models import DocumentBlock, NativeFormBlock
from app.services.llm.ljh.form_slots import pick_title


def table_grid(data):
    # Native HWP extraction marks merged cells; the page extraction leaves them empty.
    rows = (data or {}).get("rows") or []
    return tuple(tuple("" if cell == "[병합 셀]" else "".join(str(cell or "").split())
                       for cell in row) for row in rows)


def table_headings(blocks):
    titles, grids = {}, defaultdict(list)
    preceding = []
    page = None
    for block in blocks:
        if block.page_number != page:
            preceding.clear()
            page = block.page_number
        if block.block_type == "table":
            title = pick_title(preceding)
            if title:
                titles[block.block_index] = title
            grid = table_grid(block.table_data)
            if grid and any(any(row) for row in grid):
                grids[grid].append(block.block_index)
            preceding.clear()
        elif block.content:
            # A section title may end in a parenthesized writing instruction.
            title = re.sub(r"\s*[(（][^()（）]*(?:작성|기재|이내)[^()（）]*[)）]\s*$", "", block.content).strip()
            if title and not re.fullmatch(r"[-–]?\s*\d+\s*[-–]?", title):
                preceding.append(title)
    return titles, grids


def resolve_source_headings(db, draft, context, sections):
    """Use detached display labels; edits still target the original section IDs and revisions."""
    from .files import _draft_template

    targets = []
    for section in sections:
        validation = (section.writing_rules or {}).get("draft_validation") or {}
        target = validation.get("original_fill_target") or validation.get("fill_target") or {}
        if target.get("kind") == "table_cell":
            targets.append((section, target))
    if not targets or not draft.form_version_id:
        return
    form = _draft_template(db, draft, context)
    blocks = db.scalars(select(DocumentBlock).where(DocumentBlock.version_id == form.id)
                        .order_by(DocumentBlock.block_index))
    titles, grids = table_headings(blocks)
    if not titles:
        return
    native = {}
    if any("table_index_in_section" in (target.get("source_locator") or {}) for _, target in targets):
        native_grids = defaultdict(list)
        for block in db.scalars(select(NativeFormBlock).where(NativeFormBlock.version_id == form.id)):
            native_grids[table_grid(block.table_data)].append((block.section_index, block.table_index))
        for grid, locations in native_grids.items():
            indexes = grids.get(grid, [])
            if len(locations) == len(indexes) == 1:
                native[locations[0]] = indexes[0]
    for section, target in targets:
        locator = target.get("source_locator") or {}
        index = target.get("block_index")
        if "table_index_in_section" in locator:
            index = native.get((locator.get("section_index"), locator["table_index_in_section"]))
        title = titles.get(index)
        if not title:
            continue
        path = section.field_label.split(" > ")
        if len(path) > 1 and path[0] in titles.values():
            path = path[1:]
        if path[0] != title:
            path.insert(0, title)
        label = " > ".join(path)
        if label != section.field_label:
            db.expunge(section)
            section.field_label = label
