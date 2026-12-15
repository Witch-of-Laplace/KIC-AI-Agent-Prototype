"""Block 10: 최종 Tier는 사전 Tier를 물려받지 않고 조사 결과로 다시 정한다 (단조 상향 제거, #150).

하한(final_tier_floor): 품질 게이트 실패·위임장 경쟁은 Tier 1, 범위 밖 안건·표본 오류 이력 유형은 Tier 2.
"""

import json
from pathlib import Path

from kic_proxy_agent.engine.tier_engine import RuleEngine, retag_tier_change, tier_change_note
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    AuditFailureType,
    AuditResult,
    MeetingBundle,
    PreTierResult,
    QualityGateResult,
    RepairAction,
    Tier,
    VoteChoice,
    VoteDraft,
)

SAMPLE = Path(__file__).resolve().parents[1] / "data" / "samples" / "sample_meeting_acorp.json"
AGENDA = AgendaItem(
    agenda_id="AG-05", proposal_number="3", title="Say on Pay", agenda_type=AgendaType.SAY_ON_PAY
)
CLEAN_AUDIT = AuditResult(passed=True, confidence=0.9)


def _draft(vote: VoteChoice = VoteChoice.FOR, i: int = 1) -> VoteDraft:
    return VoteDraft(
        agenda_id="AG-05",
        sample_index=i,
        recommended_vote=vote,
        confidence=0.85,
        summary="s",
        counter_argument="c",
    )


def _final(pre: Tier, floor: Tier = Tier.TIER_3, **kw):
    kwargs = {
        "draft_samples": [_draft()],
        "audit": CLEAN_AUDIT,
        "replan_count": 0,
        "max_replan": 2,
        "prior_precedents": [],
    } | kw
    return RuleEngine().finalize_tier(
        meeting_id="MTG-1",
        agenda=AGENDA,
        pre_tier=PreTierResult(agenda_id="AG-05", pre_tier=pre, final_tier_floor=floor),
        **kwargs,
    )


def test_clean_investigation_lowers_pre_tier() -> None:
    assert _final(Tier.TIER_2).final_tier == Tier.TIER_3
    assert _final(Tier.TIER_1).final_tier == Tier.TIER_3


def test_downgrade_note_follows_final_tier() -> None:
    assert tier_change_note(Tier.TIER_2, Tier.TIER_3) == (
        "조사 결과 상향 신호 없음 -> 사전 Tier 2에서 Tier 3로 하향"
    )
    assert tier_change_note(Tier.TIER_2, Tier.TIER_2) is None
    # 후처리·종합으로 다시 올라가면 옛 하향 사유를 지우고 최종값 기준으로 다시 붙인다
    reasons = retag_tier_change(["x"], Tier.TIER_1, Tier.TIER_3)
    assert reasons == ["x", "조사 결과 상향 신호 없음 -> 사전 Tier 1에서 Tier 3로 하향"]
    assert retag_tier_change(reasons, Tier.TIER_1, Tier.TIER_2) == [
        "x",
        "조사 결과 상향 신호 없음 -> 사전 Tier 1에서 Tier 2로 하향",
    ]
    assert retag_tier_change(reasons, Tier.TIER_1, Tier.TIER_1) == ["x"]


def test_investigation_signals_still_raise_tier() -> None:
    assert _final(Tier.TIER_3, draft_samples=[_draft(VoteChoice.AGAINST)]).final_tier == Tier.TIER_2
    split = [_draft(VoteChoice.FOR, 1), _draft(VoteChoice.AGAINST, 2)]
    assert _final(Tier.TIER_2, draft_samples=split).final_tier == Tier.TIER_1
    failed = AuditResult(
        passed=False, failure_type=AuditFailureType.MISSING_EVIDENCE, confidence=0.9
    )
    out = _final(Tier.TIER_2, audit=failed)
    assert out.final_tier == Tier.TIER_1 and out.judgment_deferred


def test_failed_audit_without_type_is_deferred_tier1() -> None:
    failed = AuditResult(passed=False, repair_action=RepairAction.ESCALATE_TIER1, confidence=0.9)
    out = _final(Tier.TIER_2, audit=failed)
    assert out.final_tier == Tier.TIER_1 and out.judgment_deferred


def test_floor_keeps_final_tier() -> None:
    assert _final(Tier.TIER_1, floor=Tier.TIER_1).final_tier == Tier.TIER_1
    assert _final(Tier.TIER_2, floor=Tier.TIER_2).final_tier == Tier.TIER_2


def _pre(agenda_type: AgendaType, *, gate_ids=(), contest=False, escalated=None):
    meeting = MeetingBundle.model_validate(
        {**json.loads(SAMPLE.read_text(encoding="utf-8")), "is_proxy_contest": contest}
    )
    agenda = meeting.agendas[0].model_copy(update={"agenda_type": agenda_type})
    gate = QualityGateResult(passed=not gate_ids, forced_tier1_agenda_ids=list(gate_ids))
    return RuleEngine().evaluate_pre_tier(meeting, agenda, gate, escalated_agenda_types=escalated)


def test_pre_tier_sets_floors() -> None:
    aid = _pre(AgendaType.AUDITOR_RATIFICATION).agenda_id
    assert _pre(AgendaType.AUDITOR_RATIFICATION, gate_ids=[aid]).final_tier_floor == Tier.TIER_1
    assert _pre(AgendaType.AUDITOR_RATIFICATION, contest=True).final_tier_floor == Tier.TIER_1
    assert _pre(AgendaType.SHAREHOLDER_PROPOSAL).final_tier_floor == Tier.TIER_2
    assert _pre(AgendaType.OTHER).final_tier_floor == Tier.TIER_2
    escalated = {AgendaType.AUDITOR_RATIFICATION}
    assert (
        _pre(AgendaType.AUDITOR_RATIFICATION, escalated=escalated).final_tier_floor == Tier.TIER_2
    )
