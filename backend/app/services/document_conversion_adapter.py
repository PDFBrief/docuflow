import os
import tempfile
from pathlib import Path

import requests


def normalize_to_pdf(
    file_path: str | Path, *, output_dir: str | Path | None = None
) -> Path:
    source = Path(file_path)
    if not source.exists():
        raise FileNotFoundError(f"File not found: {source}")

    suffix = source.suffix.lower()
    if suffix == ".pdf":
        return source

    if suffix not in {".hwp", ".hwpx"}:
        return source

    if output_dir is None:
        raise ValueError("An output directory is required for HWP/HWPX conversion.")

    return _call_conversion_service(source, Path(output_dir))


def _call_conversion_service(source: Path, output_dir: Path) -> Path:
    base_url = os.getenv("HWP_CONVERSION_SERVICE_URL", "").strip()
    if not base_url:
        raise RuntimeError("HWP_CONVERSION_SERVICE_URL is not configured")

    timeout = int(os.getenv("HWP_CONVERSION_TIMEOUT_SECONDS", "120"))
    output_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = output_dir / f"{source.stem}.pdf"

    with source.open("rb") as file_obj:
        response = requests.post(
            f"{base_url.rstrip('/')}/convert",
            files={"file": (source.name, file_obj)},
            timeout=timeout,
        )

    if response.status_code != 200:
        raise RuntimeError(
            f"Conversion service returned {response.status_code}: {response.text}"
        )
    if not response.content.startswith(b"%PDF-"):
        raise RuntimeError("Conversion service returned an invalid PDF response.")

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=output_dir, prefix=f".{source.stem}-", suffix=".part", delete=False
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(response.content)
        os.replace(temporary_path, pdf_path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return pdf_path
