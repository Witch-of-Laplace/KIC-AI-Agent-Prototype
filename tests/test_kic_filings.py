"""이슈 #6: 13F-HR·N-PX 파서와 KIC 적재 (합성 fixture, 실제 SEC 접속 없음)."""

import json
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.__main__ import main
from kic_proxy_agent.ingest.edgar_client import HttpResponse
from kic_proxy_agent.ingest.edgar_filings import SUBMISSIONS_URL, archive_url
from kic_proxy_agent.ingest.kic_filings import (
    load_kic_filings,
    parse_13f,
    parse_npx_vote_table,
)
from kic_proxy_agent.ingest.security_map import COMPANY_TICKERS_URL, OpenFigiClient
from kic_proxy_agent.schemas import AgendaType, VoteChoice
from tests.edgar_fakes import FakeTransport, make_client

FIX = Path(__file__).parent / "fixtures"
INFO = (FIX / "13f_infotable.xml").read_bytes()
PRIMARY = (FIX / "13f_primary_doc.xml").read_bytes()
NPX = (FIX / "npx_votetable.xml").read_bytes()
ACC_13F = "0000000001-25-000001"
ACC_NPX = "0000000001-25-000002"


def test_13f_aggregates_by_cusip_and_weights_against_report_total() -> None:
    report = parse_13f(PRIMARY, INFO, accession_number=ACC_13F, value_in_dollars=True)
    assert report.report_period == "2025-06-30"
    assert report.total_value_usd == 10_000_000  # 옵션 행 포함 보고서 합계
    assert report.warnings == []
    alpha, beta = report.holdings
    assert (alpha.cusip, alpha.value_usd_thousands, alpha.weight_bps) == ("00000AA11", 7500, 7500)
    assert alpha.source_section == "infoTable[0,1]"
    assert alpha.source_accession_number == ACC_13F
    # 콜옵션 행은 보유 주식이 아니므로 제외 (분모에는 포함)
    assert (beta.value_usd_thousands, beta.weight_bps, beta.source_section) == (
        2000,
        2000,
        "infoTable[2]",
    )
    assert report.option_rows == ["infoTable[3]"]


def test_13f_thousands_unit_and_total_mismatch_warning() -> None:
    primary = PRIMARY.replace(b">10000000<", b">9000000<")
    report = parse_13f(primary, INFO, accession_number=ACC_13F, value_in_dollars=False)
    assert report.holdings[0].value_usd_thousands == 7_500_000
    assert report.total_value_usd == 10_000_000_000
    assert any("tableValueTotal" in w for w in report.warnings)


def test_npx_maps_votes_and_skips_unmappable_rows() -> None:
    result = parse_npx_vote_table(NPX, accession_number=ACC_NPX, filing_year=2025)
    sop, director, shp, multi = result.records
    assert (sop.agenda_type, sop.kic_vote, sop.management_rec) == (
        AgendaType.SAY_ON_PAY,
        VoteChoice.AGAINST,
        VoteChoice.FOR,
    )
    assert sop.against_management and sop.meeting_date == "2025-05-14"
    assert (sop.source_accession_number, sop.source_section) == (ACC_NPX, "proxyTable[0]")
    assert (director.agenda_type, director.kic_vote) == (
        AgendaType.DIRECTOR_ELECTION,
        VoteChoice.AGAINST,  # WITHHOLD = 반대 취급
    )
    assert (shp.agenda_type, shp.kic_vote, shp.against_management) == (
        AgendaType.SHAREHOLDER_PROPOSAL,
        VoteChoice.FOR,
        True,
    )
    # 빈도 투표(1 YEAR)·분할 투표는 VoteChoice로 표현 불가 → 만들지 않고 보고
    assert [s.split(":")[0] for s in result.skipped] == ["proxyTable[3]", "proxyTable[4]"]
    # categoryType이 2개(COMPENSATION + SAY-ON-PAY)여도 아는 값을 찾아 쓴다
    assert (multi.agenda_type, multi.source_section) == (AgendaType.SAY_ON_PAY, "proxyTable[5]")


def test_npx_and_13f_merge_tables_split_across_files() -> None:
    npx = parse_npx_vote_table([NPX, NPX], accession_number=ACC_NPX, filing_year=2025)
    assert len(npx.records) == 8 and npx.records[-1].source_section == "proxyTable[11]"
    report = parse_13f(PRIMARY, [INFO, INFO], accession_number=ACC_13F, value_in_dollars=True)
    assert report.holdings[0].source_section == "infoTable[0,1,4,5]"
    assert report.holdings[0].weight_bps == 7500  # 분모도 두 파일 합계


def _routes(
    cik_int: int, extra: dict[str, tuple[str, list[tuple[str, bytes]]]] | None = None
) -> dict:
    """extra: {accession: (form, [(파일명, 본문)])} — 2024년 이후 공시를 더 붙인다."""
    extra = extra or {}
    sub = {
        "cik": str(cik_int),
        "name": "SYNTH SOVEREIGN FUND",
        "filings": {
            "recent": {
                "form": ["N-PX", "13F-HR", "13F-HR"] + [form for form, _ in extra.values()],
                "accessionNumber": [ACC_NPX, ACC_13F, "0000000001-23-000009", *extra],
                "filingDate": ["2025-08-20", "2025-08-14", "2023-05-15"]
                + ["2024-08-14"] * len(extra),
                "primaryDocument": ["primary_doc.xml", "xslForm13F_X02/primary_doc.xml", "p.xml"]
                + ["primary_doc.xml"] * len(extra),
            }
        },
    }
    base = f"https://www.sec.gov/Archives/edgar/data/{cik_int}/"
    idx = {
        ACC_13F: ["primary_doc.xml", "infotable.xml", "0000000001-25-000001-index.htm"],
        ACC_NPX: ["primary_doc.xml", "votetable.xml"],
    }
    routes = {
        SUBMISSIONS_URL.format(cik=f"{cik_int:010d}"): [HttpResponse(200, json.dumps(sub).encode())]
    }
    for acc, names in idx.items():
        body = {"directory": {"item": [{"name": n} for n in names]}}
        routes[f"{base}{acc.replace('-', '')}/index.json"] = [
            HttpResponse(200, json.dumps(body).encode())
        ]
    routes[archive_url(str(cik_int), ACC_13F, "primary_doc.xml")] = [HttpResponse(200, PRIMARY)]
    routes[archive_url(str(cik_int), ACC_13F, "infotable.xml")] = [HttpResponse(200, INFO)]
    routes[archive_url(str(cik_int), ACC_NPX, "primary_doc.xml")] = [
        HttpResponse(200, b"<edgarSubmission/>")
    ]
    routes[archive_url(str(cik_int), ACC_NPX, "votetable.xml")] = [HttpResponse(200, NPX)]
    for acc, (_, files) in extra.items():
        body = {"directory": {"item": [{"name": n} for n, _ in files]}}
        routes[f"{base}{acc.replace('-', '')}/index.json"] = [
            HttpResponse(200, json.dumps(body).encode())
        ]
        for name, content in files:
            routes[archive_url(str(cik_int), acc, name)] = [HttpResponse(200, content)]
    return routes


def test_load_kic_filings_uses_index_and_since(tmp_path: Path) -> None:
    client = make_client(tmp_path, FakeTransport(_routes(1441689)))
    loaded = load_kic_filings(client, "1441689", since="2024-01-01")
    assert [r.report_period for r in loaded.thirteen_f] == ["2025-06-30"]
    assert loaded.thirteen_f[0].holdings[0].source_accession_number == ACC_13F
    assert len(loaded.npx) == 1 and len(loaded.npx[0].records) == 4
    assert loaded.npx[0].records[0].filing_year == 2025
    assert loaded.failed == []


def test_load_kic_filings_reports_broken_filings_and_keeps_the_rest(tmp_path: Path) -> None:
    # 합성: 13F 첨부 누락 / 깨진 XML / proxyVoteTable 없는 N-PX — 공시 단위로 실패를 남긴다
    extra = {
        "0000000001-24-000001": ("13F-HR", [("primary_doc.xml", PRIMARY)]),
        "0000000001-24-000002": (
            "13F-HR",
            [("primary_doc.xml", PRIMARY), ("info.xml", b"<informationTable")],
        ),
        "0000000001-24-000003": ("N-PX", [("primary_doc.xml", b"<edgarSubmission/>")]),
    }
    client = make_client(tmp_path, FakeTransport(_routes(1441689, extra)))
    loaded = load_kic_filings(client, "1441689", since="2024-01-01")
    assert len(loaded.thirteen_f) == 1 and len(loaded.npx) == 1  # 정상 공시는 유지
    assert [f.split(" ")[0] for f in loaded.failed] == list(extra)
    assert "informationTable" in loaded.failed[0] and "ParseError" in loaded.failed[1]
    assert "proxyVoteTable" in loaded.failed[2]


def test_load_kic_filings_merges_split_information_tables(tmp_path: Path) -> None:
    extra = {
        "0000000001-24-000004": (
            "13F-HR",
            [("primary_doc.xml", PRIMARY), ("info1.xml", INFO), ("info2.xml", INFO)],
        )
    }
    client = make_client(tmp_path, FakeTransport(_routes(1441689, extra)))
    split = load_kic_filings(client, "1441689", since="2024-01-01").thirteen_f[-1]
    assert split.total_value_usd == 20_000_000
    assert any("파일 2개" in w for w in split.warnings)


def test_cli_kic_writes_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    client = make_client(tmp_path / "edgar", FakeTransport(_routes(1441689)))
    out = tmp_path / "kic"
    code = main(["kic", "--out", str(out), "--no-map"], client=client)
    assert code == 0
    holdings = json.loads((out / "13f_2025-06-30.json").read_text(encoding="utf-8"))
    assert holdings["holdings"][0]["weight_bps"] == 7500
    npx = json.loads((out / "npx_2025.json").read_text(encoding="utf-8"))
    assert len(npx["records"]) == 4 and len(npx["skipped"]) == 2
    assert "13F 1건" in capsys.readouterr().out


def test_cli_kic_maps_cusips_to_ciks(tmp_path: Path) -> None:
    from tests.test_security_map import FakePost

    tickers = {"0": {"cik_str": 1111, "ticker": "ALSY", "title": "ALPHA SYNTH"}}
    routes = _routes(1441689)
    routes[COMPANY_TICKERS_URL] = [HttpResponse(200, json.dumps(tickers).encode())]
    client = make_client(tmp_path / "edgar", FakeTransport(routes))
    figi = OpenFigiClient(cache_path=tmp_path / "figi.json", post=FakePost(), sleep=lambda _: None)
    out = tmp_path / "kic"
    assert main(["kic", "--out", str(out)], client=client, figi=figi) == 0
    holdings = json.loads((out / "13f_2025-06-30.json").read_text(encoding="utf-8"))
    assert [(h["cusip"], h["cik"]) for h in holdings["holdings"]] == [
        ("00000AA11", "0000001111"),
        ("00000BB22", None),  # 티커 BTA-B는 company_tickers에 없음
    ]
    assert holdings["unmatched"] == ["00000BB22"]
    npx = json.loads((out / "npx_2025.json").read_text(encoding="utf-8"))
    assert npx["records"][0]["cik"] == "0000001111" and npx["unmatched"] == ["00000BB22"]
