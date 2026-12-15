"""Block 5~10 안건 단위 LangGraph 서브그래프.

흐름 (기획서 p.5):
  START --(초기)--> [5 사전 분류] -> [6 Planner] -> [7 Investigator] -> [8 Drafter] -> [9 Auditor] -> [10 Tier 확정]
        --(재계획: 추가 공시/담당자 지시)--> [6 Planner]                                      |
        --(Synthesis 모순 재검증)--------------------------------------------------------> [9 Auditor]
                                        ^                                   ^                |
                                        |---(근거 부족, 최대 2회)------------|                |
                                                                            |---(모순/형식)---|
                                                                            |--[recalculate]<-|(수치 오류)
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable
from typing import Any, Literal

from langgraph.graph import END, START, StateGraph

from kic_proxy_agent.engine.tier_engine import RuleEngine, escalate_tier, retag_tier_change
from kic_proxy_agent.graph.state import AgendaGraphState
from kic_proxy_agent.llm.client import AgentLLMClient, retry_with_backoff
from kic_proxy_agent.llm.runtime import is_retryable_llm_error
from kic_proxy_agent.schemas import (
    AgendaAnalysisResult,
    AgendaItem,
    AgendaType,
    AuditFailureType,
    AuditLogEntry,
    EvidenceItem,
    InvestigationPlan,
    LessonMemory,
    MeetingBundle,
    Precedent,
    PrecedentStatus,
    RepairAction,
    SearchBudget,
    Tier,
    VoteChoice,
    VoteDraft,
    normalize_cik,
)
from kic_proxy_agent.tools.memory import MemoryStore
from kic_proxy_agent.tools.retrieval import ReadOnlyToolkit, extract_proposal_anchor

# 재계획 누적 시 컨텍스트 팽창 방지 상한 (#150: 기본 연결 표와 별도로 추가 검색 슬롯 보장)
_MAX_RETRIEVED_BY_TIER: dict[Tier, int] = {
    Tier.TIER_1: 8,
    Tier.TIER_2: 4,
    Tier.TIER_3: 2,
}


def _safe_cik(cik: str) -> str:
    try:
        return normalize_cik(cik)
    except ValueError:
        return cik.strip()


def _prior_company_votes(
    meeting: MeetingBundle, agenda_type: AgendaType, memory: MemoryStore
) -> list[Precedent]:
    """동일 기업·안건 유형의 과거 KIC 투표(확정 선례 + N-PX candidate)를 중복 없이 조회한다."""
    by_id: dict[str, Precedent] = {}
    m_cik = _safe_cik(meeting.cik)
    for cik_q in dict.fromkeys((meeting.cik, m_cik)):
        for p in memory.query_precedents(cik_q, agenda_type, only_confirmed=False):
            if p.status != PrecedentStatus.EXCLUDED:
                by_id[p.precedent_id] = p
    for p in meeting.prior_kic_votes:
        if (
            p.agenda_type == agenda_type
            and p.status != PrecedentStatus.EXCLUDED
            and (not p.company_cik or _safe_cik(p.company_cik) == m_cik)
        ):
            by_id.setdefault(p.precedent_id, p)
    return list(by_id.values())


def _sample_agreement(drafts: list[VoteDraft]) -> float:
    """다중 샘플 간 다수결 합의 비율(0.0~1.0)을 계산한다."""
    if len(drafts) <= 1:
        return 1.0
    top_votes = Counter(d.recommended_vote for d in drafts).most_common(1)[0][1]
    return round(top_votes / len(drafts), 4)


def _select_majority_draft(drafts: list[VoteDraft]) -> VoteDraft:
    """다수 샘플에서 최빈 추천 투표(다수결) 초안을 선택하고 분열 시 확신도를 보정한다."""
    if len(drafts) == 1:
        return drafts[0]
    counts = Counter(d.recommended_vote for d in drafts)
    winner = max(drafts, key=lambda d: (counts[d.recommended_vote], d.confidence, -d.sample_index))
    agreement = _sample_agreement(drafts)
    if agreement < 1.0 and winner.confidence > agreement:
        return winner.model_copy(update={"confidence": agreement})
    return winner


def build_agenda_graph(
    *,
    rule_engine: RuleEngine,
    llm: AgentLLMClient,
    memory: MemoryStore,
    ablation: Any | None = None,
):
    """안건 1건에 대한 Block 5~10 LangGraph를 생성 및 컴파일한다.

    `ablation`(선택): eval/benchmark.py의 AblationConfig와 동일한 4개 불리언 스위치
    (`enable_planner`, `enable_auditor_repair`, `enable_lesson_memory`, `enable_pre_tier_skip`)를
    지원한다 (#29 소거 실험 · 기준선 B2'). None이면 전체 B3 모드로 동작한다.
    """
    enable_planner = True if ablation is None else bool(ablation.enable_planner)
    enable_auditor_repair = True if ablation is None else bool(ablation.enable_auditor_repair)
    enable_lesson_memory = True if ablation is None else bool(ablation.enable_lesson_memory)
    enable_pre_tier_skip = True if ablation is None else bool(ablation.enable_pre_tier_skip)
    single_draft_sample = (
        False if ablation is None else bool(getattr(ablation, "single_draft_sample", False))
    )
    toolkit_cache: dict[tuple[str, int, int], ReadOnlyToolkit] = {}
    toolkit_lock = threading.Lock()
    lesson_lock = threading.Lock()

    def _get_toolkit(meeting: MeetingBundle) -> ReadOnlyToolkit:
        key = (meeting.meeting_id, id(meeting), len(meeting.documents))
        with toolkit_lock:
            tk = toolkit_cache.get(key)
            if tk is None:
                if len(toolkit_cache) >= 2:
                    toolkit_cache.clear()
                tk = ReadOnlyToolkit(meeting, rule_engine)
                toolkit_cache[key] = tk
            return tk

    def _call_llm(fn: Callable[[], Any]) -> Any:
        # 자체 재시도(max_retries > 1)를 수행하는 RealAgentLLMClient의 이중 재시도(3x3=9회)를 방지한다
        if getattr(llm, "max_retries", 0) > 1:
            return fn()
        return retry_with_backoff(fn, retry_if=is_retryable_llm_error)

    def _effective_budget(tier, *, force_investigate: bool = False) -> SearchBudget:
        bgt = rule_engine.get_search_budget(tier)
        skip = bgt.skip_investigation
        turns = bgt.max_search_turns
        samples = 1 if single_draft_sample else bgt.draft_samples
        if (not enable_pre_tier_skip or force_investigate) and skip:
            skip, turns = False, max(1, turns)
        if (
            skip != bgt.skip_investigation
            or turns != bgt.max_search_turns
            or samples != bgt.draft_samples
        ):
            return SearchBudget(
                max_search_turns=turns,
                draft_samples=samples,
                skip_investigation=skip,
            )
        return bgt

    def route_entry(
        state: AgendaGraphState,
    ) -> Literal["pre_classify", "planner", "auditor"]:
        # Block 11 Synthesis 모순 시 Block 9 Auditor 재검증 직행 (기획서 p.5)
        if (
            state.get("is_synthesis_recheck")
            and state.get("selected_draft")
            and state.get("pre_tier")
        ):
            return "auditor"
        # 추가 공시 · 담당자 지시 재계획 시 Block 5 생략하고 Block 6 Planner 직행 (기획서 p.5)
        if state.get("is_replan") and state.get("pre_tier"):
            return "planner"
        return "pre_classify"

    def node_pre_classify(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        qg = state["quality_gate"]
        escalated_types = memory.get_escalated_agenda_types()

        pre_tier = rule_engine.evaluate_pre_tier(
            meeting,
            agenda,
            qg,
            escalated_agenda_types=escalated_types,
        )
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 5 (Pre-Tier)",
                event="pre_classified",
                detail={
                    "pre_tier": int(pre_tier.pre_tier),
                    "rules_version": pre_tier.rules_version,
                    "rules": pre_tier.triggered_rule_ids,
                    "sources": pre_tier.triggered_rule_source_ids,
                    "red_flags": pre_tier.triggered_red_flags,
                },
            )
        )
        gate_forced_t1 = (
            not qg.passed
            and pre_tier.pre_tier == Tier.TIER_1
            and (not qg.forced_tier1_agenda_ids or agenda.agenda_id in qg.forced_tier1_agenda_ids)
        )
        return {
            "pre_tier": pre_tier,
            "replan_count": state.get("replan_count", 0),
            "redraft_count": state.get("redraft_count", 0),
            "max_replan": state.get("max_replan", 1 if gate_forced_t1 else 2),
            "max_redraft": state.get("max_redraft", 2),
            "evidences": state.get("evidences", []),
            "evidences_added_on_replan": 0,
            "recalculated_metrics": state.get("recalculated_metrics", {}),
            "min_sample_agreement": state.get("min_sample_agreement", 1.0),
            "had_sample_disagreement": state.get("had_sample_disagreement", False),
            "had_against_sample": state.get("had_against_sample", False),
        }

    def node_planner(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        pre_tier = state["pre_tier"]
        audit = state.get("audit")
        human_instruction = state.get("human_instruction")
        human_question_answer = state.get("human_question_answer")
        additional_filing_note = state.get("additional_filing_note")

        replan_reason = None
        missing_queries = None
        replan_count = state.get("replan_count", 0)
        if audit and not audit.passed and audit.repair_action == RepairAction.REPLAN_SEARCH:
            replan_reason = audit.notes
            missing_queries = audit.missing_queries
            # 실제 재계획(Block 6 재진입) 시에만 replan_count 증가 (최대 2회 정확히 보장)
            replan_count += 1

        force_inv = bool(
            replan_count
            or replan_reason
            or human_instruction
            or additional_filing_note
            or state.get("is_replan")
        )
        mapped_rules = rule_engine.map_rules_for_agenda(agenda.agenda_type)
        budget = _effective_budget(
            rule_engine.investigation_tier(pre_tier), force_investigate=force_inv
        )
        precedents = _prior_company_votes(meeting, agenda.agenda_type, memory)
        lessons = (
            memory.query_lessons(agenda.agenda_type, only_confirmed=True)
            if enable_lesson_memory
            else []
        )

        if enable_planner:
            plan = _call_llm(
                lambda: llm.plan_investigation(
                    agenda=agenda,
                    pre_tier=pre_tier,
                    mapped_rules=mapped_rules,
                    budget=budget,
                    precedents=precedents,
                    lessons=lessons,
                    replan_reason=replan_reason,
                    human_instruction=human_instruction,
                    human_question_answer=human_question_answer,
                    missing_queries=missing_queries,
                    additional_filing_note=additional_filing_note,
                )
            )
        else:
            # Planner 비활성 스위치(#29, B2' / B3_no_planner): LLM 계획 없이 고정 쿼리 사용
            base_rules = [str(r["rule_id"]) for r in mapped_rules if r.get("rule_id")]
            plan = InvestigationPlan(
                agenda_id=agenda.agenda_id,
                hypothesis="고정 파이프라인(Planner 비활성): 안건 제목 기반 1회 탐색",
                required_evidence=["기본 추출 표"],
                planned_queries=[] if budget.skip_investigation else [agenda.title],
                mapped_rule_ids=list(dict.fromkeys([*base_rules, *pre_tier.triggered_rule_ids])),
                budget=budget,
            )
        # Tier 예산·유효 규칙 ID 하드 가드: LLM 출력의 예산 초과·환각 rule_id 차단 (#20)
        valid_rule_ids = rule_engine.get_valid_rule_ids()
        base_rule_ids = [str(r["rule_id"]) for r in mapped_rules if r.get("rule_id")]
        clean_rule_ids = [rid for rid in plan.mapped_rule_ids if rid in valid_rule_ids]
        if not clean_rule_ids:
            clean_rule_ids = list(dict.fromkeys([*base_rule_ids, *pre_tier.triggered_rule_ids]))
        clamped_queries = (
            []
            if budget.skip_investigation
            else list(dict.fromkeys(q.strip() for q in plan.planned_queries if q.strip()))[
                : max(0, budget.max_search_turns)
            ]
        )
        plan = plan.model_copy(
            update={
                "agenda_id": agenda.agenda_id,
                "budget": budget,
                "planned_queries": clamped_queries,
                "mapped_rule_ids": clean_rule_ids,
            }
        )
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 6 (Planner)",
                event="planned",
                detail={
                    "hypothesis": plan.hypothesis,
                    "queries": plan.planned_queries,
                    "skip_investigation": plan.budget.skip_investigation,
                    "max_search_turns": plan.budget.max_search_turns,
                    "draft_samples": plan.budget.draft_samples,
                    "applied_lessons": plan.applied_lesson_ids,
                    "replan_reason": plan.replan_reason,
                    "replan_count": replan_count,
                    "question_for_human": plan.question_for_human,
                },
            )
        )
        return {"plan": plan, "replan_count": replan_count}

    def node_investigator(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        plan = state["plan"]
        force_inv = bool(
            state.get("replan_count")
            or state.get("is_replan")
            or state.get("human_instruction")
            or state.get("additional_filing_note")
        )
        budget = _effective_budget(
            rule_engine.investigation_tier(state["pre_tier"]), force_investigate=force_inv
        )

        prev_evs = list(state.get("evidences", []))
        prev_ids = {e.doc_id for e in prev_evs}
        docs_by_id = {d.doc_id: d for d in meeting.documents}

        # 1. 기본 연결 표/섹션 우선 로드 (항상 보존)
        src_docs: list[EvidenceItem] = []
        src_ids: set[str] = set()
        for doc_id in agenda.source_doc_ids:
            if doc_id not in src_ids and (doc := docs_by_id.get(doc_id)) is not None:
                src_ids.add(doc.doc_id)
                src_docs.append(
                    EvidenceItem(
                        doc_id=doc.doc_id,
                        section=doc.section,
                        page=doc.page,
                        kind=doc.kind,
                        snippet=doc.text,
                    )
                )

        # 2. 탐색 예산과 쿼리가 있을 때만 하이브리드 인덱스 구축 및 검색 실행 (예산 초과 0건 보장, #20)
        search_turns_used = 0
        new_hits: list[EvidenceItem] = []
        seen_new: set[str] = set()
        if not budget.skip_investigation and plan.planned_queries:
            toolkit = _get_toolkit(meeting)
            search_kw = _search_kwargs(agenda)
            for query in plan.planned_queries[: max(0, budget.max_search_turns)]:
                search_turns_used += 1
                for hit in toolkit.search_sections_and_footnotes(query, **search_kw):
                    if (
                        hit.doc_id not in src_ids
                        and hit.doc_id not in prev_ids
                        and hit.doc_id not in seen_new
                    ):
                        seen_new.add(hit.doc_id)
                        new_hits.append(hit)

        # 3. 기본 연결 문서는 전부 보존하고 추가 검색 근거만 Tier별 상한 적용(#150)
        # 레드 플래그 조사 힌트가 켜진 안건은 Tier 3여도 Tier 2 상한 (investigation_tier)
        extra_cap = _MAX_RETRIEVED_BY_TIER.get(rule_engine.investigation_tier(state["pre_tier"]), 4)
        prev_non_src = [e for e in prev_evs if e.doc_id not in src_ids]
        draft = state.get("selected_draft")
        if draft is not None and prev_non_src:
            cited_ids = {eid for claim in draft.claims for eid in claim.evidence_ids}
            prev_cited = [e for e in prev_non_src if e.doc_id in cited_ids]
            prev_uncited = [e for e in prev_non_src if e.doc_id not in cited_ids]
            keep_cited = prev_cited[: max(0, extra_cap - (1 if new_hits else 0))]
            extra = (keep_cited + new_hits + prev_uncited)[:extra_cap]
        else:
            extra = (new_hits + prev_non_src)[:extra_cap]
        evidences = src_docs + extra
        added_count = sum(1 for e in evidences if e.doc_id not in prev_ids)

        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 7 (Investigator)",
                event="investigated",
                detail={
                    "doc_ids": [e.doc_id for e in evidences],
                    "added_doc_count": added_count,
                    "search_turns_used": search_turns_used,
                    "budget_max_search_turns": budget.max_search_turns,
                },
            )
        )
        return {"evidences": evidences, "evidences_added_on_replan": added_count}

    def route_after_investigate(
        state: AgendaGraphState,
    ) -> Literal["drafter", "finalize_tier"]:
        # 재계획 탐색에서 신규 문서가 0건이면 동일 근거로 Drafter/Auditor 재호출을 생략하고 보류 확정 (#150)
        if (
            state.get("replan_count", 0) > 0
            and state.get("evidences_added_on_replan", 0) == 0
            and state.get("audit") is not None
            and state.get("selected_draft") is not None
            and not state.get("human_instruction")
            and not state.get("human_question_answer")
            and not state.get("additional_filing_note")
        ):
            return "finalize_tier"
        return "drafter"

    def node_drafter(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        plan = state["plan"]
        budget = _effective_budget(rule_engine.investigation_tier(state["pre_tier"]))
        evidences = state.get("evidences", [])
        mapped_rules = rule_engine.map_rules_for_agenda(agenda.agenda_type)
        m_cik = _safe_cik(meeting.cik)
        prec_by_id: dict[str, Precedent] = {}
        for cik_q in dict.fromkeys((meeting.cik, m_cik)):
            for p in memory.query_precedents(cik_q, agenda.agenda_type):
                prec_by_id[p.precedent_id] = p
        precedents = list(prec_by_id.values())
        # 동종 안건 유형의 다른 기업 확정 선례도 조회 (데모 시나리오 5: 다음 기업에서 인용)
        all_type_precedents = memory.query_precedents(None, agenda.agenda_type)
        peer_precedents = [p for p in all_type_precedents if _safe_cik(p.company_cik) != m_cik]

        # Auditor의 REDRAFT(모순·무효 인용) 피드백을 전달해 재작성 시 캐시 고착 및 맹목 재시도 방지
        audit = state.get("audit")
        audit_feedback: str | None = None
        if audit and not audit.passed and audit.repair_action == RepairAction.REDRAFT:
            parts = [f"failure={audit.failure_type.value}", audit.notes]
            if audit.invalid_ids:
                parts.append(f"invalid_ids={','.join(audit.invalid_ids)}")
            audit_feedback = " | ".join(p for p in parts if p)

        # REDRAFT·RECALCULATE·REPLAN 재작성은 1샘플만 생성하되 이전 패스의 불일치/반대 신호는 단조 유지 (#150)
        effective_samples = (
            1
            if (state.get("redraft_count", 0) > 0 or state.get("replan_count", 0) > 0)
            else max(1, budget.draft_samples)
        )
        effective_plan = (
            plan.model_copy(
                update={"budget": budget.model_copy(update={"draft_samples": effective_samples})}
            )
            if effective_samples != plan.budget.draft_samples
            else plan
        )
        drafts = _call_llm(
            lambda: llm.draft_votes(
                agenda=agenda,
                plan=effective_plan,
                evidences=evidences,
                precedents=precedents,
                peer_precedents=peer_precedents,
                mapped_rules=mapped_rules,
                human_instruction=state.get("human_instruction"),
                human_question_answer=state.get("human_question_answer"),
                recalculated_metrics=state.get("recalculated_metrics"),
                audit_feedback=audit_feedback,
            )
        )
        drafts = drafts[:effective_samples]
        selected = _select_majority_draft(drafts)
        agreement = _sample_agreement(drafts)
        min_agreement = min(float(state.get("min_sample_agreement", 1.0)), agreement)
        had_disagreement = bool(state.get("had_sample_disagreement")) or (
            len({d.recommended_vote for d in drafts}) > 1
        )
        had_against = bool(state.get("had_against_sample")) or any(
            d.recommended_vote == VoteChoice.AGAINST for d in drafts
        )
        drafts = [selected, *[d for d in drafts if d.sample_index != selected.sample_index]]
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 8 (Drafter)",
                event="drafted",
                detail={
                    "samples": len(drafts),
                    "budget_draft_samples": effective_samples,
                    "sample_agreement": agreement,
                    "min_sample_agreement": min_agreement,
                    "vote": selected.recommended_vote.value,
                    "engagement_flag": selected.engagement_flag,
                    "confidence": selected.confidence,
                    "cited_precedents": selected.cited_precedent_ids,
                },
            )
        )
        return {
            "draft_samples": drafts,
            "selected_draft": selected,
            "min_sample_agreement": min_agreement,
            "had_sample_disagreement": had_disagreement,
            "had_against_sample": had_against,
        }

    def node_recalculate(state: AgendaGraphState) -> dict:
        """Block 9 자기 수리: 수치 오류 시 결정론적 코드로 재계산 후 Block 8 재작성."""
        meeting = state["meeting"]
        agenda = state["agenda"]
        metrics = dict(state.get("recalculated_metrics", {}))

        def _num(val: Any) -> float | None:
            if val is None or isinstance(val, bool):
                return None
            try:
                return float(val)
            except (TypeError, ValueError):
                return None

        if agenda.agenda_type == AgendaType.SAY_ON_PAY:
            prev_v = _num(agenda.extracted_facts.get("ceo_pay_prev_usd"))
            curr_v = _num(agenda.extracted_facts.get("ceo_pay_curr_usd"))
            if prev_v and curr_v is not None:
                metrics["ceo_pay_yoy_pct"] = ReadOnlyToolkit.calculate_yoy_pct(prev_v, curr_v)
        elif agenda.agenda_type == AgendaType.AUDITOR_RATIFICATION:
            audit_f = _num(agenda.extracted_facts.get("audit_fees_usd"))
            non_audit_f = _num(agenda.extracted_facts.get("non_audit_fees_usd"))
            if audit_f is not None and non_audit_f is not None and (audit_f + non_audit_f) > 0:
                metrics["non_audit_fee_ratio"] = round(non_audit_f / (audit_f + non_audit_f), 4)

        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 9 (Recalculate)",
                event="recalculated",
                detail={"metrics": metrics},
            )
        )
        return {
            "recalculated_metrics": metrics,
            "redraft_count": state.get("redraft_count", 0) + 1,
        }

    def _search_kwargs(agenda: AgendaItem) -> dict[str, Any]:
        """Investigator 검색 인자 (재계획 전 사전 확인도 같은 인자로 검색한다)."""
        is_sop = agenda.agenda_type == AgendaType.SAY_ON_PAY
        kw: dict[str, Any] = {
            "prefer_footnotes": agenda.agenda_type
            not in (AgendaType.SHAREHOLDER_PROPOSAL, AgendaType.CHARTER_AMENDMENT),
            "top_k": 2,
        }
        prop_anchor = None if is_sop else extract_proposal_anchor(agenda.source_doc_ids)
        if prop_anchor is not None:
            kw["anchor_proposal_prefix"] = prop_anchor
        return kw

    def _replan_adds_evidence(
        meeting: MeetingBundle,
        agenda: AgendaItem,
        queries: list[str],
        evidences: list[EvidenceItem],
    ) -> bool:
        """감사가 요청한 검색어를 Investigator와 같은 방식으로 돌려 지금 근거에 없는 문서가 나오는가.

        LLM 없이 로컬 검색만 한다. 하나도 안 나오면 재계획 패스(Planner·검색·초안·감사)는 결국
        '재탐색 신규 근거 0건 → 보류'로 끝나므로 그 패스를 돌리지 않는다 (#150 7번).
        """
        have = {e.doc_id for e in evidences}
        toolkit = _get_toolkit(meeting)
        kw = _search_kwargs(agenda)
        return any(
            hit.doc_id not in have
            for q in queries
            if q.strip()
            for hit in toolkit.search_sections_and_footnotes(q, **kw)
        )

    def node_auditor(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        selected = state["selected_draft"]
        evidences = state.get("evidences", [])
        replan_count = state.get("replan_count", 0)
        redraft_count = state.get("redraft_count", 0)

        prev_audit = state.get("audit")
        plan = state.get("plan")
        pre_tier = state["pre_tier"]
        valid_doc_ids = {d.doc_id for d in meeting.documents}
        is_routine_t3 = (
            pre_tier.pre_tier == Tier.TIER_3
            and not pre_tier.triggered_red_flags
            and selected.recommended_vote != VoteChoice.AGAINST
            and not state.get("had_against_sample")
            and not state.get("synthesis_feedback")
        )
        audit_kw: dict[str, Any] = {
            "agenda": agenda,
            "draft": selected,
            "evidences": evidences,
            "valid_doc_ids": valid_doc_ids,
            "valid_rule_ids": rule_engine.get_valid_rule_ids(),
            "replan_count": replan_count,
            "recalculated_metrics": state.get("recalculated_metrics"),
            "synthesis_feedback": state.get("synthesis_feedback"),
        }
        if getattr(llm, "supports_routine_tier3_auditor", False):
            audit_kw["routine_tier3"] = is_routine_t3
        audit = _call_llm(lambda: llm.audit_draft(**audit_kw))

        def _norm_qs(qs: list[str] | None) -> set[str]:
            return {" ".join(q.lower().split()) for q in (qs or []) if q and q.strip()}

        max_replan = state.get("max_replan", 2)
        escalated_reason: str | None = None
        if not audit.passed and audit.repair_action == RepairAction.REPLAN_SEARCH:
            cur_missing = _norm_qs(audit.missing_queries)
            prev_missing = _norm_qs(prev_audit.missing_queries if prev_audit else None)
            cur_planned = _norm_qs(plan.planned_queries if plan else None)
            if replan_count >= max_replan:
                escalated_reason = "max_replan"
            elif audit.failure_type == AuditFailureType.RULE_CONFLICT:
                # 규칙 충돌은 원문 추가 탐색으로 해소되지 않으므로 재계획 생략 후 보류 (#150)
                escalated_reason = "rule_conflict"
            elif (
                replan_count >= 1
                and cur_missing
                and (cur_missing <= prev_missing or cur_missing <= cur_planned)
            ):
                # 재탐색에서도 동일 질의를 반복 요청하면 추가 Planner·Investigator 패스 생략 (#150)
                escalated_reason = "duplicate_missing_queries"
            elif (
                audit.failure_type == AuditFailureType.MISSING_EVIDENCE
                and audit.missing_queries
                # 사람 지시·답변·추가 공시가 있으면 재계획이 그것으로 새 근거를 찾을 수 있다
                # (route_after_investigate와 같은 조건)
                and not state.get("human_instruction")
                and not state.get("human_question_answer")
                and not state.get("additional_filing_note")
                and not _replan_adds_evidence(meeting, agenda, audit.missing_queries, evidences)
            ):
                # 요청한 근거가 이미 근거 묶음에 있다 (실LLM 감사 '근거 없음' 재요청의 88%):
                # 다시 찾아도 새 근거가 없으므로 재계획 패스를 생략하고 보류 (#150 7번)
                escalated_reason = "missing_evidence_already_provided"
            if escalated_reason is not None:
                audit = audit.model_copy(update={"repair_action": RepairAction.ESCALATE_TIER1})

        # Self-consistency 확신도 보정: 현재·이전 패스 다중 샘플 분열 시 Auditor 과신 상한 제한
        agreement = min(
            _sample_agreement(state.get("draft_samples", [])),
            float(state.get("min_sample_agreement", 1.0)),
        )
        if agreement < 1.0 and audit.confidence > agreement:
            audit = audit.model_copy(update={"confidence": agreement})

        # Auditor 실패 시 교훈 메모리(후보) 기록 (기획서 p.5; enable_lesson_memory=False면 비활성)
        created_lessons = list(state.get("created_lesson_ids", []))
        if (
            enable_lesson_memory
            and not audit.passed
            and audit.repair_action == RepairAction.REPLAN_SEARCH
        ):
            with lesson_lock:
                base_id = f"LES-{agenda.agenda_type.value}-FN"
                existing_ids = {
                    ls.lesson_id
                    for ls in memory.query_lessons(agenda.agenda_type, only_confirmed=False)
                }
                if created_lessons:
                    lesson_id = created_lessons[0]
                elif base_id not in existing_ids:
                    lesson_id = base_id
                elif f"{base_id}-{meeting.meeting_id}" not in existing_ids:
                    lesson_id = f"{base_id}-{meeting.meeting_id}"
                else:
                    lesson_id = f"{base_id}-{meeting.meeting_id}-{agenda.agenda_id}"
                memory.save_lesson(
                    LessonMemory(
                        lesson_id=lesson_id,
                        agenda_type=agenda.agenda_type,
                        trigger="auditor_failure",
                        lesson_text=f"Auditor 탐지 교훈: {audit.notes}",
                        recommended_query=(
                            audit.missing_queries[0] if audit.missing_queries else None
                        ),
                        confirmed_by_human=False,
                    )
                )
            if lesson_id not in created_lessons:
                created_lessons.append(lesson_id)
        elif not audit.passed and audit.repair_action == RepairAction.REDRAFT:
            redraft_count += 1

        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 9 (Auditor)",
                event="audited",
                detail={
                    "passed": audit.passed,
                    "failure_type": audit.failure_type.value,
                    "repair_action": audit.repair_action.value,
                    "replan_count": replan_count,
                    "redraft_count": redraft_count,
                    "synthesis_recheck": bool(state.get("synthesis_feedback")),
                    "notes": audit.notes,
                    **({"escalated_reason": escalated_reason} if escalated_reason else {}),
                },
            )
        )
        return {
            "audit": audit,
            "redraft_count": redraft_count,
            "created_lesson_ids": created_lessons,
        }

    def route_after_audit(
        state: AgendaGraphState,
    ) -> Literal["planner", "recalculate", "drafter", "finalize_tier"]:
        if not enable_auditor_repair:
            return "finalize_tier"
        audit = state["audit"]
        if audit.passed or audit.repair_action in (
            RepairAction.ACCEPT,
            RepairAction.ESCALATE_TIER1,
        ):
            return "finalize_tier"

        if audit.repair_action == RepairAction.REPLAN_SEARCH:
            # 최대 2회까지만 재계획/재탐색 (기획서 p.5~6)
            if state.get("replan_count", 0) < state.get("max_replan", 2):
                return "planner"
            return "finalize_tier"

        if audit.repair_action == RepairAction.RECALCULATE:
            if state.get("redraft_count", 0) < state.get("max_redraft", 2):
                return "recalculate"
            return "finalize_tier"

        if audit.repair_action == RepairAction.REDRAFT:
            if state.get("redraft_count", 0) <= state.get("max_redraft", 2):
                return "drafter"
            return "finalize_tier"

        return "finalize_tier"

    def node_finalize_tier(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        precedents = _prior_company_votes(meeting, agenda.agenda_type, memory)

        out = rule_engine.finalize_tier(
            meeting_id=meeting.meeting_id,
            agenda=agenda,
            pre_tier=state["pre_tier"],
            draft_samples=state["draft_samples"],
            audit=state["audit"],
            replan_count=state.get("replan_count", 0),
            max_replan=state.get("max_replan", 2),
            prior_precedents=precedents,
        )
        final_tier = out.final_tier
        reasons = list(out.escalation_reasons)
        judgment_deferred = out.judgment_deferred

        # REDRAFT 1샘플 재작성 후에도 이전 패스의 반대·불일치 신호를 단조 상향으로 유지 (#150, #226)
        had_against = bool(state.get("had_against_sample")) or any(
            d.recommended_vote == VoteChoice.AGAINST for d in state["draft_samples"]
        )
        had_disagreement = bool(state.get("had_sample_disagreement")) or (
            len({d.recommended_vote for d in state["draft_samples"]}) > 1
        )
        min_agreement = min(
            float(state.get("min_sample_agreement", 1.0)),
            _sample_agreement(state["draft_samples"]),
        )
        if had_against and final_tier == Tier.TIER_3:
            final_tier = escalate_tier(final_tier, Tier.TIER_2)
            reasons.append("이전 초안 패스에서 반대(AGAINST) 의견 관측 -> 최소 Tier 2 유지")
        if had_disagreement and final_tier != Tier.TIER_1:
            final_tier = escalate_tier(final_tier, Tier.TIER_1)
            reasons.append("이전 초안 패스에서 찬반 불일치 관측 -> Tier 1 상향 유지")
        if min_agreement < 0.70 and not judgment_deferred:
            final_tier = escalate_tier(final_tier, Tier.TIER_1)
            judgment_deferred = True
            reasons.append("이전 초안 패스 합의도 낮음(<0.70) -> 판단 보류 및 Tier 1 유지")
        audit = state["audit"]
        if (
            state.get("replan_count", 0) > 0
            and state.get("evidences_added_on_replan", 0) == 0
            and not audit.passed
        ):
            if audit.repair_action == RepairAction.REPLAN_SEARCH:
                audit = audit.model_copy(update={"repair_action": RepairAction.ESCALATE_TIER1})
            reasons.append("재탐색 신규 근거 0건 -> 동일 근거 재작성 생략 후 보류 확정")

        # 최종 등급이 Tier 3가 아니면 무작위 표본 검사 표시·사유를 해제한다 (#226)
        tier3_sampled = out.tier3_audit_sampled if final_tier == Tier.TIER_3 else False
        if out.tier3_audit_sampled and not tier3_sampled:
            reasons = [r for r in reasons if r != "Tier 3 무작위 표본 검사(10%) 대상으로 선정"]
        # 하향 사유는 이전 패스 신호까지 반영한 최종 Tier 기준으로 붙인다 (#150)
        reasons = retag_tier_change(reasons, state["pre_tier"].pre_tier, final_tier)

        result = AgendaAnalysisResult(
            agenda=agenda,
            pre_tier=state["pre_tier"],
            plan=state["plan"],
            evidences=state.get("evidences", []),
            draft_samples=state["draft_samples"],
            selected_draft=state["selected_draft"],
            audit=audit,
            final_tier=final_tier,
            tier_escalation_reasons=reasons,
            replan_count=state.get("replan_count", 0),
            recalculated_metrics=state.get("recalculated_metrics", {}),
            judgment_deferred=judgment_deferred,
            differs_from_agency=out.differs_from_agency,
            agency_rec_diff=out.agency_rec_diff,
            tier3_audit_sampled=tier3_sampled,
            needs_human_question=state["plan"].question_for_human,
            human_question_answer=state.get("human_question_answer"),
            min_sample_agreement=min_agreement,
            had_sample_disagreement=had_disagreement,
            had_against_sample=had_against,
        )
        claims = state["selected_draft"].claims
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 10 (Finalize Tier)",
                event="tier_finalized",
                detail={
                    "pre_tier": int(state["pre_tier"].pre_tier),
                    "final_tier": int(final_tier),
                    "judgment_deferred": judgment_deferred,
                    "replan_count": state.get("replan_count", 0),
                    "sample_agreement": _sample_agreement(state["draft_samples"]),
                    "min_sample_agreement": min_agreement,
                    "claims_count": len(claims),
                    "evidence_id_count": sum(len(c.evidence_ids) for c in claims),
                    "rule_id_count": sum(len(c.rule_ids) for c in claims),
                    "differs_from_agency": out.differs_from_agency,
                    "tier3_audit_sampled": tier3_sampled,
                    "escalation_reasons": reasons,
                },
            )
        )
        return {
            "final_tier": final_tier,
            "tier_escalation_reasons": reasons,
            "result": result,
        }

    graph = StateGraph(AgendaGraphState)
    graph.add_node("pre_classify", node_pre_classify)
    graph.add_node("planner", node_planner)
    graph.add_node("investigator", node_investigator)
    graph.add_node("drafter", node_drafter)
    graph.add_node("recalculate", node_recalculate)
    graph.add_node("auditor", node_auditor)
    graph.add_node("finalize_tier", node_finalize_tier)

    graph.add_conditional_edges(
        START,
        route_entry,
        {
            "pre_classify": "pre_classify",
            "planner": "planner",
            "auditor": "auditor",
        },
    )
    graph.add_edge("pre_classify", "planner")
    graph.add_edge("planner", "investigator")
    graph.add_conditional_edges(
        "investigator",
        route_after_investigate,
        {"drafter": "drafter", "finalize_tier": "finalize_tier"},
    )
    graph.add_edge("drafter", "auditor")
    graph.add_edge("recalculate", "drafter")
    graph.add_conditional_edges(
        "auditor",
        route_after_audit,
        {
            "planner": "planner",
            "recalculate": "recalculate",
            "drafter": "drafter",
            "finalize_tier": "finalize_tier",
        },
    )
    graph.add_edge("finalize_tier", END)
    return graph.compile()
