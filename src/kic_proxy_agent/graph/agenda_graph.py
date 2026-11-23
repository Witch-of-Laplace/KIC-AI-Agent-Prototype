"""Block 5~10 안건 단위 LangGraph 서브그래프.

흐름 (기획서 p.5):
  [5 사전 분류] -> [6 Planner] -> [7 Investigator] -> [8 Drafter] -> [9 Auditor] -> [10 Tier 확정]
                       ^                  ^                ^              |
                       |----(근거 부족, 최대 2회)----------|              |
                                                           |---(모순/형식)-|
"""

from __future__ import annotations

from typing import Literal

from langgraph.graph import END, START, StateGraph

from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.state import AgendaGraphState
from kic_proxy_agent.llm.client import AgentLLMClient
from kic_proxy_agent.schemas import (
    AgendaAnalysisResult,
    AuditLogEntry,
    LessonMemory,
    RepairAction,
)
from kic_proxy_agent.tools.memory import MemoryStore
from kic_proxy_agent.tools.retrieval import ReadOnlyToolkit


def build_agenda_graph(
    *,
    rule_engine: RuleEngine,
    llm: AgentLLMClient,
    memory: MemoryStore,
):
    """안건 1건에 대한 Block 5~10 LangGraph를 생성 및 컴파일한다."""

    def node_pre_classify(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        qg = state["quality_gate"]

        pre_tier = rule_engine.evaluate_pre_tier(meeting, agenda, qg)
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 5 (Pre-Tier)",
                event="pre_classified",
                detail={
                    "pre_tier": int(pre_tier.pre_tier),
                    "rules": pre_tier.triggered_rule_ids,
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
        }

    def node_planner(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        pre_tier = state["pre_tier"]
        audit = state.get("audit")
        human_instruction = state.get("human_instruction")

        mapped_rules = rule_engine.map_rules_for_agenda(agenda.agenda_type)
        budget = rule_engine.get_search_budget(pre_tier.pre_tier)
        precedents = memory.query_precedents(meeting.cik, agenda.agenda_type)
        lessons = memory.query_lessons(agenda.agenda_type)

        replan_reason = None
        missing_queries = None
        if audit and not audit.passed and audit.repair_action == RepairAction.REPLAN_SEARCH:
            replan_reason = audit.notes
            missing_queries = audit.missing_queries

        plan = llm.plan_investigation(
            agenda=agenda,
            pre_tier=pre_tier,
            mapped_rules=mapped_rules,
            budget=budget,
            precedents=precedents,
            lessons=lessons,
            replan_reason=replan_reason,
            human_instruction=human_instruction,
            missing_queries=missing_queries,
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
                    "replan_reason": plan.replan_reason,
                },
            )
        )
        return {"plan": plan}

    def node_investigator(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        plan = state["plan"]

        toolkit = ReadOnlyToolkit(meeting, rule_engine)
        existing_map = {e.doc_id: e for e in state.get("evidences", [])}

        # 1. 기본 연결 표/섹션 우선 로드
        for item in toolkit.get_documents_by_ids(agenda.source_doc_ids):
            existing_map.setdefault(item.doc_id, item)

        # 2. Tier 3가 아니고 탐색 예산이 있을 때만 추가 쿼리 실행 (비용 -45% 핵심)
        if not plan.budget.skip_investigation:
            turns = 0
            for query in plan.planned_queries:
                if turns >= plan.budget.max_search_turns:
                    break
                hits = toolkit.search_sections_and_footnotes(query, prefer_footnotes=True, top_k=2)
                for hit in hits:
                    existing_map.setdefault(hit.doc_id, hit)
                turns += 1

        evidences = list(existing_map.values())
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 7 (Investigator)",
                event="investigated",
                detail={"doc_ids": [e.doc_id for e in evidences]},
            )
        )
        return {"evidences": evidences}

    def node_drafter(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        plan = state["plan"]
        evidences = state.get("evidences", [])
        mapped_rules = rule_engine.map_rules_for_agenda(agenda.agenda_type)
        precedents = memory.query_precedents(meeting.cik, agenda.agenda_type)

        drafts = llm.draft_votes(
            agenda=agenda,
            plan=plan,
            evidences=evidences,
            precedents=precedents,
            mapped_rules=mapped_rules,
            human_instruction=state.get("human_instruction"),
        )
        selected = drafts[0]
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 8 (Drafter)",
                event="drafted",
                detail={
                    "samples": len(drafts),
                    "vote": selected.recommended_vote.value,
                    "engagement_flag": selected.engagement_flag,
                    "confidence": selected.confidence,
                },
            )
        )
        return {"draft_samples": drafts, "selected_draft": selected}

    def node_auditor(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        selected = state["selected_draft"]
        evidences = state.get("evidences", [])
        replan_count = state.get("replan_count", 0)
        redraft_count = state.get("redraft_count", 0)

        toolkit = ReadOnlyToolkit(meeting, rule_engine)
        audit = llm.audit_draft(
            agenda=agenda,
            draft=selected,
            evidences=evidences,
            valid_doc_ids=toolkit.get_valid_doc_ids(),
            valid_rule_ids=rule_engine.get_valid_rule_ids(),
            replan_count=replan_count,
        )

        # Auditor 실패 시 교훈 메모리(후보) 기록 (기획서 p.5)
        if not audit.passed and audit.repair_action == RepairAction.REPLAN_SEARCH:
            memory.save_lesson(
                LessonMemory(
                    lesson_id=f"LES-{agenda.agenda_type.value}-FN",
                    agenda_type=agenda.agenda_type,
                    trigger="auditor_failure",
                    lesson_text=f"Auditor 탐지 교훈: {audit.notes}",
                    recommended_query=(
                        audit.missing_queries[0] if audit.missing_queries else None
                    ),
                    confirmed_by_human=False,
                )
            )
            replan_count += 1
        elif not audit.passed and audit.repair_action in (
            RepairAction.REDRAFT,
            RepairAction.RECALCULATE,
        ):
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
                    "notes": audit.notes,
                },
            )
        )
        return {
            "audit": audit,
            "replan_count": replan_count,
            "redraft_count": redraft_count,
        }

    def route_after_audit(
        state: AgendaGraphState,
    ) -> Literal["planner", "drafter", "finalize_tier"]:
        audit = state["audit"]
        if audit.passed or audit.repair_action in (
            RepairAction.ACCEPT,
            RepairAction.ESCALATE_TIER1,
        ):
            return "finalize_tier"

        if audit.repair_action == RepairAction.REPLAN_SEARCH:
            if state.get("replan_count", 0) <= state.get("max_replan", 2):
                return "planner"
            return "finalize_tier"

        if audit.repair_action in (RepairAction.REDRAFT, RepairAction.RECALCULATE):
            if state.get("redraft_count", 0) <= state.get("max_redraft", 2):
                return "drafter"
            return "finalize_tier"

        return "finalize_tier"

    def node_finalize_tier(state: AgendaGraphState) -> dict:
        meeting = state["meeting"]
        agenda = state["agenda"]
        precedents = memory.query_precedents(meeting.cik, agenda.agenda_type)

        final_tier, escalation_reasons = rule_engine.finalize_tier(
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
            final_tier=final_tier,
            tier_escalation_reasons=escalation_reasons,
            replan_count=state.get("replan_count", 0),
        )
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                block="Block 10 (Finalize Tier)",
                event="tier_finalized",
                detail={
                    "pre_tier": int(state["pre_tier"].pre_tier),
                    "final_tier": int(final_tier),
                    "escalation_reasons": escalation_reasons,
                },
            )
        )
        return {
            "final_tier": final_tier,
            "tier_escalation_reasons": escalation_reasons,
            "result": result,
        }

    graph = StateGraph(AgendaGraphState)
    graph.add_node("pre_classify", node_pre_classify)
    graph.add_node("planner", node_planner)
    graph.add_node("investigator", node_investigator)
    graph.add_node("drafter", node_drafter)
    graph.add_node("auditor", node_auditor)
    graph.add_node("finalize_tier", node_finalize_tier)

    graph.add_edge(START, "pre_classify")
    graph.add_edge("pre_classify", "planner")
    graph.add_edge("planner", "investigator")
    graph.add_edge("investigator", "drafter")
    graph.add_edge("drafter", "auditor")
    graph.add_conditional_edges(
        "auditor",
        route_after_audit,
        {
            "planner": "planner",
            "drafter": "drafter",
            "finalize_tier": "finalize_tier",
        },
    )
    graph.add_edge("finalize_tier", END)
    return graph.compile()
