"""이슈 #13: 실제 DEF 14A SCT 발췌 회귀 테스트 (네트워크 없음).

tests/fixtures/real_excerpts/*_sct.htm 은 SEC EDGAR 공개 위임장에서 SCT 제목 문단~표 끝을 그대로
잘라낸 발췌다(숫자 변경 없음). 기대값은 원문 표의 칸 값이다.
"""

from pathlib import Path

import pytest

from kic_proxy_agent.ingest.comp_extract import extract_sct, peo_total
from kic_proxy_agent.ingest.def14a_parser import parse_def14a

REAL = Path(__file__).parent / "fixtures" / "real_excerpts"


def _load(name: str):
    parsed = parse_def14a((REAL / f"{name}_sct.htm").read_bytes())
    return parsed, extract_sct(parsed)


def _by(ex, prefix: str, year: int):
    return next(r for r in ex.rows if r.name.startswith(prefix) and r.year == year)


def test_nvda_spacer_cells_marker_cells_and_title_on_second_row() -> None:
    # 유형: 값 칸 colspan≠머리말 colspan, 빈 간격 칸, 각주 마커 "(4)"가 별도 칸, 직함이 둘째 연도 행
    parsed, ex = _load("nvda")
    assert ex.confidence == "high" and ex.issues == []
    assert len(ex.rows) == 15
    huang = [r for r in ex.rows if r.name.startswith("Jen-Hsun Huang")]
    assert [r.year for r in huang] == [2026, 2025, 2024]
    assert {r.name for r in huang} == {"Jen-Hsun Huang President and CEO"}
    v = huang[0].values
    assert v["salary"].amount == 1_497_627 and v["all_other"].amount == 4_045_691
    assert v["total"].amount == 36_343_830 and v["total"].raw == "36,343,830"
    assert v["total"].doc_id == ex.table_doc_id
    peo = peo_total(ex, parsed)  # 발췌엔 ecd:PeoName이 없어 CEO 직함으로 찾는다
    assert peo is not None and peo.amount == 36_343_830


def test_amd_name_only_row_then_title_row_with_values() -> None:
    # 유형: 이름 줄(값 없음) 다음 줄에 직함+값, 머리말 colspan 2·3 vs 값 칸 4
    parsed, ex = _load("amd")
    assert ex.confidence == "high" and ex.issues == []
    assert len(ex.rows) == 13
    su = _by(ex, "Lisa T. Su", 2025)
    assert su.name == "Lisa T. Su Chair, President and Chief Executive Officer"
    assert su.values["stock_awards"].amount == 41_669_390
    assert su.values["bonus"].amount is None and su.values["bonus"].raw == "—"
    assert su.values["total"].amount == 55_161_779
    assert _by(ex, "Jean Hu", 2023).values["bonus"].amount == 2_000_000
    peo = peo_total(ex, parsed)
    assert peo is not None and peo.amount == 55_161_779


def test_wfc_non_bold_title_paragraph_and_column_letter_row() -> None:
    # 유형: SCT 제목이 굵지 않은 문단 → (#86) 제목 그 자체인 문단이라 SCT 섹션 헤딩으로 잡고, 표도 그 섹션에.
    # "(a)…(i)" 줄, "Bonus1 ($)"처럼 머리말에 붙은 각주 숫자
    parsed, ex = _load("wfc")
    sct = parsed.section("SCT")
    assert sct is not None and sct.heading == "2025 Summary Compensation Table"
    assert ex.table_doc_id is not None and ex.table_doc_id.startswith(sct.doc_id + "-TABLE-")
    assert ex.confidence == "high" and ex.issues == []
    assert len(ex.rows) == 10
    scharf = _by(ex, "Charles W. Scharf", 2025)
    assert scharf.values["bonus"].amount == 9_375_000
    assert scharf.values["total"].amount == 94_522_642
    # 사업부 CEO("CEO of CIB", "Co-CEO of …")는 PEO로 보지 않는다
    peo = peo_total(ex, parsed)
    assert peo is not None and peo.amount == 94_522_642


def test_tsla_zero_width_spacers_and_dash_total_stays_low() -> None:
    # 유형: 폭 없는 공백(U+200B) 간격 칸으로 칸 수가 머리행의 두 배. CEO Total이 "—"이면 지어내지 않고 low
    _, ex = _load("tsla")
    assert ex.confidence == "low"
    assert any("Elon Musk" in i and "Total" in i for i in ex.issues)
    taneja = _by(ex, "Vaibhav Taneja", 2024)
    assert taneja.values["total"].amount == 139_472_935
    musk = _by(ex, "Elon Musk", 2024)
    assert musk.values["total"].amount is None and musk.values["total"].raw.strip("\u200b") == "—"


def test_grid_expands_colspan_and_rowspan() -> None:
    html = """<p><b>Summary Compensation Table</b></p><table>
    <tr><td>Name</td><td>Year</td><td colspan="2">Salary ($)</td><td colspan="2">Stock Awards ($)</td>
        <td colspan="2">All Other ($)</td><td colspan="2">Total ($)</td></tr>
    <tr><td rowspan="2">Jane Roe, CEO</td><td>2025</td><td>$</td><td>100</td><td>$</td><td>200</td>
        <td>$</td><td>50</td><td>$</td><td>350</td></tr>
    <tr><td>2024</td><td>$</td><td>90</td><td>$</td><td>180</td><td>$</td><td>40</td>
        <td>$</td><td>310</td></tr>
    </table>"""
    parsed = parse_def14a(html)
    t = parsed.tables_in("SCT")[0]
    assert t.grid[1][0] == (0, 1) and t.grid[2][0] == (1, 2)  # rowspan 칸 다음 행은 한 칸 밀린다
    ex = extract_sct(parsed)
    assert ex.confidence == "high" and [r.year for r in ex.rows] == [2025, 2024]
    assert ex.rows[1].name == "Jane Roe, CEO" and ex.rows[1].values["total"].amount == 310


def test_partial_columns_sum_mismatch_is_low() -> None:
    # 열이 생략된 표도 구성 항목이 3개 이상이면 합계를 본다 (1 차이 넘으면 low)
    html = """<p><b>Summary Compensation Table</b></p><table>
    <tr><td>Name</td><td>Year</td><td>Salary ($)</td><td>Stock Awards ($)</td>
        <td>All Other Compensation ($)</td><td>Total ($)</td></tr>
    <tr><td>Jane Roe, CEO</td><td>2025</td><td>100</td><td>200</td><td>50</td><td>999</td></tr>
    </table>"""
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "low" and any("합계" in i for i in ex.issues)


@pytest.mark.parametrize(
    ("salary", "total"),
    [("Salary ($)", "Total (million) ($)"), ("Salary (‘000) ($)", "Total ($)")],  # TSLA Pro Forma
)
def test_non_dollar_unit_header_is_low(salary: str, total: str) -> None:
    html = f"""<p><b>Summary Compensation Table</b></p><table>
    <tr><td>Name</td><td>Year</td><td>{salary}</td><td>{total}</td></tr>
    <tr><td>Jane Roe, CEO</td><td>2025</td><td>100</td><td>100</td></tr></table>"""
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "low" and any("달러 단위" in i for i in ex.issues)


def test_pro_forma_sct_is_not_picked() -> None:
    html = """<p><b>Pro Forma Summary Compensation Table</b></p><table>
    <tr><td>Name</td><td>Year</td><td>Salary ($)</td><td>Total ($)</td></tr>
    <tr><td>Jane Roe, CEO</td><td>2026</td><td>100</td><td>100</td></tr></table>
    <p><b>Summary Compensation Table</b></p><table>
    <tr><td>Name</td><td>Year</td><td>Salary ($)</td><td>Total ($)</td></tr>
    <tr><td>Jane Roe, CEO</td><td>2025</td><td>80</td><td>80</td></tr></table>"""
    ex = extract_sct(parse_def14a(html))
    assert [r.year for r in ex.rows] == [2025] and ex.table_doc_id == "SEC-SCT-2-TABLE-1"


def test_omc_incentive_column_split_into_labeled_sub_columns() -> None:
    # 유형: 'Non-Equity Incentive Plan Compensation (1)' 머리 칸 하나 아래 'Incentive Award' →
    # 'Cash Portion' | 'Value of Long-Term Equity Portion at Grant Date / RSUs/Options' 두 하위 열.
    # 두 하위 칸 값은 그 머리 열 하나의 값(합)이고, 칸마다 원문 위치를 parts에 남긴다.
    _, ex = _load("omc")
    assert ex.confidence == "high" and ex.issues == []
    assert len(ex.rows) == 12
    wren_23 = _by(ex, "John D. Wren", 2023).values
    neip = wren_23["non_equity_incentive"]
    assert neip.amount == 9_500_000 + 2_500_000
    assert [(p.raw, p.amount) for p in neip.parts] == [
        ("9,500,000", 9_500_000),
        ("2,500,000", 2_500_000),
    ]
    assert len({(p.row, p.col) for p in neip.parts}) == 2
    assert wren_23["total"].amount == 20_150_620
    wren_25 = _by(ex, "John D. Wren", 2025).values
    assert wren_25["option_awards"].amount == 69_280_000
    assert wren_25["non_equity_incentive"].amount is None  # 두 하위 칸 모두 '—'
    assert _by(ex, "Daryl D. Simm", 2024).values["non_equity_incentive"].amount == 5_000_000


def test_two_values_under_one_header_without_sub_headers_stay_low() -> None:
    # 하위 머리말 없이 한 머리 칸(colspan 2) 아래 값이 둘이면 어느 값인지 모른다 → low 그대로
    html = """<p><b>Summary Compensation Table</b></p><table>
    <tr><td>Name</td><td>Year</td><td>Salary ($)</td><td colspan="2">Bonus ($)</td>
        <td>All Other Compensation ($)</td><td>Total ($)</td></tr>
    <tr><td>Jane Roe, CEO</td><td>2025</td><td>100</td><td>20</td><td>30</td><td>50</td>
        <td>200</td></tr></table>"""
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "low" and ex.rows == []
