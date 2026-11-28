"""이슈 #13: 평가 표본 106곳 SCT 회귀 (실원문 표의 행을 그대로 옮긴 짧은 발췌).

칸 텍스트·숫자는 2026 DEF 14A 원문 그대로다 (빈 간격 칸·'$' 칸만 뺐다, BE는 간격 칸을 남겼다).
"""

from kic_proxy_agent.ingest.comp_extract import extract_sct
from kic_proxy_agent.ingest.def14a_parser import parse_def14a


def _ex(head: list[str], *rows: list[str]):
    tr = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in (head, *rows))
    html = f"<html><body><p><b>Summary Compensation Table</b></p><table>{tr}</table></body></html>"
    return extract_sct(parse_def14a(html))


def _people(ex) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for r in ex.rows:
        out.setdefault(r.name, []).append(r.year)
    return out


def test_non_equity_header_with_en_dash_or_non_breaking_hyphen() -> None:
    # PSTG (CIK 1474432) "Non–Equity" (U+2013), ABBV (CIK 1551152) "Non‑Equity" (U+2011)
    for dash in ("–", "‑"):
        head = ["Name and Principal Position", "Fiscal Year", "Salary ($)", "Bonus ($)(1)",
                "Stock Awards ($)(2)(3)", f"Non{dash}Equity Incentive Plan Compensation ($)(4)",
                "All Other Compensation ($)(5)", "Total ($)"]  # fmt: skip
        ex = _ex(
            head,
            ["Charles Giancarlo Chief Executive Officer", "2026", "850,000", "—", "16,011,708",
             "1,568,250", "5,008", "18,434,966"],
            ["", "2025", "841,667", "—", "12,143,667", "1,060,800", "8,472", "14,054,606"],
        )  # fmt: skip
        assert ex.confidence == "high", ex.issues
        assert ex.rows[0].values["non_equity_incentive"].amount == 1_568_250


def test_title_line_ending_with_comma_continues_on_next_row() -> None:
    # LIN (CIK 1707925): "Executive Vice President," / "North America" (이름 꼴이지만 직함)
    head = ["Name and Principal Position", "Year", "Salary ($)(1)", "Stock Awards ($)(2)",
            "Option Awards ($)(2)", "Non-equity Incentive Plan Compensation ($)(3)",
            "Change in Pension Value and Nonqualified Deferred Compensation Earnings ($)(4)",
            "All Other Compensation ($)(5)", "Total ($)"]  # fmt: skip
    ex = _ex(
        head,
        ["Sean F. Durbin", "2024", "737,500", "2,658,769", "1,082,374", "859,247", "105,000",
         "48,575", "5,491,465"],
        ["Executive Vice President,", "2023", "693,750", "2,140,162", "882,198", "1,167,416",
         "101,000", "2,400,307", "7,384,833"],
        ["North America", "2022", "668,750", "1,352,058", "558,643", "1,111,864", "45,000",
         "1,417,213", "5,153,528"],
        ["David P. Strauss", "2024", "773,750", "2,213,228", "902,166", "933,294", "29,000",
         "28,814", "4,880,252"],
    )  # fmt: skip
    assert ex.issues == [], ex.issues
    assert _people(ex) == {
        "Sean F. Durbin Executive Vice President, North America": [2024, 2023, 2022],
        "David P. Strauss": [2024],
    }


def _td(text: str, span: int) -> str:
    return f'<td colspan="{span}">{text}</td>'


def test_bare_footnote_number_in_gap_column_is_a_marker() -> None:
    # BE (CIK 1664703): 위 첨자 태그 없이 작은 글씨로 올린 각주 "5"·"6"이 간격 열에 따로 든 칸
    head = ["Name and Principal Position", "Fiscal Year", "Salary ($)", "Stock Awards ($)1", "",
            "Non-Equity Incentive Plan Compensation ($)3", "All Other Compensation ($)4", "",
            "Total ($)"]  # fmt: skip
    hdr = "".join(_td(t, 3) for t in head)

    def row(name: str, year: str, *vals: str) -> str:
        cells = [_td(name, 3), _td(year, 3)]
        for v in vals:  # 값 칸은 colspan 2 + 빈 칸 1, 간격 칸(마커 또는 빈 칸)은 colspan 3
            cells += [_td(v[1:], 3)] if v.startswith("|") else [_td(v, 2), _td("", 1)]
        return "<tr>" + "".join(cells) + "</tr>"

    body = row("KR Sridhar Founder, Chairman and Chief Executive Officer", "2025", "935,385",
               "—", "|", "2,470,000", "97,362", "|5", "3,502,747")  # fmt: skip
    body += row("", "2024", "876,923", "42,394,800", "|6", "1,579,500", "110,522", "|",
                "44,961,745")  # fmt: skip
    html = (
        "<html><body><p><b>Summary Compensation Table</b></p>"
        f"<table><tr>{hdr}</tr>{body}</table></body></html>"
    )
    ex = extract_sct(parse_def14a(html))
    assert ex.issues == [] and ex.confidence == "high", ex.issues
    assert [(r.year, r.values["total"].amount) for r in ex.rows] == [
        (2025, 3_502_747),
        (2024, 44_961_745),
    ]
    assert ex.rows[1].values["non_equity_incentive"].amount == 1_579_500
