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

from collections import Counter
from collections.abc import Callable
from typing import Any, Literal

from langgraph.graph import END, START, StateGraph

from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.state import AgendaGraphState
from kic_proxy_agent.llm.client import AgentLLMClient, retry_with_backoff
from kic_proxy_agent.schemas import (
    AgendaAnalysisResult,
    AgendaType,
    AuditLogEntry,
    EvidenceItem,
    InvestigationPlan,
    LessonMemory,
    MeetingBundle,
    Precedent,
    PrecedentStatus,
    RepairAction,
    SearchBudget,
    VoteDraft,
    normalize_cik,
)
from kic_proxy_agent.tools.memory import MemoryStore
from kic_proxy_agent.tools.retrieval import ReadOnlyToolkit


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

    def _call_llm(fn: Callable[[], Any]) -> Any:
        # 자체 재시도(max_retries > 1)를 수행하는 RealAgentLLMClient의 이중 재시도(3x3=9회)를 방지한다
        if getattr(llm, "max_retries", 0) > 1:
            return fn()
        return retry_with_backoff(fn)

    def _effective_budget(tier, *, force_investigate: bool = False) -> SearchBudget:
        bgt = rule_engine.get_search_budget(tier)
        if (not enable_pre_tier_skip or force_investigate) and bgt.skip_investigation:
            return SearchBudget(
                max_search_turns=max(1, bgt.max_search_turns),
                draft_samples=bgt.draft_samples,
                skip_investigation=False,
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
        return {
            "pre_tier": pre_tier,
            "replan_count": state.get("replan_count", 0),
            "redraft_count": state.get("redraft_count", 0),
            "max_replan": state.get("max_replan", 2),
            "max_redraft": state.get("max_redraft", 2),
            "evidences": state.get("evidences", []),
            "recalculated_metrics": state.get("recalculated_metrics", {}),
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
        budget = _effective_budget(pre_tier.pre_tier, force_investigate=force_inv)
        precedents = _prior_company_votes(meeting, agenda.agenda_type, memory)
        lessons = memory.query_lessons(agenda.agenda_type) if enable_lesson_memory else []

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
        # Tier 예산 하드 가드: LLM 출력이 예산을 초과하지 못하도록 그래프 레벨에서도 강제 (#20)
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
        budget = _effective_budget(state["pre_tier"].pre_tier, force_investigate=force_inv)

        existing_map = {e.doc_id: e for e in state.get("evidences", [])}
        docs_by_id = {d.doc_id: d for d in meeting.documents}

        # 1. 기본 연결 표/섹션 우선 로드 (불필요한 전체 BM25·3-gram 재인덱싱 생략)
        for doc_id in agenda.source_doc_ids:
            if (doc := docs_by_id.get(doc_id)) is not None:
                existing_map.setdefault(
                    doc.doc_id,
                    EvidenceItem(
                        doc_id=doc.doc_id,
                        section=doc.section,
                        page=doc.page,
                        kind=doc.kind,
                        snippet=doc.text,
                    ),
                )

        # 2. 탐색 예산과 쿼리가 있을 때만 하이브리드 인덱스 구축 및 검색 실행 (예산 초과 0건 보장, #20)
        search_turns_used = 0
        if not budget.skip_investigation and plan.planned_queries:
            toolkit = ReadOnlyToolkit(meeting, rule_engine)
            for query in plan.planned_queries[: max(0, budget.max_search_turns)]:
                search_turns_used += 1
                hits = toolkit.search_sections_and_footnotes(query, prefer_footnotes=True, top_k=2)
                for hit in hits:
                    existing_map.setdefault(hit.doc_id, hit)

        evidences = list(existing_map.values())
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 7 (Investigator)",
                event="investigated",
                detail={
                    "doc_ids": [e.doc_id for e in evidences],
                    "search_turns_used": search_turns_used,
                    "budget_max_search_turns": budget.max_search_turns,
                },
            )
        )
        return {"evidences": evidences}

    def node_drafter(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        plan = state["plan"]
        budget = _effective_budget(state["pre_tier"].pre_tier)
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

        drafts = _call_llm(
            lambda: llm.draft_votes(
                agenda=agenda,
                plan=plan,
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
        drafts = drafts[: max(1, budget.draft_samples)]
        selected = _select_majority_draft(drafts)
        agreement = _sample_agreement(drafts)
        drafts = [selected, *[d for d in drafts if d.sample_index != selected.sample_index]]
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 8 (Drafter)",
                event="drafted",
                detail={
                    "samples": len(drafts),
                    "budget_draft_samples": budget.draft_samples,
                    "sample_agreement": agreement,
                    "vote": selected.recommended_vote.value,
                    "engagement_flag": selected.engagement_flag,
                    "confidence": selected.confidence,
                    "cited_precedents": selected.cited_precedent_ids,
                },
            )
        )
        return {"draft_samples": drafts, "selected_draft": selected}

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

    def node_auditor(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        selected = state["selected_draft"]
        evidences = state.get("evidences", [])
        replan_count = state.get("replan_count", 0)
        redraft_count = state.get("redraft_count", 0)

        valid_doc_ids = {d.doc_id for d in meeting.documents}
        audit = _call_llm(
            lambda: llm.audit_draft(
                agenda=agenda,
                draft=selected,
                evidences=evidences,
                valid_doc_ids=valid_doc_ids,
                valid_rule_ids=rule_engine.get_valid_rule_ids(),
                replan_count=replan_count,
                recalculated_metrics=state.get("recalculated_metrics"),
                synthesis_feedback=state.get("synthesis_feedback"),
            )
        )
        # Self-consistency 확신도 보정: Drafter 다중 샘플 의견 분열 시 Auditor 과신 상한 제한
        agreement = _sample_agreement(state.get("draft_samples", []))
        if agreement < 1.0 and audit.confidence > agreement:
            audit = audit.model_copy(update={"confidence": agreement})

        # Auditor 실패 시 교훈 메모리(후보) 기록 (기획서 p.5; enable_lesson_memory=False면 비활성)
        if (
            enable_lesson_memory
            and not audit.passed
            and audit.repair_action == RepairAction.REPLAN_SEARCH
        ):
            base_id = f"LES-{agenda.agenda_type.value}-FN"
            has_confirmed = any(
                ls.lesson_id == base_id and ls.confirmed_by_human
                for ls in memory.query_lessons(agenda.agenda_type, only_confirmed=True)
            )
            lesson_id = f"{base_id}-{meeting.meeting_id}" if has_confirmed else base_id
            memory.save_lesson(
                LessonMemory(
                    lesson_id=lesson_id,
                    agenda_type=agenda.agenda_type,
                    trigger="auditor_failure",
                    lesson_text=f"Auditor 탐지 교훈: {audit.notes}",
                    recommended_query=(audit.missing_queries[0] if audit.missing_queries else None),
                    confirmed_by_human=False,
                )
            )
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
                },
            )
        )
        return {
            "audit": audit,
            "redraft_count": redraft_count,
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

        result = AgendaAnalysisResult(
            agenda=agenda,
            pre_tier=state["pre_tier"],
            plan=state["plan"],
            evidences=state.get("evidences", []),
            draft_samples=state["draft_samples"],
            selected_draft=state["selected_draft"],
            audit=state["audit"],
            final_tier=out.final_tier,
            tier_escalation_reasons=out.escalation_reasons,
            replan_count=state.get("replan_count", 0),
            recalculated_metrics=state.get("recalculated_metrics", {}),
            judgment_deferred=out.judgment_deferred,
            differs_from_agency=out.differs_from_agency,
            agency_rec_diff=out.agency_rec_diff,
            tier3_audit_sampled=out.tier3_audit_sampled,
            needs_human_question=state["plan"].question_for_human,
            human_question_answer=state.get("human_question_answer"),
        )
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 10 (Finalize Tier)",
                event="tier_finalized",
                detail={
                    "pre_tier": int(state["pre_tier"].pre_tier),
                    "final_tier": int(out.final_tier),
                    "judgment_deferred": out.judgment_deferred,
                    "differs_from_agency": out.differs_from_agency,
                    "tier3_audit_sampled": out.tier3_audit_sampled,
                    "escalation_reasons": out.escalation_reasons,
                },
            )
        )
        return {
            "final_tier": out.final_tier,
            "tier_escalation_reasons": out.escalation_reasons,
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
    graph.add_edge("investigator", "drafter")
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
