import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from pathlib import PurePosixPath

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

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
    converter = os.getenv("HWP_CONVERTER_BIN", "hwp").strip() or "hwp"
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
