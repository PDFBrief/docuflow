from io import BytesIO
from pathlib import Path
import os
import shutil

import pymupdf as pdf
import pytest
from hwpx import HwpxDocument

from app.services.llm.contracts import ToolFailure
from app.services.llm.ys.draft_inline_fields import template_targets
from app.services.llm.ys.files import _render
from app.services.llm.ys.edit_preflight import pdf_candidates
from app.services.llm.ys.uploaded_documents import edit_bytes
from app.services.llm.ys.uploaded_hwp import edit_hwp
from app.services.llm.ys.uploaded_hwpx import Package, hwpx_date_candidates
from app.services.llm.ys.uploaded_schemas import ReplaceUploadedTextInput


@pytest.fixture
def native_service(monkeypatch):
    from fastapi.testclient import TestClient
    from app.services.llm.ys import uploaded_hwp

    repo = Path(__file__).resolve().parents[2]
    binary = os.getenv("HWP_CONVERTER_BIN") or shutil.which("hwp") or repo / ".work/hwp-cli/v1.6.0/hwp.exe"
    if not Path(binary).is_file():
        pytest.skip("hwp-cli required for the native HWP integration test")
    monkeypatch.syspath_prepend(str(repo))
    from conversion.app.main import app

    monkeypatch.setenv("HWP_CONVERTER_BIN", str(binary))
    monkeypatch.setenv("HWP_CONVERSION_SERVICE_URL", "http://testserver")
    with TestClient(app) as client:
        def post(url, *, files, data, **kwargs):
            return client.post(url, files=files, data=data)
        monkeypatch.setattr(uploaded_hwp.httpx, "post", post)
        yield


def form(suffix):
    rows = ["년 월 일 순으로 입력하세요", "년 월 일", "2025년 월 일"]
    if suffix == ".pdf":
        with pdf.open() as doc:
            page = doc.new_page()
            for i, row in enumerate(rows):
                page.insert_text((50, 60 + i * 40), row, fontname="korea")
            return doc.tobytes()
    doc = HwpxDocument.new()
    for row in rows:
        doc.add_paragraph(row)
    stream = BytesIO()
    doc.save_to_stream(stream, format=suffix[1:])
    return stream.getvalue()


@pytest.mark.parametrize("suffix", [".pdf", ".hwpx", ".hwp"])
def test_selected_date_in_uploaded_file_and_draft(suffix, tmp_path, request):
    if suffix == ".hwp":
        request.getfixturevalue("native_service")
    raw = form(suffix)
    args = ReplaceUploadedTextInput(filename="form" + suffix, field_hint="날짜", replacement_text="2026년 11월 25일")
    if suffix == ".pdf":
        regions = pdf_candidates(raw, args)
    elif suffix == ".hwpx":
        regions = [r for r, _ in hwpx_date_candidates(Package(raw), args)]
    else:
        regions = edit_hwp(raw, args, inspect_dates=True)[3]
    assert len(regions) == 2
    with pytest.raises(ToolFailure, match="여러 곳"):
        edit_bytes(raw, suffix, args)
    uploaded, count, _, _ = edit_bytes(raw, suffix, args, {"regions": regions[1:]})
    assert count == 1

    template = tmp_path / args.filename
    template.write_bytes(raw)
    _, target = list(template_targets(raw, suffix))[1]
    section = dict(fill_target=target, field_label=target["label"], status="user_edited", content=args.replacement_text)
    draft, _, extension, _ = _render(template, "신청서", [section])
    assert extension == suffix and template.read_bytes() == raw
    for result in (uploaded, draft):
        values = [t.get("original_text") for _, t in template_targets(result, suffix)]
        assert len(values) == 2
        assert "".join(values[0].split()) == "년월일"
        assert "".join(values[1].split()) == "2026년11월25일"
