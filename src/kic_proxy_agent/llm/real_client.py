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
from kic_proxy_agent.llm import prompts as pr
from kic_proxy_agent.llm import runtime as rt
from kic_proxy_agent.llm.client import (
    MockAgentLLMClient,
    retry_with_backoff,
    validate_citations_deterministic,
    wrap_untrusted_document,
)
from kic_proxy_agent.llm.runtime import ModelRole, ProviderCaller, RawLLMResponse

_M = TypeVar("_M", bound=BaseModel)


def _wrap_evidences(evidences: list[s.EvidenceItem]) -> list[dict[str, Any]]:
    """외부 공시 원문 조각을 프롬프트 인젝션 격리 데이터 칸으로 감싼다 (기획서 p.6)."""
    return [
        {
            "doc_id": e.doc_id,
            "section": e.section,
            "page": e.page,
            "kind": e.kind,
            "content": wrap_untrusted_document(e.doc_id, e.section, e.snippet),
        }
        for e in evidences
    ]


def _enforce_plan_budget(
    plan: s.InvestigationPlan,
    agenda: s.AgendaItem,
    budget: s.SearchBudget,
    mapped_rules: list[dict[str, Any]],
) -> s.InvestigationPlan:
    """Block 6 예산 강제: LLM이 Tier별 탐색 턴·샘플 수·생략 플래그를 초과하지 못하게 차단 (#20)."""
    if budget.skip_investigation:
        queries: list[str] = []
    else:
        deduped = list(dict.fromkeys(q.strip() for q in plan.planned_queries if q.strip()))
        queries = deduped[: max(0, budget.max_search_turns)]
    default_rules = [str(r["rule_id"]) for r in mapped_rules if r.get("rule_id")]
    rule_ids = plan.mapped_rule_ids or default_rules
    return plan.model_copy(
        update={
            "agenda_id": agenda.agenda_id,
            "budget": budget,
            "planned_queries": queries,
            "mapped_rule_ids": rule_ids,
        }
    )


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
        system_prompt: str | None = None,
    ) -> _M:
        sp = system_prompt or f"Return valid JSON only conforming to {schema.__name__} schema."
        resp = self.complete(
            role,
            sp,
            json.dumps(payload, ensure_ascii=False, default=str),
            operation=op,
            temperature=temperature,
        )
        return schema.model_validate_json(rt.strip_json_fence(resp.text))

    # --- AgentLLMClient Protocol 구현 (#20~#23 도메인 프롬프트·가드 연동) ---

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
        rules: list[dict[str, Any]] = args[2] if len(args) > 2 else kwargs["mapped_rules"]
        bgt: s.SearchBudget = args[3] if len(args) > 3 else kwargs["budget"]
        precs: list[s.Precedent] = args[4] if len(args) > 4 else kwargs["precedents"]
        lessons: list[s.LessonMemory] = args[5] if len(args) > 5 else kwargs["lessons"]
        data = {
            "agenda": ag.model_dump(mode="json"),
            "pre_tier": pre.model_dump(mode="json"),
            "mapped_rules": rules,
            "budget": bgt.model_dump(mode="json"),
            "precedents": [p.model_dump(mode="json") for p in precs],
            "lessons": [ls.model_dump(mode="json") for ls in lessons],
            "replan_reason": args[6] if len(args) > 6 else kwargs.get("replan_reason"),
            "human_instruction": args[7] if len(args) > 7 else kwargs.get("human_instruction"),
            "human_question_answer": (
                args[8] if len(args) > 8 else kwargs.get("human_question_answer")
            ),
            "missing_queries": args[9] if len(args) > 9 else kwargs.get("missing_queries"),
            "additional_filing_note": (
                args[10] if len(args) > 10 else kwargs.get("additional_filing_note")
            ),
        }
        plan = self._model_call(
            ModelRole.CLAUDE,
            s.InvestigationPlan,
            "plan_investigation",
            data,
            system_prompt=pr.PLANNER_SYSTEM_PROMPT,
        )
        return _enforce_plan_budget(plan, ag, bgt, rules)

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
        precs: list[s.Precedent] = args[3] if len(args) > 3 else kwargs["precedents"]
        peers: list[s.Precedent] = args[4] if len(args) > 4 else kwargs["peer_precedents"]
        rules: list[dict[str, Any]] = args[5] if len(args) > 5 else kwargs["mapped_rules"]
        n = max(1, plan.budget.draft_samples)
        valid_docs = sorted({e.doc_id for e in evs} | set(ag.source_doc_ids))
        valid_rules = sorted(
            {str(r["rule_id"]) for r in rules if r.get("rule_id")} | set(ag.detected_red_flags)
        )
        base = {
            "agenda": ag.model_dump(mode="json"),
            "plan": plan.model_dump(mode="json"),
            "evidences": _wrap_evidences(evs),
            "valid_doc_ids": valid_docs,
            "valid_rule_ids": valid_rules,
            "precedents": [p.model_dump(mode="json") for p in precs],
            "peer_precedents": [p.model_dump(mode="json") for p in peers],
            "mapped_rules": rules,
            "human_instruction": args[6] if len(args) > 6 else kwargs.get("human_instruction"),
            "human_question_answer": (
                args[7] if len(args) > 7 else kwargs.get("human_question_answer")
            ),
            "recalculated_metrics": (
                args[8] if len(args) > 8 else kwargs.get("recalculated_metrics")
            ),
        }
        doc_set, rule_set = set(valid_docs), set(valid_rules)
        drafts: list[s.VoteDraft] = []
        for i in range(n):
            draft = self._model_call(
                ModelRole.CLAUDE,
                s.VoteDraft,
                "draft_votes",
                {**base, "sample": i + 1},
                temperature=0.0 if n == 1 else 0.2,
                system_prompt=pr.DRAFTER_SYSTEM_PROMPT,
            ).model_copy(update={"agenda_id": ag.agenda_id, "sample_index": i + 1})
            if doc_set and rule_set:
                ok, invalid = validate_citations_deterministic(draft, doc_set, rule_set)
                if not ok:
                    draft = self._model_call(
                        ModelRole.CLAUDE,
                        s.VoteDraft,
                        "draft_votes_citation_repair",
                        {
                            **base,
                            "sample": i + 1,
                            "previous_draft": draft.model_dump(mode="json"),
                            "invalid_ids": invalid,
                        },
                        temperature=0.0,
                        system_prompt=pr.DRAFTER_CITATION_REPAIR_PROMPT,
                    ).model_copy(update={"agenda_id": ag.agenda_id, "sample_index": i + 1})
            drafts.append(draft)
        return drafts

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
        evs: list[s.EvidenceItem] = args[2] if len(args) > 2 else kwargs["evidences"]
        docs: set[str] = args[3] if len(args) > 3 else kwargs["valid_doc_ids"]
        rules: set[str] = args[4] if len(args) > 4 else kwargs["valid_rule_ids"]
        # 기획서 p.6 환각 방지 하드 가드: 없는 원문/조항 ID 인용 시 LLM 호출 전 즉시 차단
        ok, invalid = validate_citations_deterministic(draft, docs, rules)
        if not ok:
            return s.AuditResult(
                passed=False,
                failure_type=s.AuditFailureType.INVALID_CITATION,
                repair_action=s.RepairAction.REDRAFT,
                confidence=0.0,
                notes=f"결정론적 인용 검증 실패 (없는 ID 또는 인용 누락): {', '.join(invalid)}",
            )
        data = {
            "agenda": ag.model_dump(mode="json"),
            "draft": draft.model_dump(mode="json"),
            "evidences": _wrap_evidences(evs),
            "valid_doc_ids": sorted(docs),
            "valid_rule_ids": sorted(rules),
            "replan_count": args[5] if len(args) > 5 else kwargs["replan_count"],
            "recalculated_metrics": (
                args[6] if len(args) > 6 else kwargs.get("recalculated_metrics")
            ),
            "synthesis_feedback": args[7] if len(args) > 7 else kwargs.get("synthesis_feedback"),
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
        data = {
            "meeting_id": meeting.meeting_id,
            "company_name": meeting.company_name,
            "agendas": {
                aid: {
                    "title": r.agenda.title,
                    "agenda_type": r.agenda.agenda_type.value,
                    "final_tier": int(r.final_tier),
                    "recommended_vote": r.selected_draft.recommended_vote.value,
                    "engagement_flag": r.selected_draft.engagement_flag,
                    "summary": r.selected_draft.summary,
                }
                for aid, r in agenda_results.items()
            },
        }
        return self._model_call(
            ModelRole.CLAUDE, s.SynthesisReport, "check_meeting_synthesis", data
        )


def make_llm_client(**kwargs: Any) -> RealAgentLLMClient:
    """기본 LLM 클라이언트 팩토리 (API 키 없으면 자동으로 Mock 폴백)."""
    return RealAgentLLMClient(**kwargs)
