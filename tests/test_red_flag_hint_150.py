"""#150: 과거 투표에서 반대를 가려내지 못한 보수 레드 플래그는 Tier를 올리지 않고 조사 힌트로만 쓴다."""

from __future__ import annotations

import pytest

from eval import benchmark as bm
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.agenda_graph import build_agenda_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    AuditResult,
    QualityGateResult,
    Tier,
    VoteChoice,
    VoteDraft,
)
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

HINTS = ["RF-COMP-01", "RF-COMP-02", "RF-COMP-03", "RF-COMP-05", "RF-COMP-06"]


def _meeting():
    return (
        SampleSecProvider()
        .fetch_meeting("acorp")
        .model_copy(update={"is_proxy_contest": False, "kic_holding_weight_bps": 1.0})
    )


def _sop(flags: list[str], **kw) -> AgendaItem:
    return AgendaItem(
        agenda_id="AG-90",
        proposal_number="2",
        title="Advisory vote on executive compensation",
        agenda_type=AgendaType.SAY_ON_PAY,
        detected_red_flags=flags,
        **kw,
    )


def _pre(engine: RuleEngine, agenda: AgendaItem):
    return engine.evaluate_pre_tier(_meeting(), agenda, QualityGateResult(passed=True))


@pytest.mark.parametrize("flag", HINTS)
def test_hint_flag_keeps_tier3_but_is_recorded_and_investigated(flag: str) -> None:
    engine = RuleEngine()
    pre = _pre(engine, _sop([flag]))
    assert pre.pre_tier == Tier.TIER_3
    assert pre.triggered_red_flags == [flag]
    assert flag in pre.triggered_rule_ids
    assert engine.investigation_tier(pre) == Tier.TIER_2


def test_unobserved_repricing_flag_still_forces_tier1() -> None:
    engine = RuleEngine()
    pre = _pre(engine, _sop(["RF-COMP-03", "RF-COMP-04"]))
    assert pre.pre_tier == Tier.TIER_1
    assert engine.investigation_tier(pre) == Tier.TIER_1


def test_hint_does_not_lower_tier_from_other_rules() -> None:
    pre = _pre(RuleEngine(), _sop(["RF-COMP-06"], prior_year_support_pct=65.0))
    assert pre.pre_tier == Tier.TIER_1


def test_no_flag_still_skips_investigation() -> None:
    engine = RuleEngine()
    pre = _pre(engine, _sop([]))
    assert pre.pre_tier == Tier.TIER_3
    assert engine.get_search_budget(engine.investigation_tier(pre)).skip_investigation


def test_graph_investigates_hinted_tier3_agenda(tmp_path) -> None:
    engine = RuleEngine()
    graph = build_agenda_graph(
        llm=MockAgentLLMClient(),
        rule_engine=engine,
        memory=LocalJsonMemoryStore(tmp_path),
    )
    out = graph.invoke(
        {
            "meeting": _meeting(),
            "agenda": _sop(["RF-COMP-03"]),
            "quality_gate": QualityGateResult(passed=True),
        }
    )
    assert out["pre_tier"].pre_tier == Tier.TIER_3
    assert out["plan"].budget == engine.get_search_budget(Tier.TIER_2)


class _StubLLM(MockAgentLLMClient):
    """검색어 2개를 내고, 정해진 투표로만 초안을 쓰고, 감사를 통과시키는 LLM."""

    def __init__(self, vote: VoteChoice) -> None:
        super().__init__()
        self.vote = vote

    def plan_investigation(self, *args, **kw):
        plan = super().plan_investigation(*args, **kw)
        return plan.model_copy(
            update={"planned_queries": ["executive compensation", "director attendance"]}
        )

    def draft_votes(self, *args, **kw):
        return [
            VoteDraft(
                agenda_id="AG-90",
                sample_index=i,
                recommended_vote=self.vote,
                confidence=0.9,
                summary="stub",
                counter_argument="stub",
            )
            for i in (1, 2)
        ]

    def audit_draft(self, *args, **kw):
        return AuditResult(passed=True, confidence=0.9)


def _run(tmp_path, vote: VoteChoice, weight_bps: float):
    graph = build_agenda_graph(
        llm=_StubLLM(vote), rule_engine=RuleEngine(), memory=LocalJsonMemoryStore(tmp_path)
    )
    meeting = _meeting().model_copy(
        update={"kic_holding_weight_bps": weight_bps, "prior_kic_votes": []}
    )
    return graph.invoke(
        {
            "meeting": meeting,
            "agenda": _sop(["RF-COMP-03"]),
            "quality_gate": QualityGateResult(passed=True),
        }
    )


def test_hinted_tier3_keeps_as_much_evidence_as_tier2(tmp_path) -> None:
    hinted = _run(tmp_path / "t3", VoteChoice.FOR, 1.0)
    tier2 = _run(tmp_path / "t2", VoteChoice.FOR, 20.0)
    assert (hinted["pre_tier"].pre_tier, tier2["pre_tier"].pre_tier) == (Tier.TIER_3, Tier.TIER_2)
    ids = [e.doc_id for e in hinted["evidences"]]
    assert len(ids) > 2
    assert ids == [e.doc_id for e in tier2["evidences"]]


@pytest.mark.parametrize(
    ("vote", "want"), [(VoteChoice.AGAINST, Tier.TIER_2), (VoteChoice.FOR, Tier.TIER_3)]
)
def test_hinted_agenda_goes_to_review_only_when_draft_is_against(tmp_path, vote, want) -> None:
    assert _run(tmp_path, vote, 1.0)["result"].final_tier == want


def test_b1_plus_against_counts_as_human_review(monkeypatch) -> None:
    monkeypatch.setattr(
        "kic_proxy_agent.engine.quality_gate.run_quality_gate",
        lambda m: QualityGateResult(passed=True),
    )
    agenda = _sop(["RF-COMP-06"])
    meeting = _meeting().model_copy(update={"agendas": [agenda], "prior_kic_votes": []})
    label = {f"{meeting.meeting_id}:{agenda.agenda_id}": VoteChoice.AGAINST}
    case = bm.run_b1_plus([meeting], label)[1][0]
    assert case.predicted_vote == VoteChoice.AGAINST
    assert case.predicted_tier == Tier.TIER_2
