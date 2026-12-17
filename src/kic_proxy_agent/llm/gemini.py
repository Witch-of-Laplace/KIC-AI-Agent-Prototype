"""Gemini API 백엔드 (선택): `LLM_BACKEND=gemini`이면 세 역할을 모두 Gemini로 부른다. 기본은 꺼짐.

SDK 없이 httpx로 공식 REST `models.generateContent`를 부른다 (전용 패키지 추가 없음).
- 키는 `x-goog-api-key` 헤더로만 보내고, 오류 문구에서는 가린다.
- `maxOutputTokens`에는 생각 토큰이 포함되므로 하한을 넉넉히 둔다.
- `temperature`는 보내지 않는다 (Gemini 3.6 이후 모델은 무시한다).
- `store=false`로 프로젝트 로그 저장을 끈다 (Google의 남용 감시용 단기 로그는 별개).
문서(2026-12-17 확인): https://aistudio.google.com/api-reference/generate-content/generate-content
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from kic_proxy_agent.llm.runtime import ModelRole, ProviderCaller, RawLLMResponse

if TYPE_CHECKING:
    import httpx

BACKEND_NAME = "gemini"
PROVIDER = "gemini"
API_KEY_ENV_VAR = "GEMINI_API_KEY"
API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_GEMINI_TIMEOUT_SEC = 300.0
# SDK와 달리 caller 안에 재시도가 없어, 429·503 때 공통 재시도 간격(0.05초)으로는 너무 짧다.
MIN_RETRY_DELAY_SEC = 2.0
# Carbon의 비스트리밍 응답 상한(32,768)보다 낮게 둔다.
MIN_OUTPUT_TOKENS = 16_384
# 셋 다 정식(stable) 모델이고 종료일 공지 없음 (aistudio.google.com/docs/deprecations, 2026-12-17)
GEMINI_DEFAULT_MODELS: dict[ModelRole, str] = {
    ModelRole.CLAUDE: "gemini-4-neon",
    ModelRole.GPT: "gemini-4-carbon",
    ModelRole.MINI: "gemini-3.5-flash-lite",
}
# claude_cli와 같은 방침(#150): 초안은 low, 감사·추출은 모델 기본값(Carbon medium, Flash-Lite minimal)
GEMINI_THINKING_LEVELS: dict[ModelRole, str] = {ModelRole.CLAUDE: "low"}


class GeminiError(RuntimeError):
    """Gemini 호출 실패. 재시도 여부는 runtime.is_retryable_llm_error가 두 속성으로 정한다."""

    def __init__(
        self, message: str, *, status_code: int | None = None, retryable: bool | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


def is_gemini_model(model: str) -> bool:
    return model.strip().lower().startswith("gemini-")


def parse_response(data: Any, model: str) -> RawLLMResponse:
    """generateContent 응답 → RawLLMResponse. 차단·잘림이면 이유를 담아 실패한다."""
    if not isinstance(data, dict):
        raise GeminiError(f"Gemini 응답이 객체가 아닙니다 (model={model})")
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason")
        raise GeminiError(
            f"Gemini가 답을 주지 않았습니다 (blockReason={reason}, model={model})", retryable=False
        )
    cand = candidates[0]
    usage = data.get("usageMetadata") or {}
    # 생각 토큰은 candidatesTokenCount와 따로 오고 출력 단가로 과금된다
    thoughts = int(usage.get("thoughtsTokenCount") or 0)
    output = int(usage.get("candidatesTokenCount") or 0) + thoughts
    finish = cand.get("finishReason")
    if finish != "STOP":
        raise GeminiError(
            f"Gemini 응답이 중단되었습니다 (finishReason={finish}, model={model}, "
            f"출력 토큰={output}, 그중 생각={thoughts})",
            retryable=False,
        )
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(str(p.get("text") or "") for p in parts if not p.get("thought"))
    if not text.strip():
        raise GeminiError(f"Gemini 응답이 비어 있습니다 (model={model})")
    return RawLLMResponse(
        text, model, int(usage.get("promptTokenCount") or 0), output, False, PROVIDER
    )


def gemini_caller(
    api_key: str,
    *,
    timeout: float = DEFAULT_GEMINI_TIMEOUT_SEC,
    thinking_level: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> ProviderCaller:
    """generateContent 호출 caller (`transport` 주입으로 단위 테스트에서 네트워크를 쓰지 않음)."""
    key = api_key.strip()

    def _call(model: str, system: str, user: str, _temp: float, max_tok: int) -> RawLLMResponse:
        import httpx

        # 헤더에 못 넣는 키는 httpx 오류 문구에 값이 드러날 수 있어 먼저 막는다
        if not (key.isascii() and key.isprintable()) or " " in key:
            raise GeminiError(f"{API_KEY_ENV_VAR} 형식이 잘못되었습니다", retryable=False)
        config: dict[str, Any] = {"maxOutputTokens": max(max_tok, MIN_OUTPUT_TOKENS)}
        if thinking_level:
            config["thinkingConfig"] = {"thinkingLevel": thinking_level}
        if "json" in system.lower() or "json" in user.lower():
            config["responseMimeType"] = "application/json"
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": config,
            "store": False,
        }
        url = f"{API_BASE}/{quote(model, safe='')}:generateContent"
        try:
            with httpx.Client(timeout=timeout, transport=transport) as client:
                resp = client.post(url, json=body, headers={"x-goog-api-key": key})
        except httpx.HTTPError as exc:
            # 원래 예외에는 요청 헤더(키)가 달려 있으므로 종류만 남긴다
            raise GeminiError(f"Gemini 연결 실패: {type(exc).__name__} (model={model})") from None
        try:
            data = resp.json()
        except ValueError:
            data = None
        if resp.status_code != 200:
            err = data.get("error") if isinstance(data, dict) else None
            err = err if isinstance(err, dict) else {}
            detail = f"{err.get('status')}: {err.get('message')}".replace(key, "***")
            raise GeminiError(
                f"Gemini 오류 {resp.status_code} (model={model}) {detail[:300]}",
                status_code=resp.status_code,
            )
        return parse_response(data, model)

    return _call
