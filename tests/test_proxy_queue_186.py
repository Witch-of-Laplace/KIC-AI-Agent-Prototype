"""#186: KIC 13F 보유 종목의 새 DEF 14A → 분석 대기열. 이미 본 공시는 건너뛴다 (가짜 submissions, 네트워크 없음)."""

import json
from pathlib import Path

from kic_proxy_agent.ingest.edgar_client import HttpResponse
from kic_proxy_agent.ingest.edgar_filings import SUBMISSIONS_URL
from kic_proxy_agent.ingest.proxy_queue import ProxyQueue, holding_targets, scan_new_proxies
from kic_proxy_agent.schemas import HoldingRecord
from tests.edgar_fakes import FakeTransport, fake_submissions, make_client

CIK_A, CIK_B = "0000000101", "0000000202"


def _holding(cik: str | None, period: str, weight: float, cusip: str) -> HoldingRecord:
    return HoldingRecord(
        cusip=cusip,
        issuer_name=f"ISSUER {cusip}",
        ticker=None,
        cik=cik,
        value_usd_thousands=1.0,
        weight_bps=weight,
        report_period=period,
    )


HOLDINGS = [
    _holding(CIK_A, "2026-03-31", 30.0, "000000AA1"),
    _holding(CIK_A, "2026-03-31", 5.0, "000000AA2"),  # 같은 회사 두 종목 → 비중 합산
    _holding(CIK_B, "2026-03-31", 10.0, "000000BB1"),
    _holding(None, "2026-03-31", 50.0, "000000CC1"),  # CIK 미연결 → 조회 불가
    _holding("0000000303", "2025-12-31", 99.0, "000000DD1"),  # 이전 분기만 보유 → 제외
]


def _client(tmp_path: Path):
    routes = {
        # 접수번호는 EDGAR 전체에서 공시마다 하나뿐이라 회사마다 다르게 만든다
        SUBMISSIONS_URL.format(cik=cik): [
            HttpResponse(200, json.dumps(fake_submissions(cik, n, prefix)).encode())
        ]
        for cik, n, prefix in ((CIK_A, "alpha", "26"), (CIK_B, "bravo", "27"))
    }
    transport = FakeTransport(routes)
    return make_client(tmp_path / "edgar", transport), transport


def test_holding_targets_latest_period_by_cik_sorted_by_weight() -> None:
    targets, unmapped = holding_targets(HOLDINGS)
    assert [(t.cik, t.weight_bps) for t in targets] == [(CIK_A, 35.0), (CIK_B, 10.0)]
    assert unmapped == 1
    top1, _ = holding_targets(HOLDINGS, top=1)
    assert [t.cik for t in top1] == [CIK_A]


def test_two_new_filings_then_zero_on_rerun(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    queue = ProxyQueue(tmp_path / "queue.json")
    targets, _ = holding_targets(HOLDINGS)

    first = scan_new_proxies(client, targets, queue, since="2026-01-01")
    assert [(i.cik, i.form_type) for i in first.added] == [(CIK_A, "DEF 14A"), (CIK_B, "DEF 14A")]
    assert first.errors == []
    item = first.added[0]
    assert item.filing_date == "2026-04-01" and item.status == "대기"
    assert item.source_url.endswith("/def14a.htm") and item.weight_bps == 35.0

    again = scan_new_proxies(
        client, targets, ProxyQueue(tmp_path / "queue.json"), since="2026-01-01"
    )
    assert again.added == []
    assert len(ProxyQueue(tmp_path / "queue.json").items()) == 2  # 파일에 남는다


def test_since_filters_old_filings_and_errors_do_not_stop_scan(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    queue = ProxyQueue(tmp_path / "queue.json")
    targets, _ = holding_targets(
        [*HOLDINGS, _holding("0000000999", "2026-03-31", 1.0, "000000EE1")]
    )
    result = scan_new_proxies(client, targets, queue, since="2026-01-01")
    assert len(result.added) == 2  # 작년 DEF 14A(2025-04-01)는 since 이전이라 제외
    assert [e.split(":")[0] for e in result.errors] == ["0000000999"]  # 404여도 나머지는 계속


def test_cli_queue_writes_file_and_skips_on_rerun(tmp_path: Path, capsys) -> None:
    from kic_proxy_agent.ingest.__main__ import main

    kic_dir = tmp_path / "kic"
    kic_dir.mkdir()
    rows = [h.model_dump() for h in HOLDINGS]
    (kic_dir / "13f_2026-03-31.json").write_text(json.dumps({"holdings": rows}), encoding="utf-8")
    qfile = tmp_path / "q.json"
    args = ["queue", "--since", "2026-01-01", "--kic-dir", str(kic_dir), "--queue", str(qfile)]
    client, _ = _client(tmp_path)
    assert main(args, client=client) == 0
    assert "새 공시 2건" in capsys.readouterr().out
    assert main(args, client=client) == 0
    assert "새 공시 0건" in capsys.readouterr().out
    assert len(json.loads(qfile.read_text(encoding="utf-8"))) == 2


def test_cli_queue_fails_when_no_mapped_holdings(tmp_path: Path, capsys) -> None:
    from kic_proxy_agent.ingest.__main__ import main

    kic_dir = tmp_path / "kic"
    kic_dir.mkdir()
    rows = [_holding(None, "2026-03-31", 1.0, "000000ZZ1").model_dump()]
    (kic_dir / "13f_2026-03-31.json").write_text(json.dumps({"holdings": rows}), encoding="utf-8")
    client, _ = _client(tmp_path)
    args = [
        "queue",
        "--since",
        "2026-01-01",
        "--kic-dir",
        str(kic_dir),
        "--queue",
        str(tmp_path / "q"),
    ]
    assert main(args, client=client) == 1
    assert "CIK가 연결된 종목이 없습니다" in capsys.readouterr().err
