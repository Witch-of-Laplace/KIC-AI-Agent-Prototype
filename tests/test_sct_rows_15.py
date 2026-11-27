"""이슈 #13/#15: 평가 표본 SCT 행·사람 묶기 회귀 (실원문 표의 행을 그대로 옮긴 짧은 발췌).

칸 텍스트·숫자는 2026 DEF 14A 원문 그대로다 (빈 간격 칸·'$' 칸만 뺐다). 출처는 테스트마다 적는다.
"""

from kic_proxy_agent.ingest.comp_extract import extract_sct
from kic_proxy_agent.ingest.def14a_parser import parse_def14a

HEAD = [
    "Name and Principal Position", "Year", "Salary ($)", "Stock Awards ($)(1)",
    "Non-Equity Incentive Plan Compensation ($)(2)", "All Other Compensation ($)(3)", "Total ($)",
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


def test_year_only_rows_of_new_neo_are_not_unreadable_totals() -> None:
    # SWKS (CIK 4127): Brace는 2025 신임 — 2024·2023 행은 연도만 있고 칸이 비었다
    ex = _ex(
        ["Philip G. Brace(4)", "2025", "571,154", "22,608,588", "1,155,048", "201,816(5)",
         "24,536,606"],
        ["Chief Executive Officer and President", "2024", "", "", "", "", ""],
        ["", "2023", "", "", "", "", ""],
        ["Liam K. Griffin(7)", "2025", "745,675", "10,416,730", "0", "13,554,636(8)",
         "24,717,041"],
        ["Former Chairman, Chief Executive Officer &amp; President", "2024", "1,175,002",
         "15,523,244", "1,370,289", "27,992", "18,096,527"],
    )  # fmt: skip
    assert ex.issues == [] and ex.confidence == "high"
    assert _people(ex) == {
        "Philip G. Brace Chief Executive Officer and President": [2025],
        "Liam K. Griffin Former Chairman, Chief Executive Officer & President": [2025, 2024],
    }


def test_all_dash_rows_are_no_comp_years_and_keep_wrapped_title() -> None:
    # TREX (CIK 1069878): Gandhi 2024·2023, Rudolph 2023 행은 모든 칸 '—' (그해 NEO 아님)
    ex = _ex(
        ["Prithvi S. Gandhi (7)", "2025", "129,231", "500,000", "98,446", "223,910", "951,587"],
        ["Sr. Vice President and", "2024", "—", "—", "—", "—", "—"],
        ["Chief Financial Officer", "2023", "—", "—", "—", "—", "—"],
        ["Jacob T. Rudolph (9)", "2025", "375,000", "430,100", "221,220", "110,067",
         "1,136,387"],
        ["Sr. Vice President and Chief", "2024", "350,000", "402,050", "238,392", "101,478",
         "1,091,920"],
        ["Human Resources Officer", "2023", "—", "—", "—", "—", "—"],
    )  # fmt: skip
    assert ex.issues == [], ex.issues
    assert _people(ex) == {
        "Prithvi S. Gandhi Sr. Vice President and Chief Financial Officer": [2025],
        "Jacob T. Rudolph Sr. Vice President and Chief Human Resources Officer": [2025, 2024],
    }


def test_wrapped_title_words_are_not_a_new_person() -> None:
    # AVY (CIK 8818): "SVP & Chief" / "Human Resources Officer" — 값 있는 셋째 연도 행
    ex = _ex(
        ["Deena Baker-Nel(6)", "2025", "562,154", "1,492,673", "133,380", "151,513", "2,339,720"],
        ["SVP &amp; Chief", "2024", "518,646", "690,688", "349,272", "197,506", "1,756,112"],
        ["Human Resources Officer", "2023", "481,277", "1,120,641", "0", "114,973",
         "1,716,891"],
    )  # fmt: skip
    assert ex.issues == [] and list(_people(ex)) == [
        "Deena Baker-Nel SVP & Chief Human Resources Officer"
    ]


def test_dash_row_without_year_and_title_plus_dash_row() -> None:
    # NTRS (CIK 73124) 행 6: 연도 칸까지 모두 '—', TTD (CIK 1671933) 행 12: 직함 + '—' 하나
    ex = _ex(
        ["DAVID W. FOX, JR. Chief Financial Officer", "2025", "646,250", "1,533,225",
         "1,147,500", "124,098", "3,451,073"],
        ["", "2024", "560,000", "726,040", "657,000", "74,222", "2,017,262"],
        ["", "—", "—", "—", "—", "—", "—"],
        ["Vivek Kundra (6)", "2025", "453,699", "4,639,873", "4,539,958", "19,346",
         "9,652,876"],
        ["Chief Operating Officer", "—", "", "", "", "", ""],
    )  # fmt: skip
    assert ex.issues == [], ex.issues
    assert _people(ex)["Vivek Kundra Chief Operating Officer"] == [2025]


def test_title_in_its_own_unlabeled_column() -> None:
    # R (CIK 85961): 머리말 "Name" | "Principal Position" — 직함이 열 KEY 없는 칸에
    head = ["Name", "Principal Position", *HEAD[1:]]
    ex = _ex(
        ["John J. Diez", "President and COO", "2025", "800,001", "3,068,262", "896,200",
         "114,770", "4,879,233"],
        ["", "", "2024", "705,001", "2,346,779", "563,084", "101,801", "3,716,665"],
        head=head,
    )  # fmt: skip
    assert ex.issues == [] and list(_people(ex)) == ["John J. Diez President and COO"]


def test_officer_and_principal_position_header_is_the_name_column() -> None:
    # APD (CIK 2969): 머리말 "Officer and Principal Position"
    head = ["Officer and Principal Position", *HEAD[1:]]
    ex = _ex(
        ["Eduardo Menezes Chief Executive Officer", "2025", "810,846", "10,918,501", "—",
         "79,940", "11,809,287"],
        head=head,
    )  # fmt: skip
    assert ex.issues == [] and ex.rows[0].name == "Eduardo Menezes Chief Executive Officer"


def test_all_dash_peo_rows_still_unreadable() -> None:
    # TSLA (CIK 1318605): Musk 행은 Total까지 '—' — 첫 사람의 행이므로 값 없는 PEO 행으로 남는다
    ex = _ex(["Elon Musk Technoking of Tesla and Chief Executive Officer", "2024", "—", "—", "—",
              "—", "—"])  # fmt: skip
    assert ex.confidence == "low" and "Total 값을 읽지 못함" in ex.issues[0]
