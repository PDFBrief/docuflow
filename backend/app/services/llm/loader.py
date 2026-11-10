from app.services.processing_diagnostics import diagnostic_stage, diagnosed
import logging
import os
from dataclasses import dataclass
import httpx
from dotenv import load_dotenv
from app.core.config import BACKEND_ROOT, ollama_gpu_layers
from app.services.model_concurrency import inference_slot, async_inference_slot
from app.services.pipeline_runtime import is_async_pipeline, await_io, blocking_work

SYSTEM_PROMPT = (
    "당신은 한국어 문서 요약 도우미입니다. 제공된 문서에 있는 사실만 사용하여 한국어로 요약하세요. "
    "금액, 날짜, 지원 대상, 신청 조건을 정확히 유지하세요. 문서에 없는 정보는 추측하지 마세요. "
    "OCR 오류로 의미가 불명확한 부분은 확인 필요로 표시하세요."
    "**같은 마크 다운은 제거해주세요."
)


@dataclass(frozen=True)
class Ollama:
    model: str
    base_url: str
    context: int
    gpu_layers: int
    keep_alive: str
    timeout: float

    # 오류 확인용 코드: 연결·시간 초과·JSON 응답 오류까지 기록한다.
    @diagnosed("summary_request")
    def _post(self, payload):
        if is_async_pipeline():
            return await_io(self._apost(payload))
        with inference_slot("LLM_MAX_CONCURRENCY", 5), httpx.Client(
            base_url=self.base_url, timeout=self.timeout, trust_env=False
        ) as client:
            response = client.post("/api/generate", json=payload)
            # 오류 확인용 코드: HTTP 실패 시 Ollama가 반환한 원인을 기록한다.
            if response.is_error:
                logging.getLogger(__name__).error(
                    "Ollama request failed | endpoint=/api/generate | model=%s | status=%s | response=%s",
                    self.model,
                    response.status_code,
                    response.text[:2000],
                )
            response.raise_for_status()
            data = response.json()
        if data.get("error"):
            raise RuntimeError(str(data["error"]))
        return data

    async def _apost(self, payload):
        async with async_inference_slot("LLM_MAX_CONCURRENCY", 5):
            async with httpx.AsyncClient(
                base_url=self.base_url, timeout=self.timeout, trust_env=False
            ) as client:
                response = await client.post("/api/generate", json=payload)
                if response.is_error:
                    logging.getLogger(__name__).error(
                        "Ollama request failed | endpoint=/api/generate | model=%s | status=%s | response=%s",
                        self.model,
                        response.status_code,
                        response.text[:2000],
                    )
                response.raise_for_status()
                data = response.json()
        if data.get("error"):
            raise RuntimeError(str(data["error"]))
        return data

    def _summary_payload(self, text):
        return {
            "model": self.model,
            "system": SYSTEM_PROMPT,
            "prompt": text,
            "stream": False,
            "think": False,
            "keep_alive": self.keep_alive,
            "options": {
                "num_ctx": self.context,
                "num_gpu": self.gpu_layers,
                "num_predict": 512,
                "temperature": 0.2,
            },
        }

    @staticmethod
    def _summary_result(data):
        answer = data.get("response")
        if (
            data.get("done") is not True
            or not isinstance(answer, str)
            or not answer.strip()
        ):
            raise RuntimeError("Ollama returned an empty summary.")
        return answer.strip()

    def summarize(self, text: str) -> str:
        return self._summary_result(self._post(self._summary_payload(text)))

    async def asummarize(self, text: str) -> str:
        with diagnostic_stage(
            "summary_request", model=self.model, endpoint="/api/generate"
        ):
            return self._summary_result(await self._apost(self._summary_payload(text)))

    def unload(self):
        self._post(
            {"model": self.model, "prompt": "", "stream": False, "keep_alive": 0}
        )


def get_llm():
    blocking_work(load_dotenv, BACKEND_ROOT / ".env", override=False)
    llm = Ollama(
        os.getenv("LLM_MODEL_NAME", "qwen3:1.7b"),
        os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/"),
        int(os.getenv("LLM_CONTEXT_SIZE", "2048")),
        ollama_gpu_layers("LLM_GPU_LAYERS"),
        os.getenv("LLM_KEEP_ALIVE", "10m"),
        float(os.getenv("LLM_TIMEOUT_SECONDS", "180")),
    )
    # The first actual request loads the model; avoid duplicate warmup requests.
    return llm
