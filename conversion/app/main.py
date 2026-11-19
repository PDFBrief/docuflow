import os
import shutil
import subprocess
import tempfile
import base64
import hashlib
from pathlib import Path
from pathlib import PurePosixPath

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from pydantic import ValidationError
from .hwp_editing import HwpEditInput, HwpEditFailure, converter_binary, edit_native_hwp

app = FastAPI()


def _find_soffice() -> str:
    soffice = shutil.which("soffice")
    if soffice:
        return soffice
    raise RuntimeError("LibreOffice not found")


def _convert_docx_to_pdf(input_path: Path, output_dir: Path) -> Path:
    soffice = _find_soffice()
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
            str(output_dir),
            str(input_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr or result.stdout or "DOCX conversion failed")

    pdf_path = output_dir / f"{input_path.stem}.pdf"
    if not pdf_path.exists():
        raise RuntimeError(f"PDF was not produced for {input_path.name}")
    return pdf_path


def _convert_hwp_to_pdf(input_path: Path, output_dir: Path) -> Path:
    converter = os.getenv("HWP_CONVERTER_BIN", "ahwp").strip() or "ahwp"
    font_dir = os.getenv("HWP_FONT_DIR", "").strip()
    if font_dir and not Path(font_dir).is_dir():
        raise RuntimeError(
            f"HWP_FONT_DIR must point to a directory in the conversion container: {font_dir}"
        )

    out_pdf = output_dir / f"{input_path.stem}.pdf"
    cmd = [converter, "render", str(input_path), "-o", str(out_pdf)]
    if font_dir:
        cmd.extend(["--font-dir", font_dir])

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=300,
        encoding="utf-8",
    )
    if result.returncode != 0:
        raise RuntimeError(
            result.stderr or result.stdout or "HWP/HWPX conversion failed"
        )

    if not out_pdf.exists():
        raise RuntimeError(f"HWP/HWPX conversion produced no PDF: {out_pdf}")
    return out_pdf


@app.post("/convert")
async def convert(file: UploadFile = File(...)):
    filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not filename:
        raise HTTPException(status_code=400, detail="A filename is required.")
    suffix = Path(filename).suffix.lower()
    if suffix not in {".docx", ".hwp", ".hwpx"}:
        raise HTTPException(status_code=415, detail=f"Unsupported file type: {suffix}")

    work_dir = Path(tempfile.mkdtemp(prefix="docuflow-convert-"))
    # hwp-cli repeats the output stem in its atomic-save path. A 64-character
    # storage hash can exceed Windows MAX_PATH during the ACL step.
    # Keep internal paths short; FileResponse retains the client's filename.
    input_path = work_dir / f"source{suffix}"
    output_dir = work_dir / "out"
    output_dir.mkdir()
    try:
        max_bytes = int(os.getenv("CONVERSION_MAX_FILE_BYTES", str(50 * 1024 * 1024)))
        size = 0
        with input_path.open("wb") as input_file:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise HTTPException(
                        status_code=413, detail="Uploaded file exceeds the size limit."
                    )
                input_file.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")

        if suffix == ".docx":
            pdf_path = _convert_docx_to_pdf(input_path, output_dir)
        else:
            pdf_path = _convert_hwp_to_pdf(input_path, output_dir)
        if not pdf_path.is_file() or pdf_path.stat().st_size == 0:
            raise RuntimeError("Conversion did not produce a non-empty PDF.")
        return FileResponse(
            pdf_path,
            media_type="application/pdf",
            filename=f"{PurePosixPath(filename).stem}.pdf",
            background=BackgroundTask(shutil.rmtree, work_dir, ignore_errors=True),
        )
    except Exception:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise
    finally:
        await file.close()


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/edit/hwp")
async def edit_hwp(file: UploadFile = File(...), edit: str = Form(...)):
    work_dir = None
    try:
        if Path(file.filename or "").suffix.lower() != ".hwp":
            raise HTTPException(415, "HWP 원본 파일이 필요합니다.")
        try:
            request = HwpEditInput.model_validate_json(edit, strict=True)
        except ValidationError:
            raise HTTPException(
                422, "수정할 항목 또는 변경 전·후 문자열을 확인해 주세요."
            ) from None
        work_dir = Path(tempfile.mkdtemp(prefix="df-hwp-edit-"))
        source = work_dir / "source.hwp"
        max_bytes = int(os.getenv("CONVERSION_MAX_FILE_BYTES", str(50 * 1024 * 1024)))
        size = 0
        with source.open("wb") as stream:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise HTTPException(
                        413, "수정할 HWP 파일이 업로드 크기 제한을 넘었습니다."
                    )
                stream.write(chunk)
        if not size:
            raise HTTPException(400, "비어 있는 파일은 수정할 수 없습니다.")
        content, count, before, source_hash = await run_in_threadpool(
            edit_native_hwp, source, request, work_dir
        )
        if content is not None and len(content) > max_bytes:
            raise HTTPException(413, "수정된 HWP 파일이 크기 제한을 넘었습니다.")
        return dict(
            format="hwp",
            source_sha256=source_hash,
            output_sha256=(
                hashlib.sha256(content).hexdigest() if content is not None else None
            ),
            content=(
                base64.b64encode(content).decode("ascii")
                if content is not None
                else None
            ),
            replacement_count=count,
            before_values=before,
        )
    except HwpEditFailure as error:
        raise HTTPException(error.status_code, str(error)) from None
    finally:
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)
        await file.close()
