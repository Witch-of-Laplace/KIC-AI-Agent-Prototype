"""이슈 #85: 같은 회계연도에 PEO가 둘인 회사(AMZN·SNOW)의 SCT↔XBRL PEO별 대조 (실원문 발췌).

- SNOW FY2025: Ramaswamy·Slootman 둘 다 ecd:IndividualAxis 멤버 사실이 있다 → 둘 다 대조.
- AMZN 2025: PeoName은 Jassy·Bezos 둘이지만 PeoTotalCompAmt 멤버 사실은 Jassy뿐(PVP 표 Bezos 'N/A').
- 한 명이라도 값이 다르면 mismatch, 한 명이라도 SCT 행·XBRL 값을 못 찾으면 missing → Tier 1.
"""

from pathlib import Path

from kic_proxy_agent.engine.quality_gate import reconcile_xbrl, run_quality_gate
from kic_proxy_agent.ingest.comp_extract import enrich_say_on_pay, extract_sct
from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.schemas import AgendaItem, AgendaType, MeetingBundle

DIR = Path(__file__).parent / "fixtures" / "real_excerpts"
SCT = "<p><b>Summary Compensation Table</b></p>"
PVP = "<p><b>Pay Versus Performance</b></p>"
SNOW_SLOOTMAN_XBRL = 'contextRef="c-4" decimals="0" name="ecd:PeoTotalCompAmt"'


def _html(name: str) -> str:
    return (DIR / name).read_text(encoding="utf-8")


def _rec(html: str):
    parsed = parse_def14a(html)
    return reconcile_xbrl(parsed, extract_sct(parsed))


def _replace_in_sct(html: str, old: str, new: str) -> str:
    """SCT 표 부분에서만 바꾼다 (XBRL context·PVP는 그대로)."""
    head, rest = html.split(SCT, 1)
    sct, pvp = rest.split(PVP, 1)
    assert old in sct
    return head + SCT + sct.replace(old, new) + PVP + pvp


def _replace_xbrl_value(html: str, marker: str, old: str, new: str) -> str:
    """marker 뒤 첫 ix:nonFraction 값 하나만 바꾼다 (XBRL 쪽 숫자 변형)."""
    i = html.index(marker)
    j = html.index(">", i) + 1
    assert html[j:].startswith(old)
    return html[:j] + new + html[j + len(old) :]


def _gate_tier1(html: str) -> tuple[bool, list[str]]:
    parsed = parse_def14a(html)
    ex = extract_sct(parsed)
    sop = AgendaItem(
        agenda_id="PROP-3",
        proposal_number="3",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        source_doc_ids=[ex.table_doc_id or ""],
    )
    m = MeetingBundle(
        meeting_id="M",
        cik="1",
        company_name="Excerpt",
        ticker="X",
        meeting_date="2026-05-14",
        filing_url="https://www.sec.gov/x",
        filing_hash="h",
        collected_at="t",
        xbrl_reconciliation=reconcile_xbrl(parsed, ex),
        documents=parsed.to_chunks(),
        agendas=[enrich_say_on_pay(sop, parsed, ex)],
    )
    gate = run_quality_gate(m)
    return "PROP-3" in gate.forced_tier1_agenda_ids, gate.reasons


def test_snow_both_peos_reconciled_each_and_matched() -> None:
    rec = _rec(_html("snow_sct_pvp.htm"))
    assert rec.status == "matched", rec.missing_reason
    by = {p.member: p for p in rec.peo_reconciliations}
    assert set(by) == {"snow:SridharRamaswamyMember", "snow:FrankSlootmanMember"}
    assert by["snow:SridharRamaswamyMember"].sct_usd == 101_325_374
    assert by["snow:SridharRamaswamyMember"].xbrl_usd == 101_325_374
    assert (
        by["snow:FrankSlootmanMember"].sct_usd == by["snow:FrankSlootmanMember"].xbrl_usd == 44_339
    )
    assert all(p.year == 2025 and p.status == "matched" for p in rec.peo_reconciliations)
    # PEO가 둘이면 값 하나를 골라 대표로 쓰지 않는다
    assert rec.ceo_total_comp_sct_usd is None and rec.ceo_total_comp_xbrl_usd is None
    tier1, reasons = _gate_tier1(_html("snow_sct_pvp.htm"))
    assert not tier1, reasons


def test_snow_one_peo_xbrl_differs_is_mismatch_and_tier1() -> None:
    """Ramaswamy는 맞아도 Slootman XBRL 값이 다르면 전체 mismatch."""
    html = _replace_xbrl_value(_html("snow_sct_pvp.htm"), SNOW_SLOOTMAN_XBRL, "44,339", "54,339")
    rec = _rec(html)
    assert rec.status == "mismatch"
    by = {p.member: p.status for p in rec.peo_reconciliations}
    assert by == {"snow:SridharRamaswamyMember": "matched", "snow:FrankSlootmanMember": "mismatch"}
    tier1, reasons = _gate_tier1(html)
    assert tier1 and any("mismatch" in r and "Slootman" in r for r in reasons)


def test_snow_peo_row_found_by_value_despite_name_typo() -> None:
    """SCT 이름 칸이 XBRL 이름과 달라도(Slootman→Slootmann) PEO 총보수 값이 그 행 하나와 맞으면
    그 행이 PEO다 (값 기준 대조, #150). 이름은 다른 사람 행을 가리킬 때만 막는다."""
    html = _replace_in_sct(_html("snow_sct_pvp.htm"), "Slootman", "Slootmann")
    rec = _rec(html)
    assert rec.status == "matched"
    assert any("Slootmann" in p.name for p in rec.peo_reconciliations)


def test_snow_one_peo_xbrl_nil_is_missing() -> None:
    """Slootman 2025 XBRL 값이 xsi:nil이면 그 PEO는 대조 불가 → missing."""
    html = _html("snow_sct_pvp.htm")
    i = html.index(SNOW_SLOOTMAN_XBRL)
    start = html.rindex("<ix:nonFraction", 0, i)
    end = html.index("</ix:nonFraction>", i)
    nil = (
        '<ix:nonFraction unitRef="usd" contextRef="c-4" name="ecd:PeoTotalCompAmt" xsi:nil="true">'
    )
    html = html[:start] + nil + html[end:]
    rec = _rec(html)
    assert rec.status == "missing"
    by = {p.member: p for p in rec.peo_reconciliations}
    assert by["snow:FrankSlootmanMember"].status == "missing"
    assert "Slootman" in (rec.missing_reason or "")


def test_amzn_peo_with_member_fact_is_reconciled_bezos_na_not_compared() -> None:
    """AMZN 2025: XBRL PEO 멤버 사실은 Jassy뿐(PVP 표 Bezos N/A) → Jassy 대조로 matched."""
    rec = _rec(_html("amzn_sct_pvp.htm"))
    assert rec.status == "matched", rec.missing_reason
    assert [p.member for p in rec.peo_reconciliations] == ["amzn:JassyMember"]
    assert rec.ceo_total_comp_sct_usd == rec.ceo_total_comp_xbrl_usd == 2_069_861
    assert rec.ceo_cap_xbrl_usd == 13_205_807


def test_amzn_xbrl_differs_is_mismatch() -> None:
    html = _replace_xbrl_value(
        _html("amzn_sct_pvp.htm"), 'contextRef="c1" decimals="0"', "2,069,861", "2,079,861"
    )
    rec = _rec(html)
    assert rec.status == "mismatch"
    tier1, _ = _gate_tier1(html)
    assert tier1


def test_two_peo_rows_without_individual_axis_stay_missing() -> None:
    """멤버 구분 없는 XBRL에서 같은 해 PEO 행이 둘이면 하나를 고르지 않는다."""
    html = _html("snow_sct_pvp.htm")
    while "<xbrli:segment>" in html:
        s = html.index("<xbrli:segment>")
        html = html[:s] + html[html.index("</xbrli:segment>", s) + len("</xbrli:segment>") :]
    # 두 사람 PeoName이 모두 FY2025(c-1) context를 쓰는 변형
    html = html.replace(
        'contextRef="c-3" name="ecd:PeoName"', 'contextRef="c-1" name="ecd:PeoName"'
    )
    extra = (
        '<p><ix:nonNumeric contextRef="c-1" name="ecd:PeoName">Frank Slootman</ix:nonNumeric></p>'
    )
    html = html.replace("</body>", extra + "</body>")
    rec = _rec(html)
    assert rec.status == "missing"
    assert "IndividualAxis 구분 없음" in (rec.missing_reason or "")
    assert rec.peo_reconciliations == []


SNOW_RAMASWAMY_XBRL = 'contextRef="c-3" decimals="0" name="ecd:PeoTotalCompAmt"'


def test_snow_undimensioned_peo_fact_mixed_with_members_is_missing() -> None:
    """리뷰 재현: Ramaswamy context c-3의 segment를 지워 차원 없는 2025 사실(값 1,234)로 만들면
    Slootman 멤버만 대조해 통과시키지 않는다 (origin/main도 이 입력은 missing)."""
    html = _html("snow_sct_pvp.htm")
    s = html.index('<xbrli:context id="c-3">')
    seg = html.index("<xbrli:segment>", s)
    html = html[:seg] + html[html.index("</xbrli:segment>", seg) + len("</xbrli:segment>") :]
    html = _replace_xbrl_value(html, SNOW_RAMASWAMY_XBRL, "101,325,374", "1,234")
    rec = _rec(html)
    assert rec.status == "missing"
    assert rec.peo_reconciliations == []
    assert rec.ceo_total_comp_sct_usd is None and rec.ceo_total_comp_xbrl_usd is None
    tier1, _ = _gate_tier1(html)
    assert tier1


def test_snow_undimensioned_peo_total_alone_is_missing() -> None:
    """PeoName 멤버는 그대로 두고 Ramaswamy PeoTotalCompAmt만 차원 없는 FY2025(c-1) 사실로 옮겨도
    멤버 아닌 사실이 섞인 해라 missing."""
    html = _html("snow_sct_pvp.htm").replace(
        SNOW_RAMASWAMY_XBRL, 'contextRef="c-1" decimals="0" name="ecd:PeoTotalCompAmt"'
    )
    rec = _rec(html)
    assert rec.status == "missing"
    assert "멤버 아닌 사실" in (rec.missing_reason or "")
    assert rec.peo_reconciliations == []


def test_snow_peo_row_without_any_member_is_missing() -> None:
    """Ramaswamy의 PEO 멤버 사실을 지우고 PeoName도 차원 없는 context로 옮기면 그 사람 값이
    N/A인지 XBRL로 확인할 수 없다 → Slootman만으로 통과시키지 않는다."""
    html = _html("snow_sct_pvp.htm")
    for name in ("ecd:PeoTotalCompAmt", "ecd:PeoActuallyPaidCompAmt"):
        i = html.index(f'contextRef="c-3" decimals="0" name="{name}"')
        start = html.rindex("<ix:nonFraction", 0, i)
        end = html.index("</ix:nonFraction>", i) + len("</ix:nonFraction>")
        html = html[:start] + html[end:]
    html = html.replace(
        'contextRef="c-3" name="ecd:PeoName"', 'contextRef="c-1" name="ecd:PeoName"'
    )
    rec = _rec(html)
    assert rec.status == "missing"
    assert "Ramaswamy" in (rec.missing_reason or "")
    assert rec.peo_reconciliations == []
