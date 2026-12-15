"""#150 보수표 근본 수정: 겉모양 규칙 대신 법정 XBRL 값·합계 항등식·칸 내용으로 판정한다 (합성 fixture).

1. PEO 행: XBRL ecd:PeoTotalCompAmt 값과 Total이 맞는 행 (이름 표기·연도 표기와 무관)
2. 열: 연도 열은 칸 내용, Total 열은 구성 항목 합계로 (머리말 단어 목록을 늘리지 않음)
"""

from pathlib import Path

from kic_proxy_agent.engine.quality_gate import reconcile_xbrl
from kic_proxy_agent.ingest.comp_extract import anchor_peo_rows, extract_sct
from kic_proxy_agent.ingest.def14a_parser import parse_def14a

XBRL_25 = '<ix:nonFraction name="ecd:PeoTotalCompAmt" contextRef="fy25" unitRef="usd" decimals="0">'
HTML = (Path(__file__).parent / "fixtures" / "def14a_sct_full.htm").read_text(encoding="utf-8")


def _rec(html: str):
    parsed = parse_def14a(html)
    ex = extract_sct(parsed)
    return parsed, ex, reconcile_xbrl(parsed, ex)


def test_peo_row_found_by_value_when_name_is_abbreviated() -> None:
    # XBRL "J. Roe" ↔ SCT "Jane Roe": 이름 규칙 없이 값으로 같은 행
    _, _ex, rec = _rec(HTML.replace("Jane Roe</ix:nonNumeric>", "J. Roe</ix:nonNumeric>"))
    assert rec.status == "matched" and rec.ceo_total_comp_sct_usd == 10_800_000


def test_retail_fiscal_year_labelled_by_start_year() -> None:
    # 2026-01-31에 끝난 해를 SCT는 '2025'로 부른다 (lululemon·Ross): XBRL 연도가 하나 크다
    html = (
        HTML.replace("<xbrli:startDate>2025-01-01", "<xbrli:startDate>2025-02-02")
        .replace("<xbrli:endDate>2025-12-31", "<xbrli:endDate>2026-01-31")
        .replace("<xbrli:startDate>2024-01-01", "<xbrli:startDate>2024-02-04")
        .replace("<xbrli:endDate>2024-12-31", "<xbrli:endDate>2025-02-01")
    )
    parsed, ex, rec = _rec(html)
    anchors = anchor_peo_rows(ex, parsed)
    assert anchors and anchors[0].row.year == 2025 and anchors[0].xbrl_year == 2026
    assert rec.status == "matched"


def test_year_shift_rejected_when_prior_year_disagrees() -> None:
    # 연도가 하나 어긋났는데 전년 값이 SCT 전년 행과 다르면 정렬을 믿지 않는다
    html = (
        HTML.replace("<xbrli:startDate>2025-01-01", "<xbrli:startDate>2025-02-02")
        .replace("<xbrli:endDate>2025-12-31", "<xbrli:endDate>2026-01-31")
        .replace("<xbrli:startDate>2024-01-01", "<xbrli:startDate>2024-02-04")
        .replace("<xbrli:endDate>2024-12-31", "<xbrli:endDate>2025-02-01")
        .replace('contextRef="fy24" unitRef="usd" decimals="0">9,000,000', 'contextRef="fy24" unitRef="usd" decimals="0">9,500,000')
    )  # fmt: skip
    parsed, ex, _ = _rec(html)
    assert anchor_peo_rows(ex, parsed) is None


def test_name_pointing_to_another_row_blocks_value_anchor() -> None:
    # XBRL이 PEO로 이름 붙인 사람이 값으로 찾은 행이 아닌 다른 행이면 정하지 않는다
    parsed, ex, _ = _rec(HTML.replace("Jane Roe</ix:nonNumeric>", "John Poe</ix:nonNumeric>"))
    assert anchor_peo_rows(ex, parsed) is None


def test_same_person_tagged_as_two_members_is_one_peo() -> None:
    # 같은 사람을 두 IndividualAxis 멤버로 같은 값에 태그 (MDT MarthaMember·GeoffMarthaMember)
    ctx = (
        '<xbrli:context id="m1"><xbrli:entity><xbrli:segment><xbrldi:explicitMember '
        'dimension="ecd:IndividualAxis">x:RoeMember</xbrldi:explicitMember></xbrli:segment>'
        "</xbrli:entity><xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate>"
        "<xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period></xbrli:context>"
    )
    fact = XBRL_25.replace('contextRef="fy25"', 'contextRef="{c}"')
    html = HTML.replace(
        '<xbrli:context id="fy24">',
        ctx
        + ctx.replace('"m1"', '"m2"').replace("x:RoeMember", "x:JaneRoeMember")
        + '<xbrli:context id="fy24">',
    )
    html = html.replace(f"{XBRL_25}10,800,000</ix:nonFraction>",
        fact.format(c="m1") + "10,800,000</ix:nonFraction>"
        + fact.format(c="m2") + "10,800,000</ix:nonFraction>")  # fmt: skip
    parsed = parse_def14a(html)
    anchors = anchor_peo_rows(extract_sct(parsed), parsed)
    assert anchors and len(anchors) == 1 and anchors[0].row.values["total"].amount == 10_800_000


def _retail(html: str) -> str:
    """2026-01-31·2025-02-01에 끝나는 회계연도 (SCT는 시작 연도 '2025'·'2024'로 부름)."""
    return (
        html.replace("<xbrli:startDate>2025-01-01", "<xbrli:startDate>2025-02-02")
        .replace("<xbrli:endDate>2025-12-31", "<xbrli:endDate>2026-01-31")
        .replace("<xbrli:startDate>2024-01-01", "<xbrli:startDate>2024-02-04")
        .replace("<xbrli:endDate>2024-12-31", "<xbrli:endDate>2025-02-01")
    )


def _with_tsr(html: str) -> str:
    def f(name: str, ctx: str, v: str) -> str:
        return f'<ix:nonFraction name="{name}" contextRef="{ctx}" unitRef="usd" decimals="2">{v}</ix:nonFraction>'

    tsr = "".join(
        f("ecd:TotalShareholderRtnAmt", c, a) + f("ecd:PeerGroupTotalShareholderRtnAmt", c, b)
        for c, a, b in (("fy25", "150.00", "130.00"), ("fy24", "120.00", "110.00"))
    )
    return html.replace("</body>", f"<p>{tsr}</p></body>")


def test_retail_year_tsr_uses_xbrl_year_of_the_pay_year() -> None:
    # SCT '2025' 보수 옆의 TSR은 XBRL 2026(=같은 회계연도) 값이어야 한다 (1년 앞 TSR 금지)
    from kic_proxy_agent.ingest.comp_extract import enrich_say_on_pay
    from kic_proxy_agent.schemas import AgendaItem, AgendaType

    parsed = parse_def14a(_with_tsr(_retail(HTML)))
    sop = AgendaItem(agenda_id="P", proposal_number="2", title="Say on Pay",
                     agenda_type=AgendaType.SAY_ON_PAY, source_doc_ids=[])  # fmt: skip
    facts = enrich_say_on_pay(sop, parsed, extract_sct(parsed)).extracted_facts
    assert facts["ceo_pay_curr_usd"] == 10_800_000
    assert facts["company_tsr_pct"] == 50.0
    assert {s["fiscal_year"] for s in facts["tsr_sources"]} == {2026}


def test_untitled_path_skips_pro_forma_table() -> None:
    # 제목 대신 'Pro Forma' 표는 XBRL 값이 맞아도 SCT로 보지 않는다
    ex = extract_sct(
        parse_def14a(HTML.replace("Summary Compensation Table", "Pro Forma Compensation Table"))
    )
    assert not ex.rows and "섹션·표 없음" in ex.issues[0]


def test_nil_member_defers_to_name_method() -> None:
    # 그해 값이 nil인 PEO 멤버가 있으면 일부 기간 PEO였을 수 있다 → 값 기준으로 정하지 않는다
    ctx = (
        '<xbrli:context id="n1"><xbrli:entity><xbrli:segment><xbrldi:explicitMember '
        'dimension="ecd:IndividualAxis">x:OtherMember</xbrldi:explicitMember></xbrli:segment>'
        "</xbrli:entity><xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate>"
        "<xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period></xbrli:context>"
    )
    nil = '<ix:nonFraction name="ecd:PeoTotalCompAmt" contextRef="n1" unitRef="usd" xsi:nil="true"></ix:nonFraction>'
    html = HTML.replace('<xbrli:context id="fy24">', ctx + '<xbrli:context id="fy24">').replace(
        "</body>", f"<p>{nil}</p></body>"
    )
    parsed = parse_def14a(html)
    assert anchor_peo_rows(extract_sct(parsed), parsed) is None
