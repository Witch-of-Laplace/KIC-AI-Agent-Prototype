"""Block 1~13 주총 단위 전체 오케스트레이션 LangGraph.

흐름 (기획서 p.5):
  [1~3 수집·파싱·추출] -> [4 품질 게이트] -> [5~10 안건 병렬 실행]
       -> (공개 자료로 안 되면: [6·7 담당자 질문 interrupt] -> 해당 안건 6 재계획)
       -> [11 주총 단위 점검(Synthesis)]
              |--(모순 시: 해당 안건만 Block 9 재검증 -> 10 -> 11)
              v
       [12 담당자 승인(interrupt)]
              |--(추가 조사 지시 / 추가 공시 DEFA14A -> 해당 안건만 Block 6 재계획)
              v
       [13 결재 요약 · 투표 지시 파일 · 선례/교훈 확정] -> END
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Literal

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from kic_proxy_agent.engine.approval import (
    MIN_REASON_LEN,
    approval_tier,
    cited_ids,
    dual_approval_enabled,
    final_engagement_flag,
    final_vote_and_tier,
    has_valid_second_approval,
    recorded_second_reviewer,
    render_meeting_summary_md,
)
from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine, escalate_tier, retag_tier_change
from kic_proxy_agent.graph.agenda_graph import _sample_agreement, build_agenda_graph
from kic_proxy_agent.graph.state import MeetingGraphState
from kic_proxy_agent.llm.client import AgentLLMClient, retry_with_backoff
from kic_proxy_agent.llm.runtime import is_retryable_llm_error
from kic_proxy_agent.schemas import (
    AdditionalFilingEvent,
    AgendaAnalysisResult,
    AuditLogEntry,
    FinalDeliverable,
    HumanAction,
    HumanDecision,
    LessonMemory,
    Precedent,
    PrecedentStatus,
    Tier,
    VoteChoice,
    VotingInstructionRow,
)
from kic_proxy_agent.tools.memory import MemoryStore
from kic_proxy_agent.tools.sec_ingest import SecIngestionProvider


def meeting_year(meeting_date: str) -> int:
    """주총일 앞 4자리 연도. 비었거나 '[DATE]'처럼 숫자가 아니면 0 (#53)."""
    head = (meeting_date or "")[:4]
    return int(head) if len(head) == 4 and head.isdigit() else 0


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

        # 초기 진입 시 추가 공시(DEFA14A/8-K) 이벤트가 함께 전달된 경우 문서 병합
        add_event = state.get("additional_filing_event")
        add_notes: dict[str, str] = {}
        if add_event is not None:
            existing_ids = {d.doc_id for d in meeting.documents}
            new_docs = [d for d in add_event.new_documents if d.doc_id not in existing_ids]
            if new_docs:
                meeting = meeting.model_copy(
                    update={"documents": list(meeting.documents) + new_docs}
                )
            for aid in add_event.affected_agenda_ids:
                add_notes[aid] = (
                    f"{add_event.filing_type} ({add_event.filing_date}): {add_event.summary}"
                )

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
                    "additional_filing": add_event.filing_type if add_event else None,
                },
            )
        )
        return {
            "meeting": meeting,
            "quality_gate": qg,
            "target_agenda_ids": [a.agenda_id for a in meeting.agendas],
            "replan_agenda_ids": [],
            "synthesis_recheck_ids": [],
            "synthesis_feedback_by_agenda": {},
            "human_instructions": {},
            "human_question_answers": {},
            "additional_filing_notes": add_notes,
            "pending_human_questions": {},
            "agenda_results": {},
            "human_decisions": {},
            "synthesis_round": 0,
            "max_synthesis_rounds": state.get("max_synthesis_rounds", 1),
            "all_approved": False,
        }

    def node_run_agendas_parallel(state: MeetingGraphState) -> dict:
        meeting = state["meeting"]
        qg = state["quality_gate"]
        target_ids = set(state.get("target_agenda_ids") or [a.agenda_id for a in meeting.agendas])
        replan_ids = set(state.get("replan_agenda_ids", []))
        recheck_ids = set(state.get("synthesis_recheck_ids", []))
        instructions = state.get("human_instructions", {})
        q_answers = state.get("human_question_answers", {})
        add_notes = state.get("additional_filing_notes", {})
        syn_feedback = state.get("synthesis_feedback_by_agenda", {})
        existing_results = dict(state.get("agenda_results", {}))
        lesson_ids_by_agenda = {
            aid: list(ids) for aid, ids in state.get("meeting_lesson_ids_by_agenda", {}).items()
        }

        target_agendas = [a for a in meeting.agendas if a.agenda_id in target_ids]

        def _invoke_one(agenda):
            prev = existing_results.get(agenda.agenda_id)
            payload: dict = {
                "meeting": meeting,
                "agenda": agenda,
                "quality_gate": qg,
                "human_instruction": instructions.get(agenda.agenda_id),
                "human_question_answer": q_answers.get(agenda.agenda_id),
                "additional_filing_note": add_notes.get(agenda.agenda_id),
                "synthesis_feedback": syn_feedback.get(agenda.agenda_id),
                "is_replan": agenda.agenda_id in replan_ids,
                "is_synthesis_recheck": agenda.agenda_id in recheck_ids,
                "evidences": prev.evidences if prev else [],
                "created_lesson_ids": list(lesson_ids_by_agenda.get(agenda.agenda_id, [])),
            }
            if prev is not None:
                prev_samples = prev.draft_samples or []
                payload["pre_tier"] = prev.pre_tier
                payload["plan"] = prev.plan
                payload["draft_samples"] = prev.draft_samples
                payload["selected_draft"] = prev.selected_draft
                payload["recalculated_metrics"] = prev.recalculated_metrics
                payload["had_against_sample"] = prev.had_against_sample or any(
                    d.recommended_vote == VoteChoice.AGAINST for d in prev_samples
                )
                payload["had_sample_disagreement"] = prev.had_sample_disagreement or (
                    len({d.recommended_vote for d in prev_samples}) > 1
                )
                payload["min_sample_agreement"] = min(
                    float(prev.min_sample_agreement), _sample_agreement(prev_samples)
                )
                payload["replan_count"] = 0
                payload["redraft_count"] = 0
                payload["max_replan"] = 2
                payload["max_redraft"] = 2

            out = agenda_subgraph.invoke(payload)
            return agenda.agenda_id, out["result"], list(out.get("created_lesson_ids", []))

        with ThreadPoolExecutor(max_workers=min(4, max(1, len(target_agendas)))) as pool:
            for agenda_id, analysis, created_lids in pool.map(_invoke_one, target_agendas):
                existing_results[agenda_id] = analysis
                if created_lids:
                    merged = list(
                        dict.fromkeys([*lesson_ids_by_agenda.get(agenda_id, []), *created_lids])
                    )
                    lesson_ids_by_agenda[agenda_id] = merged

        # Block 6·7 담당자 질문 수집 (아직 답변이 없는 질문만)
        pending_questions = {
            aid: res.needs_human_question
            for aid, res in existing_results.items()
            if res.needs_human_question and aid not in q_answers
        }

        return {
            "agenda_results": existing_results,
            "meeting_lesson_ids_by_agenda": lesson_ids_by_agenda,
            "target_agenda_ids": [],
            "replan_agenda_ids": [],
            "synthesis_recheck_ids": [],
            "pending_human_questions": pending_questions,
        }

    def route_after_agendas(
        state: MeetingGraphState,
    ) -> Literal["ask_human_question", "synthesis"]:
        if state.get("pending_human_questions"):
            return "ask_human_question"
        return "synthesis"

    def node_ask_human_question(state: MeetingGraphState) -> dict:
        """Block 6·7 담당자 질문 Tool: 승인 대기(interrupt) 후 답변 수신 -> 해당 안건 Block 6 재계획."""
        meeting = state["meeting"]
        questions = state.get("pending_human_questions", {})
        answers = dict(state.get("human_question_answers", {}))

        payload = {
            "type": "human_question",
            "meeting_id": meeting.meeting_id,
            "questions": questions,
        }
        incoming = interrupt(payload)
        if isinstance(incoming, dict):
            for aid, ans in incoming.items():
                answers[aid] = str(ans)
                memory.append_audit_log(
                    AuditLogEntry(
                        meeting_id=meeting.meeting_id,
                        agenda_id=aid,
                        block="Block 6-7 (Human Question)",
                        event="question_answered",
                        detail={"question": questions.get(aid), "answer": str(ans)},
                    )
                )

        answered_ids = [aid for aid in questions if aid in answers]
        return {
            "human_question_answers": answers,
            "pending_human_questions": {},
            "target_agenda_ids": answered_ids,
            "replan_agenda_ids": answered_ids,
        }

    def node_synthesis(state: MeetingGraphState) -> dict:
        """Block 11: 주총 단위 일관성 점검 (모순 시 Block 9 재검증으로 회부, 기획서 p.5)."""
        meeting = state["meeting"]
        results = dict(state["agenda_results"])
        syn_round = state.get("synthesis_round", 0) + 1
        max_rounds = state.get("max_synthesis_rounds", 1)

        report = (
            llm.check_meeting_synthesis(meeting, results)
            if getattr(llm, "max_retries", 0) > 1
            else retry_with_backoff(
                lambda: llm.check_meeting_synthesis(meeting, results),
                retry_if=is_retryable_llm_error,
            )
        )

        recheck_ids: list[str] = []
        feedback_map = dict(state.get("synthesis_feedback_by_agenda", {}))

        if report.has_contradiction:
            for issue in report.issues:
                for aid in report.recheck_agenda_ids:
                    if aid in issue.related_agenda_ids:
                        feedback_map[aid] = f"[{issue.issue_id}] {issue.description}"

            # 상한 이내라면 Block 9 재검증 회부, 상한 도달 시 Tier 상향 확정
            if syn_round <= max_rounds and report.recheck_agenda_ids:
                recheck_ids = list(report.recheck_agenda_ids)
            for aid in report.recheck_agenda_ids:
                if aid in results:
                    cur: AgendaAnalysisResult = results[aid]
                    new_tier = escalate_tier(cur.final_tier, Tier.TIER_2)
                    reasons = list(cur.tier_escalation_reasons)
                    note = "Block 11 Synthesis 주총 단위 일관성 점검 연동 상향"
                    if note not in reasons:
                        reasons.append(note)
                    reasons = retag_tier_change(reasons, cur.pre_tier.pre_tier, new_tier)
                    tier3_sampled = cur.tier3_audit_sampled if new_tier == Tier.TIER_3 else False
                    if cur.tier3_audit_sampled and not tier3_sampled:
                        reasons = [
                            r for r in reasons if r != "Tier 3 무작위 표본 검사(10%) 대상으로 선정"
                        ]
                    results[aid] = cur.model_copy(
                        update={
                            "final_tier": new_tier,
                            "tier_escalation_reasons": reasons,
                            "tier3_audit_sampled": tier3_sampled,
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
                    "recheck_agenda_ids": recheck_ids,
                    "issues": [i.model_dump() for i in report.issues],
                },
            )
        )
        return {
            "synthesis": report,
            "agenda_results": results,
            "synthesis_round": syn_round,
            "target_agenda_ids": recheck_ids,
            "synthesis_recheck_ids": recheck_ids,
            "synthesis_feedback_by_agenda": feedback_map,
        }

    def route_after_synthesis(
        state: MeetingGraphState,
    ) -> Literal["run_agendas", "human_approval"]:
        if state.get("synthesis_recheck_ids"):
            return "run_agendas"
        return "human_approval"

    def node_human_approval(state: MeetingGraphState) -> dict:
        """Block 12: 담당자 승인 (Human-in-the-Loop).

        LangGraph interrupt()로 실행을 일시 중지하고 담당자의 결정 또는 추가 공시 이벤트를 대기한다.
        - approve / override: 최종 찬반 및 Tier 하향(사람만 가능), 교훈/선례 확정
        - request_reinvestigation: 해당 안건만 Block 6 재계획으로 분기
        - AdditionalFilingEvent(DEFA14A/8-K): 추가 공시 문서 병합 후 영향 안건만 Block 6 재계획
        """
        meeting = state["meeting"]
        results = state["agenda_results"]
        existing_decisions = dict(state.get("human_decisions", {}))

        ordered_review = sorted(
            results.values(),
            key=lambda r: (int(r.final_tier), r.agenda.proposal_number),
        )
        review_payload = {
            "type": "human_approval",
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
                    "judgment_deferred": r.judgment_deferred,
                    "mock_agency_rec": (
                        r.agenda.mock_agency_rec.value if r.agenda.mock_agency_rec else None
                    ),
                    "differs_from_agency": r.differs_from_agency,
                    "agency_rec_diff": r.agency_rec_diff,
                    "tier3_audit_sampled": r.tier3_audit_sampled,
                    "recommended_vote": r.selected_draft.recommended_vote.value,
                    "engagement_flag": r.selected_draft.engagement_flag,
                    "summary": r.selected_draft.summary,
                    "counter_argument": r.selected_draft.counter_argument,
                }
                for r in ordered_review
                if r.agenda.agenda_id not in existing_decisions
            ],
        }

        incoming = interrupt(review_payload)

        # 추가 공시(DEFA14A/8-K) 이벤트가 대기 중 도착한 경우 해당 안건만 Block 6 재계획 (기획서 p.5)
        if isinstance(incoming, dict) and incoming.get("event_type") == "additional_filing":
            event = AdditionalFilingEvent.model_validate(incoming["payload"])
            existing_doc_ids = {d.doc_id for d in meeting.documents}
            new_docs = [d for d in event.new_documents if d.doc_id not in existing_doc_ids]
            updated_meeting = meeting.model_copy(
                update={"documents": list(meeting.documents) + new_docs}
            )
            add_notes = dict(state.get("additional_filing_notes", {}))
            for aid in event.affected_agenda_ids:
                add_notes[aid] = f"{event.filing_type} ({event.filing_date}): {event.summary}"
                existing_decisions.pop(aid, None)
            memory.append_audit_log(
                AuditLogEntry(
                    meeting_id=meeting.meeting_id,
                    block="Block 1 (Additional Filing Signal)",
                    event="additional_filing_replan",
                    detail=event.model_dump(mode="json"),
                )
            )
            return {
                "meeting": updated_meeting,
                "human_decisions": existing_decisions,
                "additional_filing_notes": add_notes,
                "target_agenda_ids": list(event.affected_agenda_ids),
                "replan_agenda_ids": list(event.affected_agenda_ids),
                "all_approved": False,
            }

        reinvestigate_ids: list[str] = []
        new_instructions = dict(state.get("human_instructions", {}))

        raw_list = incoming if isinstance(incoming, list) else [incoming]
        for raw in raw_list:
            decision = raw if isinstance(raw, HumanDecision) else HumanDecision.model_validate(raw)
            if decision.action == HumanAction.REQUEST_REINVESTIGATION:
                reinvestigate_ids.append(decision.agenda_id)
                new_instructions[decision.agenda_id] = (
                    decision.follow_up_instruction or "추가 근거 확인 요청"
                )
                existing_decisions.pop(decision.agenda_id, None)
            else:
                existing_decisions[decision.agenda_id] = decision
                # Tier 3 표본 검사에서 조용한 오류 발견 시 해당 유형을 최소 Tier 2로 격상 (기획서 p.8)
                if decision.tier3_sample_error_found and decision.agenda_id in results:
                    agenda_type = results[decision.agenda_id].agenda.agenda_type
                    memory.escalate_agenda_type(agenda_type)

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
            "replan_agenda_ids": reinvestigate_ids,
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
        """Block 13: 결재 요약·투표 지시 파일 생성 + 선례(후보/확정/제외)·교훈 메모리 확정."""
        meeting = state["meeting"]
        results = state["agenda_results"]
        decisions = state["human_decisions"]

        rows: list[VotingInstructionRow] = []
        saved_precedent_ids: list[str] = []
        candidate_precedent_ids: list[str] = []
        excluded_precedent_ids: list[str] = []
        confirmed_lesson_ids: list[str] = []

        valid_doc_ids = {d.doc_id for d in meeting.documents}
        valid_rule_ids = rule_engine.get_valid_rule_ids()
        lesson_ids_by_agenda = state.get("meeting_lesson_ids_by_agenda", {})

        for agenda in meeting.agendas:
            res = results[agenda.agenda_id]
            dec = decisions[agenda.agenda_id]

            final_vote, final_tier = final_vote_and_tier(res, dec)
            raw_ev_ids, raw_rule_ids = cited_ids(res)
            # Redraft 한도 초과로 미해결된 무효 인용 ID가 Block 13 산출물·선례에 실리지 않도록 차단
            evidence_ids = [did for did in raw_ev_ids if did in valid_doc_ids]
            rule_ids = [rid for rid in raw_rule_ids if rid in valid_rule_ids]

            rows.append(
                VotingInstructionRow(
                    meeting_id=meeting.meeting_id,
                    company_name=meeting.company_name,
                    ticker=meeting.ticker,
                    meeting_date=meeting.meeting_date,
                    proposal_number=agenda.proposal_number,
                    agenda_title=agenda.title,
                    mock_agency_rec=agenda.mock_agency_rec,
                    differs_from_agency=res.differs_from_agency,
                    final_vote=final_vote,
                    engagement_flag=final_engagement_flag(res, dec),
                    final_tier=int(final_tier),
                    reviewer=dec.reviewer,
                    rationale=dec.rationale,
                    evidence_ids=evidence_ids,
                    rule_ids=rule_ids,
                    rules_version=res.pre_tier.rules_version,
                    agenda_id=agenda.agenda_id,
                    agenda_type=agenda.agenda_type,
                    second_reviewer=recorded_second_reviewer(dec),
                )
            )

            # 1. 선례 생애주기 관리: 후보(candidate) -> 확정(confirmed) -> 제외(excluded)
            year = meeting_year(meeting.meeting_date)
            prec_id = f"PREC-{year}-{meeting.ticker}-{agenda.agenda_id}"
            cleaned_rationale = dec.rationale.strip()
            # 2인 결재 정책이 켜져 있으면 2차 승인 없는 Tier 1 결정(Agent·담당자 Tier 중 위험한 쪽)은
            # 선례·교훈으로 확정하지 않는다 (#190)
            dual_ok = has_valid_second_approval(
                dec, approval_tier(res, dec), enabled=dual_approval_enabled()
            )
            has_valid_rationale = len(cleaned_rationale) >= MIN_REASON_LEN and dual_ok
            if dec.exclude_from_precedent:
                memory.save_precedent(
                    Precedent(
                        precedent_id=prec_id,
                        company_cik=meeting.cik,
                        company_name=meeting.company_name,
                        year=year,
                        agenda_type=agenda.agenda_type,
                        vote=final_vote,
                        status=PrecedentStatus.EXCLUDED,
                        rationale=cleaned_rationale or "담당자 제외 지정",
                        rule_ids=rule_ids,
                        evidence_ids=evidence_ids,
                    )
                )
                excluded_precedent_ids.append(prec_id)
            elif has_valid_rationale:
                # 기획서 p.4 불변식: '최소 길이(MIN_REASON_LEN) 이상 이유를 쓴 승인만 선례로 확정'
                memory.save_precedent(
                    Precedent(
                        precedent_id=prec_id,
                        company_cik=meeting.cik,
                        company_name=meeting.company_name,
                        year=year,
                        agenda_type=agenda.agenda_type,
                        vote=final_vote,
                        status=PrecedentStatus.CONFIRMED,
                        rationale=cleaned_rationale,
                        rule_ids=rule_ids,
                        evidence_ids=evidence_ids,
                    )
                )
                saved_precedent_ids.append(prec_id)
            else:
                # 사유 미기재·최소 길이 미달 건은 candidate로만 보관 (only_confirmed=True로 인용 차단)
                memory.save_precedent(
                    Precedent(
                        precedent_id=prec_id,
                        company_cik=meeting.cik,
                        company_name=meeting.company_name,
                        year=year,
                        agenda_type=agenda.agenda_type,
                        vote=final_vote,
                        status=PrecedentStatus.CANDIDATE,
                        rationale="",
                        rule_ids=rule_ids,
                        evidence_ids=evidence_ids,
                    )
                )
                candidate_precedent_ids.append(prec_id)

            # 2. 교훈 메모리: 담당자 수정(OVERRIDE) 저장 + 해당 주총·안건 생성 교훈만 선택 확정 (기획서 p.5)
            if dec.action == HumanAction.OVERRIDE:
                override_lesson_id = f"LES-OVR-{meeting.ticker}-{agenda.agenda_id}"
                memory.save_lesson(
                    LessonMemory(
                        lesson_id=override_lesson_id,
                        agenda_type=agenda.agenda_type,
                        trigger="human_override",
                        lesson_text=(
                            f"담당자 수정({agenda.title}): 초안 {res.selected_draft.recommended_vote.value.upper()}(Tier {int(res.final_tier)}) "
                            f"-> 확정 {final_vote.value.upper()}(Tier {int(final_tier)}). 사유: {dec.rationale}"
                        ),
                        recommended_query=None,
                        confirmed_by_human=has_valid_rationale,
                    )
                )
                if has_valid_rationale:
                    confirmed_lesson_ids.append(override_lesson_id)

            if dec.confirm_lessons and dual_ok:
                scoped_ids = set(lesson_ids_by_agenda.get(agenda.agenda_id, []))
                for lesson in memory.query_lessons(agenda.agenda_type, only_confirmed=False):
                    if not lesson.confirmed_by_human and lesson.lesson_id in scoped_ids:
                        memory.confirm_lesson(lesson.lesson_id, confirmed=True)
                        confirmed_lesson_ids.append(lesson.lesson_id)

        summary_md = render_meeting_summary_md(
            meeting,
            results,
            decisions,
            synthesis=state["synthesis"],
            rules_version=rule_engine.rules_version,
        )
        deliverable = FinalDeliverable(
            meeting_id=meeting.meeting_id,
            company_name=meeting.company_name,
            executive_summary_md=summary_md,
            voting_instructions=rows,
            saved_precedent_ids=saved_precedent_ids,
            candidate_precedent_ids=candidate_precedent_ids,
            excluded_precedent_ids=excluded_precedent_ids,
            confirmed_lesson_ids=sorted(set(confirmed_lesson_ids)),
        )
        memory.append_audit_log(
            AuditLogEntry(
                meeting_id=meeting.meeting_id,
                block="Block 13 (Deliverable)",
                event="deliverable_generated",
                detail={
                    "rows": len(rows),
                    "saved_precedents": saved_precedent_ids,
                    "candidate_precedents": candidate_precedent_ids,
                    "excluded_precedents": excluded_precedent_ids,
                    "confirmed_lessons": deliverable.confirmed_lesson_ids,
                },
            )
        )
        return {"deliverable": deliverable}

    graph = StateGraph(MeetingGraphState)
    graph.add_node("ingest_and_gate", node_ingest_and_gate)
    graph.add_node("run_agendas", node_run_agendas_parallel)
    graph.add_node("ask_human_question", node_ask_human_question)
    graph.add_node("synthesis", node_synthesis)
    graph.add_node("human_approval", node_human_approval)
    graph.add_node("generate_deliverable", node_generate_deliverable)

    graph.add_edge(START, "ingest_and_gate")
    graph.add_edge("ingest_and_gate", "run_agendas")
    graph.add_conditional_edges(
        "run_agendas",
        route_after_agendas,
        {
            "ask_human_question": "ask_human_question",
            "synthesis": "synthesis",
        },
    )
    graph.add_edge("ask_human_question", "run_agendas")
    graph.add_conditional_edges(
        "synthesis",
        route_after_synthesis,
        {
            "run_agendas": "run_agendas",
            "human_approval": "human_approval",
        },
    )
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
