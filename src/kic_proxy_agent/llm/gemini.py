"""Gemini API 백엔드 (선택): `LLM_BACKEND=gemini`이면 세 역할을 모두 Gemini로 부른다. 기본은 꺼짐.

SDK 없이 httpx로 공식 REST `models.generateContent`를 부른다 (전용 패키지 추가 없음).
- 키는 `x-goog-api-key` 헤더로만 보내고, 오류 문구에서는 가린다.
- `maxOutputTokens`에는 생각 토큰이 포함되므로 하한을 넉넉히 둔다.
- `temperature`는 보내지 않는다 (Gemini 3.6 이후 모델은 무시한다).
- `store=false`로 프로젝트 로그 저장을 끈다 (Google의 남용 감시용 단기 로그는 별개).
문서(2026-12-17 확인): https://aistudio.google.com/api-reference/generate-content/generate-content
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from kic_proxy_agent.llm.runtime import (
    LLMQuotaError,
    LLMStoppedError,
    ModelRole,
    ProviderCaller,
    RawLLMResponse,
)

if TYPE_CHECKING:
    import httpx

BACKEND_NAME = "gemini"
PROVIDER = "gemini"
API_KEY_ENV_VAR = "GEMINI_API_KEY"
API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_GEMINI_TIMEOUT_SEC = 900.0
# SDK와 달리 caller 안에 재시도가 없어, 5xx·연결 오류 때 공통 재시도 간격(0.05초)으로는 너무 짧다.
MIN_RETRY_DELAY_SEC = 2.0
# 429는 분당 한도가 풀릴 만큼 더 기다린다. 끝내 안 풀리면 일일·지출 한도로 보고 멈춘다.
RATE_LIMIT_WAITS_SEC = (10.0, 20.0, 40.0)
# Google 권장 최소값이자 Carbon의 비스트리밍 응답 상한 (docs/whats-new-gemini-4-carbon)
MIN_OUTPUT_TOKENS = 32_768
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


class GeminiStoppedError(GeminiError, LLMStoppedError):
    """차단·잘림으로 답을 끝까지 받지 못함 (다른 백엔드의 잘림과 같게 처리된다)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class GeminiQuotaError(GeminiError, LLMQuotaError):
    """기다려도 429가 풀리지 않음."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=429, retryable=False)


def is_gemini_model(model: str) -> bool:
    return model.strip().lower().startswith("gemini-")


def parse_response(data: Any, model: str) -> RawLLMResponse:
    """generateContent 응답 → RawLLMResponse. 차단·잘림이면 이유를 담아 실패한다."""
    if not isinstance(data, dict):
        raise GeminiError(f"Gemini 응답이 객체가 아닙니다 (model={model})")
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason")
        raise GeminiStoppedError(
            f"Gemini가 답을 주지 않았습니다 (blockReason={reason}, model={model})"
        )
    cand = candidates[0]
    usage = data.get("usageMetadata") or {}
    # 생각 토큰은 candidatesTokenCount와 따로 오고 출력 단가로 과금된다
    thoughts = int(usage.get("thoughtsTokenCount") or 0)
    output = int(usage.get("candidatesTokenCount") or 0) + thoughts
    finish = cand.get("finishReason")
    if finish != "STOP":
        raise GeminiStoppedError(
            f"Gemini 응답이 중단되었습니다 (finishReason={finish}, model={model}, "
            f"출력 토큰={output}, 그중 생각={thoughts})",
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
            raise GeminiError(f"{API_KEY_ENV_VAR} 형식이 잘못되었습니다", status_code=401)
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
        failure: type[httpx.HTTPError] | None = None
        try:
            with httpx.Client(timeout=timeout, transport=transport) as client:
                for wait in (*RATE_LIMIT_WAITS_SEC, None):
                    resp = client.post(url, json=body, headers={"x-goog-api-key": key})
                    if resp.status_code != 429 or wait is None:
                        break
                    time.sleep(wait)
        except httpx.HTTPError as exc:
            failure = type(exc)
        if failure is not None:
            # 원래 예외에는 요청 헤더(키)가 달려 있어, __context__에도 안 남게 except 밖에서 던진다.
            # 읽기 시간 초과는 이미 과금됐을 수 있어 다시 부르지 않는다.
            raise GeminiError(
                f"Gemini 연결 실패: {failure.__name__} (model={model})",
                retryable=False if issubclass(failure, httpx.ReadTimeout) else None,
            )
        try:
            data = resp.json()
        except ValueError:
            data = None
        if resp.status_code != 200:
            err = data.get("error") if isinstance(data, dict) else None
            err = err if isinstance(err, dict) else {}
            detail = f"{err.get('status')}: {err.get('message')}".replace(key, "***")
            msg = f"Gemini 오류 {resp.status_code} (model={model}) {detail[:300]}"
            if resp.status_code == 429:
                raise GeminiQuotaError(msg)
            raise GeminiError(msg, status_code=resp.status_code)
        return parse_response(data, model)

    return _call
