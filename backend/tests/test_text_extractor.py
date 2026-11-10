import tempfile
import unittest
from io import BytesIO
import os
from pathlib import Path
from unittest.mock import MagicMock, patch
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document as DocxDocument
from openpyxl import Workbook
from PIL import Image
from pptx import Presentation
from pptx.util import Inches
from pypdf import PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)

from app.services.paddle_ocr_service import PaddleOCRService
from app.services.preparations import process_uploaded_version
from app.services.text_extractor import (
    ImageBlock,
    TextBlock,
    _image_assets,
    extract_document_content,
)
from app.services.text_extractor import TableBlock, cleanup_extracted_images


class TextExtractorTests(unittest.TestCase):
    def test_extract_text_supports_paddleocr_rec_texts_format(self):
        raw_result = [{"rec_texts": ["테스트", "문장"], "rec_scores": [0.91, 0.88]}]

        texts, confidences = PaddleOCRService._extract_text(raw_result)

        self.assertEqual(texts, ["테스트", "문장"])
        self.assertEqual(confidences, [0.91, 0.88])

    def test_extracts_text_table_and_image_from_pptx(self):
        with tempfile.TemporaryDirectory() as directory:
            pptx_path = Path(directory) / "deck.pptx"
            presentation = Presentation()
            slide = presentation.slides.add_slide(presentation.slide_layouts[6])
            textbox = slide.shapes.add_textbox(
                Inches(1), Inches(1), Inches(3), Inches(1)
            )
            textbox.text_frame.text = "Slide Title"

            table = slide.shapes.add_table(
                2, 2, Inches(1), Inches(2), Inches(3), Inches(1)
            ).table
            table.cell(0, 0).text = "A1"
            table.cell(0, 1).text = "B1"
            table.cell(1, 0).text = "A2"
            table.cell(1, 1).text = "B2"

            image_buffer = BytesIO()
            Image.new("RGB", (10, 10), color="blue").save(image_buffer, format="PNG")
            image_buffer.seek(0)
            slide.shapes.add_picture(
                image_buffer, Inches(5), Inches(1), Inches(2), Inches(2)
            )

            presentation.save(str(pptx_path))

            blocks = extract_document_content(pptx_path)

        text_blocks = [block for block in blocks if isinstance(block, TextBlock)]
        table_blocks = [block for block in blocks if isinstance(block, TableBlock)]
        image_blocks = [block for block in blocks if isinstance(block, ImageBlock)]

        self.assertTrue(any(block.text == "Slide Title" for block in text_blocks))
        self.assertTrue(
            any(
                block.rows and block.rows[0][0] == "A1" and block.rows[1][1] == "B2"
                for block in table_blocks
            )
        )
        self.assertTrue(image_blocks)

    def test_excel_blocks_use_sheet_number_as_page_index(self):
        with tempfile.TemporaryDirectory() as directory:
            workbook_path = Path(directory) / "sheeted.xlsx"
            workbook = Workbook()
            first = workbook.active
            first.title = "First"
            first["A1"] = "alpha"
            second = workbook.create_sheet("Second")
            second["A1"] = "beta"
            workbook.save(workbook_path)

            blocks = extract_document_content(workbook_path)

        self.assertTrue(blocks)
        self.assertTrue(
            all(
                block.page_index == 0
                for block in blocks
                if isinstance(block, TableBlock) and block.table_index == 0
            )
        )
        self.assertTrue(
            all(
                block.page_index == 1
                for block in blocks
                if isinstance(block, TableBlock) and block.table_index == 1
            )
        )

    @patch("app.services.preparations.save_document_blocks")
    @patch(
        "app.services.preparations.resolve_source_path", return_value=Path("dummy.pdf")
    )
    def test_process_uploaded_version_defaults_to_ocr_enabled(
        self,
        resolve_source_path,
        save_document_blocks,
    ):
        db = MagicMock()
        version = MagicMock()
        db.get.return_value = version

        process_uploaded_version(db, "version-1", Path("dummy.pdf"))

        self.assertTrue(save_document_blocks.call_args.kwargs["run_ocr"])
        self.assertEqual(save_document_blocks.call_args.args[1], "version-1")

    @patch("app.services.text_extractor._extract_pdf")
    @patch("app.services.text_extractor.convert_docx_to_pdf")
    def test_docx_can_convert_to_pdf_before_extraction(
        self,
        convert_docx_to_pdf,
        extract_pdf,
    ):
        with tempfile.TemporaryDirectory() as directory:
            docx_path = Path(directory) / "converted.docx"
            docx_path.write_bytes(b"ignored")
            pdf_path = Path(directory) / "converted.pdf"
            convert_docx_to_pdf.return_value = pdf_path
            with patch.dict(os.environ, {"DOCX_PDF_CONVERSION": "true"}, clear=False):
                extract_document_content(docx_path)

        convert_docx_to_pdf.assert_called_once()
        extract_pdf.assert_called_once_with(pdf_path)

    @patch("app.services.text_extractor._extract_hwp_hwpx")
    @patch("app.services.text_extractor._extract_pdf")
    @patch("app.services.document_conversion_adapter.normalize_to_pdf")
    def test_hwp_conversion_service_is_used_before_extraction(
        self,
        normalize_to_pdf,
        extract_pdf,
        extract_hwp_hwpx,
    ):
        with tempfile.TemporaryDirectory() as directory:
            hwp_path = Path(directory) / "notice.hwp"
            hwp_path.write_bytes(b"placeholder")
            pdf_path = Path(directory) / "notice.pdf"
            normalize_to_pdf.return_value = pdf_path

            with patch.dict(
                os.environ,
                {
                    "HWP_CONVERSION_ENABLED": "true",
                    "HWP_CONVERSION_SERVICE_URL": "http://conversion-service:8001",
                },
                clear=False,
            ):
                extract_document_content(hwp_path)

        normalize_to_pdf.assert_called_once()
        self.assertEqual(normalize_to_pdf.call_args.args[0], hwp_path)
        self.assertIn("output_dir", normalize_to_pdf.call_args.kwargs)
        extract_pdf.assert_called_once_with(pdf_path)
        extract_hwp_hwpx.assert_not_called()

    def test_resolves_image_paths_from_root_and_manifest_relative_hrefs(self):
        container = b"""<ocf:container xmlns:ocf="urn:oasis:names:tc:opendocument:xmlns:container">
  <ocf:rootfiles>
    <ocf:rootfile full-path="Contents/content.hpf" media-type="application/hwpml-package+xml"/>
  </ocf:rootfiles>
</ocf:container>"""
        manifest = b"""<opf:package xmlns:opf="http://www.idpf.org/2007/opf">
  <opf:manifest>
    <opf:item id="root" href="BinData/root.png" media-type="image/png"/>
    <opf:item id="parent" href="../BinData/parent.png" media-type="image/png"/>
    <opf:item id="relative" href="Images/relative.png" media-type="image/png"/>
    <opf:item id="absolute" href="/BinData/absolute.png" media-type="image/png"/>
  </opf:manifest>
</opf:package>"""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.zip"
            with ZipFile(path, "w", ZIP_DEFLATED) as archive:
                archive.writestr("META-INF/container.xml", container)
                archive.writestr("Contents/content.hpf", manifest)
                archive.writestr("BinData/root.png", b"root")
                archive.writestr("BinData/parent.png", b"parent")
                archive.writestr("Contents/Images/relative.png", b"relative")
                archive.writestr("BinData/absolute.png", b"absolute")

            with ZipFile(path) as archive:
                assets = _image_assets(archive)

        self.assertEqual(
            assets,
            {
                "root": "BinData/root.png",
                "parent": "BinData/parent.png",
                "relative": "Contents/Images/relative.png",
                "absolute": "BinData/absolute.png",
            },
        )

    @staticmethod
    def create_pdf(path: Path) -> bytes:
        image_buffer = BytesIO()
        Image.new("RGB", (3, 2), "red").save(image_buffer, format="JPEG")

        writer = PdfWriter()
        page = writer.add_blank_page(width=300, height=400)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        font_ref = writer._add_object(font)
        image_stream = DecodedStreamObject()
        image_stream.set_data(image_buffer.getvalue())
        image_stream.update(
            {
                NameObject("/Type"): NameObject("/XObject"),
                NameObject("/Subtype"): NameObject("/Image"),
                NameObject("/Width"): NumberObject(3),
                NameObject("/Height"): NumberObject(2),
                NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
                NameObject("/BitsPerComponent"): NumberObject(8),
                NameObject("/Filter"): NameObject("/DCTDecode"),
            }
        )
        image_ref = writer._add_object(image_stream)
        page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
                NameObject("/XObject"): DictionaryObject(
                    {NameObject("/Im0"): image_ref}
                ),
            }
        )
        content = DecodedStreamObject()
        content.set_data(b"""BT /F1 12 Tf 20 370 Td (Leading text) Tj ET
20 250 m 220 250 l S
20 285 m 220 285 l S
20 320 m 220 320 l S
20 250 m 20 320 l S
120 250 m 120 320 l S
220 250 m 220 320 l S
BT /F1 10 Tf 30 300 Td (A1) Tj ET
BT /F1 10 Tf 130 300 Td (B1) Tj ET
BT /F1 10 Tf 30 265 Td (A2) Tj ET
BT /F1 10 Tf 130 265 Td (B2) Tj ET
q 50 0 0 40 30 160 cm /Im0 Do Q
BT /F1 12 Tf 20 145 Td (Trailing text) Tj ET""")
        page[NameObject("/Contents")] = writer._add_object(content)
        next_page = writer.add_blank_page(width=300, height=400)
        next_page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
            }
        )
        next_page_content = DecodedStreamObject()
        next_page_content.set_data(b"BT /F1 12 Tf 20 370 Td (Second page) Tj ET")
        next_page[NameObject("/Contents")] = writer._add_object(next_page_content)
        with path.open("wb") as file:
            writer.write(file)
        return image_buffer.getvalue()

    def test_extracts_text_and_images_in_inline_order(self):
        image_bytes = b"test-image-bytes"
        container = b"""<?xml version="1.0" encoding="UTF-8"?>
<ocf:container xmlns:ocf="urn:oasis:names:tc:opendocument:xmlns:container">
  <ocf:rootfiles>
    <ocf:rootfile full-path="Contents/content.hpf" media-type="application/hwpml-package+xml"/>
  </ocf:rootfiles>
</ocf:container>"""
        manifest = b"""<?xml version="1.0" encoding="UTF-8"?>
<opf:package xmlns:opf="http://www.idpf.org/2007/opf">
  <opf:manifest>
    <opf:item id="section0" href="section0.xml" media-type="application/xml"/>
    <opf:item id="image1" href="../BinData/image1.png" media-type="image/png"/>
  </opf:manifest>
  <opf:spine><opf:itemref idref="section0"/></opf:spine>
</opf:package>"""
        section = b"""<?xml version="1.0" encoding="UTF-8"?>
<hs:sec xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section"
        xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hc="http://www.hancom.co.kr/hwpml/2011/core">
  <hp:p><hp:run><hp:t>Before</hp:t><hp:pic><hc:img binaryItemIDRef="image1"/></hp:pic>
    <hp:tbl>
      <hp:tr>
        <hp:tc><hp:subList>
          <hp:p><hp:run><hp:t>Cell </hp:t><hp:t>first text</hp:t></hp:run></hp:p>
          <hp:p><hp:run><hp:t>Cell second paragraph</hp:t></hp:run></hp:p>
        </hp:subList></hp:tc>
        <hp:tc><hp:subList><hp:p><hp:run><hp:t>Right cell</hp:t></hp:run></hp:p></hp:subList></hp:tc>
      </hp:tr>
      <hp:tr>
        <hp:tc><hp:subList><hp:p><hp:run><hp:t>Bottom left</hp:t></hp:run></hp:p></hp:subList></hp:tc>
        <hp:tc><hp:subList><hp:p><hp:run><hp:t>Bottom right</hp:t></hp:run></hp:p></hp:subList></hp:tc>
      </hp:tr>
    </hp:tbl>
    <hp:t>after</hp:t></hp:run></hp:p>
  <hp:p><hp:run><hp:t>Next paragraph</hp:t></hp:run></hp:p>
</hs:sec>"""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "document.hwpx"
            with ZipFile(path, "w", ZIP_DEFLATED) as archive:
                archive.writestr("META-INF/container.xml", container)
                archive.writestr("Contents/content.hpf", manifest)
                archive.writestr("Contents/section0.xml", section)
                archive.writestr("BinData/image1.png", image_bytes)

            with patch.dict(
                os.environ,
                {"DOCUMENT_STORAGE_PATH": str(Path(directory) / "storage")},
            ):
                blocks = extract_document_content(path)
                self.assertEqual(blocks[1].image_path.read_bytes(), image_bytes)
                cleanup_extracted_images(blocks)
                self.assertFalse(blocks[1].image_path.exists())

        self.assertEqual(
            [block.kind for block in blocks],
            ["text", "image", "table", "text", "text"],
        )
        self.assertIsInstance(blocks[0], TextBlock)
        self.assertEqual(blocks[0].text, "Before")
        self.assertIsInstance(blocks[1], ImageBlock)
        self.assertEqual(blocks[1].image_index, 0)
        self.assertNotIn("data", blocks[1].__dataclass_fields__)
        self.assertEqual(blocks[1].asset_path, "BinData/image1.png")
        self.assertIsInstance(blocks[2], TableBlock)
        self.assertEqual(
            blocks[2].rows,
            (
                ("Cell first text\nCell second paragraph", "Right cell"),
                ("Bottom left", "Bottom right"),
            ),
        )
        self.assertEqual(blocks[2].section_index, 0)
        self.assertEqual(blocks[2].paragraph_index, 0)
        self.assertEqual(blocks[3].text, "after")
        self.assertEqual(blocks[4].text, "Next paragraph")
        self.assertEqual([block.order for block in blocks], [0, 1, 2, 3, 4])

    def test_rejects_corrupted_hwp_files_with_clear_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "corrupted.hwp"
            path.write_bytes(b"not-a-real-hwp-file")
            with self.assertRaisesRegex(ValueError, "Invalid or corrupted HWP file"):
                extract_document_content(path)

    def test_skips_corrupted_zip_members_without_crashing(self):
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "valid.pdf"
            self.create_pdf(pdf_path)
            outer_zip = Path(directory) / "outer.zip"
            with ZipFile(outer_zip, "w", ZIP_DEFLATED) as archive:
                archive.writestr("bad.hwp", b"not-a-real-hwp-file")
                archive.writestr("valid.pdf", pdf_path.read_bytes())

            blocks = extract_document_content(outer_zip)
            self.assertTrue(any(isinstance(block, TextBlock) for block in blocks))
            self.assertTrue(
                any(
                    block.text == "Leading text"
                    for block in blocks
                    if isinstance(block, TextBlock)
                )
            )

    def test_extracts_nested_supported_files_inside_zip_archives(self):
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "inner.pdf"
            self.create_pdf(pdf_path)
            pdf_bytes = pdf_path.read_bytes()
            inner_zip = BytesIO()
            with ZipFile(inner_zip, "w", ZIP_DEFLATED) as nested:
                nested.writestr("inner.pdf", pdf_bytes)

            outer_zip = Path(directory) / "outer.zip"
            with ZipFile(outer_zip, "w", ZIP_DEFLATED) as archive:
                archive.writestr("nested.zip", inner_zip.getvalue())

            blocks = extract_document_content(outer_zip)
            self.assertTrue(any(isinstance(block, TextBlock) for block in blocks))
            self.assertTrue(
                any(
                    block.text == "Leading text"
                    for block in blocks
                    if isinstance(block, TextBlock)
                )
            )

    def test_extracts_pdf_text_tables_and_images_in_page_order(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "document.pdf"
            image_bytes = self.create_pdf(path)

            with patch.dict(
                os.environ,
                {"DOCUMENT_STORAGE_PATH": str(Path(directory) / "storage")},
            ):
                blocks = extract_document_content(path)
                self.assertEqual(blocks[2].image_path.read_bytes(), image_bytes)
                cleanup_extracted_images(blocks)
                self.assertFalse(blocks[2].image_path.exists())

        self.assertEqual(
            [block.kind for block in blocks],
            ["text", "table", "image", "text", "text"],
        )
        self.assertEqual([block.order for block in blocks], [0, 1, 2, 3, 4])
        self.assertEqual(blocks[0].text, "Leading text")
        self.assertIsInstance(blocks[1], TableBlock)
        self.assertEqual(
            blocks[1].rows,
            (("A1", "B1"), ("A2", "B2")),
        )
        self.assertEqual(blocks[1].page_index, 0)
        self.assertIsInstance(blocks[2], ImageBlock)
        self.assertEqual(blocks[2].page_index, 0)
        self.assertEqual(blocks[2].image_index, 0)
        self.assertNotIn("data", blocks[2].__dataclass_fields__)
        self.assertEqual(blocks[3].text, "Trailing text")
        self.assertEqual(blocks[4].text, "Second page")
        self.assertEqual(blocks[4].page_index, 1)

    def test_extracts_xls_blocks(self):
        with patch("app.services.text_extractor.pd.read_excel") as read_excel:
            import pandas as pd

            read_excel.return_value = {
                "Sheet1": pd.DataFrame(
                    [["Header1", "Header2"], ["Row2A", "Row2B"]],
                    columns=[0, 1],
                )
            }
            blocks = extract_document_content(Path("sheet.xls"))

        self.assertEqual(len(blocks), 1)
        self.assertIsInstance(blocks[0], TableBlock)
        self.assertEqual(
            blocks[0].rows,
            (("Header1", "Header2"), ("Row2A", "Row2B")),
        )

    def test_extracts_docx_and_xlsx_blocks_in_order(self):
        with tempfile.TemporaryDirectory() as directory:
            image_bytes = BytesIO()
            Image.new("RGB", (10, 10), "blue").save(image_bytes, format="PNG")

            docx_path = Path(directory) / "document.docx"
            doc = DocxDocument()
            paragraph = doc.add_paragraph("Intro")
            paragraph.add_run().add_picture(BytesIO(image_bytes.getvalue()), width=100)
            table = doc.add_table(rows=2, cols=2)
            table.cell(0, 0).text = "A1"
            table.cell(0, 1).text = "B1"
            table.cell(1, 0).text = "A2"
            table.cell(1, 1).text = "B2"
            doc.save(docx_path)

            with patch.dict(os.environ, {"DOCX_PDF_CONVERSION": "false"}):
                docx_blocks = extract_document_content(docx_path)
            self.assertEqual(docx_blocks[0].text, "Intro")
            self.assertIsInstance(docx_blocks[1], ImageBlock)
            self.assertEqual(docx_blocks[2].rows, (("A1", "B1"), ("A2", "B2")))

            workbook_path = Path(directory) / "sheet.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Sheet1"
            sheet["A1"] = "Header1"
            sheet["B1"] = "Header2"
            sheet["A2"] = "Row2A"
            sheet["B2"] = "Row2B"
            workbook.save(workbook_path)
            workbook.close()

            sheet_blocks = extract_document_content(workbook_path)
            self.assertEqual(len(sheet_blocks), 1)
            self.assertIsInstance(sheet_blocks[0], TableBlock)
            self.assertEqual(
                sheet_blocks[0].rows,
                (("Header1", "Header2"), ("Row2A", "Row2B")),
            )
