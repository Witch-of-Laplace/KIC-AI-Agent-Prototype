"""이슈 #13/#15: 평가 표본 SCT 칸 읽기 회귀 (실원문 표의 행을 그대로 옮긴 짧은 발췌, 네트워크 없음).

칸 텍스트·숫자는 2026 DEF 14A 원문 그대로다 (빈 간격 칸만 뺐다). 출처는 테스트마다 적는다.
"""

from kic_proxy_agent.ingest.comp_extract import extract_sct
from kic_proxy_agent.ingest.def14a_parser import parse_def14a


def _sct(header: list[str], *rows: list[str]) -> str:
    tr = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in (header, *rows))
    return f"<html><body><p><b>Summary Compensation Table</b></p><table>{tr}</table></body></html>"


def _ex(html: str):
    return extract_sct(parse_def14a(html))


def _total(ex, prefix: str, year: int) -> float | None:
    row = next(r for r in ex.rows if r.name.startswith(prefix) and r.year == year)
    return row.values["total"].amount


def test_currency_dash_and_na_cells_are_blank_not_bad_numbers() -> None:
    # AXON (CIK 1069183) 2025 행 '$—', FMC (CIK 37785) 연금 칸 'N/A' — 값 없는 칸이다
    head = [
        "Name and Principal Position", "Year", "Salary ($)", "Bonus ($)", "Stock Awards (1) ($)",
        "Non-Equity Incentive Plan Compensation (2) ($)", "All Other Compensation (3) ($)",
        "Total ($)",
    ]  # fmt: skip
    ex = _ex(_sct(
        head,
        ["Patrick Smith", "2025", "$31,201", "$—", "$—", "$—", "$8,800", "$40,001"],
        ["Chief Executive Officer", "2024", "31,201", "—", "164,463,091", "—", "31,429",
         "164,525,721"],
    ))  # fmt: skip
    assert ex.issues == [] and ex.confidence == "high"
    smith = next(r for r in ex.rows if r.year == 2025)
    assert smith.values["bonus"].amount is None and smith.values["bonus"].raw == "$—"
    assert smith.values["total"].amount == 40_001

    head = [
        "Name and Principal Position", "Year", "Salary ($)", "Stock Awards ($)",
        "Non-Equity Incentive Plan Compensation ($)",
        "Change in Pension Value and Nonqualified Deferred Compensation Earnings ($)",
        "All Other Compensation ($)", "Total ($)",
    ]  # fmt: skip
    ex = _ex(_sct(head, ["Pierre Brondeau Chairman", "2025", "1", "2", "3", "N/A", "4", "10"]))
    assert ex.issues == [] and ex.rows[0].values["pension_nqdc_change"].amount is None


def test_broken_footnote_mark_after_amount() -> None:
    # CRWV (CIK 1769628): '786,06810)' — 원문 각주 "(10)"의 여는 괄호가 빠짐
    head = [
        "Name and Principal Position", "Year", "Salary ($)", "Bonus ($)(1)",
        "Stock Awards ($)(2)", "All Other Compensation ($)", "Total ($)",
    ]  # fmt: skip
    ex = _ex(_sct(
        head,
        ["Brannin McBee Chief Development Officer and Co-Founder", "2025", "591,453", "600,000",
         "—", "786,06810)", "1,977,521"],
    ))  # fmt: skip
    assert ex.rows[0].values["all_other"].amount == 786_068
    assert ex.issues == []


def test_filing_rounding_within_one_basis_point_is_not_misalignment() -> None:
    # AFG (CIK 1042046) 2024: 구성 항목 합계 11,545,777 vs Total 11,545,807 (원문 자체 끝자리 차이)
    head = [
        "Name and Principal Position", "Year", "Salary ($)", "Bonus ($)", "Stock Awards ($)",
        "Non-Equity Incentive Plan Compensation ($)", "All Other Compensation ($)", "Total ($)",
    ]  # fmt: skip
    ok = ["S. Craig Lindner Co-Chief Executive Officer", "2024", "1,500,000", "—", "5,000,000",
          "4,000,000", "1,045,777", "11,545,807"]  # fmt: skip
    ex = _ex(_sct(head, ok))
    assert ex.issues == [] and _total(ex, "S. Craig", 2024) == 11_545_807
    # HWM (CIK 4281) Marchuk 2024: 8,556,108 vs 4,459,105 — 열 어긋남 수준 차이는 그대로 low
    bad = ["Neil E. Marchuk Executive Vice President", "2024", "700,000", "0", "6,352,858",
           "1,400,000", "103,250", "4,459,105"]  # fmt: skip
    ex = _ex(_sct(head, bad))
    assert ex.confidence == "low" and "8,556,108 ≠ Total 4,459,105" in ex.issues[0]


def test_column_header_synonyms() -> None:
    # UTHR (CIK 1082554) 'Restricted Stock Units'·'Stock Options', TPL (CIK 1811074) 'Change in
    # Actuarial Present Value…', HSY (CIK 47111) 'Non- Equity Incentive Plan Compen- sation'
    head = [
        "Name and Principal Position", "Year", "Salary(1) ($)", "Restricted Stock Units(2) ($)",
        "Stock Options(2) ($)", "Non- Equity Incentive Plan Compen- sation(5) ($)",
        "Change in Actuarial Present Value of Accumulated Benefits(3)",
        "All Other Compensation(5) ($)", "Total ($)",
    ]  # fmt: skip
    ex = _ex(_sct(
        head,
        ["Martine Rothblatt Chairperson and Chief Executive Officer", "2025", "1,545,005",
         "6,067,990", "6,075,804", "4,281,875", "55,898", "12,400", "18,038,972"],
    ))  # fmt: skip
    assert ex.issues == [] and ex.confidence == "high"
    v = ex.rows[0].values
    assert v["stock_awards"].amount == 6_067_990 and v["option_awards"].amount == 6_075_804
    assert v["non_equity_incentive"].amount == 4_281_875
    assert v["pension_nqdc_change"].amount == 55_898


def test_supplemental_total_without_pension_column() -> None:
    # DOW (CIK 1751788): 'Total Without Change in Pension' 보조 열은 Total·구성 항목이 아니다
    head = [
        "Name and Principal Position", "Year", "Salary ($)", "Bonus ($)", "Stock Awards ($)(a)",
        "Option Awards ($)(b)", "Non-Equity Incentive Plan Compensation ($)(c)",
        "Change in Pension Value and Nonqualified Deferred Compensation Earnings ($)(d)",
        "All Other Compensation ($)(e)", "Total ($)", "Total Without Change in Pension ($)",
    ]  # fmt: skip
    ex = _ex(_sct(
        head,
        ["Jim Fitterling", "2025", "1,695,200", "-", "11,910,628", "2,970,005", "533,988",
         "1,431,266", "537,690", "19,078,777", "17,647,511"],
    ))  # fmt: skip
    assert ex.issues == [] and _total(ex, "Jim Fitterling", 2025) == 19_078_777
