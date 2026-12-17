"""EDGAR 공시 목록 조회·원문 다운로드 (Block 1 · 이슈 #5).

- 목록: https://data.sec.gov/submissions/CIK##########.json 의 filings.recent
- 원문: https://www.sec.gov/Archives/edgar/data/{cik}/{accession(대시 제거)}/{primaryDocument}
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from kic_proxy_agent.ingest.edgar_client import EdgarClient, sha256_hex
from kic_proxy_agent.schemas import FilingMetadata, FormType, normalize_cik

SUBMISSIONS_BASE = "https://data.sec.gov/submissions/"
SUBMISSIONS_URL = SUBMISSIONS_BASE + "CIK{cik}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{doc}"

PROXY_FORMS = (FormType.DEF_14A, FormType.DEFA14A, FormType.FORM_8K)


@dataclass
class CompanyFilings:
    """회사 기본 정보 + 대상 서식 공시 목록 (최신순)."""

    cik: str
    name: str
    tickers: list[str] = field(default_factory=list)
    filings: list[FilingMetadata] = field(default_factory=list)
    # 원본 submissions JSON (위임장 경쟁 서식 등 대상 외 서식 확인용, #16)
    submissions: dict[str, Any] = field(default_factory=dict, repr=False)


def archive_url(cik: str, accession_number: str, primary_document: str) -> str:
    return ARCHIVE_URL.format(
        cik_int=int(normalize_cik(cik)),
        acc_nodash=accession_number.replace("-", ""),
        doc=primary_document,
    )


def _columns(raw: dict[str, Any]) -> dict[str, list[Any]]:
    """submissions 본문은 filings.recent 아래에, 오래된 페이지 파일은 최상위에 열이 있다."""
    recent = raw.get("filings", {}).get("recent")
    return recent if isinstance(recent, dict) else raw


def _to_filings(
    cik: str, cols: dict[str, list[Any]], forms: tuple[FormType, ...], since: str | None
) -> list[FilingMetadata]:
    wanted = {f.value for f in forms}
    out: list[FilingMetadata] = []
    for form, acc, date, doc in zip(
        cols.get("form", []),
        cols.get("accessionNumber", []),
        cols.get("filingDate", []),
        cols.get("primaryDocument", []),
        strict=False,
    ):
        if form not in wanted or not doc or (since and date < since):
            continue
        out.append(
            FilingMetadata(
                cik=cik,
                accession_number=acc,
                form_type=form,
                filing_date=date,
                primary_document=doc,
                source_url=archive_url(cik, acc, doc),
            )
        )
    return out


def parse_submissions(
    raw: dict[str, Any],
    forms: tuple[FormType, ...] = PROXY_FORMS,
    since: str | None = None,
) -> CompanyFilings:
    """submissions JSON에서 원하는 서식만 FilingMetadata로 변환한다 (최신순).

    `since`(YYYY-MM-DD)가 있으면 그 날짜 이후 공시만 남긴다.
    """
    if "cik" not in raw:
        raise ValueError("submissions JSON에 cik가 없습니다")
    cik = normalize_cik(str(raw["cik"]))
    filings = _to_filings(cik, _columns(raw), forms, since)
    filings.sort(key=lambda f: f.filing_date, reverse=True)
    return CompanyFilings(
        cik=cik,
        name=str(raw.get("name", "")),
        tickers=[str(t) for t in raw.get("tickers", [])],
        filings=filings,
    )


def list_filings(
    client: EdgarClient,
    cik: str,
    forms: tuple[FormType, ...] = PROXY_FORMS,
    since: str | None = None,
) -> CompanyFilings:
    """공시 목록 조회. recent(최근 약 1,000건)에 DEF 14A가 없으면 오래된 페이지도 본다."""
    # 공시 목록은 새 공시를 놓치지 않도록 캐시하지 않는다 (원문은 캐시)
    body = client.get(SUBMISSIONS_URL.format(cik=normalize_cik(cik)), use_cache=False)
    raw = json.loads(body)
    company = parse_submissions(raw, forms=forms, since=since)
    company.submissions = raw
    if FormType.DEF_14A in forms and latest(company.filings, FormType.DEF_14A) is None:
        for page in raw.get("filings", {}).get("files", []):
            name = page.get("name")
            if not name:
                continue
            if since and (page.get("filingTo") or since) < since:
                continue  # 이 페이지의 공시는 모두 since보다 오래됐다
            older = json.loads(client.get(f"{SUBMISSIONS_BASE}{name}"))
            company.filings += _to_filings(company.cik, _columns(older), forms, since)
            if latest(company.filings, FormType.DEF_14A) is not None:
                break
        company.filings.sort(key=lambda f: f.filing_date, reverse=True)
    return company


def download_filing(client: EdgarClient, filing: FilingMetadata) -> tuple[FilingMetadata, bytes]:
    """원문을 받아(캐시 우선) sha256을 채운 메타데이터와 함께 돌려준다."""
    body = client.get(filing.source_url)
    return filing.model_copy(update={"sha256_hash": sha256_hex(body)}), body


def latest(filings: list[FilingMetadata], form: FormType) -> FilingMetadata | None:
    return next((f for f in filings if f.form_type is form), None)


def additional_filings_after(
    filings: list[FilingMetadata], def14a: FilingMetadata
) -> list[FilingMetadata]:
    """DEF 14A 이후 나온 DEFA14A·8-K (재계획 신호 후보, #26에서 안건과 연결)."""
    return [
        f
        for f in filings
        if f.form_type in (FormType.DEFA14A, FormType.FORM_8K)
        and f.filing_date >= def14a.filing_date
        and f.accession_number != def14a.accession_number
    ]
