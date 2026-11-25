"""이슈 #17: 2024~25 N-PX × XBRL/SCT 데이터 기반 L2 보수 반대 임계값(`ceo_pay_yoy_pct`) 역추정.

평가 누수 방지를 위해 `train_years`에 2026년 이상이 포함되면 즉시 거부하고,
보정 결과와 출처 공시 ID(`source_ids`)를 `config/rules.yaml` 갱신용 리포트로 반환한다.
"""

from __future__ import annotations

from dataclasses import dataclass

from kic_proxy_agent.schemas import VoteChoice

DEFAULT_CANDIDATE_THRESHOLDS: tuple[float, ...] = (
    10.0,
    15.0,
    20.0,
    25.0,
    30.0,
    35.0,
    40.0,
    50.0,
    60.0,
    75.0,
)


@dataclass(frozen=True)
class HistoricalCompCase:
    """2024~25 보수 안건 1건의 N-PX 투표 정답 + XBRL/SCT 보수 YoY 결합 레코드."""

    cik: str
    filing_year: int
    ceo_pay_yoy_pct: float
    tsr_below_peer: bool
    kic_vote: VoteChoice
    source_accession_number: str = ""
    xbrl_tag: str = "ecd:PeoTotalCompAmt"


@dataclass(frozen=True)
class ThresholdCandidate:
    """후보 `ceo_pay_yoy_pct` 임계값의 L2-COMP-01 재현 성능."""

    ceo_pay_yoy_pct: float
    true_positives: int
    false_positives: int
    false_negatives: int
    recall_pct: float
    precision_pct: float
    f1_pct: float
    flag_rate_pct: float


@dataclass(frozen=True)
class L2CalibrationReport:
    """#17 L2 보수 반대 임계값 역추정 결과 (`config/rules.yaml` L2-COMP-01 반영용)."""

    train_years: tuple[int, ...]
    total_cases: int
    against_count: int
    recommended_ceo_pay_yoy_pct: float
    best_candidate: ThresholdCandidate
    candidates: tuple[ThresholdCandidate, ...]
    source_ids: tuple[str, ...]


def _eval_threshold(cases: list[HistoricalCompCase], threshold: float) -> ThresholdCandidate:
    tp = fp = fn = flagged = 0
    for c in cases:
        pred_against = c.ceo_pay_yoy_pct >= threshold and c.tsr_below_peer
        actual_against = c.kic_vote is VoteChoice.AGAINST
        if pred_against:
            flagged += 1
        if pred_against and actual_against:
            tp += 1
        elif pred_against and not actual_against:
            fp += 1
        elif not pred_against and actual_against:
            fn += 1
    recall = (tp / (tp + fn) * 100.0) if (tp + fn) else 0.0
    precision = (tp / (tp + fp) * 100.0) if (tp + fp) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    flag_rate = (flagged / len(cases) * 100.0) if cases else 0.0
    return ThresholdCandidate(
        ceo_pay_yoy_pct=threshold,
        true_positives=tp,
        false_positives=fp,
        false_negatives=fn,
        recall_pct=round(recall, 2),
        precision_pct=round(precision, 2),
        f1_pct=round(f1, 2),
        flag_rate_pct=round(flag_rate, 2),
    )


def calibrate_l2_comp_threshold(
    cases: list[HistoricalCompCase],
    *,
    train_years: tuple[int, ...] = (2024, 2025),
    candidate_thresholds: tuple[float, ...] = DEFAULT_CANDIDATE_THRESHOLDS,
    max_flag_rate_pct: float = 60.0,
) -> L2CalibrationReport:
    """2024~25년 데이터만으로 `L2-COMP-01`의 `ceo_pay_yoy_pct` 임계값을 역추정한다."""
    if any(y >= 2026 for y in train_years):
        raise ValueError(f"평가 연도(2026+) 데이터 누수 금지: train_years={train_years}")
    if not candidate_thresholds:
        raise ValueError("후보 임계값이 최소 1개 이상 필요합니다")

    year_set = set(train_years)
    train = [c for c in cases if c.filing_year in year_set]
    if not train:
        raise ValueError(f"train_years={train_years}에 해당하는 보정 표본이 없습니다")

    evaluated = tuple(_eval_threshold(train, th) for th in sorted(candidate_thresholds))
    feasible = [c for c in evaluated if c.flag_rate_pct <= max_flag_rate_pct] or list(evaluated)
    best = max(feasible, key=lambda c: (c.f1_pct, c.recall_pct, -c.flag_rate_pct))
    sources = tuple(sorted({c.source_accession_number for c in train if c.source_accession_number}))
    return L2CalibrationReport(
        train_years=tuple(sorted(year_set)),
        total_cases=len(train),
        against_count=sum(c.kic_vote is VoteChoice.AGAINST for c in train),
        recommended_ceo_pay_yoy_pct=best.ceo_pay_yoy_pct,
        best_candidate=best,
        candidates=evaluated,
        source_ids=sources,
    )
