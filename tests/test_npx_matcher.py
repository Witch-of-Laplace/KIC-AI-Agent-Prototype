"""이슈 #7: N-PX 미국 발행사 필터·DEF 14A 안건 매칭·재집계·표본 100건 정확도 단위 테스트."""

from __future__ import annotations

from pathlib import Path

from eval.npx_matcher import (
    evaluate_matching_accuracy,
    export_audit_sample_csv,
    filter_us_npx_records,
    is_annual_say_on_pay,
    match_npx_to_agendas,
    summarize_us_npx,
)
from kic_proxy_agent.schemas import AgendaType, HoldingRecord, NpxVoteRecord, VoteChoice
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def _npx(
    desc: str = "Advisory Vote on Executive Compensation",
    agenda_type: AgendaType = AgendaType.SAY_ON_PAY,
    vote: VoteChoice = VoteChoice.AGAINST,
    *,
    issuer: str = "AlphaTech Corp",
    cik: str | None = "0001999999",
    cusip: str | None = "037833100",
    meeting_date: str = "2026-05-14",
    year: int = 2026,
) -> NpxVoteRecord:
    return NpxVoteRecord(
        issuer_name=issuer,
        cik=cik,
        cusip=cusip,
        meeting_date=meeting_date,
        proposal_desc=desc,
        agenda_type=agenda_type,
        management_rec=VoteChoice.FOR,
        kic_vote=vote,
        filing_year=year,
        source_accession_number="0001441689-26-000001",
        source_section="proxyTable[0]",
    )


def test_us_filter_annual_say_on_pay_and_reaggregation() -> None:
    us_sop = _npx(cik="0000320193", cusip="037833100", vote=VoteChoice.AGAINST, year=2025)
    us_freq = _npx("Advisory Vote on Frequency of Say-on-Pay", cik="0000320193", year=2025)
    us_gp = _npx(
        "Approve Golden Parachute Merger-Related Compensation", cik="0000320193", year=2025
    )
    us_13f = _npx(cik=None, cusip="594918104", vote=VoteChoice.FOR, year=2025)
    foreign = _npx(
        issuer="Toyota Motor", cik=None, cusip="J92676113", vote=VoteChoice.FOR, year=2025
    )
    h = HoldingRecord(
        cusip="594918104",
        issuer_name="Microsoft",
        cik="0000789019",
        value_usd_thousands=1000.0,
        weight_bps=25.0,
        report_period="2025-12-31",
    )
    us_only = filter_us_npx_records([us_sop, us_freq, us_gp, us_13f, foreign], holdings=[h])
    assert len(us_only) == 4 and foreign not in us_only
    assert is_annual_say_on_pay(us_sop)
    assert not is_annual_say_on_pay(us_freq) and not is_annual_say_on_pay(us_gp)

    row = summarize_us_npx([us_sop, us_13f])[(2025, AgendaType.SAY_ON_PAY)]
    assert row.total == 2 and row.votes_against == 1 and row.against_rate_pct == 50.0


def test_match_npx_to_def14a_agendas_and_audit_accuracy(tmp_path: Path) -> None:
    mtg = SampleSecProvider().fetch_meeting("acorp")
    kw = {"cik": mtg.cik, "meeting_date": mtg.meeting_date}
    recs = [
        _npx("Elect Director Jane Doe", AgendaType.DIRECTOR_ELECTION, VoteChoice.FOR, **kw),
        _npx("Elect Director John Smith", AgendaType.DIRECTOR_ELECTION, VoteChoice.AGAINST, **kw),
        _npx(
            "Advisory Vote on Executive Compensation",
            AgendaType.SAY_ON_PAY,
            VoteChoice.AGAINST,
            **kw,
        ),
        _npx("Ratify Deloitte & Touche LLP", AgendaType.AUDITOR_RATIFICATION, VoteChoice.FOR, **kw),
        _npx("Elect Director Unknown Person", AgendaType.DIRECTOR_ELECTION, VoteChoice.FOR, **kw),
    ]
    matches = match_npx_to_agendas(recs, mtg)
    assert [m.agenda_id for m in matches[:4]] == ["AG-01", "AG-02", "AG-03", "AG-04"]
    assert matches[4].matched is False and matches[4].agenda_id is None

    audit_csv = tmp_path / "audit_100.csv"
    assert len(export_audit_sample_csv(matches, audit_csv, sample_size=4, seed=2026)) == 4
    assert audit_csv.exists()
    acc = evaluate_matching_accuracy([True] * 19 + [False])
    assert acc["accuracy_pct"] == 95.0 and acc["meets_target"] is True
    assert evaluate_matching_accuracy([True] * 9 + [False])["meets_target"] is False
