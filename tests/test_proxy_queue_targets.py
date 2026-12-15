"""대기열 조회 대상 넓히기: 최근 여러 분기 13F + 작년 N-PX 투표 회사 + 외부 주총 목록 (네트워크 없음)."""

import json
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.edgar_client import HttpResponse
from kic_proxy_agent.ingest.edgar_filings import SUBMISSIONS_URL
from kic_proxy_agent.ingest.proxy_queue import (
    ProxyQueue,
    holding_targets,
    load_target_list,
    merge_targets,
    npx_targets,
    scan_new_proxies,
)
from kic_proxy_agent.schemas import AgendaType, HoldingRecord, NpxVoteRecord, VoteChoice
from tests.edgar_fakes import FakeTransport, fake_submissions, make_client


def _h(cik: str | None, period: str, weight: float, cusip: str) -> HoldingRecord:
    return HoldingRecord(
        cusip=cusip,
        issuer_name=f"ISSUER {cusip}",
        ticker=None,
        cik=cik,
        value_usd_thousands=1.0,
        weight_bps=weight,
        report_period=period,
    )


def _npx(cik: str | None, cusip: str | None, year: int = 2025) -> NpxVoteRecord:
    return NpxVoteRecord(
        issuer_name=f"NPX {cik or cusip}",
        cusip=cusip,
        cik=cik,
        meeting_date=f"{year}-05-01",
        proposal_desc="ADVISORY VOTE ON EXECUTIVE COMPENSATION",
        agenda_type=AgendaType.SAY_ON_PAY,
        kic_vote=VoteChoice.FOR,
        filing_year=year,
    )


HOLDINGS = [
    _h("0000000101", "2026-09-30", 30.0, "000000AA1"),
    _h("0000000101", "2026-06-30", 28.0, "000000AA1"),  # 같은 회사 이전 분기 → 최신 분기 값만
    _h("0000000202", "2026-06-30", 12.0, "000000BB1"),  # 직전 분기에만 보유
    _h("0000000606", "2025-12-31", 3.0, "000000GG1"),  # 4분기 경계 안 (09·06·03·2025-12)
    _h("0000000303", "2025-09-30", 99.0, "000000CC1"),  # 5분기 전 → 4분기 밖
    _h(None, "2026-09-30", 5.0, "000000DD1"),  # CIK 없음
]


def test_lookback_quarters_adds_recent_past_holdings_with_their_own_period() -> None:
    latest_only, unmapped = holding_targets(HOLDINGS)
    assert [t.cik for t in latest_only] == ["0000000101"]
    assert unmapped == 1

    targets, _ = holding_targets(HOLDINGS, lookback_quarters=4)
    assert [(t.cik, t.weight_bps, t.report_period, t.source) for t in targets] == [
        ("0000000101", 30.0, "2026-09-30", "13F"),
        ("0000000202", 12.0, "2026-06-30", "13F 이전 분기"),
        ("0000000606", 3.0, "2025-12-31", "13F 이전 분기"),
    ]


def test_npx_targets_keep_companies_with_cik_once_latest_year() -> None:
    records = [
        _npx("0000000404", "000000EE1"),
        _npx("0000000404", "000000EE1", year=2026),  # 같은 회사 여러 해 → 최신 연도로 한 번
        _npx("0000000505", "G00000001"),  # 해외 CUSIP이어도 미국 상장 법인(ACN형)은 DEF 14A를 낸다
        _npx(None, "000000FF1"),  # CIK 없음 → 조회 불가
    ]
    targets = npx_targets(records)
    assert [(t.cik, t.weight_bps, t.source) for t in targets] == [
        ("0000000404", 0.0, "N-PX 2026 투표"),
        ("0000000505", 0.0, "N-PX 2025 투표"),
    ]


def test_merge_keeps_first_source_per_cik_and_sorts_by_weight() -> None:
    held, _ = holding_targets(HOLDINGS, lookback_quarters=4)
    npx = npx_targets([_npx("0000000101", "000000AA1"), _npx("0000000404", "000000EE1")])
    merged = merge_targets(held, npx)
    assert [(t.cik, t.source) for t in merged] == [
        ("0000000101", "13F"),
        ("0000000202", "13F 이전 분기"),
        ("0000000606", "13F 이전 분기"),
        ("0000000404", "N-PX 2025 투표"),
    ]
    # 상위 N곳 제한은 13F에만: 비중 0인 N-PX 대상은 잘리지 않는다
    top1, _ = holding_targets(HOLDINGS, top=1, lookback_quarters=4)
    assert [t.cik for t in merge_targets(top1, npx)] == ["0000000101", "0000000404"]


def test_load_target_list_reads_external_meeting_feed_csv(tmp_path: Path) -> None:
    path = tmp_path / "feed.csv"
    path.write_text(  # 엑셀 저장 CSV(BOM)
        "cik,issuer_name,ticker\n320193,APPLE INC,AAPL\n,NO CIK CORP,\n", encoding="utf-8-sig"
    )
    targets = load_target_list(path)
    assert [(t.cik, t.issuer_name, t.ticker, t.source) for t in targets] == [
        ("0000320193", "APPLE INC", "AAPL", "외부 목록")
    ]


def test_load_target_list_requires_cik_column(tmp_path: Path) -> None:
    path = tmp_path / "feed.csv"
    path.write_text("name\nAPPLE\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cik"):
        load_target_list(path)


def test_load_target_list_rejects_bad_cik(tmp_path: Path) -> None:
    path = tmp_path / "feed.csv"
    path.write_text("cik\nABC\n", encoding="utf-8")
    with pytest.raises(ValueError, match="CIK"):
        load_target_list(path)


def test_old_queue_file_without_target_source_reads_as_13f(tmp_path: Path) -> None:
    path = tmp_path / "q.json"
    path.write_text(
        json.dumps(
            [
                {
                    "accession_number": "0000000101-26-000001",
                    "cik": "0000000101",
                    "issuer_name": "OLD",
                    "ticker": None,
                    "form_type": "DEF 14A",
                    "filing_date": "2026-04-01",
                    "source_url": "https://example/def14a.htm",
                    "weight_bps": 1.0,
                    "report_period": "2026-03-31",
                    "queued_at": "2026-04-02T00:00:00+00:00",
                }
            ]
        ),
        encoding="utf-8",
    )
    assert [i.target_source for i in ProxyQueue(path).items()] == ["13F"]


def test_scan_records_target_source_on_queue_item(tmp_path: Path) -> None:
    cik = "0000000404"
    url = SUBMISSIONS_URL.format(cik=cik)
    routes = {url: [HttpResponse(200, json.dumps(fake_submissions(cik, "npx", "28")).encode())]}
    client = make_client(tmp_path / "edgar", FakeTransport(routes))
    queue = ProxyQueue(tmp_path / "q.json")
    result = scan_new_proxies(
        client, npx_targets([_npx(cik, "000000EE1")]), queue, since="2026-01-01"
    )
    assert [i.target_source for i in result.added] == ["N-PX 2025 투표"]
