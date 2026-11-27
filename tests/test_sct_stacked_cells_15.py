"""이슈 #13/#15: 평가 표본 SCT 칸·행 읽기 회귀 (실원문 표의 행을 그대로 옮긴 짧은 발췌).

칸 텍스트·숫자는 2026 DEF 14A 원문 그대로다 (빈 간격 칸·'$' 칸만 뺐다). 출처는 테스트마다 적는다.
"""

from kic_proxy_agent.ingest.comp_extract import extract_sct
from kic_proxy_agent.ingest.def14a_parser import parse_def14a

HEAD = [
    "Name and Principal Position", "Year", "Salary ($)", "Bonus ($)", "Stock Awards ($)(1)",
    "Option Awards ($)(2)", "Non-Equity Incentive Plan Compensation ($)(3)",
    "All Other Compensation ($)(4)", "Total ($)",
]  # fmt: skip


def _ex(*rows: list[str], head: list[str] = HEAD):
    tr = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in (head, *rows))
    html = f"<html><body><p><b>Summary Compensation Table</b></p><table>{tr}</table></body></html>"
    return extract_sct(parse_def14a(html))


def _people(ex) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for r in ex.rows:
        out.setdefault(r.name, []).append(r.year)
    return out


def test_years_stacked_in_one_cell_are_split_per_year() -> None:
    # AMGN (CIK 318154): 한 사람의 3개년 값이 칸마다 줄바꿈으로 쌓여 있다
    ex = _ex(
        ["Robert A. Bradway Chief Executive Officer and President", "2025 2024 2023",
         "1,925,409 1,869,242 1,786,977", "— — —", "12,599,589 12,599,930 11,138,503",
         "5,399,996 5,399,991 4,773,714", "3,907,000 3,845,000 4,264,000",
         "861,126 714,332 680,456", "24,693,120 24,428,495 22,643,650"],
        ["James E. Bradner Executive Vice President, Research and Development", "2025 2024",
         "1,238,580 1,214,331", "500,000 1,021,429", "3,359,787 9,528,772",
         "1,439,965 1,289,932", "1,675,000 1,661,000", "426,535 198,917",
         "8,639,867 14,914,381"],
    )  # fmt: skip
    assert ex.confidence == "high" and ex.issues == []
    assert _people(ex) == {
        "Robert A. Bradway Chief Executive Officer and President": [2025, 2024, 2023],
        "James E. Bradner Executive Vice President, Research and Development": [2025, 2024],
    }
    t2024 = ex.rows[1].values["total"]
    assert t2024.amount == 24_428_495 and t2024.raw == "24,428,495" and t2024.row == 1
    assert ex.rows[4].values["bonus"].amount == 1_021_429


def test_stacked_cells_with_uneven_counts_are_not_split() -> None:
    # 값 개수가 연도 수와 다르면 나누지 않는다 (지어내지 않고 low)
    ex = _ex(["Jane Doe Chief Executive Officer", "2025 2024", "100 200", "—", "300 400",
              "— —", "— —", "— —", "400 600"])  # fmt: skip
    assert ex.confidence == "low" and ex.rows == []


def test_split_footnote_marker_cells() -> None:
    # NET (CIK 1477333): 각주 "(2)"가 "(2" + ")" 두 칸으로 쪼개졌다
    head = ["Name and Principal Position", "Year", "Salary ($)", "Stock Awards ($)(1)",
            "Option Awards ($)", "All Other Compensation ($)", "Total ($)"]  # fmt: skip
    ex = _ex(
        ["Matthew Prince", "2025", "537,500", "(2", ")", "58,251,101", "—", "1,762,451", "(3)",
         "(4)", "60,551,052"],
        ["Chief Executive Officer", "2024", "400,000", "—", "—", "1,681,094", "2,081,094"],
        head=head,
    )  # fmt: skip
    assert ex.confidence == "high" and ex.issues == []
    assert list(_people(ex)) == ["Matthew Prince Chief Executive Officer"]
    assert ex.rows[0].values["stock_awards"].amount == 58_251_101


def test_superscript_marker_cell() -> None:
    # DASH (CIK 1792789): 각주 마커가 위 첨자 "⁽²⁾" 칸
    head = ["Name and Principal Position", "Year", "Salary ($)", "Stock Awards(1) ($)",
            "All Other Compensation ($)", "Total ($)"]  # fmt: skip
    ex = _ex(
        ["Tony Xu Chief Executive Officer", "2025", "300,000", "—", "131,864", "⁽²⁾", "431,864"],
        ["", "2024", "300,000", "—", "18,518", "318,518"],
        head=head,
    )  # fmt: skip
    assert ex.confidence == "high" and ex.issues == []
    assert ex.rows[0].values["total"].amount == 431_864


def test_spaced_markers_in_one_cell() -> None:
    # ASTS (CIK 1780312): 마커 칸 "(5) (6)"
    head = ["Name and Principal Position", "Year", "Salary ($)", "Bonus ($)",
            "Stock Awards ($)(1)", "Non-Equity Incentive Plan Compensation ($)(2)",
            "All Other Compensation ($)", "Total ($)"]  # fmt: skip
    ex = _ex(
        ["Andrew Johnson", "2025", "250,000", "-", "8,841,500", "(5) (6)", "475,000", "64,938",
         "(8)", "9,631,438"],
        ["Executive Vice President, Chief Financial Officer, and Chief Legal Officer", "2024",
         "163,826", "125,000", "2,531,250", "-", "184", "2,820,260"],
        head=head,
    )  # fmt: skip
    assert ex.confidence == "high" and ex.issues == []
    assert [r.year for r in ex.rows] == [2025, 2024]


def test_all_dash_row_with_marker_in_year_cell() -> None:
    # BMRN (CIK 1048477): 그해 NEO가 아니라 연도 칸에 각주 "(6)", 값 칸은 모두 '—'
    ex = _ex(
        ["Gregory R. Friberg, M.D. Executive Vice President", "2025", "705,654", "—",
         "4,618,557", "1,272,976", "424,200", "153,196", "7,174,583"],
        ["", "2024", "161,538", "250,000", "5,092,722", "1,491,512", "123,068", "102,719",
         "7,221,559"],
        ["", "(6)", "—", "—", "—", "—", "—", "—", "—"],
    )  # fmt: skip
    assert ex.confidence == "high" and ex.issues == []
    assert list(_people(ex).values()) == [[2025, 2024]]


def test_blank_name_row_skipping_a_year_is_same_person() -> None:
    # EL (CIK 1001250): Jueptner는 2024년 NEO가 아니어서 2025 다음 행이 2023
    head = ["Name and Principal Position", "Year(1)", "Salary ($)", "Bonus ($)",
            "Stock Awards ($)(2)", "Option Awards ($)(3)",
            "Non-Equity Incentive Plan Compensation ($)(4)",
            "Change in Pension Value and Nonqualified Deferred Compensation Earnings ($)(5)",
            "All Other Compensation ($)(6)", "Total ($)"]  # fmt: skip
    ex = _ex(
        ["Fabrizio Freda Former President and Chief Executive Officer", "2025", "2,100,000",
         "0", "9,000,032", "2,249,994", "3,096,850", "1,160,671", "185,855", "17,793,402"],
        ["", "2024", "2,100,000", "0", "7,499,838", "3,750,184", "3,092,450", "1,136,764",
         "272,337", "17,851,573"],
        ["Peter Jueptner Former Group President, International", "2025", "1,250,000", "0",
         "2,688,030", "671,988", "946,950", "170,140", "106,282", "5,833,390"],
        ["", "2023", "1,176,250", "0", "4,259,083", "879,380", "636,350", "148,602", "120,491",
         "7,220,156"],
        head=head,
    )  # fmt: skip
    assert ex.confidence == "high" and ex.issues == []
    assert _people(ex)["Peter Jueptner Former Group President, International"] == [2025, 2023]


def test_director_fees_column_counts_toward_total() -> None:
    # MCHP (CIK 827054): 이사를 겸한 CEO의 "Fees Earned or Paid in Cash" 열이 Total에 더해진다
    head = ["Name and Principal Position", "Year", "Salary ($) (1)", "Bonus ($) (2)",
            "Stock Awards ($) (3)", "Non-Equity Incentive Plan Compensation ($) (4)",
            "All Other Compensation ($) (5)", "Fees Earned or Paid in Cash ($) (6)",
            "Total ($)"]  # fmt: skip
    ex = _ex(
        ["Steve Sanghi, Chair of the Board, CEO and President", "2025", "398,525", "—",
         "20,961,651", "—", "18,077", "36,278", "21,414,531"],
        ["", "2024", "398,678", "14,209", "2,921,906", "446,389", "15,732", "—", "3,796,914"],
        head=head,
    )  # fmt: skip
    assert ex.confidence == "high" and ex.issues == []
    assert ex.rows[0].values["director_fees"].amount == 36_278
