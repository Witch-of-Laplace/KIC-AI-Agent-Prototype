"""KIC 13F-HR 보유 종목·N-PX 투표 기록 수집 (Block 1·5 입력 · 이슈 #6).

- 13F-HR: primary_doc.xml(기준일·합계) + informationTable XML(종목 행)
- N-PX: 2024년 이후 신규 XML 형식의 proxyVoteTable
- 첨부 XML 파일명은 공시마다 달라 index.json 목록에서 루트 태그로 찾는다.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime

from kic_proxy_agent.ingest.edgar_client import EdgarClient
from kic_proxy_agent.ingest.edgar_filings import archive_url, list_filings
from kic_proxy_agent.schemas import (
    AgendaType,
    FilingMetadata,
    FormType,
    HoldingRecord,
    NpxVoteRecord,
    VoteChoice,
)

KIC_CIK = "0001441689"
INDEX_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/index.json"
# 2023-01-03 이후 접수된 13F는 value를 천 달러가 아닌 달러 단위로 보고한다 (SEC Form 13F 개정)
DOLLAR_VALUE_SINCE = "2023-01-03"

_VOTES = {
    "FOR": VoteChoice.FOR,
    "AGAINST": VoteChoice.AGAINST,
    "WITHHOLD": VoteChoice.AGAINST,  # 이사 선임 보류 = 반대 취급 (docs/decisions.md)
    "ABSTAIN": VoteChoice.ABSTAIN,
}
_CATEGORIES = {
    "SECTION 14A SAY-ON-PAY VOTES": AgendaType.SAY_ON_PAY,
    "DIRECTOR ELECTIONS": AgendaType.DIRECTOR_ELECTION,
    "AUDIT-RELATED": AgendaType.AUDITOR_RATIFICATION,
}


@dataclass
class ThirteenFReport:
    accession_number: str
    report_period: str
    total_value_usd: float  # 보고서 전체 행 합계 (옵션 행 포함) = weight 분모
    holdings: list[HoldingRecord] = field(default_factory=list)
    option_rows: list[str] = field(default_factory=list)  # 의결권 없는 put/call 행 위치
    warnings: list[str] = field(default_factory=list)


@dataclass
class NpxReport:
    accession_number: str
    filing_year: int
    records: list[NpxVoteRecord] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # "위치: 사유"


@dataclass
class KicFilings:
    thirteen_f: list[ThirteenFReport] = field(default_factory=list)
    npx: list[NpxReport] = field(default_factory=list)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find(el: ET.Element, name: str) -> ET.Element | None:
    return next((c for c in el.iter() if _local(c.tag) == name), None)


def _text(el: ET.Element, name: str) -> str:
    found = _find(el, name)
    return (found.text or "").strip() if found is not None else ""


def _children(root: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in root if _local(c.tag) == name]


def _iso(value: str, fmt: str) -> str:
    return datetime.strptime(value, fmt).strftime("%Y-%m-%d")


def parse_13f(
    primary_xml: bytes, info_xml: bytes, *, accession_number: str, value_in_dollars: bool
) -> ThirteenFReport:
    """13F 행을 CUSIP별로 합쳐 HoldingRecord로. weight_bps = 종목 합계 / 보고서 합계."""
    primary = ET.fromstring(primary_xml)
    period = _iso(_text(primary, "periodOfReport"), "%m-%d-%Y")
    unit = 1 / 1000 if value_in_dollars else 1.0  # → 천 달러
    to_usd = 1.0 if value_in_dollars else 1000.0

    rows = _children(ET.fromstring(info_xml), "infoTable")
    total = sum(float(_text(r, "value")) for r in rows)
    report = ThirteenFReport(accession_number, period, total * to_usd)
    stated = _text(primary, "tableValueTotal")
    if stated and float(stated) != total:
        report.warnings.append(f"tableValueTotal {stated} ≠ 행 합계 {total:g}")

    grouped: dict[str, tuple[str, float, list[int]]] = {}
    for i, row in enumerate(rows):
        if _text(row, "putCall"):
            report.option_rows.append(f"infoTable[{i}]")
            continue
        cusip = _text(row, "cusip").upper()
        name, value, idx = grouped.get(cusip, (_text(row, "nameOfIssuer"), 0.0, []))
        grouped[cusip] = (name, value + float(_text(row, "value")), [*idx, i])
    for cusip, (name, value, idx) in grouped.items():
        report.holdings.append(
            HoldingRecord(
                cusip=cusip,
                issuer_name=name,
                value_usd_thousands=round(value * unit, 3),
                weight_bps=round(value / total * 10_000, 2) if total else 0.0,
                report_period=period,
                source_accession_number=accession_number,
                source_section=f"infoTable[{','.join(map(str, idx))}]",
            )
        )
    return report


def _agenda_type(row: ET.Element) -> AgendaType:
    if _text(row, "voteSource").upper() == "SECURITY HOLDER":
        return AgendaType.SHAREHOLDER_PROPOSAL
    return _CATEGORIES.get(_text(row, "categoryType").upper(), AgendaType.OTHER)


def parse_npx_vote_table(xml: bytes, *, accession_number: str, filing_year: int) -> NpxReport:
    """proxyTable 1행 = 안건 1건. 빈도 투표·분할 투표처럼 VoteChoice로 못 담는 행은 skipped."""
    report = NpxReport(accession_number, filing_year)
    for i, row in enumerate(_children(ET.fromstring(xml), "proxyTable")):
        loc = f"proxyTable[{i}]"
        records = [r for r in row.iter() if _local(r.tag) == "voteRecord"]
        how = {_text(r, "howVoted").upper() for r in records}
        if len(how) != 1 or next(iter(how)) not in _VOTES:
            report.skipped.append(f"{loc}: howVoted={sorted(how)}")
            continue
        mgmt = {_text(r, "managementRecommendation").upper() for r in records}
        report.records.append(
            NpxVoteRecord(
                issuer_name=_text(row, "issuerName"),
                cusip=_text(row, "cusip") or None,
                meeting_date=_iso(_text(row, "meetingDate"), "%m/%d/%Y"),
                proposal_desc=_text(row, "voteDescription"),
                agenda_type=_agenda_type(row),
                management_rec=_VOTES.get(mgmt.pop()) if len(mgmt) == 1 else None,
                kic_vote=_VOTES[how.pop()],
                filing_year=filing_year,
                source_accession_number=accession_number,
                source_section=loc,
            )
        )
    return report


def filing_xml_by_root(client: EdgarClient, filing: FilingMetadata) -> dict[str, bytes]:
    """공시 폴더의 XML을 루트 태그 이름(informationTable·proxyVoteTable 등)별로 받는다."""
    url = INDEX_URL.format(
        cik_int=int(filing.cik), acc_nodash=filing.accession_number.replace("-", "")
    )
    items = json.loads(client.get(url))["directory"]["item"]
    out: dict[str, bytes] = {}
    for name in (i["name"] for i in items if i["name"].lower().endswith(".xml")):
        body = client.get(archive_url(filing.cik, filing.accession_number, name))
        out.setdefault(_local(ET.fromstring(body).tag), body)
    return out


def load_kic_filings(
    client: EdgarClient, cik: str = KIC_CIK, since: str = "2024-01-01"
) -> KicFilings:
    """KIC(기본) 13F-HR·N-PX를 `since` 이후분만 받아 파싱한다 (원문은 EdgarClient 캐시)."""
    company = list_filings(client, cik, forms=(FormType.FORM_13F_HR, FormType.N_PX), since=since)
    result = KicFilings()
    for f in company.filings:
        docs = filing_xml_by_root(client, f)
        if f.form_type is FormType.FORM_13F_HR:
            result.thirteen_f.append(
                parse_13f(
                    docs["edgarSubmission"],
                    docs["informationTable"],
                    accession_number=f.accession_number,
                    value_in_dollars=f.filing_date >= DOLLAR_VALUE_SINCE,
                )
            )
        elif "proxyVoteTable" in docs:
            year = int(f.filing_date[:4])
            result.npx.append(
                parse_npx_vote_table(
                    docs["proxyVoteTable"], accession_number=f.accession_number, filing_year=year
                )
            )
    return result
