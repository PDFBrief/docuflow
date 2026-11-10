"""Read-only DB experiment: ordered page blocks -> overlapping raw-text chunks.

From project root:
  backend/.venv/Scripts/python.exe backend/scripts/preview_overlap_chunks.py --version-id UUID --page 32
  backend/.venv/Scripts/python.exe backend/scripts/preview_overlap_chunks.py --self-test

Sizes are CHARACTERS, not embedding-model tokens. Overlap is a whole-unit target.
No LLM, embedding, or DB writes. Empty image/OCR content cannot be chunked.
Outputs JSON and a human-readable Markdown report under backend/storage.
"""

import argparse
import json
from pathlib import Path
import re
import sys
from uuid import UUID

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))


from app.services.document_paragraph_chunking import chunk_page


def self_test():
    def block(i, content, kind="paragraph", **extra):
        return dict(id=str(i), block_index=i, block_type=kind, content=content, **extra)

    cases = [
        [],
        [block(0, "")],
        [block(0, "짧은 문장.")],
        [block(0, "가" * 3500)],
        [block(i, f"{i}. 질문과 이어지는 원문입니다.\n" * 20) for i in range(8)],
    ]
    for blocks in cases:
        for overlap in (0, 30, 99):
            result = chunk_page(blocks, 100, overlap)
            for previous, current in zip(result["chunks"], result["chunks"][1:]):
                assert current["start"] > previous["start"]
                count = current["overlap_characters"]
                assert current["overlap_text"] == (
                    previous["content"][-count:] if count else ""
                )
            assert all(c["characters"] <= 100 for c in result["chunks"])
    # PDF question labels must stay with their text; wrapped lines must stay together.
    questions = [
        block(i, value, source_locator={"paragraph_path": f"page/1/line/{i}"})
        for i, value in enumerate(
            [
                "Ⅰ-1. 첫 번째 질문인가요?",
                "Ⅰ-2. 연구책임자의 소속이 변경되면",
                "남은 금액을 이체할 수 있나요?",
                "Ⅰ-3. 세 번째 질문인가요?",
                "Ⅰ-4. 네 번째 질문인가요?",
            ]
        )
    ]
    result = chunk_page(questions, 65, 15)
    assert any("변경되면\n남은 금액" in c["content"] for c in result["chunks"])
    assert all(not re.search(r"Ⅰ-\d+[.]\s*$", c["content"]) for c in result["chunks"])
    assert all(re.match(r"Ⅰ-\d+[.]", c["content"]) for c in result["chunks"])
    # Cell newlines are not row boundaries. Body and table must stay separate.
    rows = [["제목", "값"], ["셀 안\n줄바꿈", "100"], ["두 번째 행", "200"]]
    table_text = "\n".join(" | ".join(r) for r in rows)
    result = chunk_page(
        [
            block(0, "앞 본문"),
            block(1, table_text, "table", table_data={"rows": rows}),
            block(2, "뒤 본문"),
        ],
        30,
        5,
    )
    assert all(
        len({b["block_type"] for b in c["source_blocks"]}) == 1
        for c in result["chunks"]
    )
    assert any("셀 안\n줄바꿈" in c["content"] for c in result["chunks"])
    print(
        "PASS: coverage, progress, size, whole-unit overlap, item labels, wrapped lines, table rows."
    )

    # Section names come from source ranges, and overlap must not cross sections.
    result = chunk_page(
        [
            block(0, "□ 지원 대상", "heading"),
            block(1, "지원 대상의 원문 설명입니다. " * 30),
            block(2, "□ 자격 요건", "heading"),
            block(3, "자격 요건의 원문 설명입니다. " * 30),
        ],
        180,
        25,
    )
    assert any(c["context_sources"] for c in result["chunks"])
    assert all(c["embedding_characters"] <= 180 for c in result["chunks"])
    for c in result["chunks"]:
        for h in c["context_sources"]:
            assert result["source_text"][h["start"] : h["end"]] == h["text"]
        if c["content"].startswith("□ 자격 요건"):
            assert c["overlap_characters"] == 0
    assert not chunk_page([block(0, "제목 없는 평범한 본문입니다.")])[
        "detected_headings"
    ]
    # An explicitly enumerated header must recur in subsequent table chunks.
    rows = [["①명칭", "②유형", "③금액"]] + [
        [f"항목{i}", "종류", str(i)] for i in range(30)
    ]
    result = chunk_page(
        [
            block(
                0,
                "\n".join(" | ".join(r) for r in rows),
                "table",
                table_data={"rows": rows},
            )
        ],
        150,
        25,
    )
    assert all("①명칭 | ②유형 | ③금액" in c["embedding_text"] for c in result["chunks"])
    assert all(c["embedding_characters"] <= 150 for c in result["chunks"])
    print(
        "PASS: source-backed section context, section isolation, repeated table headers, final size."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version-id", type=UUID)
    parser.add_argument("--page", type=int, help="Omit to preview every stored page.")
    parser.add_argument("--size", type=int, default=1000, help="Maximum characters.")
    parser.add_argument(
        "--overlap",
        type=int,
        default=150,
        help="Target overlap characters; whole-unit overlap may vary.",
    )
    parser.add_argument(
        "--output", type=Path, default=BACKEND / "storage/chunk-preview"
    )
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    if not args.version_id:
        parser.error("--version-id is required unless --self-test is used.")
    if not 0 <= args.overlap < args.size:
        parser.error("Require 0 <= overlap < size.")

    from sqlalchemy import create_engine, text
    from app.core.config import get_database_url

    engine = create_engine(get_database_url(), connect_args={"connect_timeout": 8})
    try:
        with engine.connect() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            rows = (
                connection.execute(
                    text("""
                SELECT id, block_index, block_type, page_number, content, source_locator, table_data
                FROM document_blocks WHERE version_id=:version
                ORDER BY block_index
            """),
                    {"version": args.version_id},
                )
                .mappings()
                .all()
            )
    finally:
        engine.dispose()
    pages = {}
    for row in rows:
        if args.page is None or row["page_number"] == args.page:
            pages.setdefault(row["page_number"], []).append(dict(row))
    if not pages:
        parser.error("No matching stored blocks.")
    results = []
    for page, blocks in pages.items():
        result = chunk_page(blocks, args.size, args.overlap)
        results.append({"page_number": page, **result})
    report = {
        "version_id": str(args.version_id),
        "size_characters": args.size,
        "overlap_target_characters": args.overlap,
        "algorithm": "source-context-v3",
        "notes": [
            "No summaries, embeddings, or DB writes.",
            "Stored page numbers may be section/paragraph fallbacks.",
            "Whole-unit overlap varies; item labels are not sentence endings.",
            "Tables are isolated and structured row boundaries are preferred.",
            "Only source-backed heading candidates and explicit enumerated column headers repeat.",
            "Ambiguous headings/headers remain unresolved; oversized rows can split.",
            "Empty OCR/image blocks are skipped, not recovered.",
            "Oversized units can split; reading order and missing OCR are not repaired.",
            "Null-page blocks are grouped in stored order; real page boundaries are unknown.",
        ],
        "pages": results,
    }
    args.output.mkdir(parents=True, exist_ok=True)
    stem = str(args.version_id) + (
        f"-page-{args.page}" if args.page is not None else ""
    )
    json_path, md_path = args.output / f"{stem}.json", args.output / f"{stem}.md"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    lines = [
        f"# Raw overlap chunk preview: {args.version_id}",
        f"Maximum: {args.size} characters; target overlap: {args.overlap} characters (actual varies).",
        "Character counts are not model token counts. Items, paragraphs and table rows guide boundaries.",
    ]
    for page in results:
        lines.extend(
            [f'\n## Stored page {page["page_number"]}', "\n### Original blocks"]
        )
        lines.append(f'Empty blocks skipped: {page["empty_blocks_skipped"]}')
        for span in page["source_blocks"]:
            content = page["source_text"][span["start"] : span["end"]]
            lines.extend(
                [
                    f'\nBlock {span["block_index"]} ({span["block_type"]})',
                    "    " + content.replace("\n", "\n    "),
                ]
            )
        for chunk in page["chunks"]:
            indices = [b["block_index"] for b in chunk["source_blocks"]]
            lines.extend(
                [
                    f'\n### Chunk {chunk["chunk_index"]}',
                    f'Blocks: {indices}; characters: {chunk["characters"]}; overlap: {chunk["overlap_characters"]}',
                    f'Kind: {chunk["kind"]}; boundaries: {chunk["unit_end_reasons"]}',
                    f'Final embedding characters: {chunk["embedding_characters"]}; review: {chunk["review_flags"]}',
                    "\nOverlap from previous chunk:",
                    "    " + chunk["overlap_text"].replace("\n", "\n    "),
                    "\nFull chunk:",
                    "    " + chunk["content"].replace("\n", "\n    "),
                    "\nEmbedding input (source context + overlapping raw chunk):",
                    "    " + chunk["embedding_text"].replace("\n", "\n    "),
                ]
            )
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f'Pages: {len(results)}; chunks: {sum(len(p["chunks"]) for p in results)}')
    print(f"JSON: {json_path}\nPreview: {md_path}")


if __name__ == "__main__":
    main()
