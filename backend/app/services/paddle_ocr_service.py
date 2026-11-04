from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence
from importlib.metadata import version, PackageNotFoundError
import hashlib
import json
import threading
from functools import lru_cache

from app.core.config import is_vultr_gpu
from app.services.text_extractor import ImageBlock, TableBlock, TextBlock

# The GPU image contains both CUDA 12 (Torch) and CUDA 11 (Paddle) libraries.
# Both ship libnccl.so.2; the Docker image preloads an isolated Torch NCCL copy.
# Preserve the existing import behaviour outside the Vultr deployment.
if is_vultr_gpu():
    import torch

try:
    from paddleocr import PaddleOCR
except ImportError:  # pragma: no cover
    PaddleOCR = None


@dataclass(frozen=True)
class OCRResult:
    image_path: Path
    text: str
    confidence: float | None = None
    language: str = "ko"


class PaddleOCRService:
    """Wrapper around PaddleOCR for extracted document images."""

    def __init__(
        self,
        *,
        language: str = "korean",
        show_log: bool = False,
        use_gpu: bool | None = None,
    ) -> None:
        self.language = language
        self.show_log = show_log
        self.use_gpu = use_gpu
        self._engine: Any | None = None
        self._engine_lock = threading.RLock()

    def cache_signature(self) -> str:
        try:
            release = version("paddleocr")
        except PackageNotFoundError:
            release = "missing"
        settings = ["ocr-v1", release, self.language, self.use_gpu]
        return hashlib.sha256(json.dumps(settings).encode()).hexdigest()

    def _create_engine(self) -> Any:
        if PaddleOCR is None:
            raise RuntimeError(
                "PaddleOCR is not installed. Install paddleocr and the matching "
                "paddlepaddle package for this environment before running OCR."
            )

        kwargs: dict[str, Any] = {
            "lang": self.language,
        }
        if is_vultr_gpu():
            # Do not silently retry with automatic device selection in GPU mode.
            return PaddleOCR(**kwargs, device="gpu:0")
        if self.use_gpu is not None:
            kwargs["use_gpu"] = self.use_gpu
        try:
            return PaddleOCR(**kwargs)
        except TypeError:
            kwargs.pop("use_gpu", None)
            return PaddleOCR(**kwargs)

    @property
    def engine(self) -> Any:
        with self._engine_lock:
            if self._engine is None:
                self._engine = self._create_engine()
            return self._engine

    @staticmethod
    def _extract_text(raw_result: Any) -> tuple[list[str], list[float]]:
        texts: list[str] = []
        confidences: list[float] = []

        def _dict_get(node: Any, *keys: str) -> Any:
            for key in keys:
                if isinstance(node, dict) and key in node:
                    return node[key]
                if hasattr(node, key):
                    return getattr(node, key)
            return None

        def walk(node: Any) -> None:
            if node is None:
                return

            if isinstance(node, dict):
                for key in ("text", "rec_texts", "transcription", "content"):
                    value = _dict_get(node, key)
                    if isinstance(value, str):
                        cleaned = value.strip()
                        if cleaned:
                            texts.append(cleaned)
                    elif isinstance(value, (list, tuple)):
                        for item in value:
                            if isinstance(item, str):
                                cleaned = item.strip()
                                if cleaned:
                                    texts.append(cleaned)
                            elif isinstance(item, dict):
                                walk(item)
                for key in ("confidence", "rec_scores", "score", "scores"):
                    value = _dict_get(node, key)
                    if isinstance(value, (int, float)):
                        confidences.append(float(value))
                    elif isinstance(value, (list, tuple)):
                        for item in value:
                            if isinstance(item, (int, float)):
                                confidences.append(float(item))
                for key, value in node.items():
                    if key not in {
                        "text",
                        "rec_texts",
                        "transcription",
                        "content",
                        "confidence",
                        "rec_scores",
                        "score",
                        "scores",
                    }:
                        walk(value)
                return

            if isinstance(node, tuple):
                if len(node) >= 2 and isinstance(node[0], str):
                    cleaned = str(node[0]).strip()
                    if cleaned:
                        texts.append(cleaned)
                    if isinstance(node[1], (int, float)):
                        confidences.append(float(node[1]))
                    return
                for item in node:
                    walk(item)
                return

            if isinstance(node, list):
                for item in node:
                    walk(item)
                return

            # 아래 코드로 인해 이미지 파일 경로 및 불필요한 문자열이 들어가는 문제 있음
            # 추후 문제 없으면 삭제 예정
            # if isinstance(node, str):
            #     cleaned = node.strip()
            #     if cleaned:
            #         texts.append(cleaned)
            #         print(f"(str) item: {cleaned}")

        walk(raw_result)
        return texts, confidences

    def ocr_file(self, image_path: str | Path) -> OCRResult:
        path = Path(image_path)
        if not path.exists():
            raise FileNotFoundError(f"OCR image not found: {path}")

        # Paddle predictors are shared to avoid five model copies, but inference
        # on the same predictor must not run concurrently.
        with self._engine_lock:
            result = self.engine.ocr(str(path))
        texts, confidences = self._extract_text(result)
        normalized = " ".join(texts).strip()
        confidence = None
        if confidences:
            confidence = sum(confidences) / len(confidences)
        return OCRResult(
            image_path=path,
            text=normalized,
            confidence=confidence,
            language=self.language,
        )

    def ocr_files(self, image_paths: Iterable[str | Path]) -> list[OCRResult]:
        return [self.ocr_file(path) for path in image_paths]


@lru_cache(maxsize=4)
def _shared_service(language: str, gpu_runtime: bool):
    return PaddleOCRService(language=language)


_shared_service_lock = threading.Lock()


def shared_ocr_service(language: str = "korean"):
    # lru_cache alone can construct duplicate values on simultaneous cache misses.
    with _shared_service_lock:
        return _shared_service(language, is_vultr_gpu())


def ocr_image_file(
    image_path: str | Path,
    *,
    language: str = "korean",
    show_log: bool = False,
    use_gpu: bool | None = None,
) -> OCRResult:
    return PaddleOCRService(
        language=language,
        show_log=show_log,
        use_gpu=use_gpu,
    ).ocr_file(image_path)


def ocr_image_blocks(
    blocks: Sequence[Any],
    *,
    language: str = "korean",
    show_log: bool = False,
    use_gpu: bool | None = None,
) -> dict[int, str]:
    """OCR all image blocks in document order and return block order -> text."""
    service = PaddleOCRService(
        language=language,
        show_log=show_log,
        use_gpu=use_gpu,
    )
    ocr_by_order: dict[int, str] = {}
    for block in blocks:
        image_path = getattr(block, "image_path", None)
        if image_path is None:
            continue
        ocr_by_order[block.order] = service.ocr_file(image_path).text
    return ocr_by_order


def _table_to_text(rows: Sequence[Sequence[str | None]]) -> str:
    formatted_rows: list[str] = []
    for row in rows:
        cells = ["" if cell is None else str(cell).strip() for cell in row]
        formatted_rows.append(" | ".join(cells))
    return "\n".join(formatted_rows).strip()


def iter_block_text_entries(
    blocks: Sequence[Any],
    *,
    ocr_service: PaddleOCRService | None = None,
) -> list[dict[str, Any]]:
    """Return ordered block metadata with type labels and final text content."""
    service = ocr_service or PaddleOCRService()
    entries: list[dict[str, Any]] = []

    for block in blocks:
        kind = getattr(block, "kind", None)
        if kind == "text":
            text = str(getattr(block, "text", "")).strip()
            entries.append(
                {
                    "order": getattr(block, "order", len(entries)),
                    "kind": "TEXT",
                    "text": text,
                }
            )
        elif kind == "table":
            rows = tuple(getattr(block, "rows", ()))
            entries.append(
                {
                    "order": getattr(block, "order", len(entries)),
                    "kind": "TABLE",
                    "text": _table_to_text(rows),
                }
            )
        elif kind == "image":
            image_path = getattr(block, "image_path", None)
            text = ""
            if image_path is not None:
                text = service.ocr_file(image_path).text
            entries.append(
                {
                    "order": getattr(block, "order", len(entries)),
                    "kind": "IMAGE_OCR",
                    "text": text.strip(),
                }
            )

    return entries


def build_ordered_document_text(
    blocks: Sequence[Any],
    *,
    ocr_service: PaddleOCRService | None = None,
) -> str:
    """Render document blocks in their original order as a labeled plain-text export."""
    entries = iter_block_text_entries(blocks, ocr_service=ocr_service)
    lines: list[str] = []
    for entry in entries:
        text = entry["text"].strip()
        if not text:
            continue
        lines.append(f"[{entry['kind']}] block_order={entry['order']}")
        lines.append(text)
    return "\n\n".join(lines)


def export_ordered_document_text(
    blocks: Sequence[Any],
    output_path: str | Path,
    *,
    ocr_service: PaddleOCRService | None = None,
) -> str:
    """Write ordered document text with block-type labels and return the text."""
    text = build_ordered_document_text(blocks, ocr_service=ocr_service)
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text
