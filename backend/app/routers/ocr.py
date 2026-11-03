from fastapi import APIRouter
from app.services.text_extractor import extract_document_content
from app.services.paddle_ocr_service import export_ordered_document_text

router = APIRouter(prefix="/api/ocr", tags=["ocr"])


@router.get("")
def document_ocr():
    blocks = extract_document_content(
        "./storage/testfiles/[별첨] 에너지산업융복합단지 소재지 관련 문의처 및 현황(2026년).hwpx"
    )

    text = export_ordered_document_text(
        blocks,
        "./storage/ordered_document.txt",
    )

    print(text)
    return {"message": "OK"}
