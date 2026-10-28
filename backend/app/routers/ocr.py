from fastapi import APIRouter
from app.services.text_extractor import extract_document_content
from app.services.paddle_ocr_service import export_ordered_document_text

router = APIRouter(prefix="/api/ocr", tags=["ocr"])


@router.get("")
def document_ocr():
    blocks = extract_document_content(
        "./storage/testfiles/붙임 1. 세종 지역혁신클러스터 KSIC코드 및  지번 자료.hwp"
    )

    text = export_ordered_document_text(
        blocks,
        "./storage/ordered_document.txt",
    )

    print(text)
    return {"message": "OK"}
