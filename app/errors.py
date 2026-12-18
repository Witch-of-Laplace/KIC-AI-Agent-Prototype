"""화면에 보일 짧은 한국어 오류 문구 (#35). 원문 오류는 로그에만 남긴다."""

from __future__ import annotations

import logging
import re

from llm_mode import LLMUnavailable

from kic_proxy_agent.ingest.edgar_client import EdgarError
from kic_proxy_agent.llm.runtime import LLMQuotaError

log = logging.getLogger("kic_app")

QUOTA = "AI 사용 한도에 걸렸습니다. 잠시 뒤 다시 시도해 주세요."
TIMEOUT = "AI 응답이 늦어 중단했습니다. 다시 시도해 주세요."
DB = "저장소 연결이 잠시 끊겼습니다. 새로고침 후 다시 시도해 주세요."
MAX_STORED = 160

# 저장된 오류 문자열(실행 기록·작업)에서 알아볼 표시 → 문구
_STORED_PATTERNS = (
    (re.compile(r"RESOURCE_EXHAUSTED|\b429\b|credit balance|QuotaError", re.IGNORECASE), QUOTA),
    (re.compile(r"Timeout|timed out", re.IGNORECASE), TIMEOUT),
    (re.compile(r"OperationalError|InterfaceError"), DB),
)


def _is_db_error(exc: BaseException) -> bool:
    try:
        import psycopg
    except ImportError:
        return False
    return isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if any("Timeout" in c.__name__ for c in type(exc).__mro__):
        return True  # httpx.TimeoutException, subprocess.TimeoutExpired 등
    return "Timeout" in str(exc)  # GeminiError("Gemini 연결 실패: ReadTimeout ...")


def friendly_error(exc: BaseException) -> str:
    """예외를 담당자용 한 줄로 바꾼다. 원문은 로그로 보낸다."""
    log.warning("화면 오류: %s: %s", type(exc).__name__, exc, exc_info=exc)
    if isinstance(exc, LLMQuotaError) or getattr(exc, "status_code", None) == 429:
        return QUOTA
    if isinstance(exc, (EdgarError, LLMUnavailable)):
        return str(exc)
    if _is_db_error(exc):
        return DB
    if _is_timeout(exc):
        return TIMEOUT
    return f"처리 중 오류가 났습니다 ({type(exc).__name__})"


def friendly_stored(text: str | None) -> str:
    """저장된 오류 문자열을 화면용으로. 아는 유형은 안내문, 나머지는 줄여서 보인다."""
    if not text:
        return ""
    for pattern, message in _STORED_PATTERNS:
        if pattern.search(text):
            return message
    text = " ".join(text.split())
    return text if len(text) <= MAX_STORED else text[: MAX_STORED - 1] + "…"
