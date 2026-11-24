"""이슈 #5: EDGAR 공시 목록·Provider·수집 명령 테스트 (실제 SEC 접속 없음)."""

import json
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.__main__ import main
from kic_proxy_agent.ingest.edgar_client import HttpResponse, sha256_hex
from kic_proxy_agent.ingest.edgar_filings import (
    SUBMISSIONS_BASE,
    archive_url,
    list_filings,
    parse_submissions,
)
from kic_proxy_agent.schemas import FormType
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider
from tests.edgar_fakes import FakeTransport, fake_submissions, make_client

CIK = "1234567"


def _routes(cik: str, name: str) -> dict[str, list[HttpResponse]]:
    """가짜 회사 1곳의 submissions + 원문 3건(DEF 14A·DEFA14A·8-K) 응답."""
    sub = fake_submissions(cik, name)
    recent = sub["filings"]["recent"]
    routes = {
        f"{SUBMISSIONS_BASE}CIK{int(cik):010d}.json": [HttpResponse(200, json.dumps(sub).encode())]
    }
    for acc, doc in zip(recent["accessionNumber"][:3], recent["primaryDocument"][:3], strict=True):
        routes[archive_url(cik, acc, doc)] = [
            HttpResponse(200, f"<html>{name} {doc}</html>".encode())
        ]
    return routes


# --- 공시 목록 파싱 ------------------------------------------------------------


def test_parse_submissions_filters_and_sorts() -> None:
    company = parse_submissions(fake_submissions(CIK, "TEST CORP"))
    assert company.cik == "0001234567"
    assert [f.form_type for f in company.filings] == [
        FormType.FORM_8K,
        FormType.DEFA14A,
        FormType.DEF_14A,
        FormType.DEF_14A,
    ]
    assert company.filings[2].source_url == (
        "https://www.sec.gov/Archives/edgar/data/1234567/000000000326000003/def14a.htm"
    )


def test_parse_submissions_since_and_missing_cik() -> None:
    company = parse_submissions(fake_submissions(CIK, "T"), since="2026-01-01")
    assert len(company.filings) == 3
    with pytest.raises(ValueError):
        parse_submissions({"name": "no cik"})


def test_list_filings_reads_older_pages_when_def14a_not_recent(tmp_path: Path) -> None:
    """recent(최근 약 1,000건)에 DEF 14A가 없으면 filings.files 페이지에서 찾는다."""
    sub = fake_submissions(CIK, "BIG BANK")
    recent = sub["filings"]["recent"]
    older = {k: v[2:3] for k, v in recent.items()}  # DEF 14A 1건만 오래된 페이지로
    for k in recent:
        recent[k] = [v for i, v in enumerate(recent[k]) if i != 2 and i != 4]
    sub["filings"]["files"] = [{"name": "CIK0001234567-submissions-001.json"}]
    t = FakeTransport(
        {
            f"{SUBMISSIONS_BASE}CIK0001234567.json": [HttpResponse(200, json.dumps(sub).encode())],
            f"{SUBMISSIONS_BASE}CIK0001234567-submissions-001.json": [
                HttpResponse(200, json.dumps(older).encode())
            ],
        }
    )
    company = list_filings(make_client(tmp_path, t), CIK)
    assert [f.form_type for f in company.filings].count(FormType.DEF_14A) == 1


# --- Provider ----------------------------------------------------------------


def test_provider_fetches_latest_def14a(tmp_path: Path) -> None:
    t = FakeTransport(_routes(CIK, "TEST CORP"))
    provider = EdgarSecProvider(make_client(tmp_path, t))
    bundle = provider.fetch_meeting(CIK)

    doc_url = archive_url(CIK, "0000000003-26-000003", "def14a.htm")
    assert bundle.company_name == "TEST CORP"
    assert bundle.ticker == "TES"
    assert bundle.filing_url == doc_url
    assert bundle.filing_hash == sha256_hex(provider.raw_documents[bundle.meeting_id])
    assert bundle.meeting_date == ""  # 원문 파싱 전에는 만들지 않는다

    extra = provider.find_additional_filings(bundle.meeting_id)
    assert {f.form_type for f in extra} == {FormType.DEFA14A, FormType.FORM_8K}
    assert all(f.sha256_hash for f in extra)


def test_rerun_downloads_no_documents_again(tmp_path: Path) -> None:
    """두 번째 실행은 공시 목록 1회만 요청하고, 원문은 캐시에서 읽는다 (재요청 0회)."""
    routes = _routes(CIK, "TEST CORP")
    for _ in range(2):
        client = make_client(tmp_path, FakeTransport(routes))
        provider = EdgarSecProvider(client)
        bundle = provider.fetch_meeting(CIK)
        provider.find_additional_filings(bundle.meeting_id)
    assert client.network_calls == 1  # submissions만, 원문 3건은 캐시


def test_provider_raises_when_no_def14a(tmp_path: Path) -> None:
    sub = fake_submissions(CIK, "NO PROXY")
    sub["filings"]["recent"]["form"] = ["8-K"] * 5
    t = FakeTransport(
        {f"{SUBMISSIONS_BASE}CIK0001234567.json": [HttpResponse(200, json.dumps(sub).encode())]}
    )
    with pytest.raises(LookupError):
        EdgarSecProvider(make_client(tmp_path, t)).fetch_meeting(CIK)


# --- 수집 명령 (CIK 3개) -------------------------------------------------------


def test_cli_collects_three_ciks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    routes: dict[str, list[HttpResponse]] = {}
    for cik, name in [("111", "ALPHA"), ("222", "BETA"), ("333", "GAMMA")]:
        routes.update(_routes(cik, name))
    code = main(["111", "222", "333"], client=make_client(tmp_path, FakeTransport(routes)))
    out = capsys.readouterr().out
    assert code == 0
    assert out.count("[OK]") == 3
    assert "추가 공시 2건" in out


def test_cli_reports_failure_without_crashing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["999"], client=make_client(tmp_path, FakeTransport({})))
    assert code == 1
    assert "[실패] 999" in capsys.readouterr().err
