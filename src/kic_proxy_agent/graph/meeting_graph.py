"""Block 1~13 주총 단위 전체 오케스트레이션 LangGraph.

흐름 (기획서 p.5):
  [1~3 수집·파싱·추출] -> [4 품질 게이트] -> [5~10 안건 병렬 실행]
       -> [11 주총 단위 점검(Synthesis)] -> [12 담당자 승인(interrupt)]
              |                                     |
              |--(모순 시 재검증)                    |--(추가 조사 지시 -> 해당 안건만 5~10 재실행)
                                                    v
                                       [13 결재 요약 · 투표 지시 파일] -> END
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Literal

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine, escalate_tier
from kic_proxy_agent.graph.agenda_graph import build_agenda_graph
from kic_proxy_agent.graph.state import MeetingGraphState
from kic_proxy_agent.llm.client import AgentLLMClient
from kic_proxy_agent.schemas import (
    AgendaAnalysisResult,
    AuditLogEntry,
    FinalDeliverable,
    HumanAction,
    HumanDecision,
    Precedent,
    PrecedentStatus,
    Tier,
    VotingInstructionRow,
)
from kic_proxy_agent.tools.memory import MemoryStore
from kic_proxy_agent.tools.sec_ingest import SecIngestionProvider


def build_meeting_graph(
    *,
    sec_provider: SecIngestionProvider,
    rule_engine: RuleEngine,
    llm: AgentLLMClient,
    memory: MemoryStore,
    checkpointer=None,
):
    """Block 1~13 전체 관통 LangGraph를 컴파일하여 반환한다."""
    agenda_subgraph = build_agenda_graph(
        rule_engine=rule_engine,
        llm=llm,
        memory=memory,
    )

    def node_ingest_and_gate(state: MeetingGraphState) -> dict:
        meeting = sec_provider.fetch_meeting(state.get("meeting_ref", "sample"))
        # 작년 KIC N-PX 투표 선례를 메모리에 시드
        if meeting.prior_kic_votes:
            memory.seed_precedents(meeting.prior_kic_votes)

        qg = run_quality_gate(meeting)
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                block="Block 1-4 (Ingest & Quality Gate)",
                event="ingested",
                detail={
                    "company": meeting.company_name,
                    "agendas": len(meeting.agendas),
                    "quality_gate_passed": qg.passed,
                    "forced_tier1": qg.forced_tier1_agenda_ids,
                },
            )
        )
        return {
            "meeting": meeting,
            "quality_gate": qg,
            "target_agenda_ids": [a.agenda_id for a in meeting.agendas],
            "human_instructions": {},
            "agenda_results": {},
            "human_decisions": {},
            "synthesis_round": 0,
            "all_approved": False,
        }

    def node_run_agendas_parallel(state: MeetingGraphState) -> dict:
        meeting = state["meeting"]
        qg = state["quality_gate"]
        target_ids = set(state.get("target_agenda_ids") or [a.agenda_id for a in meeting.agendas])
        instructions = state.get("human_instructions", {})
        existing_results = dict(state.get("agenda_results", {}))

        target_agendas = [a for a in meeting.agendas if a.agenda_id in target_ids]

        def _invoke_one(agenda):
            prev = existing_results.get(agenda.agenda_id)
            out = agenda_subgraph.invoke(
                {
                    "meeting": meeting,
                    "agenda": agenda,
                    "quality_gate": qg,
                    "human_instruction": instructions.get(agenda.agenda_id),
                    "evidences": prev.evidences if prev else [],
                }
            )
            return agenda.agenda_id, out["result"]

        with ThreadPoolExecutor(max_workers=min(4, max(1, len(target_agendas)))) as pool:
            for agenda_id, analysis in pool.map(_invoke_one, target_agendas):
                existing_results[agenda_id] = analysis

        return {
            "agenda_results": existing_results,
            "target_agenda_ids": [],
        }

    def node_synthesis(state: MeetingGraphState) -> dict:
        meeting = state["meeting"]
        results = dict(state["agenda_results"])
        syn_round = state.get("synthesis_round", 0) + 1

        report = llm.check_meeting_synthesis(meeting, results)

        # 모순/연계 이슈 발견 시 해당 안건의 Tier를 코드로 안전하게 상향 (하향 불가)
        if report.has_contradiction:
            for aid in report.recheck_agenda_ids:
                if aid in results:
                    cur: AgendaAnalysisResult = results[aid]
                    new_tier = escalate_tier(cur.final_tier, Tier.TIER_2)
                    reasons = list(cur.tier_escalation_reasons)
                    reasons.append("Block 11 Synthesis 주총 단위 일관성 점검 연동 상향")
                    results[aid] = cur.model_copy(
                        update={
                            "final_tier": new_tier,
                            "tier_escalation_reasons": reasons,
                        }
                    )

        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                block="Block 11 (Synthesis)",
                event="synthesis_checked",
                detail={
                    "round": syn_round,
                    "has_contradiction": report.has_contradiction,
                    "issues": [i.model_dump() for i in report.issues],
                },
            )
        )
        return {
            "synthesis": report,
            "agenda_results": results,
            "synthesis_round": syn_round,
        }

    def node_human_approval(state: MeetingGraphState) -> dict:
        """Block 12: 담당자 승인 (Human-in-the-Loop).

        LangGraph interrupt()로 실행을 일시 중지하고 담당자의 결정을 대기한다.
        - approve / override: 최종 찬반 및 Tier 하향(사람만 가능) 기록
        - request_reinvestigation: 해당 안건만 target_agenda_ids에 넣어 Block 6 재계획으로 분기
        """
        meeting = state["meeting"]
        results = state["agenda_results"]
        existing_decisions = dict(state.get("human_decisions", {}))

        # Tier 1 -> Tier 2 -> Tier 3 순으로 검토 패키지 구성
        ordered_review = sorted(
            results.values(),
            key=lambda r: (int(r.final_tier), r.agenda.proposal_number),
        )
        review_payload = {
            "meeting_id": meeting.meeting_id,
            "company_name": meeting.company_name,
            "synthesis": state["synthesis"].model_dump(mode="json"),
            "pending_agendas": [
                {
                    "agenda_id": r.agenda.agenda_id,
                    "proposal_number": r.agenda.proposal_number,
                    "title": r.agenda.title,
                    "pre_tier": int(r.pre_tier.pre_tier),
                    "final_tier": int(r.final_tier),
                    "recommended_vote": r.selected_draft.recommended_vote.value,
                    "engagement_flag": r.selected_draft.engagement_flag,
                    "summary": r.selected_draft.summary,
                    "counter_argument": r.selected_draft.counter_argument,
                }
                for r in ordered_review
                if r.agenda.agenda_id not in existing_decisions
            ],
        }

        # 승인 대기 (Command(resume=list[dict | HumanDecision])로 재개)
        incoming = interrupt(review_payload)

        reinvestigate_ids: list[str] = []
        new_instructions = dict(state.get("human_instructions", {}))

        raw_list = incoming if isinstance(incoming, list) else [incoming]
        for raw in raw_list:
            decision = (
                raw if isinstance(raw, HumanDecision) else HumanDecision.model_validate(raw)
            )
            if decision.action == HumanAction.REQUEST_REINVESTIGATION:
                reinvestigate_ids.append(decision.agenda_id)
                new_instructions[decision.agenda_id] = (
                    decision.follow_up_instruction or "추가 근거 확인 요청"
                )
                # 재조사 대상은 이전 승인이 있었다면 제거
                existing_decisions.pop(decision.agenda_id, None)
            else:
                existing_decisions[decision.agenda_id] = decision

            memory.append_audit_log(
                AuditLogEntry(
                    meeting_id=meeting.meeting_id,
                    agenda_id=decision.agenda_id,
                    block="Block 12 (Human Approval)",
                    event=decision.action.value,
                    detail=decision.model_dump(mode="json"),
                )
            )

        all_agenda_ids = {a.agenda_id for a in meeting.agendas}
        all_approved = (len(reinvestigate_ids) == 0) and all_agenda_ids.issubset(
            set(existing_decisions.keys())
        )

        return {
            "human_decisions": existing_decisions,
            "target_agenda_ids": reinvestigate_ids,
            "human_instructions": new_instructions,
            "all_approved": all_approved,
        }

    def route_after_approval(
        state: MeetingGraphState,
    ) -> Literal["run_agendas", "human_approval", "generate_deliverable"]:
        if state.get("target_agenda_ids"):
            return "run_agendas"
        if not state.get("all_approved", False):
            return "human_approval"
        return "generate_deliverable"

    def node_generate_deliverable(state: MeetingGraphState) -> dict:
        """Block 13: 결재 요약·투표 지시 파일 생성 + 이유를 쓴 승인만 선례 확정."""
        meeting = state["meeting"]
        results = state["agenda_results"]
        decisions = state["human_decisions"]

        rows: list[VotingInstructionRow] = []
        saved_precedent_ids: list[str] = []
        md_lines = [
            f"# KIC 의결권 행사 결재 요약 — {meeting.company_name} ({meeting.ticker})",
            f"- **주총일**: {meeting.meeting_date} | **공시**: {meeting.filing_type} (`{meeting.filing_hash}`)",
            f"- **보유 비중(13F 근사)**: {meeting.kic_holding_weight_bps:.1f} bps",
            "",
            "## 안건별 최종 결정",
            "| 안건 | 제목 | 최종 Tier | Agent 초안 | 최종 결정 | 관여 플래그 | 근거 ID | 승인 사유 |",
            "|---|---|---|---|---|---|---|---|",
        ]

        for agenda in meeting.agendas:
            res = results[agenda.agenda_id]
            dec = decisions[agenda.agenda_id]

            final_vote = dec.final_vote or res.selected_draft.recommended_vote
            final_tier = dec.final_tier or res.final_tier
            evidence_ids = sorted(
                {eid for c in res.selected_draft.claims for eid in c.evidence_ids}
            )
            rule_ids = sorted({rid for c in res.selected_draft.claims for rid in c.rule_ids})

            rows.append(
                VotingInstructionRow(
                    meeting_id=meeting.meeting_id,
                    company_name=meeting.company_name,
                    ticker=meeting.ticker,
                    meeting_date=meeting.meeting_date,
                    proposal_number=agenda.proposal_number,
                    agenda_title=agenda.title,
                    final_vote=final_vote,
                    engagement_flag=dec.engagement_flag,
                    final_tier=int(final_tier),
                    reviewer=dec.reviewer,
                    rationale=dec.rationale,
                    evidence_ids=evidence_ids,
                    rule_ids=rule_ids,
                )
            )

            md_lines.append(
                f"| {agenda.proposal_number} | {agenda.title} | Tier {int(final_tier)} | "
                f"{res.selected_draft.recommended_vote.value.upper()} | **{final_vote.value.upper()}** | "
                f"{'YES' if dec.engagement_flag else '-'} | {', '.join(evidence_ids)} | "
                f"{dec.rationale or '(사유 미기재 — 선례 미등록)'} |"
            )

            # 기획서 p.4 불변식: '이유를 쓴 승인만 선례로 확정'
            if dec.rationale.strip():
                prec_id = f"PREC-{meeting.meeting_date[:4]}-{meeting.ticker}-{agenda.agenda_id}"
                memory.save_precedent(
                    Precedent(
                        precedent_id=prec_id,
                        company_cik=meeting.cik,
                        company_name=meeting.company_name,
                        year=int(meeting.meeting_date[:4]),
                        agenda_type=agenda.agenda_type,
                        vote=final_vote,
                        status=PrecedentStatus.CONFIRMED,
                        rationale=dec.rationale.strip(),
                        rule_ids=rule_ids,
                        evidence_ids=evidence_ids,
                    )
                )
                saved_precedent_ids.append(prec_id)

        if state["synthesis"].issues:
            md_lines.extend(["", "## 주총 단위 일관성 점검(Synthesis)"])
            for issue in state["synthesis"].issues:
                md_lines.append(f"- **[{issue.issue_id}]** {issue.description}")

        deliverable = FinalDeliverable(
            meeting_id=meeting.meeting_id,
            company_name=meeting.company_name,
            executive_summary_md="\n".join(md_lines),
            voting_instructions=rows,
            saved_precedent_ids=saved_precedent_ids,
        )
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                block="Block 13 (Deliverable)",
                event="deliverable_generated",
                detail={
                    "rows": len(rows),
                    "saved_precedents": saved_precedent_ids,
                },
            )
        )
        return {"deliverable": deliverable}

    graph = StateGraph(MeetingGraphState)
    graph.add_node("ingest_and_gate", node_ingest_and_gate)
    graph.add_node("run_agendas", node_run_agendas_parallel)
    graph.add_node("synthesis", node_synthesis)
    graph.add_node("human_approval", node_human_approval)
    graph.add_node("generate_deliverable", node_generate_deliverable)

    graph.add_edge(START, "ingest_and_gate")
    graph.add_edge("ingest_and_gate", "run_agendas")
    graph.add_edge("run_agendas", "synthesis")
    graph.add_edge("synthesis", "human_approval")
    graph.add_conditional_edges(
        "human_approval",
        route_after_approval,
        {
            "run_agendas": "run_agendas",
            "human_approval": "human_approval",
            "generate_deliverable": "generate_deliverable",
        },
    )
    graph.add_edge("generate_deliverable", END)

    return graph.compile(checkpointer=checkpointer or MemorySaver())
