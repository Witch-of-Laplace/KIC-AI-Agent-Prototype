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
    warnings: list[str] = field(default_factory=list)


@dataclass
class KicFilings:
    thirteen_f: list[ThirteenFReport] = field(default_factory=list)
    npx: list[NpxReport] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)  # "accession (form): 사유" — 공시 단위 실패


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find(el: ET.Element, name: str) -> ET.Element | None:
    return next((c for c in el.iter() if _local(c.tag) == name), None)


def _text(el: ET.Element, name: str) -> str:
    found = _find(el, name)
    return (found.text or "").strip() if found is not None else ""


def _children(root: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in root if _local(c.tag) == name]


def _iso(value: str, *fmts: str) -> str:
    """주어진 형식 중 맞는 것으로 YYYY-MM-DD. 모두 안 맞으면 ValueError."""
    for fmt in fmts:
        try:
            return datetime.strptime(value.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise ValueError(f"날짜 형식을 알 수 없음: {value!r}")


def _rows(xml: bytes | list[bytes], name: str) -> list[ET.Element]:
    """XML 하나 또는 여러 파일(공시 순서)의 `name` 행을 이어 붙인다. 위치 번호는 누적."""
    parts = [xml] if isinstance(xml, bytes) else xml
    return [row for part in parts for row in _children(ET.fromstring(part), name)]


def parse_13f(
    primary_xml: bytes,
    info_xml: bytes | list[bytes],
    *,
    accession_number: str,
    value_in_dollars: bool,
) -> ThirteenFReport:
    """13F 행을 CUSIP별로 합쳐 HoldingRecord로. weight_bps = 종목 합계 / 보고서 합계.

    informationTable이 여러 파일로 나뉘면 모두 합산하고 infoTable[i]는 이어 붙인 순서다.
    """
    primary = ET.fromstring(primary_xml)
    period = _iso(_text(primary, "periodOfReport"), "%m-%d-%Y")
    unit = 1 / 1000 if value_in_dollars else 1.0  # → 천 달러
    to_usd = 1.0 if value_in_dollars else 1000.0

    rows = _rows(info_xml, "infoTable")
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
    # 한 행에 categoryType이 여러 개 올 수 있다: 아는 값이 하나라도 있으면 그것을 쓴다
    categories = [
        (c.text or "").strip().upper() for c in row.iter() if _local(c.tag) == "categoryType"
    ]
    return next((_CATEGORIES[c] for c in categories if c in _CATEGORIES), AgendaType.OTHER)


def parse_npx_vote_table(
    xml: bytes | list[bytes], *, accession_number: str, filing_year: int
) -> NpxReport:
    """proxyTable 1행 = 안건 1건. 빈도 투표·분할 투표처럼 VoteChoice로 못 담는 행은 skipped.

    proxyVoteTable이 여러 파일로 나뉘면 모두 읽고 proxyTable[i]는 이어 붙인 순서다.
    """
    report = NpxReport(accession_number, filing_year)
    for i, row in enumerate(_rows(xml, "proxyTable")):
        loc = f"proxyTable[{i}]"
        records = [r for r in row.iter() if _local(r.tag) == "voteRecord"]
        how = {_text(r, "howVoted").upper() for r in records}
        if len(how) != 1 or next(iter(how)) not in _VOTES:
            report.skipped.append(f"{loc}: howVoted={sorted(how)}")
            continue
        mgmt = {_text(r, "managementRecommendation").upper() for r in records}
        try:  # 한 행의 날짜가 다르거나 비어도 공시 전체를 버리지 않는다 (#72)
            meeting_date = _iso(_text(row, "meetingDate"), "%m/%d/%Y", "%Y-%m-%d")
        except ValueError as e:
            report.skipped.append(f"{loc}: {e}")
            continue
        report.records.append(
            NpxVoteRecord(
                issuer_name=_text(row, "issuerName"),
                cusip=_text(row, "cusip") or None,
                meeting_date=meeting_date,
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


def filing_xml_by_root(client: EdgarClient, filing: FilingMetadata) -> dict[str, list[bytes]]:
    """공시 폴더의 XML을 루트 태그 이름(informationTable·proxyVoteTable 등)별로 받는다.

    같은 루트 태그 파일이 여러 개면(표가 파일 여러 개로 나뉜 경우) index.json 순서대로 모두 담는다.
    """
    url = INDEX_URL.format(
        cik_int=int(filing.cik), acc_nodash=filing.accession_number.replace("-", "")
    )
    items = json.loads(client.get(url))["directory"]["item"]
    out: dict[str, list[bytes]] = {}
    for name in (i["name"] for i in items if i["name"].lower().endswith(".xml")):
        body = client.get(archive_url(filing.cik, filing.accession_number, name))
        out.setdefault(_local(ET.fromstring(body).tag), []).append(body)
    return out


def _load_one(client: EdgarClient, f: FilingMetadata, result: KicFilings) -> None:
    docs = filing_xml_by_root(client, f)
    if f.form_type is FormType.FORM_13F_HR:
        for root in ("edgarSubmission", "informationTable"):
            if root not in docs:
                raise KeyError(f"{root} XML 없음")
        report = parse_13f(
            docs["edgarSubmission"][0],
            docs["informationTable"],
            accession_number=f.accession_number,
            value_in_dollars=f.filing_date >= DOLLAR_VALUE_SINCE,
        )
        if len(docs["informationTable"]) > 1:
            report.warnings.append(f"informationTable 파일 {len(docs['informationTable'])}개 합산")
        result.thirteen_f.append(report)
        return
    if "proxyVoteTable" not in docs:
        raise KeyError("proxyVoteTable XML 없음")
    report = parse_npx_vote_table(
        docs["proxyVoteTable"],
        accession_number=f.accession_number,
        filing_year=int(f.filing_date[:4]),
    )
    if len(docs["proxyVoteTable"]) > 1:
        report.warnings.append(f"proxyVoteTable 파일 {len(docs['proxyVoteTable'])}개 합산")
    result.npx.append(report)


def load_kic_filings(
    client: EdgarClient, cik: str = KIC_CIK, since: str = "2024-01-01"
) -> KicFilings:
    """KIC(기본) 13F-HR·N-PX를 `since` 이후분만 받아 파싱한다 (원문은 EdgarClient 캐시)."""
    company = list_filings(client, cik, forms=(FormType.FORM_13F_HR, FormType.N_PX), since=since)
    result = KicFilings()
    for f in company.filings:
        try:
            _load_one(client, f, result)
        except (ET.ParseError, KeyError, ValueError) as e:
            # 공시 하나의 형식 문제로 나머지까지 버리지 않는다
            result.failed.append(f"{f.accession_number} ({f.form_type.value}): {e!r}")
    return result
