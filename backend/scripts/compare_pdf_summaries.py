"""Compare per-page and whole-document summaries of stored PDF blocks.

Run from the project root:
    backend/.venv/Scripts/python.exe backend/scripts/compare_pdf_summaries.py --list
    backend/.venv/Scripts/python.exe backend/scripts/compare_pdf_summaries.py --version-id UUID

Reads existing blocks only: no OCR, embeddings, or database writes.
Without --version-id, selects the shortest PDF with at least two nonempty pages.
"""

import argparse
from collections import defaultdict
from datetime import datetime
from html import escape
import json
from pathlib import Path
import sys
import time
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text

from app.core.config import BACKEND_ROOT
from app.database import get_engine
from app.services.llm.loader import get_llm


def read_pdf(version_id=None):
    with get_engine().connect() as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        candidates = connection.execute(text("""
            SELECT v.id, d.name, count(*) AS blocks,
                   count(DISTINCT b.page_number) AS pages,
                   sum(length(b.content)) AS characters
            FROM document_versions v
            JOIN documents d ON d.id = v.document_id
            JOIN document_blocks b ON b.version_id = v.id
            WHERE lower(d.name) LIKE '%.pdf'
              AND d.deleted_at IS NULL AND v.is_current
              AND length(trim(b.content)) > 0
            GROUP BY v.id, d.name
            ORDER BY characters, v.id
        """)).mappings().all()
        if version_id is None:
            return [dict(row) for row in candidates]

        selected = next((row for row in candidates if row["id"] == version_id), None)
        if selected is None:
            raise ValueError("해당 버전의 현재 PDF 또는 추출된 텍스트가 없습니다.")
        blocks = (
            connection.execute(
                text("""
            SELECT block_index, page_number, block_type, content
            FROM document_blocks
            WHERE version_id = :version_id
            ORDER BY block_index
        """),
                {"version_id": version_id},
            )
            .mappings()
            .all()
        )
        return dict(selected), [dict(block) for block in blocks]


def summarize(llm, label, content):
    print(f"{label}: 요약 시작 ({len(content):,}자)", flush=True)
    started = time.perf_counter()
    summary = llm.summarize(content)
    seconds = time.perf_counter() - started
    print(f"{label}: 완료 ({seconds:.2f}초)", flush=True)
    print(summary, flush=True)
    return {
        "input": content,
        "input_characters": len(content),
        "summary": summary,
        "seconds": round(seconds, 3),
    }


def write_report(report, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    output.with_suffix(".json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    pages = "".join(
        f"<h3>{page['page_number']}페이지 · {page['input_characters']:,}자 · "
        f"{page['seconds']:.3f}초</h3><pre>{escape(page['summary'])}</pre>"
        for page in report["per_page"]
    )
    whole = report["whole_document"]
    html = f"""<!doctype html>
<html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PDF 요약 비교</title>
<style>
body {{font-family:system-ui,sans-serif;max-width:1400px;margin:32px auto;padding:0 20px;color:#172033}}
.columns {{display:grid;grid-template-columns:1fr 1fr;gap:24px}}
section {{background:#f3f5f8;padding:24px;border-radius:12px}}
pre {{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;line-height:1.7}}
.note {{background:#fff3cd;padding:16px;line-height:1.6}}
@media(max-width:800px) {{.columns {{grid-template-columns:1fr}}}}
</style>
<h1>PDF 요약 비교</h1>
<p>{escape(report['document']['name'])}</p>
<p>버전: {report['document']['id']}<br>
모델: {escape(report['model'])} / 컨텍스트: {report['context']} / 출력 상한: 512토큰</p>
<p class="note">두 방식 모두 운영 코드의 같은 요약 함수와 설정을 사용합니다.
페이지별 요약을 다시 하나로 요약하지 않습니다.
입력이 컨텍스트 한도를 넘으면 모델이 전체 내용을 반영하지 못할 수 있습니다.
문자 수는 토큰 수가 아니며, 이 테스트는 입력 잘림 여부를 측정하지 않습니다.
페이지별 방식은 호출마다 출력 상한이 적용되므로 전체 출력 분량과 처리 시간이 달라집니다.
원문 입력과 각 결과는 함께 저장된 JSON에서 확인할 수 있습니다.</p>
<div class="columns"><section><h2>페이지별 블록 요약</h2>
<p>총 {report['per_page_seconds']:.3f}초</p>{pages}</section>
<section><h2>전체 블록을 인덱스 순서로 합친 요약</h2>
<p>{whole['input_characters']:,}자 · {whole['seconds']:.3f}초</p>
<pre>{escape(whole['summary'])}</pre></section></div></html>"""
    output.write_text(html, encoding="utf-8")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="PDF 후보 목록만 출력")
    parser.add_argument("--version-id", type=UUID, help="document_versions.id")
    parser.add_argument("--output", type=Path, help="결과 HTML 경로 (JSON도 함께 저장)")
    args = parser.parse_args()

    if args.list:
        for row in read_pdf():
            print(
                f"{row['id']} | {row['pages']}페이지 | {row['characters']:,}자 | "
                f"{row['name']}"
            )
        return

    version_id = args.version_id
    if version_id is None:
        candidates = [row for row in read_pdf() if row["pages"] >= 2]
        if not candidates:
            raise ValueError("텍스트가 있는 페이지가 두 개 이상인 PDF가 없습니다.")
        version_id = candidates[0]["id"]
    document, blocks = read_pdf(version_id)
    nonempty = [
        block for block in blocks if block["content"] and block["content"].strip()
    ]
    if any(block["page_number"] is None for block in nonempty):
        raise ValueError("페이지 번호가 없는 PDF 블록이 있어 비교할 수 없습니다.")
    by_page = defaultdict(list)
    for block in nonempty:
        by_page[block["page_number"]].append(block["content"].strip())

    print(f"문서: {document['name']} / version_id={version_id}", flush=True)
    print("DB 변경 없음. 기존 블록을 읽어 LLM 요약만 실행합니다.", flush=True)
    llm = get_llm()
    try:
        per_page = []
        for page_number, contents in sorted(by_page.items()):
            result = summarize(llm, f"{page_number}페이지", "\n\n".join(contents))
            per_page.append({"page_number": page_number, **result})
        # Match document_summary_embedding.process_version's exact input recipe.
        whole = summarize(
            llm,
            "전체 문서",
            "\n\n".join(block["content"].strip() for block in nonempty),
        )
    finally:
        llm.unload()

    report = {
        "document": document,
        "model": llm.model,
        "context": llm.context,
        "per_page": per_page,
        "per_page_seconds": round(sum(page["seconds"] for page in per_page), 3),
        "whole_document": whole,
    }
    output = args.output or (
        BACKEND_ROOT
        / "storage"
        / "summary_comparisons"
        / f"{datetime.now():%Y%m%d_%H%M%S}_{version_id}.html"
    )
    if output.suffix.lower() != ".html":
        output = output.with_suffix(".html")
    write_report(report, output)
    print(f"비교 결과: {output.resolve()}", flush=True)
    print(f'원문 및 결과 JSON: {output.with_suffix(".json").resolve()}', flush=True)


if __name__ == "__main__":
    main()
