"""Deterministic raw-text paragraph construction, shared by preview and production.

Offsets are zero-based Python character offsets, end-exclusive. Existing block
order is retained. OCR/layout quality and semantic heading recognition are not
inferred; uncertain structure stays flagged.
"""

import re

CHUNKING_VERSION = "source-context-v3"

# Numbered labels are boundaries only at line starts, never sentence endings.
ITEM = re.compile(
    r"^\s*(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩIVX]+-\d+[.]|\d+(?:-\d+)*[.)」]|[①-⑳□○●▪■]|[-•]\s|제\d+조(?:\s|[（(]))"
)
SENTENCE = re.compile(r"[!?。！？](?=\s|$)|(?<![0-9A-Za-zⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ])[.](?=\s|$)")

# These detect visible formatting, not the subject or meaning of a paragraph.
SECTION = re.compile(
    r"^(?:[가-하][.、]?\s+|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+[.]\s+|\d{1,2}[.]?\s+|[□■❍]\s*)\S"
)


def _contexts(source, spans, blocks, size):
    by_id = {str(b["id"]): b for b in blocks}
    headings, tables, warnings = [], {}, []
    for span in spans:
        block = by_id[span["block_id"]]
        text = source[span["start"] : span["end"]]
        if span["block_type"] == "table":
            rows = (block.get("table_data") or {}).get("rows", [])
            serialized = [
                " | ".join("" if c is None else str(c) for c in row) for row in rows
            ]
            header = None
            # Explicit column enumerators give evidence stronger than "first row".
            # Do not guess headers for merged forms or numeric data rows.
            if "\n".join(serialized) == text:
                offset = span["start"]
                for row, raw in zip(rows[:12], serialized[:12]):
                    cells = [
                        str(c).strip() for c in row if c is not None and str(c).strip()
                    ]
                    numbered = [c for c in cells if re.match(r"^[①-⑳]", c)]
                    if len(numbered) >= 3 and len(numbered) >= len(cells) / 2:
                        header = {
                            "text": raw,
                            "start": offset,
                            "end": offset + len(raw),
                            "block_id": span["block_id"],
                            "evidence": "enumerated_columns",
                        }
                        break
                    offset += len(raw) + 1
            tables[span["block_id"]] = header
            if header is None:
                warnings.append(
                    {"block_id": span["block_id"], "reason": "table_header_unresolved"}
                )
            continue
        for match in re.finditer(r"(?m)^.+", text):
            line = match.group().strip()
            if not line or len(line) > 100 or re.search(r"[?？.!。]$", line):
                continue
            explicit = span["block_type"] == "heading"
            marked = bool(SECTION.match(line))
            bbox = (block.get("source_locator") or {}).get("bbox")
            # Large PDF text can be evidence; body text in current samples is ~11pt.
            large = bool(
                bbox
                and len(bbox) == 4
                and bbox[3] - bbox[1] >= 19
                and len(text.splitlines()) == 1
            )
            if explicit or marked or large:
                headings.append(
                    {
                        "text": match.group(),
                        "start": span["start"] + match.start(),
                        "end": span["start"] + match.end(),
                        "block_id": span["block_id"],
                        "evidence": (
                            "heading_type"
                            if explicit
                            else "marker" if marked else "large_text"
                        ),
                        "level": (
                            3
                            if line.startswith("❍")
                            else 2 if re.match(r"^[가-하][.、]?\s", line) else 1
                        ),
                    }
                )
    return headings, tables, warnings


def _units(source, spans, blocks, size, headings=()):
    """Reconstruct item continuations; preserve table rows from structured data."""
    cuts = {0: "page_start", len(source): "page_end"}
    table_ranges = []
    by_id = {str(b["id"]): b for b in blocks}
    for span in spans:
        start, end = span["start"], span["end"]
        block = by_id[span["block_id"]]
        text = source[start:end]
        if span["block_type"] == "table":
            cuts[start] = "table_start"
            after = end + (end < len(source))
            cuts[after] = "table_end"
            table_ranges.append((start, after, span["block_id"]))
            rows = (block.get("table_data") or {}).get("rows", [])
            serialized = [
                " | ".join("" if c is None else str(c) for c in row) for row in rows
            ]
            if serialized and "\n".join(serialized) == text:
                position = start
                for row in serialized[:-1]:
                    position += len(row) + 1
                    cuts[position] = "table_row"
            else:
                # Unknown table structure: keep the block intact unless oversized.
                cuts[start] = "table_structure_unknown"
            continue
        if span["block_type"] == "heading":
            cuts[start] = "heading"
        for match in re.finditer(r"(?m)^.+", text):
            if ITEM.match(match.group()):
                cuts[start + match.start()] = "item_start"
        for match in re.finditer(r"\n\s*\n", text):
            cuts[start + match.end()] = "blank_line"
        # Direct extraction without page/line locators already carries paragraph blocks.
        path = (block.get("source_locator") or {}).get("paragraph_path") or ""
        if "/line/" not in path and span["block_type"] != "image":
            cuts[start] = cuts.get(start, "stored_paragraph")
        # For PDF lines, a complete sentence ends a unit, while wrapped lines join.
        endings = list(SENTENCE.finditer(text.rstrip()))
        if endings and endings[-1].end() == len(text.rstrip()):
            cuts[end + (end < len(source))] = "sentence_end"
    for heading in headings:
        cuts[heading["start"]] = "section_start"
    positions = sorted(cuts)
    units = []
    for left, right in zip(positions, positions[1:]):
        segment = next((key for a, b, key in table_ranges if a <= left < b), "body")
        if segment == "body":
            previous = [h for h in headings if h["start"] <= left and h["level"] <= 2]
            segment = "body:" + str(previous[-1]["start"] if previous else -1)
        cursor = left
        while cursor < right:
            end = min(cursor + size, right)
            reason = cuts.get(end, "length_fallback")
            if end < right:
                # Within an oversized item/paragraph/row prefer sentence, then whitespace.
                candidates = [
                    cursor + m.end()
                    for m in SENTENCE.finditer(source[cursor:end])
                    if m.end() >= size * 0.4
                ]
                if not candidates:
                    candidates = [
                        cursor + m.end()
                        for m in re.finditer(r"\s+", source[cursor:end])
                        if m.end() >= size * 0.4
                    ]
                if candidates:
                    end = candidates[-1]
                    reason = "oversized_unit_sentence_or_space"
            units.append(
                {"start": cursor, "end": end, "segment": segment, "end_reason": reason}
            )
            cursor = end
    return units


def chunk_page(blocks, size=1000, overlap=150):
    """Pack complete units, overlap whole units, preserve exact source offsets.

    overlap is a target, not an exact length. It can be exceeded to retain one
    complete unit (up to half a chunk), or omitted when it would prevent progress.
    Tables never share a chunk with surrounding body text.
    """
    if not 0 <= overlap < size:
        raise ValueError("Require 0 <= overlap < size.")
    parts, spans = [], []
    offset = 0
    for block in sorted(blocks, key=lambda b: b["block_index"]):
        content = block["content"] or ""
        if not content.strip():
            continue
        if parts:
            offset += 1
        spans.append(
            {
                "block_id": str(block["id"]),
                "block_index": block["block_index"],
                "block_type": block["block_type"],
                "start": offset,
                "end": offset + len(content),
            }
        )
        parts.append(content)
        offset += len(content)
    source = "\n".join(parts)
    headings, tables, warnings = _contexts(source, spans, blocks, size)
    form_labels = []
    form_ids = set()
    by_id = {str(b["id"]): b for b in blocks}
    for span in spans:
        block = by_id[span["block_id"]]
        rows = (block.get("table_data") or {}).get("rows", [])
        if span["block_type"] != "table" or not rows or tables.get(span["block_id"]):
            continue
        serialized = [
            " | ".join("" if c is None else str(c) for c in row) for row in rows
        ]
        if "\n".join(serialized) != source[span["start"] : span["end"]]:
            continue
        # A conservative key/value shape candidate, not a semantic classification.
        pairs = [
            r
            for r in rows
            if len(r) == 2
            and str(r[0] or "").strip()
            and len(str(r[0])) <= 60
            and "\n" not in str(r[0])
            and not re.fullmatch(r"[\d\W]+", str(r[0]))
        ]
        if len(pairs) < len(rows) * 0.8:
            continue
        form_ids.add(span["block_id"])
        position = span["start"]
        for row, raw in zip(rows, serialized):
            if len(row) == 2 and row[0] and len(str(row[0])) <= 60:
                form_labels.append(
                    {
                        "text": str(row[0]),
                        "start": position,
                        "end": position + len(str(row[0])),
                        "row_end": position + len(raw) + 1,
                        "block_id": span["block_id"],
                        "evidence": "two_column_key_value_candidate",
                    }
                )
            position += len(raw) + 1

    def context_at(position, segment):
        active = []
        for heading in headings:
            if heading["start"] > position:
                break
            active = [h for h in active if h["level"] < heading["level"]]
            active.append(heading)
        header = tables.get(segment)
        label = next(
            (
                h
                for h in form_labels
                if h["block_id"] == segment and h["start"] <= position < h["row_end"]
            ),
            None,
        )
        candidates = active + ([header] if header else []) + ([label] if label else [])
        selected = []
        for item in candidates:
            # Preserve source text verbatim. Oversized context is flagged, never invented.
            if (
                sum(len(h["text"]) + 1 for h in selected) + len(item["text"]) + 1
                <= size // 2
            ):
                selected.append(item)
        return selected

    # Reserve context space before splitting; --size limits final embedding_text.
    reserve = min(
        size // 2,
        max(
            (
                sum(
                    len(h["text"]) + 1
                    for h in context_at(
                        span["start"],
                        span["block_id"] if span["block_type"] == "table" else "body",
                    )
                )
                for span in spans
            ),
            default=0,
        ),
    )
    payload_size = size - reserve
    units = _units(source, spans, blocks, payload_size, headings)
    heading_texts = {h["text"].strip() for h in headings}
    # Attach a standalone parent heading to the following body section.
    for index in range(len(units) - 2, -1, -1):
        unit, following = units[index : index + 2]
        lines = [
            line.strip()
            for line in source[unit["start"] : unit["end"]].splitlines()
            if line.strip()
        ]
        if (
            lines
            and all(line in heading_texts for line in lines)
            and unit["segment"].startswith("body:")
            and following["segment"].startswith("body:")
            and following["end"] - unit["start"] <= payload_size
        ):
            unit["segment"] = following["segment"]
    chunks, i = [], 0
    while i < len(units):
        j = i + 1
        while (
            j < len(units)
            and units[j]["segment"] == units[i]["segment"]
            and units[j]["end"] - units[i]["start"] <= payload_size
        ):
            j += 1
        start, end = units[i]["start"], units[j - 1]["end"]
        actual = max(0, chunks[-1]["end"] - start) if chunks else 0
        refs = []
        for span in spans:
            left, right = max(start, span["start"]), min(end, span["end"])
            if left < right:
                refs.append(
                    {
                        **span,
                        "source_start": left - span["start"],
                        "source_end": right - span["start"],
                    }
                )
        context = context_at(start, units[i]["segment"])
        # A context already contained in the raw chunk need not be duplicated.
        context = [h for h in context if not (start <= h["start"] and h["end"] <= end)]
        prefix = "".join(h["text"] + "\n" for h in context)
        # A new heading inside one multiline block may not be in reserve estimates.
        while len(prefix) + end - start > size and context:
            context.pop(0)
            prefix = "".join(h["text"] + "\n" for h in context)
        is_table = not units[i]["segment"].startswith("body:")
        flags = []
        if not context and not any(start <= h["start"] < end for h in headings):
            flags.append("section_title_unresolved")
        if is_table and tables.get(units[i]["segment"]) is None:
            flags.append("table_header_unresolved")
        chunks.append(
            {
                "chunk_index": len(chunks),
                "start": start,
                "end": end,
                "characters": end - start,
                "overlap_characters": actual,
                "overlap_text": source[start : start + actual],
                "content": source[start:end],
                "source_blocks": refs,
                "embedding_text": prefix + source[start:end],
                "embedding_characters": len(prefix) + end - start,
                "context_sources": context,
                "review_flags": flags,
                "kind": (
                    "form_candidate"
                    if units[i]["segment"] in form_ids
                    else "table" if is_table else "body"
                ),
                "unit_end_reasons": [u["end_reason"] for u in units[i:j]],
            }
        )
        if j == len(units):
            break
        next_i = j
        if overlap and units[j]["segment"] == units[i]["segment"]:
            candidates = [
                k
                for k in range(i + 1, j)
                if end - units[k]["start"] <= max(overlap, payload_size // 2)
                and units[j]["end"] - units[k]["start"] <= payload_size
            ]
            if candidates:
                next_i = min(
                    candidates, key=lambda k: abs(end - units[k]["start"] - overlap)
                )
        i = next_i
    rebuilt = "".join(c["content"][c["overlap_characters"] :] for c in chunks)
    if rebuilt != source:
        raise AssertionError("Source coverage failed.")
    return {
        "source_text": source,
        "source_blocks": spans,
        "chunks": chunks,
        "detected_headings": headings,
        "review_warnings": warnings,
        "empty_blocks_skipped": sum(not (b["content"] or "").strip() for b in blocks),
    }
