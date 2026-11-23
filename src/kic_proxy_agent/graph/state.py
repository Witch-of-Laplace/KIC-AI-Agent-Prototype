"""LangGraph State 정의 (안건 단위 / 주총 단위)."""

from __future__ import annotations

from typing import TypedDict

from kic_proxy_agent.schemas import (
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
    """Block 5~10: 안건 1건의 계획·탐색·초안·검증·Tier 확정 상태."""

    meeting: MeetingBundle
    agenda: AgendaItem
    quality_gate: QualityGateResult
    human_instruction: str | None

    # Block 5
    pre_tier: PreTierResult
    # Block 6
    plan: InvestigationPlan
    # Block 7
    evidences: list[EvidenceItem]
    # Block 8
    draft_samples: list[VoteDraft]
    selected_draft: VoteDraft
    # Block 9
    audit: AuditResult
    replan_count: int
    redraft_count: int
    max_replan: int
    max_redraft: int
    # Block 10
    final_tier: Tier
    tier_escalation_reasons: list[str]
    result: AgendaAnalysisResult


class MeetingGraphState(TypedDict, total=False):
    """Block 1~13: 주총 1건 전체 관통 워크플로우 상태."""

    meeting_ref: str
    user_goal: str

    # Block 1~4
    meeting: MeetingBundle
    quality_gate: QualityGateResult

    # Block 5~10 (안건 ID -> 분석 결과)
    target_agenda_ids: list[str]  # 재계획 시 특정 안건만 실행
    human_instructions: dict[str, str]
    agenda_results: dict[str, AgendaAnalysisResult]

    # Block 11
    synthesis: SynthesisReport
    synthesis_round: int

    # Block 12 (Human-in-the-Loop)
    human_decisions: dict[str, HumanDecision]
    all_approved: bool

    # Block 13
    deliverable: FinalDeliverable
