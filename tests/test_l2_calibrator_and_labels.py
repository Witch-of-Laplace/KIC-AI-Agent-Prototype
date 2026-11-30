"""이슈 #17(2024~25 L2 임계값 역추정) & #9(추출 정답 라벨·각주 질의 스키마/채점기) 단위 테스트."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from eval import l2_calibrator as l2c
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
from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.schemas import AgendaType, NpxVoteRecord, VoteChoice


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


def test_pvp_xbrl_series_historical_join_and_cli(tmp_path: Path) -> None:
    """#17 Inline XBRL PvP 추출·PEO 교체 연도 제외·2024~25 N-PX 시점 결합(2026 차단)·CLI 검증."""
    rows = [(2022, 10_000_000, 100, 100), (2023, 14_000_000, 110, 130)]
    rows += [(2024, 15_400_000, 140, 135), (2025, 25_000_000, 120, 180)]
    ctxs = "".join(
        f'<xbrli:context id="c{y}"><xbrli:period><xbrli:endDate>{y}-12-31</xbrli:endDate></xbrli:period></xbrli:context>'
        for y, *_ in rows
    )
    ctxs += (
        '<xbrli:context id="c25b"><xbrli:entity><xbrli:segment>'
        '<xbrldi:explicitMember dimension="ecd:IndividualAxis">ex:NewCeo</xbrldi:explicitMember>'
        "</xbrli:segment></xbrli:entity><xbrli:period><xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period></xbrli:context>"
    )
    facts = "".join(
        f'<ix:nonFraction name="ecd:PeoTotalCompAmt" contextRef="c{y}">{p}</ix:nonFraction>'
        f'<ix:nonFraction name="ecd:TotalShareholderRtnAmt" contextRef="c{y}">{c}</ix:nonFraction>'
        f'<ix:nonFraction name="ecd:PeerGroupTotalShareholderRtnAmt" contextRef="c{y}">{pr}</ix:nonFraction>'
        for y, p, c, pr in rows
    )
    facts += '<ix:nonFraction name="ecd:PeoTotalCompAmt" contextRef="c25b">5000000</ix:nonFraction>'
    html = (
        '<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" xmlns:xbrli="http://www.xbrl.org/2003/instance" '
        'xmlns:xbrldi="http://xbrl.org/2006/xbrldi" xmlns:ecd="http://xbrl.sec.gov/ecd/2025">'
        f"<head><ix:header><ix:resources>{ctxs}</ix:resources></ix:header></head><body>{facts}</body></html>"
    ).encode()
    acc = "0001193125-26-000001"
    snaps = l2c.extract_pvp_xbrl_series(parse_def14a(html), source_accession_number=acc)
    # 2025년은 PEO 2명 공존(교체 연도)이라 자동 제외 → 2023·2024만 추출
    assert [s.fiscal_year for s in snaps] == [2023, 2024]
    assert snaps[0].ceo_pay_yoy_pct == 40.0 and snaps[0].tsr_below_peer is True
    assert snaps[1].ceo_pay_yoy_pct == 10.0 and snaps[1].tsr_below_peer is False

    url = "https://www.sec.gov/Archives/edgar/data/320193/000119312526000001/def14a.htm"
    h = hashlib.sha256(url.encode()).hexdigest()
    bdir, edir, kdir, out = tmp_path / "b", tmp_path / "e", tmp_path / "k", tmp_path / "o.json"
    (edir / h[:2]).mkdir(parents=True)
    (edir / h[:2] / h).write_bytes(html)
    bdir.mkdir()
    (bdir / "320193_2026.json").write_text(json.dumps({"cik": "0000320193", "filing_url": url}))
    loaded = l2c.load_pvp_series_from_caches(batch_dir=bdir, edgar_cache_dir=edir)
    assert loaded["0000320193"][0].source_accession_number == acc

    pairs = ((2024, VoteChoice.AGAINST), (2025, VoteChoice.FOR), (2026, VoteChoice.AGAINST))
    recs = [
        NpxVoteRecord(
            issuer_name="APPLE INC",
            cik="0000320193",
            meeting_date=f"{yr}-05-15",
            proposal_desc="Advisory Vote to Approve Executive Compensation",
            agenda_type=AgendaType.SAY_ON_PAY,
            kic_vote=v,
            filing_year=yr,
        )
        for yr, v in pairs
    ]
    cases, stats = l2c.build_historical_comp_cases(recs, loaded, train_years=(2024, 2025))
    assert stats["matched_cases"] == 2 and [c.filing_year for c in cases] == [2024, 2025]

    kdir.mkdir()
    (kdir / "npx_2025.json").write_text(
        json.dumps({"records": [r.model_dump(mode="json") for r in recs]})
    )
    argv = ["--kic-dir", str(kdir), "--batch-dir", str(bdir), "--edgar-cache-dir", str(edir)]
    assert l2c.main(["calibrate", *argv, "--out", str(out)]) == 0
    res = json.loads(out.read_text(encoding="utf-8"))
    assert res["rules_yaml_patch"]["thresholds"]["ceo_pay_yoy_pct"] == 10.0
    assert acc in res["rules_yaml_patch"]["source_ids"]
    assert l2c.main(["calibrate", "--kic-dir", str(kdir), "--years", "2025", "2026"]) == 1
