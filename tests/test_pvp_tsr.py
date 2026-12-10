"""이슈 #133: Inline XBRL PvP TSR → company_tsr_pct·peer_median_tsr_pct, L2-COMP-01 발동 (합성 fixture)."""

from pathlib import Path

from kic_proxy_agent.engine.quality_gate import QualityGateResult
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.ingest.comp_extract import enrich_say_on_pay, extract_sct, pvp_tsr
from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.schemas import AgendaItem, AgendaType, MeetingBundle, Tier, VoteChoice

FULL = (Path(__file__).parent / "fixtures" / "def14a_sct_full.htm").read_text(encoding="utf-8")

_CTX = """<xbrli:context id="fy23"><xbrli:period><xbrli:startDate>2023-01-01</xbrli:startDate>
<xbrli:endDate>2023-12-31</xbrli:endDate></xbrli:period></xbrli:context>
<xbrli:context id="fy25_peo"><xbrli:entity><xbrli:segment>
<xbrldi:explicitMember dimension="ecd:IndividualAxis">x:JaneRoeMember</xbrldi:explicitMember>
</xbrli:segment></xbrli:entity><xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate>
<xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period></xbrli:context>
</ix:resources>"""


def _tsr(tag: str, ctx: str, val: str) -> str:
    return f'<td><ix:nonFraction name="ecd:{tag}" contextRef="{ctx}" unitRef="usd" decimals="2">{val}</ix:nonFraction></td>'


def _html(rows: str, *, jump: bool = False) -> bytes:
    html = FULL.replace("</ix:resources>", _CTX).replace(
        "</body>", f"<p><b>TSR</b></p><table>{rows}</table></body>"
    )
    if jump:  # 2024 PEO Total 9,000,000 → 5,000,000 (구성 합계 유지) → YoY +116%
        html = html.replace(
            "<td>950,000</td><td>&#8212;</td><td>5,000,000</td><td>1,000,000</td>",
            "<td>950,000</td><td>&#8212;</td><td>1,000,000</td><td>1,000,000</td>",
        ).replace("<td>9,000,000</td></tr>", "<td>5,000,000</td></tr>")
    return html.encode()


BOTH = (
    "<tr><td>2025</td>"
    + _tsr("TotalShareholderRtnAmt", "fy25", "120.50")
    + _tsr("PeerGroupTotalShareholderRtnAmt", "fy25", "135.25")
    + _tsr("TotalShareholderRtnAmt", "fy25_peo", "999")  # 차원 있는 사실은 무시
    + "</tr><tr><td>2024</td>"
    + _tsr("TotalShareholderRtnAmt", "fy24", "90.00")
    + _tsr("PeerGroupTotalShareholderRtnAmt", "fy24", "110.00")
    + "</tr>"
)


def _say_on_pay() -> AgendaItem:
    return AgendaItem(
        agenda_id="PROP-2",
        proposal_number="2",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        source_doc_ids=["SEC-PROP-2"],
    )


def test_tsr_from_non_dimensional_pvp_facts_for_peo_pay_year() -> None:
    parsed = parse_def14a(_html(BOTH))
    out = enrich_say_on_pay(_say_on_pay(), parsed, extract_sct(parsed))
    f = out.extracted_facts
    assert f["ceo_pay_yoy_pct"] == 20.0
    assert f["company_tsr_pct"] == 20.5 and f["peer_median_tsr_pct"] == 35.25
    src = {s["tag"]: s for s in f["tsr_sources"]}
    co = src["ecd:TotalShareholderRtnAmt"]
    assert co["context_ref"] == "fy25" and co["end_date"] == "2025-12-31"
    assert co["fiscal_year"] == 2025 and co["raw_value"] == 120.5
    assert co["doc_id"] and co["section"]
    assert src["ecd:PeerGroupTotalShareholderRtnAmt"]["raw_value"] == 135.25


def test_tsr_year_falls_back_to_latest_year_with_both_tags() -> None:
    parsed = parse_def14a(_html(BOTH))
    assert pvp_tsr(parsed, year=2030)["company_tsr_pct"] == 20.5
    assert pvp_tsr(parsed, year=None)["peer_median_tsr_pct"] == 35.25
    got = pvp_tsr(parsed, year=2024)
    assert got["company_tsr_pct"] == -10.0 and got["peer_median_tsr_pct"] == 10.0


def test_missing_peer_tsr_sets_nothing() -> None:
    rows = "<tr><td>2025</td>" + _tsr("TotalShareholderRtnAmt", "fy25", "120.50") + "</tr>"
    parsed = parse_def14a(_html(rows))
    assert pvp_tsr(parsed, year=2025) == {}
    f = enrich_say_on_pay(_say_on_pay(), parsed, extract_sct(parsed)).extracted_facts
    assert f.get("company_tsr_pct") is None and f.get("peer_median_tsr_pct") is None


def test_no_xbrl_sets_nothing() -> None:
    parsed = parse_def14a(b"<html><body><p>no xbrl</p></body></html>")
    assert pvp_tsr(parsed, year=2025) == {}


def _pre(agenda: AgendaItem):
    bundle = MeetingBundle(
        meeting_id="MTG-T",
        cik="0000000001",
        company_name="합성 회사",
        ticker="SYN",
        meeting_date="2026-05-14",
        filing_url="https://www.sec.gov/x",
        filing_hash="h",
        collected_at="2026-04-01T00:00:00+00:00",
        documents=[],
        agendas=[agenda],
    )
    return RuleEngine().evaluate_pre_tier(bundle, agenda, QualityGateResult(passed=True))


def test_l2_comp_01_fires_on_pay_jump_and_tsr_below_peer() -> None:
    parsed = parse_def14a(_html(BOTH, jump=True))
    out = enrich_say_on_pay(_say_on_pay(), parsed, extract_sct(parsed))
    assert out.extracted_facts["ceo_pay_yoy_pct"] == 116.0
    pre = _pre(out)
    assert "L2-COMP-01" in pre.triggered_rule_ids
    # #150 결정 3: Tier를 올리지 않는 조사 힌트 (조사 예산은 Tier 2)
    assert pre.pre_tier == Tier.TIER_3 and "L2-COMP-01" in pre.triggered_red_flags
    assert any("조사 힌트" in r for r in pre.reasons)


def test_l2_comp_01_not_fired_when_tsr_above_peer() -> None:
    rows = (
        "<tr><td>2025</td>"
        + _tsr("TotalShareholderRtnAmt", "fy25", "150")
        + _tsr("PeerGroupTotalShareholderRtnAmt", "fy25", "120")
        + "</tr>"
    )
    parsed = parse_def14a(_html(rows, jump=True))
    pre = _pre(enrich_say_on_pay(_say_on_pay(), parsed, extract_sct(parsed)))
    assert "L2-COMP-01" not in pre.triggered_rule_ids


def test_b1_against_from_hint_only_rule_is_at_least_tier2(monkeypatch) -> None:
    """#150 리뷰: L2-COMP-01만 켜진 보수안 — B1은 반대인데 사전 Tier는 3 → B1 Tier는 최소 2."""
    from kic_proxy_agent.engine import baselines
    from kic_proxy_agent.engine.baselines import predict_b1
    from kic_proxy_agent.schemas import QualityGateResult

    # 원문 청크 없는 합성 bundle이라 게이트를 통과시켜 규칙 효과만 본다
    monkeypatch.setattr(baselines, "run_quality_gate", lambda _m: QualityGateResult(passed=True))

    parsed = parse_def14a(_html(BOTH, jump=True))
    agenda = enrich_say_on_pay(_say_on_pay(), parsed, extract_sct(parsed))
    bundle = MeetingBundle(
        meeting_id="MTG-T",
        cik="0000000001",
        company_name="합성 회사",
        ticker="SYN",
        meeting_date="2026-05-14",
        filing_url="https://www.sec.gov/x",
        filing_hash="h",
        collected_at="2026-04-01T00:00:00+00:00",
        documents=[],
        agendas=[agenda],
    )
    pred = predict_b1([bundle])[0]
    assert "L2-COMP-01" in pred.rule_ids and pred.vote == VoteChoice.AGAINST
    assert pred.tier == Tier.TIER_2
