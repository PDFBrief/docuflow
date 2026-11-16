"""Extract ordered text, table, and image blocks from HWP, HWPX, and PDF documents."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from io import BytesIO
import logging
import mimetypes
import os
import posixpath
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Literal, TypeAlias
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from docx import Document as DocxDocument
from hwpx import ParagraphInfo, TextExtractor
from hwpx.errors import Hwp5Error
from hwpx.hwp5.package import convert as convert_hwp5
from hwpx.hwp5.package import to_hwpx_bytes
import pandas as pd
import pdfplumber
from pypdf import PdfReader
from pypdf.errors import LimitReachedError
from openpyxl import load_workbook
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from app.services.notice_store import storage_root


@dataclass(frozen=True)
class TextBlock:
    section_index: int | None
    paragraph_index: int | None
    paragraph_path: str | None
    order: int
    text: str
    page_index: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    kind: Literal["text"] = "text"


@dataclass(frozen=True)
class ImageBlock:
    section_index: int | None
    paragraph_index: int | None
    paragraph_path: str | None
    order: int
    image_index: int
    image_id: str
    asset_path: str
    image_path: Path
    mime_type: str | None
    page_index: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    kind: Literal["image"] = "image"


@dataclass(frozen=True)
class TableBlock:
    order: int
    table_index: int
    rows: tuple[tuple[str | None, ...], ...]
    page_index: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    section_index: int | None = None
    paragraph_index: int | None = None
    paragraph_path: str | None = None
    kind: Literal["table"] = "table"


DocumentBlock: TypeAlias = TextBlock | ImageBlock | TableBlock

log = logging.getLogger(__name__)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _image_assets(archive: ZipFile) -> dict[str, str]:
    container = ET.fromstring(archive.read("META-INF/container.xml"))
    manifest_path = next(
        (
            element.get("full-path")
            for element in container.iter()
            if _local_name(element.tag) == "rootfile"
            and element.get("media-type") == "application/hwpml-package+xml"
            and element.get("full-path")
        ),
        None,
    )
    if manifest_path is None:
        raise ValueError("HWPX package does not declare its main content manifest.")

    manifest = ET.fromstring(archive.read(manifest_path))
    archive_paths = set(archive.namelist())
    assets: dict[str, str] = {}
    for element in manifest.iter():
        if _local_name(element.tag) != "item":
            continue
        item_id, href = element.get("id"), element.get("href")
        if not item_id or not href:
            continue
        decoded_href = unquote(href)
        root_path = posixpath.normpath(decoded_href.lstrip("/"))
        candidates = [root_path]
        if not decoded_href.startswith("/"):
            manifest_relative_path = posixpath.normpath(
                posixpath.join(posixpath.dirname(manifest_path), decoded_href)
            )
            if manifest_relative_path not in candidates:
                candidates.append(manifest_relative_path)
        asset_path = next(
            (candidate for candidate in candidates if candidate in archive_paths),
            root_path,
        )
        assets[item_id] = asset_path
    return assets


def _child_text(extractor: TextExtractor, child: ET.Element) -> str:
    paragraph = ET.Element("p")
    run = ET.SubElement(paragraph, "run")
    run.append(deepcopy(child))
    return extractor.paragraph_text(paragraph)


def _contains_point(
    bbox: tuple[float, float, float, float],
    x: float,
    y: float,
) -> bool:
    x0, top, x1, bottom = bbox
    return x0 <= x <= x1 and top <= y <= bottom


def _new_image_directory() -> Path:
    root = storage_root() / "extracted-images"
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="extract-", dir=root))


def _store_image(
    image_directory: Path,
    image_index: int,
    asset_path: str,
    mime_type: str | None,
    data: bytes,
) -> Path:
    suffix = Path(asset_path).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
        suffix = mimetypes.guess_extension(mime_type or "") or ".bin"

    image_path = image_directory / f"image-{image_index:06d}{suffix}"
    temporary_path = image_path.with_suffix(image_path.suffix + ".part")
    try:
        with temporary_path.open("xb") as image_file:
            image_file.write(data)
        os.replace(temporary_path, image_path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return image_path


def cleanup_extracted_images(blocks: list[DocumentBlock]) -> None:
    """Delete extracted image files and their empty extraction directories."""
    root = (storage_root() / "extracted-images").resolve()
    image_directories: set[Path] = set()
    for block in blocks:
        if not isinstance(block, ImageBlock):
            continue
        image_path = block.image_path.resolve()
        if not image_path.is_relative_to(root):
            raise ValueError(
                f"Image path is outside extracted-image storage: {image_path}"
            )
        image_path.unlink(missing_ok=True)
        image_directories.add(image_path.parent)

    for directory in image_directories:
        if (
            directory.is_relative_to(root)
            and directory.is_dir()
            and not any(directory.iterdir())
        ):
            directory.rmdir()


def _extract_pdf(source: Path) -> list[DocumentBlock]:
    blocks: list[DocumentBlock] = []
    image_index = 0
    image_directory: Path | None = None

    with PdfReader(source) as reader, pdfplumber.open(source) as pdf:
        for page_index, page in enumerate(pdf.pages):
            try:
                page_items: list[
                    tuple[tuple[float, float, float, float], int, DocumentBlock]
                ] = []
                table_regions: list[tuple[float, float, float, float]] = []

                for table_index, table in enumerate(page.find_tables()):
                    bbox = tuple(float(value) for value in table.bbox)
                    table_regions.append(bbox)
                    rows = tuple(tuple(cell for cell in row) for row in table.extract())
                    page_items.append(
                        (
                            bbox,
                            table_index,
                            TableBlock(
                                order=-1,
                                table_index=table_index,
                                rows=rows,
                                page_index=page_index,
                                bbox=bbox,
                            ),
                        )
                    )

                lines: list[list[dict[str, Any]]] = []
                for word in sorted(
                    page.extract_words(),
                    key=lambda item: (float(item["top"]), float(item["x0"])),
                ):
                    center_x = (float(word["x0"]) + float(word["x1"])) / 2
                    center_y = (float(word["top"]) + float(word["bottom"])) / 2
                    if any(
                        _contains_point(bbox, center_x, center_y)
                        for bbox in table_regions
                    ):
                        continue
                    word_top = float(word["top"])
                    if not lines or abs(word_top - float(lines[-1][0]["top"])) > 3:
                        lines.append([word])
                    else:
                        lines[-1].append(word)

                for line_index, line in enumerate(lines):
                    line.sort(key=lambda word: float(word["x0"]))
                    bbox = (
                        min(float(word["x0"]) for word in line),
                        min(float(word["top"]) for word in line),
                        max(float(word["x1"]) for word in line),
                        max(float(word["bottom"]) for word in line),
                    )
                    page_items.append(
                        (
                            bbox,
                            len(table_regions) + line_index,
                            TextBlock(
                                section_index=None,
                                paragraph_index=line_index,
                                paragraph_path=f"page/{page_index + 1}/line/{line_index + 1}",
                                order=-1,
                                text=" ".join(str(word["text"]) for word in line),
                                page_index=page_index,
                                bbox=bbox,
                            ),
                        )
                    )

                try:
                    image_data_by_objid = {
                        image.indirect_reference.idnum: image
                        for image in reader.pages[page_index].images
                        if image.indirect_reference is not None
                    }
                except LimitReachedError:
                    image_data_by_objid = {}
                for image_position, image in enumerate(page.images):
                    stream = image.get("stream")
                    object_id = getattr(stream, "objid", None)
                    source_image = image_data_by_objid.get(object_id)
                    if source_image is None:
                        continue
                    bbox = (
                        float(image["x0"]),
                        float(image["top"]),
                        float(image["x1"]),
                        float(image["bottom"]),
                    )
                    image_name = source_image.name
                    if image_directory is None:
                        image_directory = _new_image_directory()
                    mime_type = mimetypes.guess_type(image_name)[0]
                    image_path = _store_image(
                        image_directory,
                        image_index,
                        image_name,
                        mime_type,
                        source_image.data,
                    )
                    page_items.append(
                        (
                            bbox,
                            len(table_regions) + len(lines) + image_position,
                            ImageBlock(
                                section_index=None,
                                paragraph_index=None,
                                paragraph_path=None,
                                order=-1,
                                image_index=image_index,
                                image_id=f"pdf-object-{object_id}",
                                asset_path=image_name,
                                image_path=image_path,
                                mime_type=mime_type,
                                page_index=page_index,
                                bbox=bbox,
                            ),
                        )
                    )
                    image_index += 1

                page_items.sort(key=lambda item: (item[0][1], item[0][0], item[1]))
                for page_block_index, (_, _, block) in enumerate(page_items):
                    if isinstance(block, TableBlock):
                        block = replace(block, paragraph_index=page_block_index)
                    elif isinstance(block, TextBlock):
                        block = replace(block, paragraph_index=page_block_index)
                    else:
                        block = replace(block, paragraph_index=page_block_index)
                    blocks.append(replace(block, order=len(blocks)))
            except LimitReachedError:
                continue

    return blocks


def _find_libreoffice_binary() -> str | None:
    candidates: list[str] = []
    if os.name == "nt":
        candidates.extend(
            [
                r"C:\Program Files\LibreOffice\program\soffice.exe",
                r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
            ]
        )
    else:
        candidates.extend(["/usr/bin/soffice", "/usr/local/bin/soffice"])
    for candidate in candidates:
        if candidate and os.path.exists(candidate):
            return candidate
    return shutil.which("soffice") or shutil.which("soffice.exe")


def _find_word_binary() -> str | None:
    if os.name != "nt":
        return None
    candidates = [
        r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
        r"C:\Program Files\Microsoft Office\root\Office15\WINWORD.EXE",
        r"C:\Program Files\Microsoft Office\root\Office14\WINWORD.EXE",
        r"C:\Program Files (x86)\Microsoft Office\root\Office16\WINWORD.EXE",
    ]
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return shutil.which("winword") or shutil.which("WINWORD.EXE")


def convert_docx_to_pdf(
    docx_path: str | Path, *, output_dir: str | Path | None = None
) -> Path:
    """Convert a DOCX file to PDF using LibreOffice when available."""
    source = Path(docx_path)
    if not source.exists():
        raise FileNotFoundError(f"DOCX file not found: {source}")

    out_dir = Path(output_dir) if output_dir is not None else source.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    soffice = _find_libreoffice_binary()
    if soffice:
        result = subprocess.run(
            [
                soffice,
                "--headless",
                "--invisible",
                "--nologo",
                "--nodefault",
                "--convert-to",
                "pdf",
                "--outdir",
                str(out_dir),
                str(source),
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            stderr = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(
                f"LibreOffice DOCX->PDF conversion failed for {source.name}: {stderr}"
            )
        pdf_path = out_dir / f"{source.stem}.pdf"
        if not pdf_path.exists():
            raise RuntimeError(
                f"LibreOffice conversion completed but no PDF was produced: {pdf_path}"
            )
        return pdf_path

    if os.name == "nt":
        winword = _find_word_binary()
        if winword:
            pdf_path = out_dir / f"{source.stem}.pdf"
            # Word can save as PDF through a batch invocation; use the document's
            # built-in PDF output when available. This is best-effort because the
            # exact Office startup flags vary by version.
            result = subprocess.run(
                [
                    winword,
                    "/n",
                    str(source),
                    "/mFileSaveAsPDF",
                    str(pdf_path),
                ],
                capture_output=True,
                text=True,
            )
            if result.returncode == 0 and pdf_path.exists():
                return pdf_path

    raise RuntimeError(
        "DOCX->PDF conversion requires LibreOffice (Windows/Linux) or Word (Windows)."
    )


def _extract_docx(path: Path) -> list[DocumentBlock]:
    """Extract ordered text, table, and image blocks from a DOCX file."""
    document = DocxDocument(str(path))
    blocks: list[DocumentBlock] = []
    image_directory = _new_image_directory()
    image_index = 0

    def append_image_block(
        image_bytes: bytes,
        image_name: str,
        *,
        paragraph_index: int | None = None,
        paragraph_path: str | None = None,
    ) -> None:
        nonlocal image_index
        mime_type = mimetypes.guess_type(image_name)[0]
        image_path = _store_image(
            image_directory, image_index, image_name, mime_type, image_bytes
        )
        blocks.append(
            ImageBlock(
                section_index=None,
                paragraph_index=paragraph_index,
                paragraph_path=paragraph_path,
                order=len(blocks),
                image_index=image_index,
                image_id=f"docx-image-{image_index}",
                asset_path=image_name,
                image_path=image_path,
                mime_type=mime_type,
                page_index=0,
            )
        )
        image_index += 1

    for paragraph_index, paragraph in enumerate(document.paragraphs):
        text = paragraph.text.strip()
        if text:
            blocks.append(
                TextBlock(
                    section_index=None,
                    paragraph_index=paragraph_index,
                    paragraph_path=f"docx/paragraph/{paragraph_index + 1}",
                    order=len(blocks),
                    text=text,
                    page_index=0,
                )
            )
        for inline in paragraph._p.iter():
            if _local_name(inline.tag) != "blip":
                continue
            rel_id = inline.get(
                "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
            )
            if not rel_id:
                continue
            rel = paragraph.part.rels.get(rel_id)
            if rel is None or not hasattr(rel, "target_part"):
                continue
            image_name = Path(rel.target_part.partname).name or "embedded-image.png"
            append_image_block(
                rel.target_part.blob,
                image_name,
                paragraph_index=paragraph_index,
                paragraph_path=f"docx/paragraph/{paragraph_index + 1}",
            )

    for table_index, table in enumerate(document.tables):
        rows = []
        for row in table.rows:
            rows.append(tuple(cell.text.strip() for cell in row.cells))
        rows = _compact_rows(rows)
        if not rows:
            continue
        blocks.append(
            TableBlock(
                order=len(blocks),
                table_index=table_index,
                rows=rows,
                section_index=None,
                paragraph_index=table_index,
                paragraph_path=f"docx/table/{table_index + 1}",
                page_index=0,
            )
        )

    return blocks


def _compact_rows(rows) -> tuple[tuple[str, ...], ...]:
    """Drop rows whose cells are all empty and trailing columns empty in every row.

    Spreadsheet forms often span thousands of formatted but empty rows/columns.
    Empty cells inside the kept width are preserved so values stay in their columns.
    """
    kept = [tuple(row) for row in rows if any(cell for cell in row)]
    width = max(
        (max(i for i, cell in enumerate(row) if cell) + 1 for row in kept), default=0
    )
    return tuple(row[:width] for row in kept)


def _extract_xlsx(path: Path) -> list[DocumentBlock]:
    """Extract ordered text and table blocks from an XLSX workbook."""
    workbook = load_workbook(path, read_only=True, data_only=True)
    blocks: list[DocumentBlock] = []
    for sheet_index, sheet in enumerate(workbook.worksheets):
        rows = []
        for row in sheet.iter_rows():
            rows.append(
                tuple(
                    "" if cell.value is None else str(cell.value).strip()
                    for cell in row
                )
            )
        rows = _compact_rows(rows)
        if rows:
            blocks.append(
                TableBlock(
                    order=len(blocks),
                    table_index=sheet_index,
                    rows=rows,
                    section_index=None,
                    paragraph_index=sheet_index,
                    paragraph_path=f"xlsx/sheet/{sheet.title}",
                    page_index=sheet_index,
                )
            )
    workbook.close()
    return blocks


def _extract_xls(path: Path) -> list[DocumentBlock]:
    """Extract ordered text and table blocks from an XLS workbook."""
    try:
        workbook = pd.read_excel(path, sheet_name=None, header=None, dtype=str)
    except ImportError as exc:
        raise ValueError(
            "Legacy Excel .xls support requires xlrd to be installed. "
            "Install xlrd==1.2.0 in the backend environment."
        ) from exc
    blocks: list[DocumentBlock] = []
    for sheet_index, (sheet_name, frame) in enumerate(workbook.items()):
        rows = [
            tuple("" if pd.isna(value) else str(value).strip() for value in row)
            for row in frame.fillna("").values.tolist()
        ]
        rows = _compact_rows(rows)
        if rows:
            blocks.append(
                TableBlock(
                    order=len(blocks),
                    table_index=sheet_index,
                    rows=rows,
                    section_index=None,
                    paragraph_index=sheet_index,
                    paragraph_path=f"xls/sheet/{sheet_name}",
                    page_index=sheet_index,
                )
            )
    return blocks


def _extract_pptx(path: Path) -> list[DocumentBlock]:
    """Extract ordered text, tables, and images from a PPTX deck."""
    try:
        presentation = Presentation(str(path))
    except Exception as exc:  # pragma: no cover - validation path
        raise ValueError(f"Invalid or corrupted PPTX file: {path.name}") from exc

    blocks: list[DocumentBlock] = []
    image_directory = _new_image_directory()
    image_index = 0

    def append_image_block(
        image_bytes: bytes,
        image_name: str,
        *,
        slide_index: int,
        shape_index: int,
        paragraph_path: str,
    ) -> None:
        nonlocal image_index
        mime_type = mimetypes.guess_type(image_name)[0] or "application/octet-stream"
        image_path = _store_image(
            image_directory,
            image_index,
            image_name,
            mime_type,
            image_bytes,
        )
        blocks.append(
            ImageBlock(
                section_index=None,
                paragraph_index=slide_index,
                paragraph_path=paragraph_path,
                order=len(blocks),
                image_index=image_index,
                image_id=f"pptx-slide-{slide_index}-shape-{shape_index}",
                asset_path=image_name,
                image_path=image_path,
                mime_type=mime_type,
                page_index=slide_index,
            )
        )
        image_index += 1

    for slide_index, slide in enumerate(presentation.slides):
        for shape_index, shape in enumerate(slide.shapes):
            paragraph_path = f"pptx/slide/{slide_index + 1}/shape/{shape_index + 1}"

            if shape.has_table:
                rows: list[tuple[str, ...]] = []
                for row in shape.table.rows:
                    rows.append(tuple(cell.text.strip() for cell in row.cells))
                if rows:
                    blocks.append(
                        TableBlock(
                            order=len(blocks),
                            table_index=len(blocks),
                            rows=tuple(rows),
                            page_index=slide_index,
                            section_index=None,
                            paragraph_index=slide_index,
                            paragraph_path=paragraph_path,
                        )
                    )
                continue

            if shape.has_text_frame:
                text = shape.text.strip()
                if text:
                    blocks.append(
                        TextBlock(
                            section_index=None,
                            paragraph_index=slide_index,
                            paragraph_path=paragraph_path,
                            order=len(blocks),
                            text=text,
                            page_index=slide_index,
                        )
                    )

            if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                image = getattr(shape, "image", None)
                if image is None:
                    continue
                image_bytes = getattr(image, "blob", None)
                if not image_bytes:
                    continue
                image_name = (
                    getattr(image, "filename", None)
                    or f"slide-{slide_index + 1}-image-{shape_index + 1}.png"
                )
                append_image_block(
                    image_bytes,
                    image_name,
                    slide_index=slide_index,
                    shape_index=shape_index,
                    paragraph_path=paragraph_path,
                )

    return blocks


def _extract_zip_archive(
    path: Path, *, seen: set[str] | None = None, depth: int = 0
) -> list[DocumentBlock]:
    """Flatten supported files from a ZIP archive in natural archive order."""
    if depth > 16:
        return []
    archive_key = str(path.resolve())
    seen = seen if seen is not None else set()
    if archive_key in seen:
        return []
    seen.add(archive_key)

    blocks: list[DocumentBlock] = []
    with ZipFile(path) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            if not name or name.startswith("/"):
                continue
            lowered = name.lower()
            if lowered.endswith(".zip"):
                entry_bytes = archive.read(info.filename)
                if not entry_bytes:
                    continue
                with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as temp:
                    temp.write(entry_bytes)
                    nested_path = Path(temp.name)
                try:
                    try:
                        nested_blocks = _extract_zip_archive(
                            nested_path,
                            seen=seen,
                            depth=depth + 1,
                        )
                    except ValueError as exc:
                        log.warning(
                            "Skipping invalid nested archive member '%s': %s", name, exc
                        )
                        continue
                finally:
                    nested_path.unlink(missing_ok=True)
                blocks.extend(_reindex_blocks(nested_blocks, start_order=len(blocks)))
                continue

            suffix = Path(name).suffix.lower()
            if suffix not in {
                ".pdf",
                ".docx",
                ".pptx",
                ".xls",
                ".xlsx",
                ".hwp",
                ".hwpx",
                ".png",
                ".jpg",
                ".jpeg",
            }:
                continue
            entry_bytes = archive.read(info.filename)
            if not entry_bytes:
                continue
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp:
                temp.write(entry_bytes)
                extracted_path = Path(temp.name)
            try:
                try:
                    extracted_blocks = extract_document_content(extracted_path)
                except ValueError as exc:
                    log.warning("Skipping invalid archive member '%s': %s", name, exc)
                    continue
            finally:
                extracted_path.unlink(missing_ok=True)
            blocks.extend(_reindex_blocks(extracted_blocks, start_order=len(blocks)))
    return blocks


def _reindex_blocks(
    blocks: list[DocumentBlock], *, start_order: int = 0
) -> list[DocumentBlock]:
    return [
        replace(block, order=start_order + index) for index, block in enumerate(blocks)
    ]


def _extract_image_file(path: Path) -> list[DocumentBlock]:
    """Treat a raw image file as a single OCR-ready ImageBlock."""
    if not path.exists() or path.stat().st_size == 0:
        raise ValueError(f"Invalid or empty image file: {path.name}")

    suffix = path.suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff"}:
        raise ValueError(f"Unsupported image format: {path.suffix or '(no extension)'}")

    image_directory = _new_image_directory()
    mime_type = mimetypes.guess_type(path.name)[0]
    image_path = _store_image(
        image_directory,
        0,
        path.name,
        mime_type,
        path.read_bytes(),
    )
    return [
        ImageBlock(
            section_index=None,
            paragraph_index=None,
            paragraph_path=None,
            order=0,
            image_index=0,
            image_id=f"image-file-{path.stem}",
            asset_path=path.name,
            image_path=image_path,
            mime_type=mime_type,
            page_index=None,
            bbox=None,
        )
    ]


def _extract_hwp_hwpx(path: Path) -> list[DocumentBlock]:
    """Extract ordered text/table/image blocks from an HWP or HWPX file."""
    suffix = path.suffix.lower()
    if suffix == ".hwp":
        try:
            raw_bytes = path.read_bytes()
            if not raw_bytes:
                raise ValueError("Empty HWP file")
            converted = convert_hwp5(raw_bytes)
        except (Hwp5Error, ValueError, OSError, EOFError, TypeError) as exc:
            raise ValueError(f"Invalid or corrupted HWP file: {path.name}") from exc
        archive_source: str | Path | BytesIO = BytesIO(to_hwpx_bytes(converted.files))
    elif suffix == ".hwpx":
        if not path.exists() or path.stat().st_size == 0:
            raise ValueError(f"Invalid or corrupted HWPX file: {path.name}")
        archive_source = path
    else:
        raise ValueError(
            f"Unsupported HWP/HWPX format: {path.suffix or '(no extension)'}"
        )

    blocks: list[DocumentBlock] = []
    image_index = 0
    table_index = 0
    image_directory: Path | None = None
    with ZipFile(archive_source) as archive, TextExtractor(archive) as extractor:
        image_assets = _image_assets(archive)

        def append_text(
            text: str,
            section_index: int,
            paragraph_index: int,
            paragraph_path: str,
        ) -> None:
            if not text:
                return
            if (
                blocks
                and isinstance(blocks[-1], TextBlock)
                and blocks[-1].section_index == section_index
                and blocks[-1].paragraph_index == paragraph_index
            ):
                previous = blocks[-1]
                blocks[-1] = TextBlock(
                    section_index=section_index,
                    paragraph_index=paragraph_index,
                    paragraph_path=paragraph_path,
                    order=previous.order,
                    text=previous.text + text,
                    page_index=section_index,
                )
                return
            blocks.append(
                TextBlock(
                    section_index=section_index,
                    paragraph_index=paragraph_index,
                    paragraph_path=paragraph_path,
                    order=len(blocks),
                    text=text,
                    page_index=section_index,
                )
            )

        def append_image(
            picture: ET.Element,
            section_index: int,
            paragraph_index: int,
            paragraph_path: str,
        ) -> None:
            nonlocal image_index, image_directory
            image_ref = next(
                (
                    element.get("binaryItemIDRef")
                    for element in picture.iter()
                    if _local_name(element.tag) == "img"
                    and element.get("binaryItemIDRef")
                ),
                None,
            )
            if image_ref is None:
                raise ValueError(
                    f"Image in section {section_index}, paragraph {paragraph_index} "
                    "has no binary image reference."
                )
            asset_path = image_assets.get(image_ref)
            if asset_path is None:
                raise ValueError(
                    f"Image asset {image_ref!r} is missing from the manifest."
                )
            if asset_path not in archive.namelist():
                raise ValueError(
                    f"Image asset {image_ref!r} points to a file not embedded "
                    "in the document."
                )
            if image_directory is None:
                image_directory = _new_image_directory()
            mime_type = mimetypes.guess_type(asset_path)[0]
            image_path = _store_image(
                image_directory,
                image_index,
                asset_path,
                mime_type,
                archive.read(asset_path),
            )
            blocks.append(
                ImageBlock(
                    section_index=section_index,
                    paragraph_index=paragraph_index,
                    paragraph_path=paragraph_path,
                    order=len(blocks),
                    image_index=image_index,
                    image_id=image_ref,
                    asset_path=asset_path,
                    image_path=image_path,
                    mime_type=mime_type,
                    page_index=section_index,
                )
            )
            image_index += 1

        def append_table(
            table: ET.Element,
            section_index: int,
            paragraph_index: int,
            paragraph_path: str,
        ) -> None:
            nonlocal table_index
            rows: list[tuple[str, ...]] = []
            cell_images: list[ET.Element] = []
            for row in table.iter():
                if _local_name(row.tag) != "tr":
                    continue
                cells = [cell for cell in row if _local_name(cell.tag) == "tc"]
                if not cells:
                    continue

                cell_texts: list[str] = []
                for cell in cells:
                    paragraphs: list[str] = []

                    def collect_paragraphs(node: ET.Element) -> None:
                        for child in node:
                            tag = _local_name(child.tag)
                            if tag == "tbl":
                                continue
                            if tag == "p":
                                text = extractor.paragraph_text(child)
                                if text:
                                    paragraphs.append(text)
                            else:
                                collect_paragraphs(child)

                    collect_paragraphs(cell)
                    cell_texts.append("\n".join(paragraphs))
                    for picture in cell.iter():
                        if _local_name(picture.tag) == "pic":
                            cell_images.append(picture)
                rows.append(tuple(cell_texts))

            blocks.append(
                TableBlock(
                    order=len(blocks),
                    table_index=table_index,
                    rows=tuple(rows),
                    section_index=section_index,
                    paragraph_index=paragraph_index,
                    paragraph_path=paragraph_path,
                    page_index=section_index,
                )
            )
            table_index += 1
            for picture in cell_images:
                append_image(picture, section_index, paragraph_index, paragraph_path)

        def walk(
            node: ET.Element,
            paragraphs: dict[int, ParagraphInfo],
            section_index: int,
        ) -> None:
            for child in node:
                if _local_name(child.tag) != "p":
                    walk(child, paragraphs, section_index)
                    continue

                info = paragraphs.get(id(child))
                if info is None:
                    raise RuntimeError(
                        "Paragraph metadata is missing during document traversal."
                    )
                paragraph_index = info.index
                paragraph_path = info.path
                for run in child:
                    if _local_name(run.tag) == "run":
                        items = run
                    else:
                        items = (run,)
                    for item in items:
                        tag = _local_name(item.tag)
                        if tag == "pic":
                            append_image(
                                item, section_index, paragraph_index, paragraph_path
                            )
                        elif tag == "tbl":
                            append_table(
                                item, section_index, paragraph_index, paragraph_path
                            )
                        elif any(
                            _local_name(nested.tag) == "p" for nested in item.iter()
                        ):
                            walk(item, paragraphs, section_index)
                        else:
                            append_text(
                                _child_text(extractor, item),
                                section_index,
                                paragraph_index,
                                paragraph_path,
                            )

        for section in extractor.iter_sections():
            paragraph_infos = {
                id(info.element): info for info in extractor.iter_paragraphs(section)
            }
            walk(section.element, paragraph_infos, section.index)

    return blocks


def extract_document_content(source: str | Path) -> list[DocumentBlock]:
    """Return text, tables, and images in document order.

    HWP/HWPX blocks use section and paragraph positions. PDF blocks use a
    zero-based page index and page-relative bounding box. Image files are
    written under ``backend/storage/extracted-images`` and referenced by
    ``ImageBlock.image_path``. Call :func:`cleanup_extracted_images` after OCR.
    """
    path = Path(source)
    suffix = path.suffix.lower()
    if suffix in {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff"}:
        return _extract_image_file(path)
    if suffix == ".zip":
        return _extract_zip_archive(path)
    if suffix == ".pdf":
        return _extract_pdf(path)
    if suffix == ".docx":
        if os.getenv("DOCX_PDF_CONVERSION", "false").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            temp_dir = Path(tempfile.mkdtemp(prefix="docx-pdf-"))
            try:
                pdf_path = convert_docx_to_pdf(path, output_dir=temp_dir)
                return _extract_pdf(pdf_path)
            except Exception as exc:
                log.warning(
                    "DOCX->PDF conversion failed for '%s'; falling back to native DOCX extraction: %s",
                    path,
                    exc,
                )
            finally:
                for candidate in list(temp_dir.iterdir()):
                    candidate.unlink(missing_ok=True)
                if temp_dir.exists() and not any(temp_dir.iterdir()):
                    temp_dir.rmdir()
        return _extract_docx(path)
    if suffix == ".pptx":
        return _extract_pptx(path)
    if suffix == ".xls":
        return _extract_xls(path)
    if suffix == ".xlsx":
        return _extract_xlsx(path)
    if suffix in {".hwp", ".hwpx"}:
        if os.getenv("HWP_CONVERSION_ENABLED", "false").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            from app.services.document_conversion_adapter import normalize_to_pdf

            with tempfile.TemporaryDirectory(prefix="hwp-pdf-") as temp_dir:
                pdf_path = normalize_to_pdf(path, output_dir=temp_dir)
                return _extract_pdf(pdf_path)
        return _extract_hwp_hwpx(path)
    raise ValueError(f"Unsupported document format: {path.suffix or '(no extension)'}")
