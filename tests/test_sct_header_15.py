"""이슈 #13/#15: 평가 표본 SCT 머리말 찾기 회귀 (실원문 표의 행을 그대로 옮긴 짧은 발췌).

칸 텍스트·숫자는 2026 DEF 14A 원문 그대로다 (빈 간격 칸·'$' 칸만 뺐다). 출처는 테스트마다 적는다.
"""

from kic_proxy_agent.ingest.comp_extract import extract_sct, peo_total
from kic_proxy_agent.ingest.def14a_parser import parse_def14a


def _html(*rows: list[str], title: str = "<p><b>Summary Compensation Table</b></p>") -> str:
    def td(c: str) -> str:
        if c.startswith("colspan="):  # "colspan=9|제목"
            span, text = c.removeprefix("colspan=").split("|", 1)
            return f'<td colspan="{span}">{text}</td>'
        return f"<td>{c}</td>"

    tr = "".join("<tr>" + "".join(td(c) for c in r) + "</tr>" for r in rows)
    return f"<html><body>{title}<table>{tr}</table></body></html>"


def _parse(*rows: list[str], **kw):
    parsed = parse_def14a(_html(*rows, **kw))
    return parsed, extract_sct(parsed)


def test_stacked_header_rows_name_and_fiscal_year() -> None:
    # CAG (CIK 23217): 머리말이 여러 줄 — "Name and / Principal Position", "Fiscal / Year"
    _, ex = _parse(
        ["", "", "", "", "", "", "Change in", "", ""],
        ["", "", "", "", "", "Non-Equity", "Pension Value", "", ""],
        ["", "", "", "", "Stock", "Incentive Plan", "Compensation", "All Other", ""],
        ["Name and", "Fiscal", "Salary", "Bonus", "Awards(1)", "Compensation(2)", "Earnings(3)",
         "Compensation(4)", "Total"],
        ["Principal Position", "Year", "($)", "($)", "($)", "($)", "($)", "($)", "($)"],
        ["Sean Connolly", "2025", "1,408,846", "—", "9,274,089", "1,884,191", "—", "573,354",
         "13,140,480"],
        ["President and Chief", "2024", "1,366,346", "—", "18,854,433", "3,246,069", "—",
         "563,378", "24,030,226"],
    )  # fmt: skip
    assert ex.confidence == "high" and ex.issues == []
    row = ex.rows[0]
    assert row.name == "Sean Connolly President and Chief" and row.year == 2025
    assert row.values["stock_awards"].amount == 9_274_089
    assert row.values["pension_nqdc_change"].raw == "—"
    assert row.values["total"].amount == 13_140_480


def test_stacked_header_adds_keys_to_single_year_total_row() -> None:
    # RBLX (CIK 1315098): Year·Total은 아래 줄에 있지만 Salary·Bonus·Stock Awards는 윗줄에
    _, ex = _parse(
        ["", "", "", "", "Stock", "All Other", ""],
        ["Name and", "", "Salary", "Bonus", "Awards", "Compensation", ""],
        ["Principal Position", "Year", "($)", "($)", "($) (1)", "($)", "Total ($)"],
        ["David Baszucki,", "2025", "—", "—", "22,669,163", "1,896,832", "24,565,995"],
        ["Founder, President and", "2024", "—", "—", "—", "2,984,326", "2,984,326"],
    )  # fmt: skip
    assert ex.confidence == "high" and ex.issues == []
    assert ex.rows[0].values["stock_awards"].amount == 22_669_163
    assert ex.rows[1].values["all_other"].amount == 2_984_326


def test_year_column_without_year_header() -> None:
    # PRU (CIK 1137774): 머리말에 Year가 없고 이름 열 뒤 빈 머리말 칸 아래에 연도만 있다
    head = ["Name &amp; Principal Position", "", "Salary ($)(3)", "Stock Awards ($)(4)",
            "Bonus ($)(5)", "Non-Equity Incentive Plan Compensation ($)(6)",
            "Change in Pension Value ($)(7)", "All Other Compensation ($)(8)", "Total ($)"]  # fmt: skip
    _, ex = _parse(
        head,
        ["Andrew F. Sullivan,", "2025", "1,089,205", "4,618,266", "—", "4,664,000", "569,312",
         "467,640", "11,408,423"],
        ["Chairman and Chief Executive Officer", "2024", "750,000", "7,625,495", "—",
         "2,385,000", "227,789", "77,146", "11,065,430"],
    )  # fmt: skip
    assert ex.confidence == "high" and ex.issues == []
    assert [r.year for r in ex.rows] == [2025, 2024]
    assert ex.rows[0].values["total"].amount == 11_408_423


def test_blank_header_cell_with_non_year_values_is_not_a_year_column() -> None:
    # 빈 머리말 칸 아래에 연도가 아닌 값이 섞이면 Year 열로 보지 않는다 (지어내지 않음)
    head = ["Name", "", "Salary ($)", "Bonus ($)", "Stock Awards ($)", "Total ($)"]
    _, ex = _parse(head, ["Jane Doe", "123", "1,000", "—", "2,000", "3,000"])
    assert ex.rows == [] and ex.confidence == "low"


def test_header_without_name_column_and_name_rows() -> None:
    # IQV (CIK 1478242)·L (CIK 60086): 머리말에 이름 열이 없고 이름·직함이 표 폭 한 줄에
    # L은 "Option/SAR Awards" 열 이름
    head = ["Year", "Salary", "Stock Awards", "Option/SAR Awards",
            "Non-Equity Incentive Plan Compensation",
            "Change in Pension Value and Nonqualified Deferred Compensation Earnings",
            "All Other Compensation", "Total"]  # fmt: skip
    parsed, ex = _parse(
        head,
        ["colspan=8|Benjamin J. Tisch President and Chief Executive Officer"],
        ["2025", "$984,615", "$900,000", "$4,093,500", "$2,600,000", "$2,819", "$172,231",
         "$8,753,165"],
        ["colspan=8|Jane J. Wang Senior Vice President and Chief Financial Officer"],
        ["2025", "984,615", "800,000", "3,070,125", "2,450,000", "9,579", "172,231",
         "7,486,550"],
        ["2024", "900,000", "800,000", "0", "2,050,000", "0", "147,365", "3,897,365"],
    )  # fmt: skip
    assert ex.confidence == "high" and ex.issues == []
    names = {r.name: r.year for r in ex.rows}
    assert list(names) == [
        "Benjamin J. Tisch President and Chief Executive Officer",
        "Jane J. Wang Senior Vice President and Chief Financial Officer",
    ]
    assert ex.rows[0].values["option_awards"].amount == 4_093_500
    peo = peo_total(ex, parsed)  # 발췌엔 ecd:PeoName이 없어 CEO 직함으로 찾는다
    assert peo is not None and peo.amount == 8_753_165


def test_title_row_inside_table_rsu_column_and_leading_marker() -> None:
    # SMR (CIK 1822966): 섹션 제목이 "Summary Executive Compensation Table"이고 SCT 제목은 표 첫 줄,
    # "RSUs ($)" 열, 값 앞에 붙은 각주 "(6) 38,686"
    _, ex = _parse(
        ["colspan=9|Summary Compensation Table"],
        ["Name and Principal Position", "Year", "Salary ($)", "Option Awards ($)(1)",
         "RSUs ($) (2)", "Non-equity Incentive plan compensation ($)(3)",
         "One-time bonus ($)(4)", "All other Compensation ($)(5)", "Total ($)"],
        ["John L. Hopkins", "2025", "632,615", "—", "2,899,987", "512,785", "—", "(6) 38,686",
         "4,084,073"],
        ["President and Chief", "2024", "613,817", "1,375,000", "1,000,000", "402,457", "—",
         "36,797", "3,428,071"],
        title="<p><b>Summary Executive Compensation Table</b></p>",
    )  # fmt: skip
    assert ex.confidence == "high" and ex.issues == []
    v = ex.rows[0].values
    assert v["stock_awards"].amount == 2_899_987 and v["all_other"].amount == 38_686
    assert v["all_other"].raw == "(6) 38,686"


def test_minus_zero_minus_cells_are_no_value() -> None:
    # UDR (CIK 74208): 값 없는 칸을 "-0-"로 적는다
    head = ["Name and Principal Position", "Year", "Salary ($)", "Bonus ($)", "Stock Awards ($)",
            "Option Awards ($)", "All Other Compensation ($)", "Total ($)"]  # fmt: skip
    _, ex = _parse(
        head,
        ["Thomas W. Toomey(2)", "2025", "900,000", "-0-", "9,010,120", "-0-", "23,318",
         "9,933,438"],
    )  # fmt: skip
    assert ex.confidence == "high" and ex.issues == []
    assert ex.rows[0].values["bonus"].amount is None
