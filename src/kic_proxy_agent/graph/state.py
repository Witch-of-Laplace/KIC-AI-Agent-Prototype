"""LangGraph State 정의 (안건 단위 / 주총 단위)."""

from __future__ import annotations

from typing import TypedDict

from kic_proxy_agent.schemas import (
    AdditionalFilingEvent,
    AgendaAnalysisResult,
    AgendaItem,
    AuditResult,
    EvidenceItem,
    FinalDeliverable,
    HumanDecision,
    InvestigationPlan,
    MeetingBundle,
    PreTierResult,
    QualityGateResult,
    SynthesisReport,
    Tier,
    VoteDraft,
)


class AgendaGraphState(TypedDict, total=False):
    """Block 5~10: 안건 1건의 계획·탐색·초안·검증·수리·Tier 확정 상태."""

    meeting: MeetingBundle
    agenda: AgendaItem
    quality_gate: QualityGateResult
    human_instruction: str | None
    human_question_answer: str | None
    additional_filing_note: str | None
    synthesis_feedback: str | None
    is_replan: bool
    is_synthesis_recheck: bool

    # Block 5
    pre_tier: PreTierResult
    # Block 6
    plan: InvestigationPlan
    # Block 7
    evidences: list[EvidenceItem]
    evidences_added_on_replan: int
    # Block 8
    draft_samples: list[VoteDraft]
    selected_draft: VoteDraft
    min_sample_agreement: float
    had_sample_disagreement: bool
    had_against_sample: bool
    # Block 9 & 수치 재계산
    audit: AuditResult
    recalculated_metrics: dict[str, float]
    replan_count: int
    redraft_count: int
    max_replan: int
    max_redraft: int
    # Block 10
    prior_final_tier: Tier | None
    created_lesson_ids: list[str]
    final_tier: Tier
    tier_escalation_reasons: list[str]
    result: AgendaAnalysisResult


class MeetingGraphState(TypedDict, total=False):
    """Block 1~13: 주총 1건 전체 관통 워크플로우 상태."""

    meeting_ref: str
    user_goal: str
    additional_filing_event: AdditionalFilingEvent | None

    # Block 1~4
    meeting: MeetingBundle
    quality_gate: QualityGateResult

    # Block 5~10 (안건 ID -> 분석 결과)
    target_agenda_ids: list[str]  # 재계획/재검증 시 특정 안건만 실행
    replan_agenda_ids: list[str]  # Block 5 생략 -> Block 6 직행 대상
    synthesis_recheck_ids: list[str]  # Block 11 -> Block 9 재검증 대상
    synthesis_feedback_by_agenda: dict[str, str]
    human_instructions: dict[str, str]
    human_question_answers: dict[str, str]
    additional_filing_notes: dict[str, str]
    agenda_results: dict[str, AgendaAnalysisResult]
    meeting_lesson_ids_by_agenda: dict[str, list[str]]

    # Block 6·7 담당자 질문 대기
    pending_human_questions: dict[str, str]

    # Block 11
    synthesis: SynthesisReport
    synthesis_round: int
    max_synthesis_rounds: int

    # Block 12 (Human-in-the-Loop)
    human_decisions: dict[str, HumanDecision]
    all_approved: bool

    # Block 13
    deliverable: FinalDeliverable
