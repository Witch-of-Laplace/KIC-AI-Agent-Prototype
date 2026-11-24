"""RealAgentLLMClient 골격 (이슈 #10 2/2): AgentLLMClient Protocol 구현 + Mock 폴백.

- Planner·Drafter·Synthesis → Claude, Auditor → GPT(이종 교차 검토), Block 3 추출 → mini.
- 역할별 API 키(또는 주입 caller)가 없으면 MockAgentLLMClient로 동작하며 모든 호출을 CostTracker에 기록.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from kic_proxy_agent import schemas as s
from kic_proxy_agent.llm import runtime as rt
from kic_proxy_agent.llm.client import MockAgentLLMClient, retry_with_backoff
from kic_proxy_agent.llm.runtime import ModelRole, ProviderCaller, RawLLMResponse

_M = TypeVar("_M", bound=BaseModel)


class RealAgentLLMClient:
    """AgentLLMClient Protocol 구현 — 키 없으면 Mock 폴백, 있으면 실모델·캐시·비용·Langfuse."""

    def __init__(
        self,
        *,
        anthropic_api_key: str | None = None,
        openai_api_key: str | None = None,
        models: dict[ModelRole, str] | None = None,
        cache: rt.ResponseCache | None = None,
        cache_dir: Path | None = None,
        use_cache: bool = True,
        cost_tracker: rt.CostTracker | None = None,
        tracer: rt.LangfuseTracer | None = None,
        usd_to_krw: float | None = None,
        callers: dict[ModelRole, ProviderCaller] | None = None,
        fallback_mock: MockAgentLLMClient | None = None,
        force_mock: bool = False,
        max_retries: int = 3,
        retry_delay_sec: float = 0.05,
    ) -> None:
        self._anthropic_key = anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY") or None
        self._openai_key = openai_api_key or os.environ.get("OPENAI_API_KEY") or None
        self.models = {
            r: (models or {}).get(r) or os.environ.get(rt.MODEL_ENV_VARS[r]) or rt.DEFAULT_MODELS[r]
            for r in ModelRole
        }
        self.cache = cache or (rt.ResponseCache(cache_dir) if use_cache else None)
        self.cost_tracker = cost_tracker or rt.CostTracker(usd_to_krw=usd_to_krw)
        self.tracer = tracer or rt.LangfuseTracer()
        self._callers, self._mock = dict(callers or {}), fallback_mock or MockAgentLLMClient()
        self.force_mock, self.max_retries, self.retry_delay_sec = (
            force_mock,
            max_retries,
            retry_delay_sec,
        )

    def has_live_backend(self, role: ModelRole) -> bool:
        if self.force_mock:
            return False
        if role in self._callers:
            return True
        return bool(self._anthropic_key if role is ModelRole.CLAUDE else self._openai_key)

    def _resolve_caller(self, role: ModelRole) -> tuple[str, ProviderCaller]:
        if role in self._callers:
            return ("anthropic" if role is ModelRole.CLAUDE else "openai", self._callers[role])
        if role is ModelRole.CLAUDE and self._anthropic_key:
            return "anthropic", rt.anthropic_caller(self._anthropic_key)
        if role in (ModelRole.GPT, ModelRole.MINI) and self._openai_key:
            return "openai", rt.openai_caller(self._openai_key)
        raise RuntimeError(f"{role.value} 호출용 API 키가 설정되지 않았습니다")

    def _finish(
        self,
        role: ModelRole,
        op: str,
        sp: str,
        up: str,
        resp: RawLLMResponse,
        t0: float,
        meta: dict[str, Any] | None,
    ) -> RawLLMResponse:
        dt = (time.perf_counter() - t0) * 1000
        rec = self.cost_tracker.record(
            role.value,
            resp.provider or "cache",
            resp.model,
            op,
            resp.input_tokens,
            resp.output_tokens,
            cached=resp.cached,
            latency_ms=dt,
            metadata=meta,
        )
        self.tracer.log_generation(system=sp, user=up, output=resp.text, rec=rec)
        return resp

    def complete(
        self,
        role: ModelRole,
        system_prompt: str,
        user_prompt: str,
        *,
        operation: str = "complete",
        temperature: float = 0.0,
        max_tokens: int = 2048,
        use_cache: bool | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> RawLLMResponse:
        """Claude·GPT·mini 공통 호출: 캐시 조회 → 3회 재시도 → 비용 집계 → Langfuse 기록."""
        model = self.models[role]
        cache = self.cache if use_cache is not False else None
        key = rt.ResponseCache.make_key(model, system_prompt, user_prompt, temperature, max_tokens)
        t0 = time.perf_counter()
        if cache is not None and (hit := cache.get(key)) is not None:
            return self._finish(role, operation, system_prompt, user_prompt, hit, t0, metadata)
        provider, caller = self._resolve_caller(role)
        resp = retry_with_backoff(
            lambda: caller(model, system_prompt, user_prompt, temperature, max_tokens),
            max_retries=self.max_retries,
            base_delay_sec=self.retry_delay_sec,
        )
        if not resp.provider:
            resp = RawLLMResponse(
                resp.text, resp.model, resp.input_tokens, resp.output_tokens, False, provider
            )
        if cache is not None:
            cache.set(key, resp)
        return self._finish(role, operation, system_prompt, user_prompt, resp, t0, metadata)

    def extract_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        role: ModelRole = ModelRole.MINI,
        operation: str = "extract_json",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """소형(mini) 폴백 추출·구조화 JSON 파싱 공통 유틸 (Block 3 #13 등에서 재사용)."""
        resp = self.complete(
            role, system_prompt, user_prompt, operation=operation, metadata=metadata
        )
        data = json.loads(rt.strip_json_fence(resp.text))
        if not isinstance(data, dict):
            raise TypeError("LLM JSON 응답이 객체(dict)가 아닙니다")
        return data

    def call_whole_proxy(
        self, prompt: str, *, role: ModelRole = ModelRole.CLAUDE
    ) -> dict[str, str]:
        """기준선 B2(`WholeProxyLLM`) 어댑터 — 키가 없으면 MockWholeProxyLLM으로 폴백."""
        if not self.has_live_backend(role):
            from kic_proxy_agent.engine.baselines import MockWholeProxyLLM

            return self._mock_call(role, "whole_proxy", lambda: MockWholeProxyLLM()(prompt))
        raw = self.extract_json(
            "Return JSON mapping agenda_id to vote.", prompt, role=role, operation="whole_proxy"
        )
        return {str(k): str(v) for k, v in raw.items()}

    def _mock_call(
        self, role: ModelRole, op: str, fn: Callable[[], Any], meta: dict[str, Any] | None = None
    ) -> Any:
        t0 = time.perf_counter()
        out = fn()
        self.cost_tracker.record(
            role.value,
            "mock",
            "mock",
            op,
            latency_ms=(time.perf_counter() - t0) * 1000,
            metadata=meta,
        )
        return out

    def _model_call(
        self,
        role: ModelRole,
        schema: type[_M],
        op: str,
        payload: dict[str, Any],
        *,
        temperature: float = 0.0,
    ) -> _M:
        sp = f"Return valid JSON only conforming to {schema.__name__} schema."
        resp = self.complete(
            role,
            sp,
            json.dumps(payload, ensure_ascii=False, default=str),
            operation=op,
            temperature=temperature,
        )
        return schema.model_validate_json(rt.strip_json_fence(resp.text))

    # --- AgentLLMClient Protocol 구현 (도메인 프롬프트 고도화는 #20~#23) ---

    def plan_investigation(self, *args: Any, **kwargs: Any) -> s.InvestigationPlan:
        ag: s.AgendaItem = args[0] if args else kwargs["agenda"]
        if not self.has_live_backend(ModelRole.CLAUDE):
            return self._mock_call(
                ModelRole.CLAUDE,
                "plan_investigation",
                lambda: self._mock.plan_investigation(*args, **kwargs),
                {"agenda_id": ag.agenda_id},
            )
        pre: s.PreTierResult = args[1] if len(args) > 1 else kwargs["pre_tier"]
        bgt: s.SearchBudget = args[3] if len(args) > 3 else kwargs["budget"]
        data = {
            "agenda": ag.model_dump(mode="json"),
            "pre_tier": pre.model_dump(mode="json"),
            "budget": bgt.model_dump(mode="json"),
        }
        return self._model_call(ModelRole.CLAUDE, s.InvestigationPlan, "plan_investigation", data)

    def draft_votes(self, *args: Any, **kwargs: Any) -> list[s.VoteDraft]:
        ag: s.AgendaItem = args[0] if args else kwargs["agenda"]
        if not self.has_live_backend(ModelRole.CLAUDE):
            return self._mock_call(
                ModelRole.CLAUDE,
                "draft_votes",
                lambda: self._mock.draft_votes(*args, **kwargs),
                {"agenda_id": ag.agenda_id},
            )
        plan: s.InvestigationPlan = args[1] if len(args) > 1 else kwargs["plan"]
        evs: list[s.EvidenceItem] = args[2] if len(args) > 2 else kwargs["evidences"]
        n = max(1, plan.budget.draft_samples)
        base = {
            "agenda": ag.model_dump(mode="json"),
            "plan": plan.model_dump(mode="json"),
            "evidences": [e.model_dump(mode="json") for e in evs],
        }
        return [
            self._model_call(
                ModelRole.CLAUDE,
                s.VoteDraft,
                "draft_votes",
                {**base, "sample": i + 1},
                temperature=0.0 if n == 1 else 0.2,
            ).model_copy(update={"sample_index": i + 1})
            for i in range(n)
        ]

    def audit_draft(self, *args: Any, **kwargs: Any) -> s.AuditResult:
        ag: s.AgendaItem = args[0] if args else kwargs["agenda"]
        if not self.has_live_backend(ModelRole.GPT):
            return self._mock_call(
                ModelRole.GPT,
                "audit_draft",
                lambda: self._mock.audit_draft(*args, **kwargs),
                {"agenda_id": ag.agenda_id},
            )
        draft: s.VoteDraft = args[1] if len(args) > 1 else kwargs["draft"]
        docs: set[str] = args[3] if len(args) > 3 else kwargs["valid_doc_ids"]
        rules: set[str] = args[4] if len(args) > 4 else kwargs["valid_rule_ids"]
        data = {
            "agenda": ag.model_dump(mode="json"),
            "draft": draft.model_dump(mode="json"),
            "valid_doc_ids": sorted(docs),
            "valid_rule_ids": sorted(rules),
        }
        return self._model_call(ModelRole.GPT, s.AuditResult, "audit_draft", data)

    def check_meeting_synthesis(
        self, meeting: s.MeetingBundle, agenda_results: dict[str, s.AgendaAnalysisResult]
    ) -> s.SynthesisReport:
        if not self.has_live_backend(ModelRole.CLAUDE):
            return self._mock_call(
                ModelRole.CLAUDE,
                "check_meeting_synthesis",
                lambda: self._mock.check_meeting_synthesis(meeting, agenda_results),
                {"meeting_id": meeting.meeting_id},
            )
        data = {"meeting_id": meeting.meeting_id, "agendas": list(agenda_results)}
        return self._model_call(
            ModelRole.CLAUDE, s.SynthesisReport, "check_meeting_synthesis", data
        )


def make_llm_client(**kwargs: Any) -> RealAgentLLMClient:
    """기본 LLM 클라이언트 팩토리 (API 키 없으면 자동으로 Mock 폴백)."""
    return RealAgentLLMClient(**kwargs)
