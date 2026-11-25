"""이슈 #72·PR #69 리뷰 회귀 테스트 (N-PX 행 날짜, CUSIP 대소문자, SCT 전년 대비, 빈도 분류, batch 재사용)."""

from __future__ import annotations

from pathlib import Path

from kic_proxy_agent.ingest import batch
from kic_proxy_agent.ingest.agenda_builder import _KINDS
from kic_proxy_agent.ingest.comp_extract import (
    CompExtraction,
    enrich_say_on_pay,
    extract_sct,
    peo_pay_yoy,
)
from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.ingest.kic_filings import parse_npx_vote_table
from kic_proxy_agent.ingest.security_map import resolve_ciks
from kic_proxy_agent.schemas import AgendaItem, AgendaType, HoldingRecord

FIX = Path(__file__).parent / "fixtures"

_ROW = """<proxyTable><issuerName>CORP {n}</issuerName><cusip>00000000{n}</cusip>
<meetingDate>{date}</meetingDate><voteDescription>Elect director {n}</voteDescription>
<vote><voteRecord><howVoted>FOR</howVoted><managementRecommendation>FOR</managementRecommendation>
</voteRecord></vote></proxyTable>"""


def _npx(*dates: str) -> bytes:
    rows = "".join(_ROW.format(n=i, date=d) for i, d in enumerate(dates))
    return f"<proxyVoteTable>{rows}</proxyVoteTable>".encode()


def test_npx_bad_row_date_skips_only_that_row() -> None:
    rep = parse_npx_vote_table(
        _npx("05/01/2025", "2025-05-02", "", "May 3"), accession_number="A-1", filing_year=2025
    )
    assert [r.meeting_date for r in rep.records] == ["2025-05-01", "2025-05-02"]
    assert [s.split(":")[0] for s in rep.skipped] == ["proxyTable[2]", "proxyTable[3]"]


class _Figi:
    def map_cusips(self, cusips):
        return {c.upper(): "TST" for c in cusips}


def test_lowercase_cusip_is_matched() -> None:
    rec = HoldingRecord(
        cusip="12345a109",
        issuer_name="X",
        value_usd_thousands=1.0,
        weight_bps=1.0,
        report_period="2025-06-30",
    )
    out, unmatched = resolve_ciks([rec], _Figi(), {"TST": "0000000001"})
    assert out[0].cik == "0000000001" and unmatched == []


def test_peo_pay_yoy_from_same_peo_two_years() -> None:
    parsed = parse_def14a((FIX / "def14a_sct_full.htm").read_bytes())
    facts = peo_pay_yoy(extract_sct(parsed), parsed)
    assert facts["ceo_pay_curr_usd"] == 10_800_000 and facts["ceo_pay_prev_usd"] == 9_000_000
    assert facts["ceo_pay_yoy_pct"] == 20.0
    assert {s["year"] for s in facts["ceo_pay_sources"]} == {2024, 2025}
    assert all(s["doc_id"] for s in facts["ceo_pay_sources"])


def test_peo_pay_yoy_empty_when_low_confidence() -> None:
    parsed = parse_def14a((FIX / "def14a_sct_full.htm").read_bytes())
    low = extract_sct(parsed).model_copy(update={"confidence": "low"})
    assert peo_pay_yoy(low, parsed) == {}


def _kind(text: str) -> str | None:
    return next((name for pat, _, name in _KINDS if pat.search(text)), None)


def test_frequency_needs_compensation_context() -> None:
    assert _kind("Advisory Vote on the Frequency of Say-on-Pay Votes") == "say_on_frequency"
    assert _kind("Frequency of advisory votes on executive compensation") == "say_on_frequency"
    assert _kind("Approve the meeting frequency of the board of directors") != "say_on_frequency"


def test_batch_default_stages_reuse_provider_extractions() -> None:
    marker = CompExtraction(table_doc_id="FROM-PROVIDER", confidence="high")

    class _P:
        def __init__(self) -> None:
            self.comp_extractions = {"M1": marker}
            self.director_extractions: dict = {}

    class _B:
        meeting_id = "M1"

    stages = batch.default_stages(_P())  # type: ignore[arg-type]
    assert stages["comp"](None, _B())["table_doc_id"] == "FROM-PROVIDER"  # type: ignore[arg-type]


def test_enrich_say_on_pay_fills_ceo_pay_facts() -> None:
    parsed = parse_def14a((FIX / "def14a_sct_full.htm").read_bytes())
    agenda = AgendaItem(
        agenda_id="PROP-2",
        proposal_number="2",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        source_doc_ids=["SEC-PROP-2"],
    )
    facts = enrich_say_on_pay(agenda, parsed, extract_sct(parsed)).extracted_facts
    assert facts["ceo_pay_prev_usd"] == 9_000_000 and facts["ceo_pay_curr_usd"] == 10_800_000
    assert facts["ceo_pay_yoy_pct"] == 20.0 and len(facts["ceo_pay_sources"]) == 2


def test_peo_pay_yoy_empty_when_prior_year_is_other_person() -> None:
    parsed = parse_def14a((FIX / "def14a_sct_full.htm").read_bytes())
    ex = extract_sct(parsed)
    rows = [
        r.model_copy(update={"name": "Someone Else, Former CEO"}) if r.year == 2024 else r
        for r in ex.rows
    ]
    assert peo_pay_yoy(ex.model_copy(update={"rows": rows}), parsed) == {}
