"""이슈 #17(2024~25 L2 임계값 역추정) & #9(추출 정답 라벨·각주 질의 스키마/채점기) 단위 테스트."""

from __future__ import annotations

from pathlib import Path

import pytest

from eval.l2_calibrator import HistoricalCompCase, calibrate_l2_comp_threshold
from eval.label_schema import (
    CompLabel,
    DirectorLabel,
    ExtractionLabelSet,
    FootnoteQueryLabel,
    load_label_set,
    save_label_set,
    score_comp_extraction,
    score_director_extraction,
)
from kic_proxy_agent.schemas import VoteChoice


def test_l2_calibrator_blocks_2026_leakage_and_finds_optimal_threshold() -> None:
    cases = [
        HistoricalCompCase("0000000001", 2024, 42.0, True, VoteChoice.AGAINST, "ACC-24-1"),
        HistoricalCompCase("0000000002", 2025, 35.0, True, VoteChoice.AGAINST, "ACC-25-1"),
        HistoricalCompCase("0000000003", 2025, 28.0, True, VoteChoice.AGAINST, "ACC-25-2"),
        HistoricalCompCase("0000000004", 2024, 15.0, True, VoteChoice.FOR, "ACC-24-2"),
        HistoricalCompCase("0000000005", 2025, 18.0, True, VoteChoice.FOR, "ACC-25-3"),
        HistoricalCompCase("0000000006", 2025, 50.0, False, VoteChoice.FOR, "ACC-25-4"),
        # 2026년 데이터는 평가 누수 방지를 위해 자동 제외되어야 한다
        HistoricalCompCase("0000000007", 2026, 5.0, True, VoteChoice.AGAINST, "ACC-26-LEAK"),
    ]
    with pytest.raises(ValueError, match="2026"):
        calibrate_l2_comp_threshold(cases, train_years=(2025, 2026))

    rep = calibrate_l2_comp_threshold(
        cases, train_years=(2024, 2025), candidate_thresholds=(15.0, 25.0, 30.0, 40.0)
    )
    assert rep.total_cases == 6 and rep.against_count == 3
    assert "ACC-26-LEAK" not in rep.source_ids and "ACC-25-1" in rep.source_ids
    # 25.0% 임계치에서 AGAINST 3건 전부 포착(Recall 100%) + FOR 오탐 0건(Precision 100%)
    assert rep.recommended_ceo_pay_yoy_pct == 25.0
    assert rep.best_candidate.recall_pct == 100.0 and rep.best_candidate.precision_pct == 100.0


def test_label_schema_roundtrip_and_95pct_accuracy_scorers(tmp_path: Path) -> None:
    label_set = ExtractionLabelSet(
        version="0.1.0",
        comp_labels=[
            CompLabel(
                cik="0000000001",
                year=2025,
                peo_name="Jane CEO",
                peo_total_usd=10_000_000.0,
                peo_prev_total_usd=8_000_000.0,
                table_doc_id="SEC-SCT-TABLE-1",
                footnote_doc_ids=["FN-SCT-4"],
            ),
            CompLabel(
                cik="0000000002",
                year=2025,
                peo_name="Bob CEO",
                peo_total_usd=5_000_000.0,
            ),
        ],
        director_labels=[
            DirectorLabel(
                cik="0000000001",
                year=2025,
                director_name="John Smith",
                outside_boards=5,
                attendance_pct=62.5,
                attendance_below_75=True,
                is_comp_committee_chair=False,
                source_doc_id="SEC-PROP-1-TABLE-1",
            ),
        ],
        footnote_queries=[
            FootnoteQueryLabel(
                query_id="Q-01",
                cik="0000000001",
                year=2025,
                query="Footnote 4 one-time special retention award",
                expected_doc_ids=["FN-SCT-4"],
            )
        ],
    )
    path = tmp_path / "labels.json"
    save_label_set(label_set, path)
    loaded = load_label_set(path)
    assert loaded == label_set

    comp_ok = score_comp_extraction(
        loaded.comp_labels,
        {("0000000001", 2025): 10_000_500.0, ("0000000002", 2025): 5_000_000.0},
    )
    assert comp_ok["accuracy_pct"] == 100.0 and comp_ok["meets_target"] is True
    comp_bad = score_comp_extraction(
        loaded.comp_labels,
        {("0000000001", 2025): 10_005_000.0, ("0000000002", 2025): 5_000_000.0},
    )
    assert comp_bad["accuracy_pct"] == 50.0 and comp_bad["meets_target"] is False

    dir_ok = score_director_extraction(
        loaded.director_labels,
        {("0000000001", 2025, "john smith"): {"outside_boards": 5, "attendance_below_75": True}},
    )
    assert dir_ok["accuracy_pct"] == 100.0 and dir_ok["meets_target"] is True
    dir_bad = score_director_extraction(
        loaded.director_labels,
        {("0000000001", 2025, "john smith"): {"outside_boards": 3, "attendance_below_75": False}},
    )
    assert dir_bad["accuracy_pct"] == 0.0 and dir_bad["meets_target"] is False
