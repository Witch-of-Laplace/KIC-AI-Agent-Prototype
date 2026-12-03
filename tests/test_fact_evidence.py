"""TSR(XBRL)·전년 Say-on-Pay(8-K 5.07)를 인용 가능한 근거 조각으로 붙인다 (#150)."""

from kic_proxy_agent.ingest.fact_evidence import attach_fact_evidence
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    DocumentChunk,
    MeetingBundle,
    MeetingVoteResult,
)

_TSR = {
    "company_tsr_pct": 247.0,
    "peer_median_tsr_pct": 96.0,
    "tsr_sources": [
        {"tag": "ecd:TotalShareholderRtnAmt", "context_ref": "c-1", "end_date": "2025-12-31",
         "fiscal_year": 2025, "raw_value": 347.0, "doc_id": "PVP-T", "section": "PvP",
         "row": 2, "col": 20},
        {"tag": "ecd:PeerGroupTotalShareholderRtnAmt", "context_ref": "c-1",
         "end_date": "2025-12-31", "fiscal_year": 2025, "raw_value": 196.0, "doc_id": None,
         "section": "", "row": None, "col": None},
    ],
    "prior_year_support_source": {"accession_number": "0000072971-25-000139",
                                  "section": "Item 5.07 table[3]", "meeting_date": "2025-04-29",
                                  "include_abstentions": True},
}  # fmt: skip

_VOTE = MeetingVoteResult(
    cik="72971",
    meeting_date="2025-04-29",
    agenda_type=AgendaType.SAY_ON_PAY,
    proposal_desc="Advisory Vote to Approve Executive Compensation",
    votes_for=2_367_075_302,
    votes_against=178_734_946,
    abstentions=15_143_256,
    broker_non_votes=291_297_408,
    source_accession_number="0000072971-25-000139",
    source_section="Item 5.07 table[3]",
)


def _bundle(facts: dict, support: float | None = 92.43) -> MeetingBundle:
    sop = AgendaItem(
        agenda_id="AG-13",
        proposal_number="13",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        source_doc_ids=["SEC-SOP"],
        prior_year_support_pct=support,
        extracted_facts=facts,
    )
    other = AgendaItem(
        agenda_id="AG-01",
        proposal_number="1",
        title="Elect",
        agenda_type=AgendaType.DIRECTOR_ELECTION,
    )
    return MeetingBundle(
        meeting_id="MTG-1",
        cik="72971",
        company_name="X",
        ticker="WFC",
        meeting_date="2026-04-28",
        filing_type="DEF 14A",
        filing_url="u",
        filing_hash="h",
        collected_at="2026-01-01T00:00:00+00:00",
        documents=[DocumentChunk(doc_id="SEC-SOP", section="s", page=0, kind="section", text="t")],
        agendas=[other, sop],
    )


def test_attaches_tsr_and_vote_chunks_to_say_on_pay_only() -> None:
    out = attach_fact_evidence(_bundle(_TSR), [_VOTE])
    sop = out.agendas[1]
    assert sop.source_doc_ids == [
        "SEC-SOP",
        "XBRL-PVP-TSR-FY2025",
        "8K-507-SOP-0000072971-25-000139",
    ]
    assert out.agendas[0].source_doc_ids == []
    docs = {d.doc_id: d.text for d in out.documents}
    tsr = docs["XBRL-PVP-TSR-FY2025"]
    assert "$347.00 -> 247.00%" in tsr and "ecd:PeerGroupTotalShareholderRtnAmt" in tsr
    assert "table cell PVP-T row 2 col 20" in tsr
    vote = docs["8K-507-SOP-0000072971-25-000139"]
    assert "For 2,367,075,302 | Against 178,734,946" in vote and "92.43%" in vote


def test_no_values_no_chunks() -> None:
    b = _bundle({}, support=None)
    assert attach_fact_evidence(b, [_VOTE]) is b
    # 접수번호가 맞는 8-K 결과가 없으면 지지율 조각을 만들지 않는다 (값을 지어내지 않음)
    only_tsr = attach_fact_evidence(_bundle(_TSR), [])
    assert only_tsr.agendas[1].source_doc_ids[-1] == "XBRL-PVP-TSR-FY2025"


def test_idempotent() -> None:
    once = attach_fact_evidence(_bundle(_TSR), [_VOTE])
    assert attach_fact_evidence(once, [_VOTE]) is once
