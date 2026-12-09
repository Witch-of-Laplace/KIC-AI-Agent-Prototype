"""이슈 #16: 블록 5 사전 Tier 실데이터 연결 (합성 데이터 — 실제 기업 수치 아님, SEC 접속 없음)."""

from pathlib import Path
from typing import Any

from kic_proxy_agent.engine.pretier_inputs import (
    connect_pretier_inputs,
    kic_exposure,
    prior_say_on_pay_support,
    proxy_contest_filings,
)
from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.ingest.vote_results import parse_item_507
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    DocumentChunk,
    HoldingRecord,
    MeetingBundle,
    MeetingVoteResult,
    Tier,
)

HTML_507 = (Path(__file__).parent / "fixtures" / "8k_item507.htm").read_text(encoding="utf-8")
CIK = "0000002222"


def _meeting(*agendas: AgendaItem, date: str = "2026-05-13") -> MeetingBundle:
    docs = [DocumentChunk(doc_id=d, section=d, page=0, kind="section", text="x") for d in DOC_IDS]
    return MeetingBundle(
        meeting_id="MTG-T",
        cik=CIK,
        company_name="합성 회사",
        ticker="SYN",
        meeting_date=date,
        filing_url="https://www.sec.gov/x",
        filing_hash="h",
        collected_at="2026-04-01T00:00:00+00:00",
        documents=docs,
        agendas=list(agendas),
    )


DOC_IDS = ["P-PROP-1", "P-PROP-2", "P-DIR", "P-DIR-TABLE-1"]
SOP = AgendaItem(
    agenda_id="AG-SOP",
    proposal_number="2",
    title="Advisory Vote on Executive Compensation",
    agenda_type=AgendaType.SAY_ON_PAY,
    source_doc_ids=["P-PROP-2"],
)
DIR = AgendaItem(
    agenda_id="AG-DIR",
    proposal_number="1a",
    title="Election of Director: Jane Q. Roe",
    agenda_type=AgendaType.DIRECTOR_ELECTION,
    source_doc_ids=["P-PROP-1"],
)


def _sop_result(
    for_: int, against: int, abstain: int, date: str, acc: str, cik: str = CIK
) -> MeetingVoteResult:
    return MeetingVoteResult(
        cik=cik,
        meeting_date=date,
        agenda_type=AgendaType.SAY_ON_PAY,
        proposal_desc="Say on pay",
        votes_for=for_,
        votes_against=against,
        abstentions=abstain,
        source_accession_number=acc,
        source_section="Item 5.07 table[1]",
    )


def _holding(cusip: str, bps: float, period: str, cik: str | None = CIK) -> HoldingRecord:
    return HoldingRecord(
        cusip=cusip,
        issuer_name="SYN",
        cik=cik,
        value_usd_thousands=1.0,
        weight_bps=bps,
        report_period=period,
        source_accession_number=f"0000000001-26-0000{period[5:7]}",
        source_section="infoTable[0]",
    )


def _pre(meeting: MeetingBundle, agenda_id: str) -> Any:
    agenda = next(a for a in meeting.agendas if a.agenda_id == agenda_id)
    return RuleEngine().evaluate_pre_tier(meeting, agenda, run_quality_gate(meeting))


# --- 지지율 (8-K 5.07) -------------------------------------------------------


def test_prior_support_uses_latest_result_before_meeting_and_counts_abstentions() -> None:
    old = _sop_result(900, 100, 0, "2024-05-10", "0000000002-24-000001")
    prev = _sop_result(760, 200, 40, "2025-05-14", "0000000002-25-000001")
    same_day = _sop_result(10, 990, 0, "2026-05-13", "0000000002-26-000001")  # 올해 결과는 제외
    got = prior_say_on_pay_support([old, prev, same_day], before="2026-05-13")
    assert got is not None
    assert got.support_pct == 76.0  # 760 / (760+200+40), 기권 포함 (docs/decisions.md)
    assert got.source_accession_number == "0000000002-25-000001"
    assert got.source_section == "Item 5.07 table[1]"
    excl = prior_say_on_pay_support([prev], before="2026-05-13", include_abstentions=False)
    assert excl is not None and excl.support_pct == 79.17
    assert prior_say_on_pay_support([same_day], before="2026-05-13") is None
    # 18개월보다 오래된 결과는 '전년' 지지율로 쓰지 않는다 (3년 주기 Say-on-Pay 등)
    assert prior_say_on_pay_support([old], before="2026-05-13") is None


def test_prior_support_ignores_other_company_results() -> None:
    other = _sop_result(100, 900, 0, "2025-06-01", "0000000003-25-000001", cik="0000009999")
    mine = _sop_result(900, 100, 0, "2025-05-14", "0000000002-25-000001")
    meeting, report = connect_pretier_inputs(_meeting(SOP), vote_results=[other, mine])
    assert meeting.agendas[0].prior_year_support_pct == 90.0
    assert report.prior_support["AG-SOP"].source_accession_number == "0000000002-25-000001"
    only_other, report2 = connect_pretier_inputs(_meeting(SOP), vote_results=[other])
    assert only_other.agendas[0].prior_year_support_pct is None and report2.warnings


def test_non_iso_meeting_date_warns_instead_of_crashing() -> None:
    holdings = [_holding("00000AA11", 13.0, "2025-12-31")]
    meeting, report = connect_pretier_inputs(
        _meeting(SOP, date="May 13, 2026"), holdings=holdings, submissions=SUBMISSIONS
    )
    assert any("YYYY-MM-DD" in w for w in report.warnings)
    assert report.exposure is not None and report.exposure.lag_days is None
    assert meeting.kic_holding_weight_bps == 13.0 and meeting.is_proxy_contest


def test_support_below_70_from_real_parser_output_forces_tier1() -> None:
    results = parse_item_507(HTML_507, cik=CIK, accession_number="0000000002-25-000003")
    meeting, report = connect_pretier_inputs(_meeting(SOP), vote_results=results)
    agenda = meeting.agendas[0]
    assert agenda.prior_year_support_pct == 67.71
    src = agenda.extracted_facts["prior_year_support_source"]
    assert src["accession_number"] == "0000000002-25-000003"
    assert src["section"] == "Item 5.07 table[1]"
    pre = _pre(meeting, "AG-SOP")
    assert pre.pre_tier == Tier.TIER_1 and "RISK-002" in pre.triggered_rule_ids
    assert report.prior_support["AG-SOP"].support_pct == 67.71


def test_support_70_to_80_gives_at_least_tier2() -> None:
    res = [_sop_result(760, 200, 40, "2025-05-14", "0000000002-25-000001")]
    meeting, _ = connect_pretier_inputs(_meeting(SOP), vote_results=res)
    pre = _pre(meeting, "AG-SOP")
    assert pre.pre_tier == Tier.TIER_2 and "RISK-003" in pre.triggered_rule_ids


def test_existing_support_value_is_not_overwritten() -> None:
    sop = SOP.model_copy(update={"prior_year_support_pct": 65.0})
    res = [_sop_result(900, 100, 0, "2025-05-14", "0000000002-25-000001")]
    meeting, report = connect_pretier_inputs(_meeting(sop), vote_results=res)
    assert meeting.agendas[0].prior_year_support_pct == 65.0
    assert report.warnings  # 원문 값과 다르면 경고로 남긴다


# --- 위임장 경쟁 (DEFC14A 등) ---------------------------------------------------


SUBMISSIONS = {
    "cik": "2222",
    "filings": {
        "recent": {
            "form": ["DFAN14A", "DEF 14A", "DEFC14A", "PREC14A", "8-K"],
            "accessionNumber": [
                "0000000009-26-000001",
                "0000000002-26-000002",
                "0000000002-24-000003",
                "0000000002-26-000004",
                "0000000002-26-000005",
            ],
            "filingDate": ["2026-04-20", "2026-04-01", "2024-04-01", "2026-03-15", "2026-03-01"],
            "primaryDocument": ["a.htm", "b.htm", "c.htm", "d.htm", "e.htm"],
        }
    },
}


def test_proxy_contest_filings_within_window() -> None:
    found = proxy_contest_filings(SUBMISSIONS, since="2025-05-13", until="2026-05-13")
    assert found == [
        "DFAN14A 0000000009-26-000001 (2026-04-20)",
        "PREC14A 0000000002-26-000004 (2026-03-15)",
    ]  # 2024년 DEFC14A는 기간 밖
    assert proxy_contest_filings({"cik": "1", "filings": {"recent": {}}}, since="2025-01-01") == []


def test_proxy_contest_forces_tier1_and_never_clears_flag() -> None:
    meeting, report = connect_pretier_inputs(_meeting(SOP), submissions=SUBMISSIONS)
    assert meeting.is_proxy_contest and len(report.contest_filings) == 2
    pre = _pre(meeting, "AG-SOP")
    assert pre.pre_tier == Tier.TIER_1 and "RISK-001" in pre.triggered_rule_ids
    already = _meeting(SOP).model_copy(update={"is_proxy_contest": True})
    quiet = {"cik": "2222", "filings": {"recent": {}}}
    assert connect_pretier_inputs(already, submissions=quiet)[0].is_proxy_contest


# --- 보유 비중 (13F) -------------------------------------------------------------


def test_exposure_sums_share_classes_from_latest_report_public_by_meeting() -> None:
    holdings = [
        _holding("00000AA11", 9.0, "2025-12-31"),
        _holding("00000AA22", 4.0, "2025-12-31", cik=None),  # CIK 매핑 없는 다른 주식 종류
        _holding("00000AA11", 30.0, "2025-09-30"),
        # 기준일 + 45일(2026-05-15)이 주총일 뒤 → 주총 때 공시 보장 안 됨, 제외
        _holding("00000AA11", 50.0, "2026-03-31"),
        _holding("99999ZZ99", 80.0, "2025-12-31", cik="0000009999"),
    ]
    exp = kic_exposure(holdings, cik=CIK, cusips=["00000aa22"], as_of="2026-05-13")
    assert exp is not None
    assert exp.weight_bps == 13.0 and exp.report_period == "2025-12-31"
    assert exp.lag_days == 133
    assert exp.sources == ["0000000001-26-000012 infoTable[0]"] * 2
    assert kic_exposure(holdings, cik="0000000001", as_of="2026-05-13") is None
    # 주총일이 기준일 + 45일 이후면 2026-03-31 보고서를 쓴다
    later = kic_exposure(holdings, cik=CIK, as_of="2026-05-15")
    assert later is not None and later.report_period == "2026-03-31"


def test_borderline_exposure_escalates_say_on_pay_to_tier2() -> None:
    holdings = [_holding("00000AA11", 13.0, "2025-12-31")]
    meeting, report = connect_pretier_inputs(_meeting(SOP), holdings=holdings)
    assert meeting.kic_holding_weight_bps == 13.0
    assert report.exposure is not None
    pre = _pre(meeting, "AG-SOP")
    assert pre.pre_tier == Tier.TIER_2 and "RISK-004" in pre.triggered_rule_ids


# --- 이사 규칙 (#14 추출 결과) ----------------------------------------------------


class _Rec:
    def __init__(self, facts: dict[str, Any]) -> None:
        self._facts = facts

    def to_extracted_facts(self) -> dict[str, Any]:
        return dict(self._facts)


class _Roster:
    def __init__(self, recs: dict[str, _Rec]) -> None:
        self.recs = recs

    def get(self, name: str) -> _Rec | None:
        return self.recs.get(name)


def test_director_violations_recorded_with_sources() -> None:
    rec = _Rec(
        {
            "director_name": "Jane Q. Roe",
            "outside_boards": 5,
            "attendance_pct": 60.0,
            "fact_sources": {
                "outside_boards": {"doc_id": "P-DIR", "section": "Directors"},
                "attendance_pct": {"doc_id": "P-DIR-TABLE-1", "section": "Attendance"},
            },
        }
    )
    meeting, report = connect_pretier_inputs(_meeting(DIR), directors=_Roster({"Jane Q. Roe": rec}))
    agenda = meeting.agendas[0]
    assert agenda.extracted_facts["outside_boards"] == 5
    assert agenda.source_doc_ids == ["P-PROP-1", "P-DIR", "P-DIR-TABLE-1"]
    assert report.directors_matched == ["AG-DIR"]
    pre = _pre(meeting, "AG-DIR")
    assert pre.pre_tier == Tier.TIER_2
    assert {"L1-DIR-02", "L1-DIR-03", "L3-DIR-01", "L3-DIR-02"} <= set(pre.triggered_rule_ids)


def test_existing_director_facts_are_kept_and_conflicts_warned() -> None:
    existing = {"attendance_pct": 60.0, "fact_sources": {"attendance_pct": {"doc_id": "P-DIR"}}}
    dir_ = DIR.model_copy(update={"extracted_facts": existing})
    rec = _Rec(
        {
            "attendance_pct": 95.0,
            "outside_boards": 2,
            "fact_sources": {
                "attendance_pct": {"doc_id": "P-DIR-TABLE-1"},
                "outside_boards": {"doc_id": "P-DIR"},
            },
        }
    )
    meeting, report = connect_pretier_inputs(
        _meeting(dir_), directors=_Roster({"Jane Q. Roe": rec})
    )
    facts = meeting.agendas[0].extracted_facts
    assert facts["attendance_pct"] == 60.0 and facts["outside_boards"] == 2
    assert facts["fact_sources"]["attendance_pct"] == {"doc_id": "P-DIR"}
    assert meeting.agendas[0].source_doc_ids == ["P-PROP-1", "P-DIR"]
    assert any("attendance_pct" in w for w in report.warnings)


def test_unmatched_director_is_warned_not_invented() -> None:
    meeting, report = connect_pretier_inputs(_meeting(DIR), directors=_Roster({}))
    assert meeting.agendas[0].extracted_facts == {}
    assert report.directors_matched == [] and "AG-DIR" in report.warnings[0]


# --- 품질 게이트 실패 (#15) ---------------------------------------------------------


def test_gate_failure_still_forces_tier1_after_connection() -> None:
    broken = SOP.model_copy(update={"source_doc_ids": ["P-MISSING"]})
    res = [_sop_result(950, 50, 0, "2025-05-14", "0000000002-25-000001")]
    meeting, _ = connect_pretier_inputs(_meeting(broken), vote_results=res)
    pre = _pre(meeting, "AG-SOP")
    assert pre.pre_tier == Tier.TIER_1 and "GATE-001" in pre.triggered_rule_ids


def test_no_inputs_returns_unchanged_meeting() -> None:
    base = _meeting(SOP, DIR)
    meeting, report = connect_pretier_inputs(base)
    assert meeting == base and report.warnings == []


def test_missing_meeting_date_uses_filing_date_so_this_years_result_does_not_leak() -> None:
    """#150: 주총일을 못 읽으면 위임장 접수일 이전 자료만 쓴다 (올해 표결 결과·주총 뒤 13F 제외)."""
    prev = _sop_result(660, 340, 0, "2025-05-14", "0000000002-25-000001")
    this_year = _sop_result(950, 50, 0, "2026-05-13", "0000000002-26-000001")
    holdings = [_holding("00000AA11", 5.0, "2025-12-31"), _holding("00000AA11", 40.0, "2026-03-31")]
    undated = _meeting(SOP, date="")
    meeting, _ = connect_pretier_inputs(
        undated, vote_results=[prev, this_year], holdings=holdings, as_of_fallback="2026-04-01"
    )
    assert meeting.agendas[0].prior_year_support_pct == 66.0
    assert meeting.kic_holding_weight_bps == 5.0
    # 주총일을 읽었으면 그 날짜가 우선이다
    dated, _ = connect_pretier_inputs(
        _meeting(SOP), vote_results=[prev, this_year], as_of_fallback="2025-01-01"
    )
    assert dated.agendas[0].prior_year_support_pct == 66.0
