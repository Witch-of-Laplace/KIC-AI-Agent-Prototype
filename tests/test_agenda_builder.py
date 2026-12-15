"""이슈 #16: DEF 14A 안건 생성 → provider → RuleEngine 사전 Tier (합성 fixture, SEC 접속 없음)."""

import json
from pathlib import Path

import pytest

from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.ingest.agenda_builder import auditor_name, build_agendas
from kic_proxy_agent.ingest.comp_extract import extract_sct
from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.ingest.director_extract import extract_directors
from kic_proxy_agent.ingest.edgar_client import HttpResponse
from kic_proxy_agent.ingest.edgar_filings import SUBMISSIONS_BASE, archive_url
from kic_proxy_agent.ingest.vote_results import parse_item_507
from kic_proxy_agent.schemas import (
    AgendaType,
    HoldingRecord,
    MeetingBundle,
    MeetingVoteResult,
    Tier,
    VoteChoice,
)
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider, SampleSecProvider
from tests.edgar_fakes import FakeTransport, make_client
from tests.test_edgar_filings import CIK, _routes

FIX = Path(__file__).parent / "fixtures"
# 기존 fixture 재사용: 이사(#14) + SCT·PVP XBRL(#13·#15) + 감사인·기타 안건(#16)
HTML = "".join(
    (FIX / n).read_text(encoding="utf-8")
    for n in ("def14a_directors.htm", "def14a_sct_full.htm", "def14a_proposals.htm")
)
HTML_507 = (FIX / "8k_item507.htm").read_text(encoding="utf-8")
DEF14A_URL = archive_url(CIK, "0000000003-26-000003", "def14a.htm")
XBRL_25 = '<ix:nonFraction name="ecd:PeoTotalCompAmt" contextRef="fy25" unitRef="usd" decimals="0">'


def _built():
    parsed = parse_def14a(HTML)
    return build_agendas(parsed, directors=extract_directors(parsed), comp=extract_sct(parsed))


def _by(agendas, pn: str):
    return next(a for a in agendas if a.proposal_number == pn)


def test_builds_one_agenda_per_proposal_with_directors_per_nominee() -> None:
    res = _built()
    got = [(a.agenda_id, a.proposal_number, a.agenda_type) for a in res.agendas]
    assert [g[1] for g in got] == ["1A", "1B", "1C", "1D", "2", "3", "4", "5", "6", "7"]
    assert [g[0] for g in got][:2] == ["AG-01", "AG-02"]
    kinds = {pn: (t, _by(res.agendas, pn).extracted_facts["proposal_kind"]) for _, pn, t in got}
    assert kinds["1A"] == (AgendaType.DIRECTOR_ELECTION, "director_election")
    assert kinds["2"] == (AgendaType.SAY_ON_PAY, "say_on_pay")
    assert kinds["3"] == (AgendaType.AUDITOR_RATIFICATION, "auditor_ratification")
    assert kinds["4"] == (AgendaType.OTHER, "say_on_frequency")
    assert kinds["5"] == (AgendaType.OTHER, "equity_plan")
    assert kinds["6"] == (AgendaType.SHAREHOLDER_PROPOSAL, "shareholder_proposal")
    assert kinds["7"] == (AgendaType.OTHER, "unclassified")
    assert any("Proposal 7" in w and "분류 실패" in w for w in res.warnings)


def test_board_recommendation_sentences_with_source() -> None:
    res = _built()
    sh = _by(res.agendas, "6")
    assert sh.management_rec is VoteChoice.AGAINST
    rec = sh.extracted_facts["board_recommendation"]
    assert rec["vote"] == "against" and rec["doc_id"] == "SEC-PROP-6"
    assert "recommends" in rec["sentence"]
    assert _by(res.agendas, "1C").management_rec is VoteChoice.FOR
    # 빈도 안건 권고(ONE YEAR)는 FOR/AGAINST가 아니므로 문장만 남기고 경고
    freq = _by(res.agendas, "4").extracted_facts["board_recommendation"]
    assert freq["vote"] is None and "ONE YEAR" in freq["sentence"]
    assert any("Proposal 4" in w and "권고" in w for w in res.warnings)
    assert _by(res.agendas, "7").extracted_facts["board_recommendation"] is None


def test_missing_board_rec_leaves_management_rec_unset_for_b0() -> None:
    from kic_proxy_agent.engine.baselines import predict_b0

    res = _built()
    for pn in ("4", "7"):  # 빈도 권고(ONE YEAR)·권고 문장 없음 → 원문에 FOR/AGAINST 없음
        assert _by(res.agendas, pn).management_rec is None
    assert _by(res.agendas, "6").management_rec is not None
    m = MeetingBundle.model_construct(meeting_id="M", agendas=res.agendas)
    b0 = {p.agenda_id: p.vote for p in predict_b0([m])}
    assert b0[_by(res.agendas, "4").agenda_id] is None
    assert b0[_by(res.agendas, "7").agenda_id] is None
    assert b0[_by(res.agendas, "6").agenda_id] is VoteChoice.AGAINST


def test_declassify_charter_amendment_not_director_election() -> None:
    extra = (
        "<p><b>PROPOSAL 8 &#8212; AMENDMENT TO THE CERTIFICATE OF INCORPORATION TO PROVIDE FOR"
        " THE ANNUAL ELECTION OF DIRECTORS</b></p>"
        "<p>The Board recommends a vote FOR this proposal.</p></body></html>"
    )
    parsed = parse_def14a(HTML.rsplit("</body></html>", 1)[0] + extra)
    res = build_agendas(parsed, directors=extract_directors(parsed), comp=extract_sct(parsed))
    p8 = _by(res.agendas, "8")
    assert p8.agenda_type is AgendaType.CHARTER_AMENDMENT
    assert p8.extracted_facts["proposal_kind"] == "charter_amendment"
    pns = [a.proposal_number for a in res.agendas]
    assert pns[:4] == ["1A", "1B", "1C", "1D"]  # 진짜 Proposal 1의 후보별 분리 유지


def test_director_agendas_carry_extracted_facts_and_sources() -> None:
    res = _built()
    smith = _by(res.agendas, "1B")
    assert smith.title == "Election of Director: John Smith, Jr."
    f = smith.extracted_facts
    assert f["outside_boards"] == 5 and f["attendance_pct"] == 62.5
    assert f["fact_sources"]["outside_boards"]["doc_id"] == "SEC-PROP-1-TABLE-1"
    assert smith.source_doc_ids[:2] == ["SEC-PROP-1", "SEC-PROP-1-TABLE-1"]
    assert _by(res.agendas, "1A").extracted_facts["is_comp_committee_chair"] is True


def test_say_on_pay_enriched_and_auditor_fee_ratio_from_table() -> None:
    res = _built()
    sop = _by(res.agendas, "2")
    assert sop.extracted_facts["sct"]["confidence"] == "high"
    assert sop.detected_red_flags  # CDA·SCT 각주의 일회성 보상 문구
    aud = _by(res.agendas, "3").extracted_facts
    assert (aud["audit_fees_usd"], aud["non_audit_fees_usd"]) == (4_000_000, 1_000_000)
    assert aud["non_audit_fee_ratio"] == 0.2 and aud["fee_year"] == 2025
    assert aud["auditor_name"] == "Synth & Co. LLP"
    assert aud["fact_sources"]["non_audit_fee_ratio"]["doc_id"] == "SEC-AUDIT-FEES-TABLE-1"
    assert _by(res.agendas, "3").source_doc_ids == ["SEC-PROP-3", "SEC-AUDIT-FEES-TABLE-1"]


def test_auditor_without_fee_table_has_no_ratio() -> None:
    html = HTML.split("<p><b>Fees Paid")[0] + "</body></html>"
    parsed = parse_def14a(html)
    aud = next(
        a for a in build_agendas(parsed).agendas if a.agenda_type is AgendaType.AUDITOR_RATIFICATION
    )
    assert "non_audit_fee_ratio" not in aud.extracted_facts
    assert RuleEngine().non_audit_fee_ratio(aud) is None


def test_auditor_name_stops_at_lowercase_word() -> None:
    assert auditor_name("We ratify the appointment of Ernst & Young LLP for 2026.") == (
        "Ernst & Young LLP"
    )
    assert auditor_name("no firm named here") is None


def test_no_proposal_sections_warns_and_returns_nothing() -> None:
    res = build_agendas(parse_def14a("<p><b>Letter to Shareholders</b></p><p>Hello.</p>"))
    assert res.agendas == [] and res.warnings


# --- provider → RuleEngine ------------------------------------------------------


def _provider(tmp_path: Path, body: str = HTML, extra_forms=(), **kw) -> EdgarSecProvider:
    routes = _routes(CIK, "TEST CORP")
    sub_url = f"{SUBMISSIONS_BASE}CIK{int(CIK):010d}.json"
    sub = json.loads(routes[sub_url][0].body)
    for form, acc, filed in extra_forms:
        recent = sub["filings"]["recent"]
        recent["form"].append(form)
        recent["accessionNumber"].append(acc)
        recent["filingDate"].append(filed)
        recent["primaryDocument"].append("x.htm")
    routes[sub_url] = [HttpResponse(200, json.dumps(sub).encode())]
    routes[DEF14A_URL] = [HttpResponse(200, body.encode())]
    return EdgarSecProvider(make_client(tmp_path, FakeTransport(routes)), **kw)


def _tiers(bundle: MeetingBundle) -> dict[str, tuple[Tier, list[str]]]:
    gate = run_quality_gate(bundle)
    engine = RuleEngine()
    out = {}
    for a in bundle.agendas:
        pre = engine.evaluate_pre_tier(bundle, a, gate)
        out[a.proposal_number] = (pre.pre_tier, pre.triggered_rule_ids)
    return out


def test_fetch_meeting_fills_agendas_and_runs_pre_tier(tmp_path: Path) -> None:
    provider = _provider(tmp_path)
    bundle = provider.fetch_meeting(CIK)
    assert bundle.meeting_date == "2026-05-14" and len(bundle.agendas) == 10
    doc_ids = {d.doc_id for d in bundle.documents}
    assert all(set(a.source_doc_ids) <= doc_ids for a in bundle.agendas)
    assert not bundle.is_proxy_contest and bundle.kic_holding_weight_bps == 0.0
    assert provider.agenda_warnings[bundle.meeting_id]
    tiers = _tiers(bundle)
    assert run_quality_gate(bundle).passed
    # 이사 규칙 위반 기록: John Smith 겸직 5곳 > 4 · 출석 62.5% < 75%
    tier, rules = tiers["1B"]
    assert tier == Tier.TIER_2
    assert {"L1-DIR-02", "L3-DIR-02", "L1-DIR-03", "L3-DIR-01"} <= set(rules)
    assert tiers["3"] == (Tier.TIER_3, ["L3-AUD-01"])
    assert tiers["6"][0] == Tier.TIER_2  # 주주제안 최소 Tier 2
    assert provider.bundles[bundle.meeting_id] is bundle


def test_prior_support_below_70_via_provider_forces_tier1(tmp_path: Path) -> None:
    results = parse_item_507(HTML_507, cik=CIK, accession_number="0000000002-25-000003")
    bundle = _provider(tmp_path, vote_results=results).fetch_meeting(CIK)
    sop = next(a for a in bundle.agendas if a.agenda_type is AgendaType.SAY_ON_PAY)
    assert sop.prior_year_support_pct == 67.71
    tier, rules = _tiers(bundle)["2"]
    assert tier == Tier.TIER_1 and "RISK-002" in rules


@pytest.mark.parametrize(("for_", "expected"), [(760, Tier.TIER_2), (950, None)])
def test_prior_support_70_to_80_via_provider_gives_tier2(
    tmp_path: Path, for_: int, expected: Tier | None
) -> None:
    res = MeetingVoteResult(
        cik=CIK,
        meeting_date="2025-05-14",
        agenda_type=AgendaType.SAY_ON_PAY,
        proposal_desc="Say on pay",
        votes_for=for_,
        votes_against=1000 - for_ - 40,
        abstentions=40,
        source_accession_number="0000000002-25-000001",
        source_section="Item 5.07 table[1]",
    )
    tier, rules = _tiers(_provider(tmp_path, vote_results=[res]).fetch_meeting(CIK))["2"]
    if expected is not None:
        assert tier == expected and "RISK-003" in rules
    else:
        assert "RISK-003" not in rules and "RISK-002" not in rules


def test_proxy_contest_in_submissions_forces_all_tier1(tmp_path: Path) -> None:
    contest = [("DEFC14A", "0000000009-26-000009", "2026-03-20")]
    provider = _provider(tmp_path, extra_forms=contest)
    bundle = provider.fetch_meeting(CIK)
    assert bundle.is_proxy_contest
    assert provider.pretier_reports[bundle.meeting_id].contest_filings
    assert all(t == Tier.TIER_1 and "RISK-001" in r for t, r in _tiers(bundle).values())


def test_xbrl_mismatch_gate_failure_forces_say_on_pay_tier1(tmp_path: Path) -> None:
    body = HTML.replace(f"{XBRL_25}10,800,000", f"{XBRL_25}10,700,000")
    bundle = _provider(tmp_path, body=body).fetch_meeting(CIK)
    assert bundle.xbrl_reconciliation.status == "mismatch"
    tier, rules = _tiers(bundle)["2"]
    assert tier == Tier.TIER_1 and "GATE-001" in rules


def test_injected_13f_holdings_raise_exposure(tmp_path: Path) -> None:
    h = HoldingRecord(
        cusip="123456789",
        issuer_name="TEST CORP",
        cik=f"{int(CIK):010d}",
        value_usd_thousands=1000,
        weight_bps=16.0,
        report_period="2025-12-31",
        source_accession_number="0000000001-26-000001",
        source_section="infoTable[1]",
    )
    provider = _provider(tmp_path, holdings=[h])
    bundle = provider.fetch_meeting(CIK)
    assert bundle.kic_holding_weight_bps == 16.0
    exp = provider.pretier_reports[bundle.meeting_id].exposure
    assert exp is not None and exp.sources == ["0000000001-26-000001 infoTable[1]"]


def test_sample_provider_path_unchanged() -> None:
    bundle = SampleSecProvider().fetch_meeting("acorp")
    assert [a.agenda_id for a in bundle.agendas] == ["AG-01", "AG-02", "AG-03", "AG-04"]


def test_empty_proposal_head_attaches_body_sub_sections_stopping_before_cda() -> None:
    """AMZN형: SEC-PROP-n 본문이 0자이면 직후 제안·반대 하위 섹션을 source_doc_ids에 붙이되 CDA는 제외한다."""
    html = """<html><body>
    <p><b>ITEM 4 — SHAREHOLDER PROPOSAL REGARDING INDEPENDENT BOARD CHAIR</b></p>
    <table><tr><td>RECOMMENDATION OF THE BOARD OF DIRECTORS ON ITEM 4</td></tr></table>
    <p><b>Beginning of Shareholder Proposal and Statement of Support</b></p>
    <p>Shareholders request that the Board of Directors adopt an independent board chair policy.
    The proponent submitted this shareholder proposal under Rule 14a-8.</p>
    <p><b>End of Shareholder Proposal and Statement of Support</b></p>
    <p>The Board of Directors recommends a vote AGAINST this proposal because our lead
    independent director provides strong oversight.</p>
    <p><b>Compensation Discussion and Analysis</b></p>
    <p>Our executive compensation program links pay with long-term shareholder performance.</p>
    </body></html>"""
    parsed = parse_def14a(html)
    built = build_agendas(parsed)
    assert len(built.agendas) == 1
    ag = built.agendas[0]
    assert ag.agenda_type is AgendaType.SHAREHOLDER_PROPOSAL
    assert ag.source_doc_ids[0] == "SEC-PROP-4"
    assert len(ag.source_doc_ids) >= 3
    by_id = {s.doc_id: s for s in parsed.sections}
    joined = "\n".join(by_id[did].text for did in ag.source_doc_ids if did in by_id)
    assert "independent board chair policy" in joined
    assert "strong oversight" in joined
    assert "SEC-CDA" not in ag.source_doc_ids


def test_empty_proposal_head_stops_before_unrelated_sections() -> None:
    """머리 본문이 0자인 안건에 임원·주주 현황처럼 안건과 무관한 절이 붙지 않는다."""
    html = """<html><body>
    <p><b>PROPOSAL 3 — RATIFICATION OF THE APPOINTMENT OF INDEPENDENT AUDITORS</b></p>
    <p><b>Audit Committee Report</b></p>
    <p>The Audit Committee recommends ratification of the appointment of the independent auditor.</p>
    <p><b>Directors and Officers</b></p>
    <p>The following table lists our executive officers and their ages as of the record date.</p>
    <p><b>Principal Stockholders</b></p>
    <p>The following table lists holders of more than five percent of our common stock.</p>
    </body></html>"""
    parsed = parse_def14a(html)
    ag = build_agendas(parsed).agendas[0]
    assert ag.agenda_type is AgendaType.AUDITOR_RATIFICATION
    by_id = {s.doc_id: s for s in parsed.sections}
    joined = "\n".join(by_id[did].text for did in ag.source_doc_ids if did in by_id)
    assert "recommends ratification" in joined
    assert "executive officers and their ages" not in joined
    assert "five percent" not in joined
