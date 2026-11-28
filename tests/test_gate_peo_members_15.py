"""이슈 #15: 평가 표본 PEO 멤버 대조 회귀 (실원문 SCT 행·XBRL 사실 값을 옮긴 짧은 발췌).

이름·숫자·회계기간·IndividualAxis 멤버는 2026 DEF 14A 원문 그대로다. 출처는 테스트마다 적는다.
"""

from kic_proxy_agent.engine.quality_gate import reconcile_xbrl
from kic_proxy_agent.ingest.comp_extract import extract_sct, peo_name_matches
from kic_proxy_agent.ingest.def14a_parser import parse_def14a

HEAD = ["Name and Principal Position", "Year", "Salary ($)", "Stock Awards ($)",
        "All Other Compensation ($)", "Total ($)"]  # fmt: skip
FY25 = ("2025-01-01", "2025-12-31")


def _html(rows: list[list[str]], facts: list[tuple], ctxs: dict[str, tuple]) -> str:
    """ctxs: id → (start, end, IndividualAxis 멤버|None). facts: (이름, ctx, 값|None=nil|텍스트)."""
    c = ""
    for cid, (start, end, member) in ctxs.items():
        seg = (
            f'<xbrli:segment><xbrldi:explicitMember dimension="ecd:IndividualAxis">{member}'
            "</xbrldi:explicitMember></xbrli:segment>"
            if member
            else ""
        )
        c += (
            f'<xbrli:context id="{cid}"><xbrli:entity>{seg}</xbrli:entity><xbrli:period>'
            f"<xbrli:startDate>{start}</xbrli:startDate><xbrli:endDate>{end}</xbrli:endDate>"
            "</xbrli:period></xbrli:context>"
        )
    ix = ""
    for name, cid, v in facts:
        if name == "ecd:PeoName":
            ix += f'<p><ix:nonNumeric name="{name}" contextRef="{cid}">{v}</ix:nonNumeric></p>'
        elif v is None:
            ix += f'<p><ix:nonFraction name="{name}" contextRef="{cid}" xsi:nil="true"/></p>'
        else:
            ix += (
                f'<p><ix:nonFraction name="{name}" contextRef="{cid}" unitRef="usd" '
                f'decimals="0">{v}</ix:nonFraction></p>'
            )
    tr = "".join("<tr>" + "".join(f"<td>{x}</td>" for x in r) + "</tr>" for r in [HEAD, *rows])
    return (
        f'<html><body><div style="display:none"><ix:header><ix:resources>{c}'
        "</ix:resources></ix:header></div><p><b>Summary Compensation Table</b></p>"
        f"<table>{tr}</table><p><b>Pay Versus Performance</b></p>{ix}</body></html>"
    )


def _rec(html: str):
    parsed = parse_def14a(html)
    ex = extract_sct(parsed)
    assert ex.confidence == "high", ex.issues
    return reconcile_xbrl(parsed, ex)


T = "ecd:PeoTotalCompAmt"


def test_former_peo_member_tagged_zero_without_sct_row_is_not_compared() -> None:
    # LUV (CIK 92380) FY2025: luv:GaryC.KellyMember 0, Jordan 16,587,882 = SCT
    ctxs = {"k": (*FY25, "luv:GaryC.KellyMember"), "j": (*FY25, "luv:RobertE.JordanMember")}
    rows = [["Robert E. Jordan Chief Executive Officer &amp; President", "2025", "800,000",
             "15,000,000", "787,882", "16,587,882"]]  # fmt: skip
    facts = [(T, "k", "0"), (T, "j", "16,587,882"), ("ecd:PeoName", "j", "Robert E. Jordan")]
    rec = _rec(_html(rows, facts, ctxs))
    assert rec.status == "matched" and [p.member for p in rec.peo_reconciliations] == [
        "luv:RobertE.JordanMember"
    ]


def test_nil_member_without_sct_row_is_skipped_but_with_row_stays_missing() -> None:
    # FNF (CIK 1331875) FY2025: Quirk(Executive Vice-Chairman) 멤버 값 nil, PeoName "Mr. Nolan"
    ctxs = {"y": (*FY25, None), "n": (*FY25, "fnf:MichaelJNolanMember"),
            "q": (*FY25, "fnf:RaymondRQuirkMember")}  # fmt: skip
    nolan = ["Michael J. Nolan Chief Executive Officer", "2025", "1,000,000", "10,000,000",
             "646,893", "11,646,893"]  # fmt: skip
    quirk = ["Raymond R. Quirk Executive Vice-Chairman", "2025", "1,000,000", "4,000,000",
             "831,097", "5,831,097"]  # fmt: skip
    facts = [(T, "n", "11,646,893"), (T, "q", None), ("ecd:PeoName", "y", "Mr. Nolan")]
    rec = _rec(_html([nolan], facts, ctxs))  # 그해 SCT 행 없는 nil 멤버 (WDAY Fernandez 꼴)
    assert rec.status == "matched" and len(rec.peo_reconciliations) == 1
    # 그해 SCT 행이 있는 nil 멤버는 일부 기간 PEO였을 수 있다 (SNOW Slootman) → missing
    assert _rec(_html([nolan, quirk], facts, ctxs)).status == "missing"


def test_zero_member_with_its_own_peo_row_still_mismatches() -> None:
    # 0으로 태그된 멤버라도 그해 SCT PEO 행(PeoName)이면 대조한다 → 값이 다르면 mismatch
    ctxs = {"y": (*FY25, None), "b": (*FY25, "oscr:MrBertoliniMember"),
            "s": (*FY25, "oscr:MrSchlosserMember")}  # fmt: skip
    rows = [
        ["Mark T. Bertolini Chief Executive Officer", "2025", "1,000,000", "100,000", "49,308",
         "1,149,308"],
        ["Mario Schlosser Chief Technology Officer", "2025", "700,000", "6,000,000", "614,572",
         "7,314,572"],
    ]  # fmt: skip
    facts = [(T, "b", "1,149,308"), (T, "s", "0"), ("ecd:PeoName", "y", "Mr. Bertolini"),
             ("ecd:PeoName", "y", "Mr. Schlosser")]  # fmt: skip
    assert _rec(_html(rows, facts, ctxs)).status == "mismatch"


def test_non_member_fact_repeating_a_member_value_is_not_ambiguous() -> None:
    # BMRN (CIK 1048477) FY2025: 멤버 아닌 사실 21,927,563 = AlexanderHardyMember 사실
    ctxs = {"y": (*FY25, None), "h": (*FY25, "bmrn:AlexanderHardyMember")}
    rows = [["Alexander Hardy President and CEO", "2025", "1,300,000", "19,000,000", "1,627,563",
             "21,927,563"]]  # fmt: skip
    facts = [
        (T, "h", "21,927,563"),
        (T, "y", "21,927,563"),
        ("ecd:PeoName", "y", "Alexander Hardy"),
    ]
    assert _rec(_html(rows, facts, ctxs)).status == "matched"
    # 멤버 아닌 사실 값이 멤버 값과 다르면 누구 값인지 모르므로 그대로 missing
    facts[1] = (T, "y", "20,000,000")
    rec = _rec(_html(rows, facts, ctxs))
    assert rec.status == "missing" and "멤버 아닌 사실" in (rec.missing_reason or "")


def test_duplicate_member_facts_rounded_within_tolerance() -> None:
    # AFG (CIK 1042046) FY2025: 같은 멤버 사실이 11,042,500(반올림)과 11,042,543 두 번
    ctxs = {"c": (*FY25, "afg:CarlHLindnerIIIMember"), "d": (*FY25, "afg:CarlHLindnerIIIMember")}
    rows = [["Carl H. Lindner III Co-Chief Executive Officer", "2025", "1,500,000", "9,000,000",
             "542,543", "11,042,543"]]  # fmt: skip
    facts = [(T, "c", "11,042,500"), (T, "d", "11,042,543"),
             ("ecd:PeoName", "c", "Carl H. Lindner III")]  # fmt: skip
    assert _rec(_html(rows, facts, ctxs)).status == "matched"
    facts[0] = (T, "c", "11,000,000")  # 중복 값끼리 $1,000 넘게 다르면 고르지 않는다
    assert _rec(_html(rows, facts, ctxs)).status == "missing"


def test_52_53_week_fiscal_year_ending_in_early_january() -> None:
    # EXEL (CIK 939767): FY2025 = 2025-01-04~2026-01-02, FY2024 = 2023-12-30~2025-01-03
    ctxs = {"a": ("2025-01-04", "2026-01-02", None), "b": ("2023-12-30", "2025-01-03", None)}
    rows = [
        ["Michael M. Morrissey, Ph.D. President and Chief Executive Officer", "2025",
         "1,500,000", "30,000,000", "1,739,183", "33,239,183"],
        ["", "2024", "1,400,000", "10,000,000", "1,332,048", "12,732,048"],
    ]  # fmt: skip
    facts = [(T, "a", "33,239,183"), (T, "b", "12,732,048"), ("ecd:PeoName", "a", "Dr. Morrissey")]
    rec = _rec(_html(rows, facts, ctxs))
    assert rec.status == "matched" and rec.ceo_total_comp_xbrl_usd == 33_239_183


def test_accented_peo_name_matches_ascii_member_name() -> None:
    # EL (CIK 1001250): 멤버 el:StephaneDeLaFaverieMember ↔ SCT "Stéphane de La Faverie"
    assert peo_name_matches("Stephane De La Faverie", "Stéphane de La Faverie President and CEO")


def test_mid_word_capital_i_and_lowercase_l_are_the_same_name() -> None:
    # V (CIK 1403161): SCT "Ryan Mclnerney"(소문자 l) ↔ PeoName "McInerney"
    assert peo_name_matches("McInerney", "Ryan Mclnerney Chief Executive Officer")
    assert not peo_name_matches("MCINERNEY", "Ryan Mclnerney Chief Executive Officer")


def test_single_surname_peo_name_does_not_match_a_first_name() -> None:
    # V: 전임 PEO PeoName "Kelly"(Alfred F. Kelly, Jr.) ≠ NEO "Kelly Mahon Tullier"
    assert not peo_name_matches("Kelly", "Kelly Mahon Tullier Vice Chair, Chief People Officer")
    assert peo_name_matches("Kelly", "Alfred F. Kelly, Jr. Executive Chairman")
    assert peo_name_matches("Mr. Ricks", "David A. Ricks Chair and Chief Executive Officer")


def test_unnamed_member_linked_to_plain_peo_name_by_equal_value() -> None:
    # CEG (CIK 1868275) FY2025: ceg:Peo1Member 17,115,179 = 차원 없는 사실, PeoName "Mr. Dominguez"
    ctxs = {"y": (*FY25, None), "p": (*FY25, "ceg:Peo1Member")}
    rows = [["Joseph Dominguez President and Chief Executive Officer", "2025", "1,400,000",
             "14,000,000", "1,715,179", "17,115,179"]]  # fmt: skip
    facts = [(T, "p", "17,115,179"), (T, "y", "17,115,179"), ("ecd:PeoName", "y", "Mr. Dominguez")]
    rec = _rec(_html(rows, facts, ctxs))
    assert rec.status == "matched" and rec.ceo_total_comp_xbrl_usd == 17_115_179
    # 차원 없는 값이 멤버 값과 다르면 멤버가 누구인지 잇지 않는다 → missing
    facts[1] = (T, "y", "17,000,000")
    assert _rec(_html(rows, facts, ctxs)).status == "missing"
