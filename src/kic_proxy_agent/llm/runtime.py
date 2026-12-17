"""LLM 런타임 공통 계층 (이슈 #10 1/2): 모델 슬롯, 디스크 캐시, 토큰·원화 비용 집계, Langfuse.

`anthropic`·`openai`·`langfuse`는 선택 extra이므로 실제 호출 시에만 lazy import한다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[3] / "data" / "cache" / "llm"
DEFAULT_USD_TO_KRW = 1400.0
DEFAULT_TIMEOUT_SEC = 60.0
_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)
_FENCE_SEARCH_RE = re.compile(r"```(?:json)?\s*\n?(.*?)\n?```", re.DOTALL | re.IGNORECASE)
_LOG = logging.getLogger(__name__)


class ModelRole(StrEnum):
    """기획서 p.6 역할별 LLM 슬롯 (Claude: 에이전트, GPT: 이종 교차 검토, mini: 추출 폴백)."""

    CLAUDE = "claude"
    GPT = "gpt"
    MINI = "mini"


DEFAULT_MODELS: dict[ModelRole, str] = {
    ModelRole.CLAUDE: "claude-sonnet-5-5",
    ModelRole.GPT: "gpt-4o",
    ModelRole.MINI: "gpt-4o-mini",
}
MODEL_ENV_VARS: dict[ModelRole, str] = {
    ModelRole.CLAUDE: "KIC_CLAUDE_MODEL",
    ModelRole.GPT: "KIC_GPT_MODEL",
    ModelRole.MINI: "KIC_MINI_MODEL",
}
LEGACY_MODEL_ENV_VARS: dict[ModelRole, str] = {
    ModelRole.CLAUDE: "AGENT_MODEL",
    ModelRole.GPT: "AUDITOR_MODEL",
    ModelRole.MINI: "EXTRACTOR_MODEL",
}


def read_llm_dotenv(dotenv_path: Path | None = None) -> dict[str, str]:
    """선택적 로컬 `.env` 파서 — `os.environ`을 오염시키거나 비밀값을 출력하지 않는다."""
    candidates = (
        [dotenv_path]
        if dotenv_path is not None
        else [Path.cwd() / ".env", Path(__file__).resolve().parents[3] / ".env"]
    )
    for p in candidates:
        if p.is_file():
            out: dict[str, str] = {}
            for raw in p.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.removeprefix("export ").partition("=")
                key = k.strip()
                val = v.strip().strip('"').strip("'")
                if key and val:
                    out[key] = val
            return out
    return {}


DEFAULT_PRICING_USD_PER_1M: dict[str, tuple[float, float]] = {
    "claude-opus-4-5": (5.00, 25.00),
    "claude-opus-4": (15.00, 75.00),
    "claude-opus": (15.00, 75.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-4-5-20250929": (3.00, 15.00),
    "claude-sonnet": (3.00, 15.00),
    "claude-3-7-sonnet": (3.00, 15.00),
    "claude-3-5-sonnet": (3.00, 15.00),
    "claude-haiku": (0.80, 4.00),
    "opus": (15.00, 75.00),
    "sonnet": (3.00, 15.00),
    "haiku": (0.80, 4.00),
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "o3-mini": (1.10, 4.40),
    # Gemini 표준 유료 단가, 출력은 생각 토큰 포함 (aistudio.google.com/docs/pricing, 2026-12-17)
    "gemini-4-carbon": (4.00, 20.00),
    "gemini-4-neon": (3.00, 15.00),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-3.8-flash": (1.50, 7.50),  # 2027-01-01부터의 단가. 2026-12-31까지는 절반
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "mock": (0.0, 0.0),
}


@dataclass(frozen=True)
class RawLLMResponse:
    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached: bool = False
    provider: str = ""
    cost_usd: float | None = None  # 공급자가 직접 보고한 API 정가 환산 비용 (claude_cli)


ProviderCaller = Callable[[str, str, str, float, int], RawLLMResponse]


@dataclass(frozen=True)
class LLMCallRecord:
    role: str
    provider: str
    model: str
    operation: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    cost_krw: float
    cached: bool
    latency_ms: float
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    metadata: dict[str, Any] = field(default_factory=dict)
    reported_cost_usd: float | None = None


def estimate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    *,
    pricing: dict[str, tuple[float, float]] | None = None,
    usd_to_krw: float = DEFAULT_USD_TO_KRW,
) -> tuple[float, float]:
    table = pricing or DEFAULT_PRICING_USD_PER_1M
    rates = table.get(model)
    if rates is None:
        # 긴 접두어 우선 매칭 (예: "gpt-4o-mini-2024"가 "gpt-4o"보다 "gpt-4o-mini"에 먼저 매칭)
        matched = next(
            (
                v
                for k, v in sorted(table.items(), key=lambda kv: -len(kv[0]))
                if model.startswith(k)
            ),
            None,
        )
        if matched is None:
            _LOG.warning("미등록 LLM 모델 단가(%s) — 비용을 0원으로 집계합니다", model)
            return 0.0, 0.0
        rates = matched
    usd = (input_tokens * rates[0] + output_tokens * rates[1]) / 1_000_000.0
    return round(usd, 8), round(usd * usd_to_krw, 4)


def strip_json_fence(text: str) -> str:
    """마크다운 코드펜스·앞뒤 설명 문구가 섞인 LLM 응답에서 유효한 JSON 객체를 추출한다."""
    s = text.strip()
    if not s:
        return s
    if m := _FENCE_RE.match(s):
        return m.group(1).strip()
    first_fenced: str | None = None
    for m in _FENCE_SEARCH_RE.finditer(s):
        cand = m.group(1).strip()
        if first_fenced is None:
            first_fenced = cand
        try:
            json.loads(cand)
            return cand
        except ValueError:
            continue
    decoder = json.JSONDecoder()
    for i, ch in enumerate(s):
        if ch == "{":
            try:
                _, end = decoder.raw_decode(s, i)
                return s[i:end].strip()
            except ValueError:
                continue
    return first_fenced if first_fenced is not None else s


def is_retryable_llm_error(exc: Exception) -> bool:
    """일시적 장애(429·5xx·네트워크)만 재시도하고 인증/스키마/요청 오류(4xx)와 한도 중단은 즉시 실패한다."""
    if getattr(exc, "retryable", None) is False:
        return False
    if isinstance(exc, (ValueError, TypeError, KeyError, AttributeError)):
        return False
    status = getattr(exc, "status_code", None)
    return not (isinstance(status, int) and 400 <= status < 500 and status not in (408, 409, 429))


class LLMQuotaError(RuntimeError):
    """사용 한도 도달: 재시도하지 않고 일괄 실행 전체를 멈춘다 (백엔드 공통, #277)."""

    retryable = False


class LLMStoppedError(ValueError):
    """잘림·거절로 답을 끝까지 받지 못했다."""


class ResponseCache:
    """요청 해시 기반 디스크 JSON 응답 캐시 (`data/cache/llm/`, 스레드 안전·원자적 쓰기)."""

    def __init__(self, cache_dir: Path | None = None) -> None:
        self.cache_dir, self._lock = cache_dir or DEFAULT_CACHE_DIR, threading.Lock()

    @staticmethod
    def make_key(model: str, system: str, user: str, temperature: float, max_tokens: int) -> str:
        body = {"m": model, "s": system, "u": user, "t": temperature, "k": max_tokens}
        return hashlib.sha256(
            json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

    def _path(self, key: str) -> Path:
        return self.cache_dir / key[:2] / f"{key}.json"

    def get(self, key: str) -> RawLLMResponse | None:
        path = self._path(key)
        with self._lock:
            if not path.exists():
                return None
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
                raw_cost = d.get("cost_usd")
                return RawLLMResponse(
                    str(d["text"]),
                    str(d["model"]),
                    int(d.get("input_tokens", 0)),
                    int(d.get("output_tokens", 0)),
                    True,
                    str(d.get("provider", "cache")),
                    float(raw_cost) if isinstance(raw_cost, (int, float)) else None,
                )
            except (OSError, ValueError, KeyError, TypeError):
                return None

    def set(self, key: str, resp: RawLLMResponse, *, operation: str | None = None) -> None:
        path = self._path(key)
        data: dict[str, Any] = {
            k: getattr(resp, k)
            for k in ("text", "model", "input_tokens", "output_tokens", "provider")
        }
        if resp.cost_usd is not None:
            data["cost_usd"] = resp.cost_usd
        if operation:
            data["operation"] = operation
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                tmp.replace(path)
            except OSError:
                tmp.unlink(missing_ok=True)
                raise


class CostTracker:
    """모든 LLM 호출의 토큰·USD·원화(KRW) 비용을 스레드 안전하게 집계한다."""

    def __init__(
        self,
        *,
        usd_to_krw: float | None = None,
        pricing: dict[str, tuple[float, float]] | None = None,
    ) -> None:
        env_raw = (os.environ.get("KIC_USD_KRW_RATE") or "").strip()
        self.usd_to_krw = (
            float(usd_to_krw)
            if usd_to_krw is not None
            else (float(env_raw) if env_raw else DEFAULT_USD_TO_KRW)
        )
        self.pricing = pricing or DEFAULT_PRICING_USD_PER_1M
        self._lock = threading.Lock()
        self._records: list[LLMCallRecord] = []

    def record(
        self,
        role: str,
        provider: str,
        model: str,
        operation: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        *,
        cached: bool = False,
        latency_ms: float = 0.0,
        metadata: dict[str, Any] | None = None,
        cost_usd: float | None = None,
    ) -> LLMCallRecord:
        if cost_usd is not None and not cached and provider != "mock":
            usd, krw = round(cost_usd, 8), round(cost_usd * self.usd_to_krw, 4)
        else:
            usd, krw = (
                (0.0, 0.0)
                if cached or provider == "mock"
                else estimate_cost(
                    model,
                    input_tokens,
                    output_tokens,
                    pricing=self.pricing,
                    usd_to_krw=self.usd_to_krw,
                )
            )
        reported = round(cost_usd, 8) if (cost_usd is not None and provider != "mock") else None
        rec = LLMCallRecord(
            role,
            provider,
            model,
            operation,
            input_tokens,
            output_tokens,
            usd,
            krw,
            cached,
            round(latency_ms, 2),
            metadata=dict(metadata or {}),
            reported_cost_usd=reported,
        )
        with self._lock:
            self._records.append(rec)
        return rec

    def records(self) -> list[LLMCallRecord]:
        with self._lock:
            return list(self._records)

    def summary(self) -> dict[str, Any]:
        recs = self.records()
        by_role: dict[str, dict[str, Any]] = {}
        by_model: dict[str, dict[str, Any]] = {}
        for r in recs:
            for bucket, key in ((by_role, r.role), (by_model, r.model)):
                b = bucket.setdefault(key, {"calls": 0, "tokens": 0, "cost_krw": 0.0})
                b["calls"] += 1
                b["tokens"] += r.input_tokens + r.output_tokens
                b["cost_krw"] = round(b["cost_krw"] + r.cost_krw, 4)
        return {
            "total_calls": len(recs),
            "live_calls": sum(1 for r in recs if not r.cached and r.provider != "mock"),
            "cache_hits": sum(1 for r in recs if r.cached),
            "mock_calls": sum(1 for r in recs if r.provider == "mock"),
            "input_tokens": sum(r.input_tokens for r in recs),
            "output_tokens": sum(r.output_tokens for r in recs),
            "total_cost_usd": round(sum(r.cost_usd for r in recs), 8),
            "total_cost_krw": round(sum(r.cost_krw for r in recs), 4),
            "usd_to_krw": self.usd_to_krw,
            "by_role": by_role,
            "by_model": by_model,
        }


class LangfuseTracer:
    """Langfuse 선택 연동 래퍼 — 키·패키지 없거나 장애 시 조용히 무시."""

    def __init__(self, client: Any = None) -> None:
        if client is not None:
            self._client = client
        elif os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"):
            try:
                from langfuse import Langfuse  # type: ignore[import-not-found]

                self._client = Langfuse()
            except Exception:  # noqa: BLE001
                self._client = None
        else:
            self._client = None

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def log_generation(self, *, system: str, user: str, output: str, rec: LLMCallRecord) -> None:
        if self._client is None:
            return
        meta = {"cost_usd": rec.cost_usd, "cost_krw": rec.cost_krw, "cached": rec.cached}
        usage = {"input": rec.input_tokens, "output": rec.output_tokens}
        payload = {"system": system, "user": user}
        try:
            if hasattr(self._client, "trace"):
                tr = self._client.trace(name=rec.operation, metadata=rec.metadata)
                tr.generation(
                    name=f"{rec.operation}:{rec.role}",
                    model=rec.model,
                    input=payload,
                    output=output,
                    usage=usage,
                    metadata=meta,
                )
            elif hasattr(self._client, "start_generation"):
                gen = self._client.start_generation(
                    name=f"{rec.operation}:{rec.role}",
                    model=rec.model,
                    input=payload,
                    metadata={**rec.metadata, **meta},
                )
                gen.update(output=output, usage_details=usage)
                gen.end()
        except Exception:  # noqa: BLE001
            return


DEFAULT_ANTHROPIC_MIN_MAX_TOKENS = 4096


def anthropic_caller(
    api_key: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    min_max_tokens: int = DEFAULT_ANTHROPIC_MIN_MAX_TOKENS,
    thinking_type: str = "between_tools",
    effort: str = "low",
) -> ProviderCaller:
    """Anthropic SDK(Claude) 호출 래퍼 (lazy import + 연결 재사용·Sonnet 5.5 파라미터·중단 검증)."""
    client: Any = None
    lock = threading.Lock()

    def _call(model: str, system: str, user: str, _temp: float, max_tok: int) -> RawLLMResponse:
        nonlocal client
        if client is None:
            with lock:
                if client is None:
                    import anthropic  # type: ignore[import-not-found]

                    client = anthropic.Anthropic(api_key=api_key, timeout=timeout)
        effective_max = max(max_tok, min_max_tokens)
        # Sonnet 5.5는 temperature를 거부(400)하므로 넘기지 않고 thinking/effort로 제어한다 (#270)
        r = client.messages.create(
            model=model,
            max_tokens=effective_max,
            thinking={"type": thinking_type},
            output_config={"effort": effort},
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        stop_reason = getattr(r, "stop_reason", None)
        if stop_reason in ("max_tokens", "refusal"):
            raise LLMStoppedError(
                f"Anthropic 응답이 중단되었습니다 (stop_reason={stop_reason}, "
                f"model={model}, max_tokens={effective_max})"
            )
        u = r.usage
        text = "".join(
            getattr(b, "text", "") for b in r.content if getattr(b, "type", "text") == "text"
        )
        return RawLLMResponse(
            text,
            model,
            int(getattr(u, "input_tokens", 0)),
            int(getattr(u, "output_tokens", 0)),
            False,
            "anthropic",
        )

    return _call


def openai_caller(
    api_key: str, *, timeout: float = DEFAULT_TIMEOUT_SEC, json_mode: bool = True
) -> ProviderCaller:
    """OpenAI SDK(GPT·mini) 호출 래퍼 (연결 재사용·JSON 모드·추론 모델 파라미터 호환)."""
    client: Any = None
    lock = threading.Lock()

    def _call(model: str, system: str, user: str, temp: float, max_tok: int) -> RawLLMResponse:
        nonlocal client
        if client is None:
            with lock:
                if client is None:
                    import openai  # type: ignore[import-not-found]

                    client = openai.OpenAI(api_key=api_key, timeout=timeout)
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        kwargs: dict[str, Any] = {"model": model, "messages": msgs}
        if model.startswith(("o1", "o3", "o4", "gpt-5")):
            kwargs["max_completion_tokens"] = max_tok
        else:
            kwargs["max_tokens"] = max_tok
            kwargs["temperature"] = temp
        if json_mode and ("json" in system.lower() or "json" in user.lower()):
            kwargs["response_format"] = {"type": "json_object"}
        r = client.chat.completions.create(**kwargs)
        u = r.usage
        i_tok = int(getattr(u, "prompt_tokens", 0)) if u else 0
        o_tok = int(getattr(u, "completion_tokens", 0)) if u else 0
        return RawLLMResponse(
            r.choices[0].message.content or "", model, i_tok, o_tok, False, "openai"
        )

    return _call
