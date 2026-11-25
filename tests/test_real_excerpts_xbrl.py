"""실제 DEF 14A 발췌(tests/fixtures/real_excerpts)로 XBRL 보수 대조 회귀 테스트.

- WELL: PEO 행과 XBRL 값이 같아도 다른 행(행 7) 칸 정렬 문제로 표 신뢰도가 low면 missing
  (원인은 missing_reason에), 그 행이 없으면 matched.
- LLY: ecd:PeoName "Mr. Ricks"(경칭+성)로 SCT "David A. Ricks" 행을 찾는다.
- AMZN·SNOW: PEO가 여럿인 해는 ecd:IndividualAxis 멤버로 구분, 모르면 고르지 않는다.
"""

from pathlib import Path

import pytest

from kic_proxy_agent.engine.quality_gate import _fact_for_year, reconcile_xbrl, run_quality_gate
from kic_proxy_agent.ingest.comp_extract import enrich_say_on_pay, extract_sct, peo_name_matches
from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.schemas import AgendaItem, AgendaType, MeetingBundle

DIR = Path(__file__).parent / "fixtures" / "real_excerpts"
PEO_TOTAL = "ecd:PeoTotalCompAmt"


def _html(name: str) -> str:
    return (DIR / name).read_text(encoding="utf-8")


def _well_low() -> str:
    """WELL 발췌에서 PEO 아닌 행(Chaudhri 2025) Total 칸 하나만 바꿔 합계를 깨뜨린 변형.

    #13 격자 정렬로 원문 발췌는 high가 됐으므로, low 표를 믿지 않는지는 이 변형으로 본다.
    """
    return _html("well_sct_pvp.htm").replace("185,810,445", "185,810,945", 1)


def test_well_original_excerpt_is_high_and_matched() -> None:
    """#13: 행 7(Chaudhri) 칸 정렬이 격자 열로 맞아 원문 발췌 그대로 high·matched."""
    parsed = parse_def14a(_html("well_sct_pvp.htm"))
    ex = extract_sct(parsed)
    assert ex.confidence == "high", ex.issues
    rec = reconcile_xbrl(parsed, ex)
    assert rec.status == "matched" and rec.ceo_total_comp_sct_usd == 821_090_355


def test_well_equal_values_on_low_confidence_table_stay_missing_with_reason() -> None:
    """WELL: PEO 행 Total = XBRL(821,090,355)이지만 다른 행 합계가 깨진 표는 믿지 않는다."""
    parsed = parse_def14a(_well_low())
    ex = extract_sct(parsed)
    assert ex.confidence == "low" and any("Chaudhri" in i and "합계" in i for i in ex.issues)
    rec = reconcile_xbrl(parsed, ex)
    assert rec.ceo_total_comp_sct_usd == rec.ceo_total_comp_xbrl_usd == 821_090_355
    assert rec.status == "missing" and "신뢰도 low" in (rec.missing_reason or "")


def test_well_matches_once_sct_table_is_clean() -> None:
    """행 7 문제가 없는 경우(그 행을 뺀 발췌 변형) 같은 회계연도·PEO 값이 matched."""
    html = _html("well_sct_pvp.htm")
    start = html.index("Nikhil Chaudhri")
    row_start = html.rindex("<tr", 0, start)
    nxt = html.index("John F. Burkart", start)
    html = html[:row_start] + html[html.rindex("<tr", 0, nxt) :]
    parsed = parse_def14a(html)
    ex = extract_sct(parsed)
    assert ex.confidence == "high", ex.issues
    rec = reconcile_xbrl(parsed, ex)
    assert rec.status == "matched" and rec.missing_reason is None
    assert rec.ceo_total_comp_sct_usd == rec.ceo_total_comp_xbrl_usd == 821_090_355


def test_well_gate_forces_tier1_with_reason() -> None:
    parsed = parse_def14a(_well_low())
    ex = extract_sct(parsed)
    sop = AgendaItem(
        agenda_id="PROP-2",
        proposal_number="2",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        source_doc_ids=[ex.table_doc_id],
    )
    m = MeetingBundle(
        meeting_id="M",
        cik="0000766704",
        company_name="Welltower",
        ticker="WELL",
        meeting_date="2026-05-20",
        filing_url="https://www.sec.gov/x",
        filing_hash="h",
        collected_at="t",
        xbrl_reconciliation=reconcile_xbrl(parsed, ex),
        documents=parsed.to_chunks(),
        agendas=[enrich_say_on_pay(sop, parsed, ex)],
    )
    gate = run_quality_gate(m)
    assert "PROP-2" in gate.forced_tier1_agenda_ids
    assert any("XBRL 보수 숫자 대조 실패" in r and "신뢰도 low" in r for r in gate.reasons)


def test_lly_tampered_sct_total_is_not_matched() -> None:
    html = _html("lly_sct_pvp.htm").replace("36,698,337", "36,798,337", 1)  # SCT 칸만
    parsed = parse_def14a(html)
    rec = reconcile_xbrl(parsed, extract_sct(parsed))
    assert rec.status != "matched"


def test_lly_peo_name_with_honorific_matches_sct_row() -> None:
    parsed = parse_def14a(_html("lly_sct_pvp.htm"))
    rec = reconcile_xbrl(parsed, extract_sct(parsed))
    assert rec.status == "matched"
    assert rec.ceo_total_comp_sct_usd == rec.ceo_total_comp_xbrl_usd == 36_698_337


@pytest.mark.parametrize(
    ("peo", "row", "ok"),
    [
        ("Mr. Ricks", "David A. Ricks", True),
        ("Jen-Hsun Huang", "Jen-Hsun Huang", True),
        ("Sridhar Ramaswamy", "Sridhar Ramaswamy Chief Executive Officer", True),
        ("Mr. Cook", "Jeff Williams", False),
        ("Mr. Ricks", "Chair, President, and Chief Executive Officer", False),
        ("Mr.", "David A. Ricks", False),
    ],
)
def test_peo_name_matches(peo: str, row: str, ok: bool) -> None:
    assert peo_name_matches(peo, row) is ok


def _value(name: str, year: int, peo: str | None) -> float | None:
    fact = _fact_for_year(parse_def14a(_html(name)), PEO_TOTAL, year, peo)
    return fact.value if fact else None


def test_amzn_individual_axis_member_selects_peo() -> None:
    assert _value("amzn_pvp.htm", 2025, "Andrew R. Jassy") == 2_069_861
    assert _value("amzn_pvp.htm", 2025, "Jeffrey P. Bezos") is None  # 2025 Bezos 사실 없음
    assert _value("amzn_pvp.htm", 2021, "Jeffrey P. Bezos") == 1_681_840
    assert _value("amzn_pvp.htm", 2021, "Andrew R. Jassy") == 212_701_169
    assert _value("amzn_pvp.htm", 2025, None) is None  # PEO를 모르면 고르지 않는다


def test_snow_two_peos_in_one_year_split_by_member() -> None:
    assert _value("snow_pvp.htm", 2025, "Sridhar Ramaswamy") == 101_325_374
    assert _value("snow_pvp.htm", 2025, "Frank Slootman") == 44_339
    assert _value("snow_pvp.htm", 2024, "Frank Slootman") == 21_225_625
    assert _value("snow_pvp.htm", 2025, None) is None
    assert _value("snow_pvp.htm", 2025, "Michael Scarpelli") is None


def test_non_ecd_prefix_bound_to_ecd_namespace_is_normalized() -> None:
    html = _html("snow_pvp.htm").replace("ecd:", "e1:").replace("xmlns:ecd=", "xmlns:e1=")
    parsed = parse_def14a(html)
    assert any(f.name == PEO_TOTAL for f in parsed.facts)
    fact = _fact_for_year(parsed, PEO_TOTAL, 2025, "Sridhar Ramaswamy")
    assert fact is not None and fact.value == 101_325_374
