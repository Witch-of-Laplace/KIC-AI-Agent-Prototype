"""이슈 #13 리뷰 반영: SCT 사람 묶기·ecd:PeoName으로 PEO 찾기 (합성 HTML, 네트워크 없음)."""

from kic_proxy_agent.ingest.comp_extract import (
    extract_sct,
    peo_name_matches,
    peo_pay_yoy,
    peo_total,
)
from kic_proxy_agent.ingest.def14a_parser import parse_def14a

HEAD = "<tr><td>Name</td><td>Year</td><td>Salary ($)</td><td>Total ($)</td></tr>"


def _sct(rows: str, xbrl: str = "") -> str:
    return f"""<html><body>{xbrl}<p><b>Summary Compensation Table</b></p>
    <table>{HEAD}{rows}</table></body></html>"""


def _row(name: str, year: int, total: int) -> str:
    return f"<tr><td>{name}</td><td>{year}</td><td>{total}</td><td>{total}</td></tr>"


def test_ascending_years_new_name_after_one_year_officer_is_new_person() -> None:
    # 오름차순 표: A는 2026 한 해, B는 2025부터. B 첫 행(2025)이 A(2026)에 합쳐지면 안 된다
    html = _sct(
        _row("Jane Roe, Chief Executive Officer", 2026, 300)
        + _row("John Doe", 2025, 100)
        + _row("Chief Financial Officer", 2026, 200)
    )
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "high", ex.issues
    assert [(r.name, r.year) for r in ex.rows] == [
        ("Jane Roe, Chief Executive Officer", 2026),
        ("John Doe Chief Financial Officer", 2025),
        ("John Doe Chief Financial Officer", 2026),
    ]


def test_ascending_years_quoted_nickname_is_new_person() -> None:
    # 따옴표 별칭 이름("John “Jack” Doe")도 사람 이름 → 1년치 CEO에 합치지 않는다
    html = _sct(
        _row("Jane Roe, Chief Executive Officer", 2026, 300)
        + _row("John “Jack” Doe", 2025, 100)
        + _row("Chief Financial Officer", 2026, 200)
    )
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "high", ex.issues
    assert [(r.name, r.year) for r in ex.rows][1:] == [
        ("John “Jack” Doe Chief Financial Officer", 2025),
        ("John “Jack” Doe Chief Financial Officer", 2026),
    ]


def test_unrecognized_name_merge_is_caught_as_low() -> None:
    # 이름 꼴로 못 알아본 이름(소문자)이 합쳐지면, 직함 줄만 있는 사람이 생겨 low
    html = _sct(
        _row("Jane Roe, Chief Executive Officer", 2026, 300)
        + _row("john doe", 2025, 100)
        + _row("Chief Financial Officer", 2026, 200)
    )
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "low"
    assert any("사람 이름으로 시작하지 않음" in i for i in ex.issues)


def test_mixed_year_direction_is_low() -> None:
    html = _sct(
        _row("Jane Roe, CEO", 2026, 300)
        + _row("", 2025, 250)
        + _row("John Doe, CFO", 2025, 100)
        + _row("", 2026, 200)
    )
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "low" and any("연도 방향" in i for i in ex.issues)


def test_wrapped_title_line_without_name_stays_with_same_person() -> None:
    # 내림차순 표에서 둘째 행 이름 칸이 줄바꿈된 직함("Technology Officer"·"Architect")
    html = _sct(
        _row("Jane Roe Chief", 2026, 300)
        + _row("Technology Officer", 2025, 250)
        + _row("John Doe EVP, Chief Corporate", 2026, 200)
        + _row("Architect", 2025, 150)
    )
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "high", ex.issues
    assert {r.name for r in ex.rows} == {
        "Jane Roe Chief Technology Officer",
        "John Doe EVP, Chief Corporate Architect",
    }


def test_person_without_latest_year_row_is_low() -> None:
    # 내림차순 표에서 이름 꼴 줄이 사람을 잘못 나누면 최근 연도 행 없는 사람이 생긴다 → low
    html = _sct(_row("Jane Roe, CEO", 2026, 300) + _row("Amazon Web Services", 2025, 250))
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "low"
    assert any("최근 연도 2026 행 없음" in i for i in ex.issues)


def test_peo_name_matches_short_forms() -> None:
    assert peo_name_matches("Mr. Cook", "Timothy D. Cook Chief Executive Officer")
    assert peo_name_matches("Lisa Su", "Lisa T. Su Chair, President and CEO")
    assert peo_name_matches("Timothy D. Cook", "Tim Cook") is False  # 다른 단어(timothy)
    assert peo_name_matches("Mr. Cook", "Jeff Williams") is False
    assert peo_name_matches("Mr. Cook", "Cookson Smith") is False  # 단어 단위, 부분 문자열 아님


CTX = """<div style="display:none"><ix:header><ix:resources>
<xbrli:context id="fy26"><xbrli:period><xbrli:startDate>2025-10-01</xbrli:startDate>
<xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:period></xbrli:context>
<xbrli:context id="fy25"><xbrli:period><xbrli:startDate>2024-10-01</xbrli:startDate>
<xbrli:endDate>2025-09-30</xbrli:endDate></xbrli:period></xbrli:context>
<xbrli:context id="fy26neo"><xbrli:entity><xbrli:segment>
<xbrldi:explicitMember dimension="ecd:ExecutiveCategoryAxis">ecd:NonPeoNeoMember</xbrldi:explicitMember>
</xbrli:segment></xbrli:entity><xbrli:period><xbrli:startDate>2025-10-01</xbrli:startDate>
<xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:period></xbrli:context>
</ix:resources></ix:header></div>"""


def _peo(name: str, ctx: str) -> str:
    return f'<p><ix:nonNumeric name="ecd:PeoName" contextRef="{ctx}">{name}</ix:nonNumeric></p>'


def test_non_peo_neo_tagged_peo_name_is_ignored() -> None:
    # AAPL형: NonPeoNeo 멤버 context에도 ecd:PeoName을 단 공시 → 그 이름은 PEO 후보가 아니다
    xbrl = CTX + _peo("Mr. Cook", "fy26") + _peo("Ms. Adams", "fy26neo")
    html = _sct(
        _row("Timothy D. Cook, Chief Executive Officer", 2026, 900)
        + _row("Katherine Adams, Senior Vice President", 2026, 300),
        xbrl,
    )
    parsed = parse_def14a(html)
    peo = peo_total(extract_sct(parsed), parsed)
    assert peo is not None and peo.amount == 900


def test_peo_name_by_fiscal_year_picks_that_years_peo() -> None:
    # PEO 교체: FY2026 PeoName은 새 CEO, FY2025는 전임. 최근 연도 Total은 새 CEO 행에서만 고른다
    xbrl = CTX + _peo("Lisa Su", "fy26") + _peo("Mr. Roe", "fy25")
    html = _sct(
        _row("Lisa Su, Chief Executive Officer", 2026, 800)
        + _row("Jane Roe, Former Chief Executive Officer", 2026, 500)
        + _row("Officer", 2025, 400),
        xbrl,
    )
    parsed = parse_def14a(html)
    ex = extract_sct(parsed)
    assert ex.confidence == "high", ex.issues
    peo = peo_total(ex, parsed)
    assert peo is not None and peo.amount == 800


def test_former_peo_tagged_in_latest_pvp_context_uses_comp_amt_years() -> None:
    """AMZN형: 전 CEO가 최신 PvP 컨텍스트에 PeoName으로 함께 태깅돼도 PeoTotalCompAmt 연도만 인정한다."""
    xbrl = """<div style="display:none"><ix:header><ix:resources>
    <xbrli:context id="j25"><xbrli:entity><xbrli:segment>
    <xbrldi:explicitMember dimension="ecd:IndividualAxis">co:JassyMember</xbrldi:explicitMember>
    </xbrli:segment></xbrli:entity><xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate>
    <xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period></xbrli:context>
    <xbrli:context id="j24"><xbrli:entity><xbrli:segment>
    <xbrldi:explicitMember dimension="ecd:IndividualAxis">co:JassyMember</xbrldi:explicitMember>
    </xbrli:segment></xbrli:entity><xbrli:period><xbrli:startDate>2024-01-01</xbrli:startDate>
    <xbrli:endDate>2024-12-31</xbrli:endDate></xbrli:period></xbrli:context>
    <xbrli:context id="b25"><xbrli:entity><xbrli:segment>
    <xbrldi:explicitMember dimension="ecd:IndividualAxis">co:BezosMember</xbrldi:explicitMember>
    </xbrli:segment></xbrli:entity><xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate>
    <xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period></xbrli:context>
    <xbrli:context id="b21"><xbrli:entity><xbrli:segment>
    <xbrldi:explicitMember dimension="ecd:IndividualAxis">co:BezosMember</xbrldi:explicitMember>
    </xbrli:segment></xbrli:entity><xbrli:period><xbrli:startDate>2021-01-01</xbrli:startDate>
    <xbrli:endDate>2021-12-31</xbrli:endDate></xbrli:period></xbrli:context>
    </ix:resources></ix:header></div>
    <p><ix:nonNumeric name="ecd:PeoName" contextRef="b25">Jeffrey P. Bezos</ix:nonNumeric>
    <ix:nonNumeric name="ecd:PeoName" contextRef="j25">Andrew R. Jassy</ix:nonNumeric>
    <ix:nonFraction name="ecd:PeoTotalCompAmt" contextRef="j25">2,069,861</ix:nonFraction>
    <ix:nonFraction name="ecd:PeoTotalCompAmt" contextRef="j24">1,596,889</ix:nonFraction>
    <ix:nonFraction name="ecd:PeoTotalCompAmt" contextRef="b21">1,681,840</ix:nonFraction></p>"""
    sct_rows = (
        _row("Andrew R. Jassy President and Chief Executive Officer", 2025, 2069861)
        + _row("", 2024, 1596889)
        + _row("Jeffrey P. Bezos Founder and Executive Chair", 2025, 1681840)
        + _row("", 2024, 1681840)
    )
    parsed = parse_def14a(_sct(sct_rows, xbrl))
    ex = extract_sct(parsed)
    assert ex.confidence == "high", ex.issues
    peo = peo_total(ex, parsed)
    assert peo is not None and peo.amount == 2069861
    yoy = peo_pay_yoy(ex, parsed)
    assert yoy["ceo_pay_curr_usd"] == 2069861 and yoy["ceo_pay_yoy_pct"] == 29.62

    # SNOW형: 같은 해(2025) 두 멤버 모두 PeoTotalCompAmt가 있으면 여전히 보수적으로 None 유지
    both_25 = xbrl.replace('contextRef="b21"', 'contextRef="b25"')
    parsed_multi = parse_def14a(_sct(sct_rows, both_25))
    assert peo_total(extract_sct(parsed_multi), parsed_multi) is None

    # PvP 표에서 전임 PEO 칸이 0이면 그 해 PEO로 세지 않는다 (LUV·WDAY형)
    zero_25 = xbrl.replace(
        "</ix:nonFraction></p>",
        '</ix:nonFraction><ix:nonFraction name="ecd:PeoTotalCompAmt" contextRef="b25">0'
        "</ix:nonFraction></p>",
    )
    parsed_zero = parse_def14a(_sct(sct_rows, zero_25))
    peo_zero = peo_total(extract_sct(parsed_zero), parsed_zero)
    assert peo_zero is not None and peo_zero.amount == 2069861
