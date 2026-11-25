"""이슈 #32·#33 준비: 확신도 보정(ECE)·검토량-포착 곡선·원화 비용 집계 단위 테스트."""

from __future__ import annotations

import itertools
import json

import pytest

from eval.benchmark import (
    EvalCase,
    compute_confidence_calibration,
    compute_metrics,
    compute_review_recall_curve,
    run_agenda_eval,
)
from kic_proxy_agent import schemas as s
from kic_proxy_agent.llm import ModelRole, RawLLMResponse, RealAgentLLMClient
from kic_proxy_agent.schemas import Tier, VoteChoice
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def test_eval_metrics_aggregates_cost_krw_with_backward_compat() -> None:
    # 기존 7인자 위치 생성자 호환성 유지
    legacy = EvalCase("L1", VoteChoice.FOR, Tier.TIER_3, VoteChoice.FOR, 1, 1, 1)
    assert legacy.confidence == 1.0 and legacy.cost_krw == 0.0

    cases = [
        EvalCase("C1", VoteChoice.AGAINST, Tier.TIER_1, VoteChoice.AGAINST, 1, 1, 5, 0.9, 1200.5),
        EvalCase("C2", VoteChoice.FOR, Tier.TIER_3, VoteChoice.FOR, 1, 1, 2, 0.95, 300.5),
    ]
    m = compute_metrics("B3", cases)
    assert m.total_cost_krw == pytest.approx(1501.0)
    assert m.avg_cost_krw == pytest.approx(750.5)
    empty = compute_metrics("empty", [])
    assert empty.total_cost_krw == 0.0 and empty.avg_cost_krw == 0.0


def test_compute_confidence_calibration_ece_and_bins() -> None:
    assert compute_confidence_calibration([]).ece == 0.0

    # 완벽 보정: 0.9 확신도 10건 중 9건 정답 -> bin gap = 0.0, ECE = 0.0
    perfect = [
        EvalCase(
            f"P{i}",
            VoteChoice.FOR,
            Tier.TIER_3,
            VoteChoice.FOR if i < 9 else VoteChoice.AGAINST,
            confidence=0.9,
        )
        for i in range(10)
    ]
    rep_p = compute_confidence_calibration(perfect, num_bins=5)
    assert rep_p.total_cases == 10
    assert rep_p.overall_accuracy == pytest.approx(0.9)
    assert rep_p.ece == pytest.approx(0.0, abs=1e-4)
    assert len(rep_p.bins) == 5

    # 과신(overconfident): 확신도 0.95인데 2건 모두 오답 -> ECE = 0.95
    overconf = [
        EvalCase("O1", VoteChoice.AGAINST, Tier.TIER_3, VoteChoice.FOR, confidence=0.95),
        EvalCase("O2", VoteChoice.AGAINST, Tier.TIER_3, VoteChoice.FOR, confidence=0.95),
    ]
    rep_o = compute_confidence_calibration(overconf, num_bins=5)
    assert rep_o.overall_accuracy == 0.0
    assert rep_o.ece == pytest.approx(0.95, abs=1e-4)


def test_compute_review_recall_curve_monotonic_and_matches_baseline() -> None:
    cases = [
        EvalCase("C1", VoteChoice.AGAINST, Tier.TIER_1, VoteChoice.AGAINST, confidence=0.90),
        EvalCase("C2", VoteChoice.AGAINST, Tier.TIER_3, VoteChoice.FOR, confidence=0.65),
        EvalCase("C3", VoteChoice.FOR, Tier.TIER_3, VoteChoice.FOR, confidence=0.80),
        EvalCase("C4", VoteChoice.FOR, Tier.TIER_3, VoteChoice.FOR, confidence=0.95),
    ]
    base = compute_metrics("B3", cases)
    curve = compute_review_recall_curve(cases, thresholds=[0.0, 0.6, 0.7, 0.85, 1.01])

    # threshold=0.0은 기본 compute_metrics와 정확히 일치
    assert curve[0].human_review_rate_pct == base.human_review_rate_pct == 25.0
    assert curve[0].against_recall_pct == base.against_recall_pct == 50.0

    # 임계치 상승에 따라 검토량·포착률 모두 단조 비감소
    for prev, curr in itertools.pairwise(curve):
        assert curr.human_review_rate_pct >= prev.human_review_rate_pct
        assert curr.against_recall_pct >= prev.against_recall_pct

    # threshold=0.7에서 C2(conf=0.65)가 검토에 편입되어 포착률 100%, 검토량 50%
    p70 = curve[2]
    assert p70.against_recall_pct == 100.0 and p70.human_review_rate_pct == 50.0
    assert curve[-1].human_review_rate_pct == 100.0 and curve[-1].against_recall_pct == 100.0


def test_run_agenda_eval_populates_confidence_and_live_cost_krw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for v in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        monkeypatch.delenv(v, raising=False)
    mtg = SampleSecProvider().fetch_meeting("acorp")

    def fake_claude(model: str, system: str, user: str, _t: float, _k: int) -> RawLLMResponse:
        p = json.loads(user)
        aid = p["agenda"]["agenda_id"]
        if "Block 6 Investigation Planner" in system:
            plan = s.InvestigationPlan(
                agenda_id=aid,
                hypothesis="check",
                required_evidence=["t"],
                planned_queries=[],
                mapped_rule_ids=[r["rule_id"] for r in p["mapped_rules"]],
                budget=s.SearchBudget(**p["budget"]),
            )
            return RawLLMResponse(plan.model_dump_json(), model, 1000, 400)
        draft = s.VoteDraft(
            agenda_id=aid,
            recommended_vote=VoteChoice.AGAINST,
            engagement_flag=False,
            confidence=0.82,
            summary="초안",
            claims=[
                s.Claim(
                    statement="근거 주장",
                    evidence_ids=[p["valid_doc_ids"][0]],
                    rule_ids=[p["valid_rule_ids"][0]],
                )
            ],
            counter_argument="반론",
        )
        return RawLLMResponse(draft.model_dump_json(), model, 1500, 500)

    def fake_gpt(model: str, *_a: object) -> RawLLMResponse:
        res = s.AuditResult(
            passed=True,
            failure_type=s.AuditFailureType.NONE,
            repair_action=s.RepairAction.ACCEPT,
            confidence=0.77,
            notes="ok",
        )
        return RawLLMResponse(res.model_dump_json(), model, 800, 300)

    llm = RealAgentLLMClient(
        use_cache=False,
        usd_to_krw=1400.0,
        callers={ModelRole.CLAUDE: fake_claude, ModelRole.GPT: fake_gpt},
    )
    labels = {f"{mtg.meeting_id}:AG-03": VoteChoice.AGAINST}
    metrics, cases = run_agenda_eval([mtg], labels, llm=llm, anonymize=False)

    assert len(cases) == 1
    assert cases[0].confidence == pytest.approx(0.77)
    assert cases[0].cost_krw > 0.0
    assert metrics.total_cost_krw == pytest.approx(cases[0].cost_krw)
    assert metrics.total_cost_krw == pytest.approx(llm.cost_tracker.summary()["total_cost_krw"])
