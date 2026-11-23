"""기획서 p.9 평가 하네스 골자 (B0 / B1 / B2' / B3 비교).

핵심 지표:
- 포착률(Recall on KIC actual AGAINST votes) >= 90%
- 사람 검토 비중(Tier 1 + Tier 2 비율) <= 60%
- Agent 기여(B3 - B2') >= +10%p (같은 검색·규칙·검증, 계획·루프 유무만 비교)
"""

from __future__ import annotations

from dataclasses import dataclass

from kic_proxy_agent.schemas import Tier, VoteChoice


@dataclass
class EvalCase:
    """평가용 단일 보수 안건(N-PX 실제 투표 정답 포함)."""

    case_id: str
    ground_truth_kic_vote: VoteChoice  # 2026 N-PX 실제 KIC 투표
    predicted_tier: Tier
    predicted_vote: VoteChoice


@dataclass
class EvalMetrics:
    """기준선별 평가 요약 지표."""

    baseline_name: str
    total_cases: int
    actual_against_count: int
    against_recall_pct: float  # 포착률: Tier 1/2로 사람 검토에 올라왔거나 AGAINST로 포착된 비율
    human_review_rate_pct: float  # 사람 검토 비중: (Tier 1 + Tier 2) / 전체


def compute_metrics(baseline_name: str, cases: list[EvalCase]) -> EvalMetrics:
    """기획서 p.9 목표치 산식 계산 (포착 = 규칙·레드 플래그·LLM 반대 신호의 합집합 OR)."""
    total = len(cases)
    if total == 0:
        return EvalMetrics(baseline_name, 0, 0, 0.0, 0.0)

    actual_against = [c for c in cases if c.ground_truth_kic_vote == VoteChoice.AGAINST]
    caught = [
        c
        for c in actual_against
        if c.predicted_tier in (Tier.TIER_1, Tier.TIER_2)
        or c.predicted_vote == VoteChoice.AGAINST
    ]
    human_reviewed = [c for c in cases if c.predicted_tier in (Tier.TIER_1, Tier.TIER_2)]

    recall = (len(caught) / len(actual_against) * 100.0) if actual_against else 0.0
    review_rate = len(human_reviewed) / total * 100.0

    return EvalMetrics(
        baseline_name=baseline_name,
        total_cases=total,
        actual_against_count=len(actual_against),
        against_recall_pct=round(recall, 2),
        human_review_rate_pct=round(review_rate, 2),
    )


def run_benchmark_placeholder() -> None:
    """TODO(12/17~12/20): 2026 미국 보수 안건 KIC 반대 전수 + 찬성 표본 데이터로 B0~B3 실행."""
    sample_b2_prime = [
        EvalCase("C1", VoteChoice.AGAINST, Tier.TIER_1, VoteChoice.AGAINST),
        EvalCase("C2", VoteChoice.AGAINST, Tier.TIER_3, VoteChoice.FOR),
        EvalCase("C3", VoteChoice.FOR, Tier.TIER_3, VoteChoice.FOR),
    ]
    sample_b3 = [
        EvalCase("C1", VoteChoice.AGAINST, Tier.TIER_1, VoteChoice.AGAINST),
        EvalCase("C2", VoteChoice.AGAINST, Tier.TIER_2, VoteChoice.AGAINST),
        EvalCase("C3", VoteChoice.FOR, Tier.TIER_3, VoteChoice.FOR),
    ]
    m_b2p = compute_metrics("B2' (Fixed Pipeline)", sample_b2_prime)
    m_b3 = compute_metrics("B3 (Full Agent)", sample_b3)
    print(m_b2p)
    print(m_b3)
    print(f"Agent 기여 (B3 - B2'): {m_b3.against_recall_pct - m_b2p.against_recall_pct:+.2f}%p")


if __name__ == "__main__":
    run_benchmark_placeholder()
